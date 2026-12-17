"""This week against your last four (GET /datacenter/weeks, docs/DATA_TAB_V2.md D5).

For each measure: the mean of the last 7 nights (up to the latest night) against the means of
the four 7-night weeks before it (their mean, lowest and highest), and a plain sentence. A
measure with no data this week is left out. Read-only, best effort per measure, never raises.
Private.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, time as dtime, timedelta
from typing import Dict, List, Optional

from sleepctl.learning import night_metrics as nm

WEEKS_BEFORE = 4
MIN_WEEKS = 2
#: key, title, unit, good direction, table column (or special), decimals
MEASURES = (
    ("asleep", "Time asleep", "min", "higher", "sleep_min", 0),
    ("deep", "Deep sleep", "min", "higher", "deep_min", 0),
    ("rem", "REM sleep", "min", "higher", "rem_min", 0),
    ("awake", "Time awake", "min", "lower", "waso_min", 0),
    ("efficiency", "Sleep efficiency", "%", "higher", "efficiency", 1),
    ("onset", "Time to fall asleep", "min", "lower", "onset_latency_min", 0),
    ("resting_hr", "Resting heart rate", "bpm", "lower", "@resting_hr", 1),
    ("hrv", "HRV", "ms", "higher", "hrv", 1),
    ("resp", "Breathing rate", "/min", "none", "resp_rate", 1),
    ("bedtime", "Bedtime", "min", "none", "bedtime_min", 0),
    ("wake", "Wake time", "min", "none", "@wake", 0),
    ("steps", "Steps", "steps", "higher", "steps", 0),
    ("daylight", "Daylight", "min", "higher", "daylight_min", 0),
)
_TIME = ("bedtime", "wake")


def _wake_minutes(conn, lo: str, hi: str) -> Dict[str, float]:
    """Minutes after 18:00 of the night's date at which each night ended."""
    out: Dict[str, float] = {}
    try:
        for d, ts in conn.execute("SELECT night_date, MAX(COALESCE(sample_ts, ts)) FROM raw_samples "
                                  "WHERE night_date >= ? AND night_date <= ? GROUP BY night_date",
                                  (lo, hi)):
            t = nm.parse_local(ts)
            if t is not None and d:
                out[str(d)[:10]] = (t - datetime.combine(date.fromisoformat(str(d)[:10]),
                                                         dtime(18, 0))).total_seconds() / 60.0
    except Exception:
        pass
    try:
        for d, w in conn.execute("SELECT date, wake_time FROM nightly_summaries WHERE date >= ? "
                                 "AND date <= ? AND wake_time IS NOT NULL", (lo, hi)):
            t = nm.parse_local(w)
            if t is not None:
                out[str(d)[:10]] = (t - datetime.combine(date.fromisoformat(str(d)[:10]),
                                                         dtime(18, 0))).total_seconds() / 60.0
    except Exception:
        pass
    return {d: v for d, v in out.items() if 0 < v < 1080}


def _resting(conn, lo: str, hi: str) -> Dict[str, float]:
    try:
        from sleepctl.biomarkers import engine
        return {d: v for d, v, _, _, _ in engine.series(conn, "resting_hr", days=60, end=hi)
                if lo <= d <= hi}
    except Exception:
        return {}


def _amount(key: str, unit: str, diff: float) -> str:
    a = abs(diff)
    if unit == "min":
        if a >= 60:
            h, m = divmod(int(round(a)), 60)
            return f"{h} h {m:02d} min"
        return f"{a:.0f} min"
    if unit == "steps":
        return f"{a:,.0f} steps"
    if unit == "%":
        return f"{a:.1f} points"
    return f"{a:.1f} {unit}"


def _text(key: str, unit: str, change: float, dec: int) -> str:
    if round(abs(change), dec) == 0 or (unit == "min" and round(abs(change)) == 0):
        return "About the same as your last four weeks."
    if key in _TIME:
        word = "later" if change > 0 else "earlier"
        return f"{_amount(key, unit, change)} {word} than your last four weeks."
    word = "more" if change > 0 else "less"
    return f"{_amount(key, unit, change)} {word} than your last four weeks."


def _tone(v: float, before: Optional[dict], good: str) -> str:
    if not before or before["low"] <= v <= before["high"]:
        return "usual"
    if good == "none":
        return "attention"
    return "good" if (v > before["high"]) == (good == "higher") else "attention"


def build(conn, now: Optional[datetime] = None) -> dict:
    """``{week: {from, to}, measures: [...]}`` (docs/DATA_TAB_V2.md D5)."""
    from sleepctl.learning.deviations import latest_night
    now = now or datetime.now()
    to = date.fromisoformat(latest_night(conn, now))
    start = to - timedelta(days=6)
    first = start - timedelta(days=7 * WEEKS_BEFORE)
    out = {"week": {"from": start.isoformat(), "to": to.isoformat()}, "measures": []}
    try:
        table = nm.table(conn, days=(to - first).days + 2, today=to + timedelta(days=1))
    except Exception:
        table = {}
    special = {"@wake": _wake_minutes(conn, first.isoformat(), to.isoformat()),
               "@resting_hr": _resting(conn, first.isoformat(), to.isoformat())}
    for key, title, unit, good, col, dec in MEASURES:
        try:
            vals = special[col] if col.startswith("@") else \
                {d: x[col] for d, x in table.items() if x.get(col) is not None}
            this = [v for d, v in vals.items() if start.isoformat() <= d <= to.isoformat()]
            if not this:
                continue
            mean = statistics.fmean(this)
            weekly = []
            for w in range(1, WEEKS_BEFORE + 1):
                hi = start - timedelta(days=7 * (w - 1))
                lo = hi - timedelta(days=7)
                xs = [v for d, v in vals.items() if lo.isoformat() <= d < hi.isoformat()]
                if xs:
                    weekly.append(statistics.fmean(xs))
            before = change = None
            if len(weekly) >= MIN_WEEKS:
                before = {"mean": round(statistics.fmean(weekly), dec + 1),
                          "low": round(min(weekly), dec + 1), "high": round(max(weekly), dec + 1),
                          "weeks": len(weekly)}
                change = round(mean - before["mean"], dec + 1)
            out["measures"].append({
                "key": key, "title": title, "unit": unit, "good_direction": good,
                "this_week": round(mean, dec + 1), "n": len(this), "before": before,
                "change": change, "tone": _tone(mean, before, good),
                "text": (_text(key, unit, change, dec) if change is not None else
                         "Not enough earlier weeks to compare with yet.")})
        except Exception:
            continue
    return out


__all__ = ["build"]
