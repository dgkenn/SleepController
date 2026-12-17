"""Your comfortable temperature, from what you actually choose in bed.

The comfort band was measured in August (a summer comfort sweep, awake, plus one night's
awakenings at 70-72 F) and has only ever moved on morning check-ins, which stopped. By
December the same person was setting 76.5 F and holding it all night, then 89-90 F towards
morning, while the controller's neutral sat at 70 F and its band capped it near 73 F: the
bed was calibrated to a different season. Preferences drift (season, bedding, room), and the
most reliable signal is the one the user gives without being asked: the temperature they set
and keep.

Per night (noon-to-noon, 19:00-10:00 only), every minute of a **Manual** setting while a
session runs counts as a vote for that temperature, and every adopted **hand on the Pod/app**
(``user_override_adopted``, never a side switched off) counts as 30 minutes at the level they
set. Each night is summarised by its time-weighted median overall and per phase (early before
01:00, middle 01:00-04:30, late after 04:30), stored in ``settings_kv`` (``comfort_revealed``,
private) so the 7-day ``state_history`` window is not the memory.

Across nights the summaries are combined with recency weights (half-life ``HALF_LIFE_NIGHTS``)
so last month's season fades. The result is **asymmetric** on purpose: when you have chosen
warmer than the controller's neutral, the bed moves to your choice at once (being cold all
night is the failure being fixed); when you have chosen cooler, it moves only part of the way
per night of evidence.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

KV_KEY = "comfort_revealed"
HALF_LIFE_NIGHTS = 7.0
MIN_NIGHT_MINUTES = 20.0       # a night needs this much chosen time to count
OVERRIDE_MINUTES = 30.0        # weight of one hand on the Pod/app
KEEP_NIGHTS = 90
MAX_LATE_EXTRA_F = 4.0         # late-night warmth above the neutral, at most
MAX_EARLY_MIDDLE_EXTRA_F = 3.0
MIN_F, MAX_F = 60.0, 95.0      # a chosen temperature outside this is not a comfort choice
#: Asleep in Auto on a temperature you left alone: evidence, weaker than a choice (per minute).
ACCEPTED_WEIGHT = 0.3
ASLEEP_STATES = ("maintenance", "wake_window", "wake_recovery")
#: Taps this close together are one choice (the last one).
BURST_S = 120.0
#: The learned temperature rises at most this much above the earlier nights' in one night.
#: 2026-12-06 the user, frozen by two hours at max cold, set 92 F and kept it: a rescue, which
#: says "that was too cold", not "92 F is right". Learned at once, it moved the neutral from
#: 81 F to 92 F (band 90-95 F) for the next night. Warmer still wins quickly, over nights.
MAX_RISE_PER_NIGHT_F = 4.0


def _phase(t: datetime) -> str:
    h = t.hour + t.minute / 60.0
    if 12 <= h or h < 1.0:
        return "early"
    return "middle" if h < 4.5 else "late"


def _night_of(t: datetime) -> str:
    return (t.date() if t.hour >= 12 else t.date() - timedelta(days=1)).isoformat()


def _in_night(t: datetime) -> bool:
    return t.hour >= 19 or t.hour < 10


def _parse(ts) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts))
    except Exception:
        return None
    return d.replace(tzinfo=None) if d.tzinfo is not None else d


def weighted_median(pairs: List[Tuple[float, float]]) -> Optional[float]:
    pts = sorted((v, w) for v, w in pairs if w > 0 and math.isfinite(v))
    total = sum(w for _, w in pts)
    if total <= 0:
        return None
    acc = 0.0
    for v, w in pts:
        acc += w
        if acc >= total / 2.0:
            return v
    return pts[-1][0]


def _kv_get(conn, default):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        return json.loads(row[0]) if row and row[0] else default
    except Exception:
        return default


def _kv_set(conn, value) -> None:
    try:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                     "DO UPDATE SET value = excluded.value", (KV_KEY, json.dumps(value)))
        conn.commit()
    except Exception:
        pass


def _samples(conn, since: datetime) -> Dict[str, Dict[str, List[Tuple[float, float]]]]:
    """{night: {phase: [(°F, minutes)]}} from state_history + adopted overrides."""
    from sleepctl.controller.calibration import level_to_fahrenheit
    out: Dict[str, Dict[str, List[Tuple[float, float]]]] = {}

    def add(t: datetime, f: float, minutes: float) -> None:
        if not _in_night(t) or not (MIN_F <= f <= MAX_F):
            return
        out.setdefault(_night_of(t), {}).setdefault(_phase(t), []).append((f, minutes))

    try:
        rows = conn.execute("SELECT ts, state, mode, extra FROM state_history WHERE ts >= ? "
                            "ORDER BY ts", (since.isoformat(),)).fetchall()
    except Exception:
        rows = []
    prev_t = None
    for ts, state, mode, extra in rows:
        t = _parse(ts)
        if t is None:
            continue
        gap = 1.0 if prev_t is None else max(0.0, min(5.0, (t - prev_t).total_seconds() / 60.0))
        prev_t = t
        st = str(state or "").lower()
        if st in ("idle", "off", ""):
            continue
        try:
            e = json.loads(extra) if isinstance(extra, str) else (extra or {})
        except Exception:
            continue
        if e.get("power_on") is False:
            continue
        if str(mode or "") == "manual":
            if e.get("manual_by_limit"):
                continue          # the night cold limit's setting, not yours
            try:
                f = float(e.get("manual_target_f"))
            except (TypeError, ValueError):
                continue
            if math.isfinite(f):
                add(t, f, gap)
        elif str(mode or "") == "auto" and st in ASLEEP_STATES:
            # Asleep on a temperature you did not change is evidence too, if weaker than a
            # choice: 2026-12-04 the bed sat at 81 F for 7.5 h after a 99 F bedtime blast and
            # nobody touched it.
            try:
                f = float(target_f_of(e))
            except (TypeError, ValueError):
                continue
            if math.isfinite(f):
                add(t, f, gap * ACCEPTED_WEIGHT)
    try:
        evs = conn.execute("SELECT ts, data FROM events WHERE code = 'user_override_adopted' "
                           "AND ts >= ?", (since.isoformat(),)).fetchall()
    except Exception:
        evs = []
    # A burst of taps is ONE choice: only its last level counts. 2026-12-04 01:25 seven taps in
    # 12 s walked the bed from -9 to +56; counted one by one they were seven 30-min votes at
    # 81-99 F, which would have set the next night at ~89 F.
    taps = []
    for ts, data in evs:
        t = _parse(ts)
        try:
            d = json.loads(data or "{}")
            lvl = d.get("observed_level")
            if t is None or lvl is None or d.get("side_off"):
                continue
            taps.append((t, int(lvl)))
        except Exception:
            continue
    taps.sort()
    for i, (t, lvl) in enumerate(taps):
        if i + 1 < len(taps) and (taps[i + 1][0] - t).total_seconds() <= BURST_S:
            continue                                   # superseded within the burst
        add(t, float(level_to_fahrenheit(lvl)), OVERRIDE_MINUTES)
    return out


def target_f_of(extra: dict) -> float:
    """The temperature the bed was told to hold, from a state_history row's extra."""
    from sleepctl.controller.calibration import level_to_fahrenheit
    lvl = extra.get("device_target_level")
    if lvl is None:
        raise ValueError("no level")
    return float(level_to_fahrenheit(int(lvl)))


def update(conn, now: Optional[datetime] = None) -> Dict[str, dict]:
    """Summarise every night still in the 7-day history into the stored record."""
    now = now or datetime.now()
    nights = _kv_get(conn, {}) or {}
    # Every night counts, including one still running: what you chose tonight is as much your
    # choice as last night's. (Skipping "tonight" while the clock read 00:00-10:00 threw away the
    # night just slept whenever the box restarted before 10:00 -- 2026-12-04 it learned from
    # 12-01 and missed 12-03's 76.5 F.)
    for night, phases in _samples(conn, now - timedelta(days=7)).items():
        all_pairs = [p for ps in phases.values() for p in ps]
        minutes = sum(w for _, w in all_pairs)
        if minutes < MIN_NIGHT_MINUTES:
            continue
        rec = {"all": weighted_median(all_pairs), "minutes": round(minutes, 1)}
        for ph in ("early", "middle", "late"):
            ps = phases.get(ph) or []
            rec[ph] = weighted_median(ps) if sum(w for _, w in ps) >= MIN_NIGHT_MINUTES else None
        nights[night] = rec
    nights = dict(sorted(nights.items())[-KEEP_NIGHTS:])
    _kv_set(conn, nights)
    return nights


def revealed(conn, now: Optional[datetime] = None) -> Optional[dict]:
    """The neutral (and per-phase extra warmth) your recent choices reveal, or None."""
    now = now or datetime.now()
    nights = update(conn, now)
    # A fever night's choices (learning.thermal_strategy) are the fever's, not your comfort:
    # kept on record, left out of what the bed learns.
    try:
        from sleepctl.learning.thermal_strategy import excluded_nights
        skip = excluded_nights(conn)
    except Exception:
        skip = set()
    if skip:
        nights = {n: r for n, r in nights.items() if n not in skip}
    if not nights:
        return None
    latest = max(datetime.fromisoformat(n) for n in nights)
    allp: List[Tuple[float, float]] = []
    per: Dict[str, List[Tuple[float, float]]] = {"early": [], "middle": [], "late": []}
    n_eff = 0.0
    for night, rec in nights.items():
        age = (latest - datetime.fromisoformat(night)).days
        w = 0.5 ** (age / HALF_LIFE_NIGHTS) * min(1.0, float(rec.get("minutes", 0)) / 120.0)
        if rec.get("all") is None or w <= 0:
            continue
        allp.append((float(rec["all"]), w))
        n_eff += w
        for ph in per:
            if rec.get(ph) is not None:
                per[ph].append((float(rec[ph]), w))
    neutral = weighted_median(allp)
    if neutral is None:
        return None
    phase_f = {}
    for ph, pairs in per.items():
        m = weighted_median(pairs)
        if m is not None:
            phase_f[ph] = round(m, 2)
    latest_rec = nights.get(latest.date().isoformat()) or {}
    # The same, without the latest night: the reference a single night may rise above by at
    # most MAX_RISE_PER_NIGHT_F (blend).
    prev = [(float(rec["all"]), 0.5 ** ((latest - datetime.fromisoformat(n)).days
                                         / HALF_LIFE_NIGHTS)
             * min(1.0, float(rec.get("minutes", 0)) / 120.0))
            for n, rec in nights.items()
            if n != latest.date().isoformat() and rec.get("all") is not None]
    prev_neutral = weighted_median([p for p in prev if p[1] > 0])
    # ...and what the bed actually USED before the latest night: there, too, the most recent
    # warmer night won (blend). The rise is measured from that, not from an older median
    # (which put 2026-12-06 at 80.5 F, below the 81 F the user had slept on).
    earlier = sorted(n for n, rec in nights.items()
                     if n != latest.date().isoformat() and rec.get("all") is not None)
    if prev_neutral is not None and earlier:
        prev_neutral = max(prev_neutral, float(nights[earlier[-1]]["all"]))
    return {"neutral_f": round(neutral, 2), "phase_f": phase_f,
            "prev_neutral_f": round(prev_neutral, 2) if prev_neutral is not None else None,
            "phase_extra_f": phase_extra(phase_f, neutral), "n_eff": round(n_eff, 2),
            "nights": len(allp), "latest_night": latest.date().isoformat(),
            "latest_f": latest_rec.get("all")}


def phase_extra(phase_f: dict, neutral_f: float) -> Dict[str, float]:
    """How much warmer than ``neutral_f`` you have chosen each phase, capped. Measured from the
    neutral the bed will USE: from a lower one, +4 F of late warmth stacked on a raised neutral
    would run the bed warmer than anything you slept at."""
    out = {}
    for ph, m in (phase_f or {}).items():
        if m is None:
            continue
        cap = MAX_LATE_EXTRA_F if ph == "late" else MAX_EARLY_MIDDLE_EXTRA_F
        out[ph] = round(max(0.0, min(cap, float(m) - float(neutral_f))), 2)
    return out


def blend(model_neutral_f: float, rev: Optional[dict]) -> Tuple[float, str]:
    """Tonight's neutral from the model's and your revealed one (asymmetric, see module)."""
    if not rev:
        return model_neutral_f, "no recent choices to learn from"
    r = float(rev["neutral_f"])
    # The most recent night you chose WARMER wins at once, even over older cooler nights:
    # being cold is the failure; cooler evidence only ever pulls down gradually.
    latest = rev.get("latest_f")
    if latest is not None and float(latest) > r:
        r = float(latest)
    prev = rev.get("prev_neutral_f")
    capped = ""
    if prev is not None and r > float(prev) + MAX_RISE_PER_NIGHT_F:
        r = round(float(prev) + MAX_RISE_PER_NIGHT_F, 2)
        capped = f" (rising at most {MAX_RISE_PER_NIGHT_F:.0f} F a night from {float(prev):.1f} F)"
    if r >= model_neutral_f:
        if capped:
            return r, f"you chose warmer last night; moving up to {r:.1f} F{capped}"
        return r, (f"you have been choosing {r:.1f} F, warmer than the {model_neutral_f:.1f} F "
                   f"it assumed: using yours")
    w = min(0.8, float(rev.get("n_eff", 0.0)) / (float(rev.get("n_eff", 0.0)) + 2.0))
    out = model_neutral_f + w * (r - model_neutral_f)
    return round(out, 2), (f"you have been choosing {r:.1f} F, cooler than {model_neutral_f:.1f} F:"
                           f" moving {w * 100:.0f}% of the way")


__all__ = ["blend", "revealed", "update", "weighted_median"]
