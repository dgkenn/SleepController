"""Meal timing: your eating window, a "kitchen closes" time 3 h before bed, and what late
dinners do to your nights.

Eating late compresses the overnight fast and, in trials, worsens sleep onset and reduces
slow-wave sleep (e.g. Crispim 2011). This reads logged meals (``events`` with ``code='meal'``,
from POST /meal) and reports:

* the **eating window** today -- first to last meal;
* **kitchen closes** = tonight's bedtime minus ``FAST_HOURS`` hours, the time to have finished
  eating (the app can fire a notification then);
* **personal evidence** -- late-dinner nights (last meal within ``FAST_HOURS`` of bed) vs the rest,
  on sleep onset, deep sleep and HRV, with bootstrap CIs, effect sizes and n.

A meal logged after midnight is attributed to the evening it followed. Degrades quietly with no
meals logged. Private; nothing published.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

FAST_HOURS = 3.0                #: finish eating this long before bed
LATE_HOUR_FALLBACK = 21         #: with no known bedtime, a meal from this hour on is "late"
MIN_MEALS_WINDOW = 2            #: need at least this many meals in a day to call it a window


def _parse(ts: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
    except Exception:
        return None


def _night_date(d: datetime) -> str:
    """The evening a meal belongs to: its own calendar day, except a late-night meal before
    ~04:00 rolls back to the day before (so a 01:00 snack stays with the evening it followed,
    while breakfast stays on its own day)."""
    return (d - timedelta(hours=4)).date().isoformat()


def meals_by_night(conn) -> Dict[str, List[datetime]]:
    out: Dict[str, List[datetime]] = {}
    try:
        rows = conn.execute("SELECT ts FROM events WHERE code='meal'").fetchall()
    except Exception:
        return out
    for (ts,) in rows:
        d = _parse(ts)
        if d is None:
            continue
        out.setdefault(_night_date(d), []).append(d)
    for k in out:
        out[k].sort()
    return out


def _bed_dt(night_date: str, in_bed_by: Optional[str]) -> Optional[datetime]:
    if not in_bed_by:
        return None
    try:
        hh, mm = (int(x) for x in str(in_bed_by).split(":")[:2])
    except Exception:
        return None
    base = datetime.fromisoformat(night_date)
    dt = base.replace(hour=hh, minute=mm)
    if hh < 12:
        dt += timedelta(days=1)         # after-midnight bedtime
    return dt


def today(conn, now: Optional[datetime] = None, in_bed_by: Optional[str] = None) -> dict:
    """GET /day/meals: today's eating window, kitchen-closes time, and the personal evidence."""
    now = now or datetime.now()
    night = _night_date(now)
    todays = meals_by_night(conn).get(night, [])
    out: dict = {"date": night, "fast_hours": FAST_HOURS, "meals_logged": len(todays)}
    if todays:
        first, last = todays[0], todays[-1]
        out["first_meal"] = first.strftime("%H:%M")
        out["last_meal"] = last.strftime("%H:%M")
        if len(todays) >= MIN_MEALS_WINDOW:
            span = (last - first).total_seconds() / 3600.0
            out["eating_window_h"] = round(span, 1)
    bed = _bed_dt(night, in_bed_by)
    if bed is not None:
        closes = bed - timedelta(hours=FAST_HOURS)
        out["bedtime"] = bed.strftime("%H:%M")
        out["kitchen_closes"] = closes.strftime("%H:%M")
        if todays:
            gap_h = (bed - todays[-1]).total_seconds() / 3600.0
            out["last_meal_before_bed_h"] = round(gap_h, 1)
            out["late_dinner"] = gap_h < FAST_HOURS
            if gap_h < FAST_HOURS:
                out["prompt"] = (f"Last food was {gap_h:.1f} h before bed; aim to finish by "
                                 f"{out['kitchen_closes']} for an easier night.")
            else:
                out["prompt"] = f"Kitchen closes at {out['kitchen_closes']} tonight."
        else:
            out["prompt"] = f"Kitchen closes at {out['kitchen_closes']} tonight (bed {out['bedtime']})."
    out["evidence"] = evidence(conn)
    return out


def evidence(conn) -> dict:
    """Late-dinner nights vs the rest on onset, deep sleep and HRV."""
    from sleepctl.learning import recovery, smalln
    recovery.ensure_schema(conn)
    try:
        ref = {str(r[0]): {"deep": r[1], "hrv": r[2]} for r in
               conn.execute("SELECT date, deep_min, hrv_mean FROM night_reference").fetchall()}
    except Exception:
        ref = {}
    beds: Dict[str, str] = {}
    onset: Dict[str, float] = {}
    try:
        for d, bt, ol in conn.execute(
                "SELECT date, bedtime, sleep_onset_latency_min FROM nightly_summaries").fetchall():
            if bt:
                beds[str(d)] = str(bt)
            if ol is not None:
                onset[str(d)] = float(ol)
    except Exception:
        pass
    meals = meals_by_night(conn)
    late, early = set(), set()
    for day, times in meals.items():
        last = times[-1]
        bt = beds.get(day)
        bt = (bt[11:16] if bt and "T" in bt else (bt[:5] if bt else None))
        bed = _bed_dt(day, bt)
        if bed is not None:
            is_late = (bed - last).total_seconds() / 3600.0 < FAST_HOURS
        else:
            is_late = last.hour >= LATE_HOUR_FALLBACK or last.hour < 3
        (late if is_late else early).add(day)
    out: dict = {"late_nights": len(late), "other_nights": len(early), "min_n": smalln.MIN_N,
                 "effects": []}

    def _split(getter) -> Tuple[List[float], List[float]]:
        a = [getter(d) for d in late if getter(d) is not None]
        b = [getter(d) for d in early if getter(d) is not None]
        return a, b

    def _effect(name, unit, getter, worse_if_up):
        a, b = _split(getter)
        if len(a) < smalln.MIN_N or len(b) < smalln.MIN_N:
            return None
        ci = smalln.bootstrap_diff_ci(a, b)
        d = smalln.cohens_d(a, b)
        clear = smalln.ci_excludes_zero(ci)
        return {"outcome": name, "unit": unit, "late": round(statistics.fmean(a), 1),
                "other": round(statistics.fmean(b), 1), "diff": round(ci[0], 1),
                "ci": [round(ci[1], 1), round(ci[2], 1)], "n_late": len(a), "n_other": len(b),
                "cohens_d": None if d is None else round(d, 2), "size": smalln.d_word(d),
                "clear": clear, "worse": clear and ((ci[0] > 0) == worse_if_up)}

    for e in (_effect("time to fall asleep", "min", lambda d: onset.get(d), True),
              _effect("deep sleep", "min", lambda d: (ref.get(d) or {}).get("deep"), False),
              _effect("HRV", "ms", lambda d: (ref.get(d) or {}).get("hrv"), False)):
        if e:
            out["effects"].append(e)
    worse = [e for e in out["effects"] if e["worse"]]
    if worse:
        e = worse[0]
        more = "more" if e["outcome"] == "time to fall asleep" else "less"
        out["headline"] = (f"Late dinners go with {abs(e['diff']):.0f} {e['unit']} {more} "
                           f"{e['outcome']} ({e['size']} effect, n={e['n_late']} vs {e['n_other']}).")
    elif out["effects"]:
        out["headline"] = "No clear effect of late dinners on your nights yet."
    else:
        out["headline"] = None
    return out


__all__ = ["today", "evidence", "meals_by_night", "FAST_HOURS"]
