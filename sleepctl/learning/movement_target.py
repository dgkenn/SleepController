"""Today's movement target, set from readiness and your own recent days.

Not a fixed 10,000: the target is YOUR usual day (median of the last ``BASE_DAYS`` days you wore
the phone or Watch), scaled by this morning's readiness call (``learning.morning.readiness``):

    Ready       -> push      x1.1   a little more than usual
    Normal day  -> maintain  x1.0   your usual
    Easy day    -> recover   x0.8   gentle movement helps recovery; skip hard efforts

Progress through the day is judged against your own daily rhythm: the median share of a day's
steps you usually have by this hour (``profile``), so 3,000 steps at 11:00 reads "on pace" for
someone who walks in the evening and "behind" for a morning walker.

Steps come from the phone's deduplicated hourly totals (``steps_hourly``, Health's statistics
query, so the iPhone and the Watch counting the same walk count once). Until those exist, the
raw ``step_count`` samples are used and the target says so (they can double count). Active
energy (``active_energy_hourly``, kcal) gets the same treatment when the phone sends it.

Workout programmes and zone training live in the user's training app; this is everyday
movement only.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

BASE_DAYS = 28
MIN_BASE_DAYS = 7
#: A day under this many steps is a day the phone and Watch stayed in a drawer, not a real day.
MIN_DAY_STEPS = 1000.0
MIN_DAY_KCAL = 50.0
DEFAULT_STEPS = 7000.0
MODES = {"push": 1.1, "maintain": 1.0, "recover": 0.8}
CALL_TO_MODE = {"Ready": "push", "Normal day": "maintain", "Easy day": "recover"}
MODE_TEXT = {
    "push": "Push day: a little more than your usual",
    "maintain": "Maintain: your usual day",
    "recover": "Recover: easy movement helps, skip hard efforts",
}

Row = Tuple[datetime, float]          # (local naive datetime, value)


# ------------------------------------------------------------------ pure pieces
def mode_for(call: Optional[str]) -> str:
    return CALL_TO_MODE.get(call or "", "maintain")


def daily_totals(rows: Sequence[Row]) -> Dict[date, float]:
    out: Dict[date, float] = {}
    for t, v in rows:
        out[t.date()] = out.get(t.date(), 0.0) + max(0.0, v)
    return out


def hourly_profile(rows: Sequence[Row], days: Sequence[date]) -> List[float]:
    """Cumulative share of the day's total reached by the END of each hour (24 values, the
    median over ``days``); the last is 1.0. A flat 1/24 ramp when there's nothing to go on."""
    per: Dict[date, List[float]] = {d: [0.0] * 24 for d in days}
    for t, v in rows:
        if t.date() in per:
            per[t.date()][t.hour] += max(0.0, v)
    curves = []
    for hours in per.values():
        tot = sum(hours)
        if tot <= 0:
            continue
        run, c = 0.0, []
        for h in hours:
            run += h
            c.append(run / tot)
        curves.append(c)
    if not curves:
        return [round((h + 1) / 24.0, 3) for h in range(24)]
    return [round(statistics.median(c[h] for c in curves), 3) for h in range(24)]


def expected_share(profile: Sequence[float], now: datetime) -> float:
    """Share of the day's target you'd usually have by ``now`` (linear within the hour)."""
    h = now.hour
    before = profile[h - 1] if h > 0 else 0.0
    frac = (now.minute + now.second / 60.0) / 60.0
    return max(0.0, min(1.0, before + (profile[h] - before) * frac))


def pace(so_far: float, target: float, share: float) -> Tuple[str, float]:
    """("early" | "ahead" | "on pace" | "behind" | "done", expected so far)."""
    expected = target * share
    if so_far >= target:
        return "done", expected
    if expected < 300.0:
        return "early", expected
    r = so_far / expected
    return ("ahead" if r >= 1.1 else "on pace" if r >= 0.85 else "behind"), expected


def _round(x: float, to: float = 100.0) -> int:
    return int(round(x / to) * to)


def target_for(totals: Dict[date, float], today: date, mode: str, floor: float,
               default: Optional[float]) -> dict:
    """Median of the real days before today, times the mode's multiplier."""
    lo = today - timedelta(days=BASE_DAYS)
    days = sorted(d for d, v in totals.items() if lo <= d < today and v >= floor)
    base = statistics.median(totals[d] for d in days) if len(days) >= MIN_BASE_DAYS else None
    personal = base is not None
    if base is None:
        base = default
    if base is None:
        return {"target": None, "usual": None, "base_days": len(days), "personal": False,
                "days": days}
    return {"target": float(base) * MODES[mode], "usual": float(base), "base_days": len(days),
            "personal": personal, "days": days}


def plan(steps: Sequence[Row], now: datetime, call: Optional[str],
         energy: Sequence[Row] = (), raw_steps: bool = False) -> dict:
    """The day's movement card from local-time hourly rows (pure; see ``day_movement``)."""
    today = now.date()
    mode = mode_for(call)
    totals = daily_totals(steps)
    t = target_for(totals, today, mode, MIN_DAY_STEPS, DEFAULT_STEPS)
    profile = hourly_profile(steps, t["days"])
    share = expected_share(profile, now)
    so_far = totals.get(today, 0.0)
    target = float(_round(t["target"]))
    status, expected = pace(so_far, target, share)
    out: dict = {
        "date": today.isoformat(), "mode": mode, "readiness_call": call,
        "multiplier": MODES[mode], "mode_text": MODE_TEXT[mode],
        "steps": {"target": int(target), "usual": _round(t["usual"]), "so_far": int(so_far),
                  "pct": round(min(1.5, so_far / target), 3) if target else None,
                  "expected_by_now": int(expected), "pace": status,
                  "remaining": int(max(0.0, target - so_far)),
                  "personal": t["personal"], "base_days": t["base_days"]},
        "profile": profile,
        "source": "raw_step_samples" if raw_steps else "hourly_totals",
    }
    if energy:
        e_tot = daily_totals(energy)
        et = target_for(e_tot, today, mode, MIN_DAY_KCAL, None)
        if et["target"] is not None:
            e_target = float(_round(et["target"], 10.0))
            e_so = e_tot.get(today, 0.0)
            e_status, e_exp = pace(e_so, e_target, expected_share(
                hourly_profile(energy, et["days"]), now))
            out["active_energy"] = {"target_kcal": int(e_target), "usual_kcal": _round(et["usual"], 10.0),
                                    "so_far_kcal": int(e_so), "pace": e_status,
                                    "pct": round(min(1.5, e_so / e_target), 3) if e_target else None}
    s = out["steps"]
    who = "your usual" if s["personal"] else "a starter target until a week of data"
    pct = {"push": " +10%", "recover": " -20%", "maintain": ""}[mode]
    words = {"done": "target reached", "early": "the day is young", "ahead": "ahead of your usual pace",
             "on pace": "on pace", "behind": f"about {max(0, s['expected_by_now'] - s['so_far']):,} behind your usual pace"}
    out["headline"] = (f"{s['target']:,} steps today ({who}{pct}). "
                       f"{s['so_far']:,} so far, {words[s['pace']]}.")
    if raw_steps:
        out["note"] = "Counting raw step samples until the app sends hourly totals; may count a walk twice."
    return out


# ------------------------------------------------------------------ the database
def _local_rows(conn, metric: str, lo: datetime, hi: datetime) -> List[Row]:
    """(local naive datetime, value) between two local naive datetimes."""
    def u(d: datetime) -> str:
        return d.astimezone().astimezone(timezone.utc).isoformat(timespec="seconds")
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? AND ts >= ? "
                            "AND ts < ?", (metric, u(lo - timedelta(days=1)), u(hi + timedelta(days=1)))
                            ).fetchall()
    except Exception:
        return []
    out: List[Row] = []
    for ts, v in rows:
        try:
            d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except Exception:
            continue
        d = d.astimezone().replace(tzinfo=None) if d.tzinfo else d
        if lo <= d < hi and v is not None:
            out.append((d, float(v)))
    return out


def day_movement(conn, now: Optional[datetime] = None, call: Optional[str] = None) -> dict:
    """``GET /day/movement``. ``call`` = this morning's readiness call (the API passes it)."""
    now = now or datetime.now()
    lo = datetime.combine(now.date() - timedelta(days=BASE_DAYS), datetime.min.time())
    hi = now
    steps = _local_rows(conn, "steps_hourly", lo, hi)
    raw = False
    if not steps:
        steps = _local_rows(conn, "step_count", lo, hi)
        raw = bool(steps)
    energy = _local_rows(conn, "active_energy_hourly", lo, hi)
    return plan(steps, now, call, energy, raw_steps=raw)


__all__ = ["plan", "day_movement", "mode_for", "hourly_profile", "expected_share", "pace"]
