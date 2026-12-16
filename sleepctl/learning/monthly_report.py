"""The month in health: 30-day trends and ONE focus for next month.

Compares the last 30 days with the 30 before, for what Apple Health and the box already hold:

* body (``apple_health``, synced by the iPhone app): resting heart rate, HRV (SDNN), VO2max
  (cardio fitness), weight and blood pressure -- the last two only when they are in Health;
* sleep (``night_reference``, Apple's staged nights): time asleep, deep and REM minutes, and the
  morning readiness (``recovery_score``: 50 = your usual);
* regularity: the Sleep Regularity Index over the month (``schedule_audit.sri``).

Then it picks ONE thing to work on next month and, when one fits, the ready-made two-week
experiment for it (``sleepctl.experiment_templates``), so the app's "Start an experiment" tests
it properly. Never a cooler-bed experiment: the owner sleeps cold-sensitive, and nothing here may
make the bed colder than it is today.

Private (login-gated; never in the health snapshot). Pure SQL + arithmetic: tested on a
synthetic in-memory database.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

DAYS = 30
KG_TO_LB = 2.20462

# key -> (label, unit, source, column/metric, better (+1 higher, -1 lower, 0 neither),
#         change worth naming, decimals)
METRICS = {
    "resting_hr": ("Resting heart rate", "bpm", "health", "resting_heart_rate", -1, 2.0, 0),
    "hrv": ("HRV", "ms", "health", "heart_rate_variability", +1, 5.0, 0),
    "vo2_max": ("VO2max", "ml/kg/min", "health", "vo2_max", +1, 1.0, 1),
    "weight": ("Weight", "lb", "health", "body_mass", 0, 2.0, 1),
    "bp_systolic": ("Blood pressure (systolic)", "mmHg", "health", "blood_pressure_systolic",
                    -1, 5.0, 0),
    "bp_diastolic": ("Blood pressure (diastolic)", "mmHg", "health",
                     "blood_pressure_diastolic", -1, 3.0, 0),
    "sleep_h": ("Asleep", "h", "night", "total_sleep_min", +1, 1 / 3, 1),
    "deep_min": ("Deep sleep", "min", "night", "deep_min", +1, 8.0, 0),
    "rem_min": ("REM sleep", "min", "night", "rem_min", +1, 8.0, 0),
    "readiness": ("Readiness", "", "night", "recovery_score", +1, 5.0, 0),
    "regularity": ("Sleep regularity (SRI)", "", "sri", None, +1, 5.0, 0),
}

#: Templates the focus may suggest. No cooler-bed template, ever (see module docstring).
SAFE_TEMPLATES = {"anchor_bedtime", "earlier_bedtime", "earlier_winddown", "caffeine_cutoff",
                  "warmer_late"}

FOCUS = {
    "sleep_h": ("More sleep", "earlier_bedtime",
                "You averaged {now} h asleep. Next month: in bed 30 minutes earlier, tested as "
                "a two-week experiment."),
    "regularity": ("A steadier schedule", "anchor_bedtime",
                   "Your sleep times moved around (regularity {now}). Next month: the same "
                   "bedtime every night, weekends included."),
    "resting_hr": ("Recovery", "earlier_winddown",
                   "Your resting heart rate went up ({change} bpm). Next month: start winding "
                   "down earlier in the evening."),
    "hrv": ("Recovery", "earlier_winddown",
            "Your HRV fell ({change} ms). Next month: start winding down earlier in the "
            "evening."),
    "readiness": ("Recovery", "earlier_winddown",
                  "Your morning readiness slipped ({change}). Next month: start winding down "
                  "earlier."),
    "deep_min": ("Deeper sleep", "caffeine_cutoff",
                 "Deep sleep fell ({change} min a night). Caffeine is the commonest thief of "
                 "deep sleep: next month, test a noon cutoff."),
    "rem_min": ("More REM", "warmer_late",
                "REM fell ({change} min a night). REM lives in the last hours of the night: "
                "next month, test the last 3 hours a little warmer."),
}


def _health_daily(conn, metric: str, lo: date, hi: date) -> Dict[str, float]:
    try:
        rows = conn.execute(
            "SELECT substr(ts, 1, 10) AS d, AVG(value) FROM apple_health WHERE metric=? "
            "AND value IS NOT NULL AND substr(ts, 1, 10) >= ? AND substr(ts, 1, 10) < ? "
            "GROUP BY d", (metric, lo.isoformat(), hi.isoformat())).fetchall()
    except Exception:
        return {}
    return {str(d): float(v) for d, v in rows if v is not None}


def _night_daily(conn, col: str, lo: date, hi: date) -> Dict[str, float]:
    try:
        rows = conn.execute(f"SELECT date, {col} FROM night_reference WHERE {col} IS NOT NULL "
                            f"AND date >= ? AND date < ?", (lo.isoformat(), hi.isoformat())
                            ).fetchall()
    except Exception:
        return {}
    return {str(d): float(v) for d, v in rows if v is not None}


def _sri(conn, today: date) -> tuple:
    try:
        from sleepctl.learning import schedule_audit
        nights = schedule_audit._nights(conn, 2 * DAYS, today=today)
        cut = (today - timedelta(days=DAYS)).isoformat()
        cur = [n for n in nights if str(n["night"]) >= cut]
        prev = [n for n in nights if str(n["night"]) < cut]
        return schedule_audit.sri(cur), schedule_audit.sri(prev), len(cur)
    except Exception:
        return None, None, 0


def _series(key: str, lo: date, hi: date, conn) -> Dict[str, float]:
    _, _, src, col, _, _, _ = METRICS[key]
    if src == "health":
        d = _health_daily(conn, col, lo, hi)
        if key == "weight":
            d = {k: v * KG_TO_LB for k, v in d.items()}
        return d
    d = _night_daily(conn, col, lo, hi)
    if key == "sleep_h":
        d = {k: v / 60.0 for k, v in d.items()}
    return d


def _trend(change: Optional[float], better: int, big: float) -> Optional[str]:
    if change is None:
        return None
    if abs(change) < big:
        return "steady"
    if better == 0:
        return "up" if change > 0 else "down"
    return "better" if change * better > 0 else "worse"


def _metric(conn, key: str, today: date) -> Optional[dict]:
    label, unit, src, _, better, big, nd = METRICS[key]
    cur_lo, prev_lo = today - timedelta(days=DAYS), today - timedelta(days=2 * DAYS)
    if src == "sri":
        now, before, n = _sri(conn, today)
        series: Dict[str, float] = {}
    else:
        series = _series(key, cur_lo, today, conn)
        prev = _series(key, prev_lo, cur_lo, conn)
        now = statistics.fmean(series.values()) if series else None
        before = statistics.fmean(prev.values()) if prev else None
        n = len(series)
    if now is None:
        return None
    change = None if before is None else now - before
    r = (lambda x: None if x is None else round(x, nd) if nd else int(round(x)))
    return {"key": key, "label": label, "unit": unit, "now": r(now), "before": r(before),
            "change": r(change), "trend": _trend(change, better, big), "days": n,
            "series": [{"date": d, "value": round(v, max(nd, 1))}
                       for d, v in sorted(series.items())]}


def _focus(metrics: Dict[str, dict], active_experiment: Optional[str]) -> dict:
    if active_experiment:
        return {"key": "experiment", "title": "Finish your experiment", "template": None,
                "text": f"Keep going with {active_experiment}: its answer comes when both arms "
                        f"have enough nights."}
    scored: List[tuple] = []
    sleep = metrics.get("sleep_h")
    if sleep and sleep["now"] is not None and sleep["now"] < 7.0:
        # too little sleep comes first: it drives most of the rest (resting HR, HRV, readiness)
        scored.append((3.0 + (7.0 - sleep["now"]) * 2, "sleep_h"))
    reg = metrics.get("regularity")
    if reg and reg["now"] is not None and reg["now"] < 75:
        scored.append((1.0 + (75 - reg["now"]) / 10.0, "regularity"))
    for key in ("sleep_h", "regularity", "resting_hr", "hrv", "readiness", "deep_min", "rem_min"):
        m = metrics.get(key)
        if m and m["trend"] == "worse" and m["change"] is not None:
            big = METRICS[key][5]
            scored.append((min(3.0, abs(m["change"]) / big), key))
    if not scored:
        return {"key": "steady", "title": "Keep it steady", "template": "anchor_bedtime",
                "text": "A steady month. To lock it in, test the same bedtime every night for "
                        "two weeks."}
    _, key = max(scored)
    title, tpl, text = FOCUS[key]
    m = metrics[key]
    change = m.get("change")
    return {"key": key, "title": title,
            "template": tpl if tpl in SAFE_TEMPLATES else None,
            "text": text.format(now=m.get("now"),
                                change=("" if change is None else f"{change:+g}"))}


def build(conn, today: Optional[date] = None, active_experiment: Optional[str] = None) -> dict:
    today = today or datetime.now().date()
    metrics: Dict[str, dict] = {}
    for key in METRICS:
        m = _metric(conn, key, today)
        if m is not None:
            metrics[key] = m
    out = {"from": (today - timedelta(days=DAYS)).isoformat(), "to": today.isoformat(),
           "month": (today - timedelta(days=1)).strftime("%B %Y"),
           "metrics": list(metrics.values()),
           "missing": [METRICS[k][0] for k in METRICS if k not in metrics],
           "nights": (metrics.get("sleep_h") or {}).get("days", 0)}
    if not metrics:
        out["headline"] = "Not enough data yet: a month of nights and Health sync makes this."
        out["focus"] = None
        return out
    out["focus"] = _focus(metrics, active_experiment)
    parts = []
    for key in ("sleep_h", "resting_hr", "hrv", "vo2_max"):
        m = metrics.get(key)
        if not m:
            continue
        unit = f" {m['unit']}" if m["unit"] else ""
        bit = f"{m['label'].lower() if key != 'hrv' else 'HRV'} {m['now']}{unit}"
        if m["trend"] in ("better", "worse"):
            bit += f" ({m['trend']}, {m['change']:+g})"
        parts.append(bit)
    out["headline"] = ("Last 30 days: " + ", ".join(parts) + ".") if parts else "Last 30 days."
    out.update(_data_center(conn, today))
    return out


def _data_center(conn, today: date) -> dict:
    """The month through the data center (additive): the night-outcome score now vs the 30
    days before (``insight.outcomes``), and each sleep metric's Trends direction against your
    90-day band (``learning.trends``). The ``metrics`` above keep their own Apple Health /
    Apple-staged sources: read from the data-center table they would also count nights only
    the controller or Eight Sleep recorded, which would shift the numbers."""
    out: dict = {"night_score": None, "trends": None}
    try:
        from sleepctl.insight import outcomes, tunables
        if not tunables.get(conn, "outcomes_for_reports"):
            return out
        out["night_score"] = outcomes.period_compare(conn, today, DAYS, DAYS)
    except Exception:
        out["night_score"] = None
    try:
        from sleepctl.learning import trends
        t = trends.build(conn, days=DAYS, today=today)
        out["trends"] = [{"key": k, "label": m["label"], "unit": m["unit"],
                          "latest": m["latest"], "mean": m["mean"],
                          "baseline": m["baseline"], "direction": m["direction"], "n": m["n"]}
                         for k, m in t["metrics"].items()
                         if m["n"] and k in ("sleep_min", "efficiency", "awakenings_per_h",
                                             "hr_nadir", "hrv", "resp_rate", "readiness")]
    except Exception:
        out["trends"] = None
    return out


__all__ = ["build", "METRICS", "SAFE_TEMPLATES"]
