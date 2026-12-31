"""Mood, linked to the rest: what in your days and nights tracks how you feel.

Apple's State of Mind valence (-1..+1) is the mood signal. This lines each day's mood up with the
things that plausibly move it and ranks them by how clearly they track mood for *this* person,
using rank correlation (Spearman) with a bootstrap confidence interval and the sample size, so a
handful of good days cannot masquerade as a finding:

* last night's sleep -- deep minutes and total sleep (the night that ended that morning);
* that day's exercise (workout minutes) and daylight (time in daylight);
* the evening before's alcohol, and that day's caffeine.

The weekly read-out lists the factors whose CI clears zero as "what lifts (or lowers) your mood",
honest about uncertainty, and stays quiet until there are enough rated days. Private; published
output is none.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import Dict, List, Optional

MIN_DAYS = 8                    #: rated days before any mood link is reported


def _local(ts: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
    except Exception:
        return None


def _by_day(conn, metric: str, agg: str = "sum") -> Dict[str, float]:
    from sleepctl.learning import workouts
    if metric in workouts.METRICS and agg == "sum":
        return workouts.by_day(conn, metric)
    vals: Dict[str, List[float]] = {}
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric=?", (metric,)).fetchall()
    except Exception:
        return {}
    for ts, v in rows:
        d = _local(ts)
        if d is None or v is None:
            continue
        vals.setdefault(d.date().isoformat(), []).append(float(v))
    if agg == "mean":
        return {k: statistics.fmean(v) for k, v in vals.items() if v}
    return {k: sum(v) for k, v in vals.items() if v}


#: factor key -> (label, "lifts" if higher-is-better-for-mood expectation else "lowers", builder)
FACTORS = (
    ("deep_last_night", "deep sleep last night", "lifts"),
    ("sleep_last_night", "total sleep last night", "lifts"),
    ("exercise", "exercise that day", "lifts"),
    ("daylight", "daylight that day", "lifts"),
    ("alcohol_prev", "alcohol the night before", "lowers"),
    ("caffeine", "caffeine that day", "lowers"),
)


def _frame(conn) -> List[dict]:
    """One row per day with a mood rating and whatever factors are known for it."""
    from sleepctl.learning import recovery
    from sleepctl.learning.alcohol_impact import drinks_by_night
    recovery.ensure_schema(conn)
    mood = _by_day(conn, "state_of_mind", agg="mean")
    daylight = _by_day(conn, "time_in_daylight")
    exercise = _by_day(conn, "workout_minutes")
    caffeine = _by_day(conn, "dietary_caffeine")
    drinks = drinks_by_night(conn)
    try:
        ref = {str(r[0]): {"deep": r[1], "tst": r[2]} for r in
               conn.execute("SELECT date, deep_min, total_sleep_min FROM night_reference").fetchall()}
    except Exception:
        ref = {}
    rows = []
    for day, mv in mood.items():
        try:
            dt = datetime.fromisoformat(day).date()
        except Exception:
            continue
        prev = (dt - timedelta(days=1)).isoformat()   # night that ended this morning / prior eve
        ln = ref.get(prev) or {}
        rows.append({
            "day": day, "mood": mv,
            "deep_last_night": ln.get("deep"),
            "sleep_last_night": ln.get("tst"),
            "exercise": exercise.get(day),
            "daylight": daylight.get(day),
            "alcohol_prev": drinks.get(prev),
            "caffeine": caffeine.get(day),
        })
    return rows


def analyse(conn) -> dict:
    """GET /insights/mood: ranked mood links with bootstrap CIs, plus a weekly read-out."""
    from sleepctl.learning import smalln
    rows = _frame(conn)
    out: dict = {"rated_days": len(rows), "min_days": MIN_DAYS, "factors": [], "insight": None}
    if len(rows) < MIN_DAYS:
        out["note"] = f"{len(rows)} days with a mood logged; needs {MIN_DAYS} before linking."
        return out
    results = []
    for key, label, expect in FACTORS:
        xs = [r["mood"] for r in rows if r.get(key) is not None]
        ys = [r[key] for r in rows if r.get(key) is not None]
        ci = smalln.bootstrap_spearman_ci(ys, xs)
        if not ci:
            continue
        rho, lo, hi, n = ci
        clear = lo > 0 or hi < 0
        results.append({"factor": key, "label": label, "rho": round(rho, 3),
                        "ci": [round(lo, 3), round(hi, 3)], "n": n, "clear": clear,
                        "direction": "lifts" if rho > 0 else "lowers"})
    results.sort(key=lambda r: -abs(r["rho"]))
    out["factors"] = results
    lifts = [r for r in results if r["clear"] and r["rho"] > 0]
    lowers = [r for r in results if r["clear"] and r["rho"] < 0]
    parts = []
    if lifts:
        parts.append("lifts your mood: " + ", ".join(f"{r['label']} (n={r['n']})" for r in lifts[:2]))
    if lowers:
        parts.append("lowers it: " + ", ".join(f"{r['label']} (n={r['n']})" for r in lowers[:2]))
    if parts:
        out["insight"] = ("Over the last few weeks, " + "; ".join(parts)
                          + ". Early signal, not certain.")
    else:
        out["insight"] = ("Nothing stands out as moving your mood yet; keep logging mood in Today "
                          "and it will sharpen.")
    return out


__all__ = ["analyse"]
