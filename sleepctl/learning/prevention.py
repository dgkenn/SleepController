"""Wake prevention: does warming the bed when an awakening looks likely prevent it, and by how much?

Every pre-empt EPISODE is logged to ``steer_events`` (maneuver "preempt"): acted, or withheld at
random (``preempt_withhold_frac``) as the control, with the warm dose it ran (``dose_f``). The
resolver marks ``caused_wake`` when an awakening followed within the horizon (45 min: the water
needs ~15 min to reach the skin).

From that ledger, each night:

  - the DOSE POLICY: per dose on the ladder, a Beta posterior of "no awakening followed" over the
    acted episodes. The controller draws each episode's dose from it (Thompson sampling), so the
    dose that prevents more gets used more;
  - the VERDICT: the awakening rate after acted episodes against withheld ones. Withheld episodes
    also measure the trigger itself: how often an awakening really followed (its precision).
    Recall comes from the awakenings: how many had an episode start in the 45 min before them.

Public-safe summary: counts and rates only.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional

#: Nights whose episodes say nothing about prevention. 2026-12-02: the Pod 3's under-body
#: reading was taken as "running warm" all night (see config.bed_temp_comfort_signals), so
#: pre-emption ran continuously on a false signal.
VOID_NIGHTS = ("2026-12-02",)

#: Beta prior of "prevented" per dose: weakly optimistic, so every dose gets tried.
PRIOR = (2.0, 1.0)
MIN_PER_ARM = 15
HORIZON_MIN = 45.0


def _rows(conn, direction: str = "warm") -> list:
    """``(applied, caused_wake, dose_f, ts, randomised)`` of the resolved episodes that moved
    (or would have moved) the bed in ``direction``; warm and cool are never pooled. Rows from
    before the direction was recorded are warm, and were all randomised."""
    try:
        from sleepctl.learning import bed_faults
        void = tuple(sorted(set(VOID_NIGHTS) | bed_faults.nights(conn)))
        have = {r[1] for r in conn.execute("PRAGMA table_info(steer_events)").fetchall()}
        way = "COALESCE(direction, 'warm')" if "direction" in have else "'warm'"
        rnd = "COALESCE(randomised, 1)" if "randomised" in have else "1"
        dose = "dose_f" if "dose_f" in have else "NULL"
        where, args = f"maneuver = 'preempt' AND resolved = 1 AND {way} = ?", [direction]
        if "night_date" in have:
            where += f" AND COALESCE(night_date, '') NOT IN ({','.join('?' * len(void))})"
            args += void
        return conn.execute(f"SELECT applied, caused_wake, {dose}, ts, {rnd} FROM steer_events "
                            f"WHERE {where}", args).fetchall()
    except Exception:
        return []


def dose_policy(conn, ladder: List[float]) -> Dict[float, tuple]:
    """{dose: (alpha, beta)} of P(no awakening followed) for acted WARM episodes at that dose."""
    pol = {float(d): list(PRIOR) for d in ladder}
    for applied, woke, dose, _, _r in _rows(conn):
        if not applied or dose is None or woke is None:
            continue
        d = min(pol, key=lambda x: abs(x - float(dose)))
        if abs(d - float(dose)) > 0.26:
            continue
        pol[d][0 if not woke else 1] += 1.0
    return {d: tuple(v) for d, v in pol.items()}


def _rate(n_woke: int, n: int) -> Optional[float]:
    return round(n_woke / n, 3) if n else None


def _verdict(conn, direction: str) -> dict:
    rows = [r for r in _rows(conn, direction) if r[4]]     # randomised nights only
    acted = [r for r in rows if r[0] and r[1] is not None]
    held = [r for r in rows if not r[0] and r[1] is not None]
    ra, rh = _rate(sum(1 for r in acted if r[1]), len(acted)), _rate(
        sum(1 for r in held if r[1]), len(held))
    verdict, diff = "collecting", None
    if len(acted) >= MIN_PER_ARM and len(held) >= MIN_PER_ARM and ra is not None and rh is not None:
        diff = round(rh - ra, 3)
        se = math.sqrt(ra * (1 - ra) / len(acted) + rh * (1 - rh) / len(held)) or 1e-9
        z = diff / se
        verdict = ("prevents awakenings" if z > 1.64 else
                   "makes awakenings more likely" if z < -1.64 else "no clear effect yet")
    return {"acted": len(acted), "withheld": len(held), "wake_rate_acted": ra,
            "wake_rate_withheld": rh, "prevented_share": diff, "verdict": verdict}


def summary(conn) -> dict:
    """The warm pre-empt's verdict (top level), the cool one's apart (``cool``)."""
    out = _verdict(conn, "warm")
    by_dose = {}
    for r in [r for r in _rows(conn) if r[0] and r[1] is not None]:
        if r[2] is None:
            continue
        k = f"{float(r[2]):+.1f}"
        n, w = by_dose.get(k, (0, 0))
        by_dose[k] = (n + 1, w + (1 if r[1] else 0))
    return {**out, "cool": _verdict(conn, "cool"),
            # Of the withheld episodes, how often an awakening really followed: the trigger's
            # precision (acted ones are changed by the treatment).
            "trigger_precision": out["wake_rate_withheld"],
            "by_dose": {k: {"episodes": n, "wake_rate": _rate(w, n)} for k, (n, w)
                        in sorted(by_dose.items())},
            "recall": _recall(conn)}


def _recall(conn) -> Optional[dict]:
    """Share of detected awakenings (last 30 nights) that had a pre-empt episode START in the
    ``HORIZON_MIN`` before them (acted or withheld: the trigger's reach, not the treatment)."""
    from datetime import datetime, timedelta
    try:
        eps = sorted(datetime.fromisoformat(str(t)) for (t,) in conn.execute(
            "SELECT ts FROM steer_events WHERE maneuver = 'preempt'").fetchall())
        rows = conn.execute(
            "SELECT ts FROM raw_samples WHERE wake_event = 1 AND ts >= ? ORDER BY ts",
            ((datetime.now() - timedelta(days=30)).isoformat(),)).fetchall()
    except Exception:
        return None
    wakes, last = [], None
    for (ts,) in rows:
        try:
            t = datetime.fromisoformat(str(ts))
        except Exception:
            continue
        if last is None or (t - last).total_seconds() > 600:      # one awakening per 10 min
            wakes.append(t)
        last = t
    if not wakes:
        return {"awakenings": 0, "caught": 0, "recall": None}
    import bisect
    caught = 0
    for w in wakes:
        i = bisect.bisect_right(eps, w)
        if i and (w - eps[i - 1]).total_seconds() <= HORIZON_MIN * 60:
            caught += 1
    return {"awakenings": len(wakes), "caught": caught, "recall": round(caught / len(wakes), 3)}


__all__ = ["dose_policy", "summary"]
