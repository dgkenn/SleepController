"""Personal records for the data center (GET /datacenter/records).

* ``baselines``: your normal range for every night / day metric over the last ``DAYS`` days
  (median ± robust spread, plus the 10th-90th percentile "typical" range);
* ``best_nights`` / ``worst_nights``: nights ranked by a composite of how far each measure sat
  from your own baseline, each with its likely reasons -- the measures that stood out and the
  factors present that night (``learning.drivers`` frame; a factor with a clear personal effect
  in the drivers analysis is named first);
* ``streaks``: current and best runs (7 h+ asleep, a regular bedtime, alcohol-free, a full
  night in your comfort range);
* ``monthly``: the monthly report's headline and where the app opens it (``/reports/monthly``).

Read-only; private.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.learning import night_metrics as nm

DAYS = 90
TOP = 3
MIN_SCORED_METRICS = 3
#: Nights with a usable night-outcome score needed before it ranks best / worst nights.
MIN_OUTCOME_NIGHTS = 5
SLEEP_GOAL_MIN = 420
REGULAR_BEDTIME_MIN = 30
#: metric -> weight in the night score (sign: +1 higher is better)
SCORE = {"sleep_min": 1.0, "efficiency": 1.0, "deep_min": 1.0, "rem_min": 1.0,
         "awakenings_per_h": 1.0, "hrv": 1.0, "hr_nadir": 0.5, "readiness": 1.0}
FACTOR_WORDS = {"alcohol": "alcohol", "late_meal": "a late meal", "caffeine": "late caffeine",
                "late_workout": "an evening workout", "irregular_bedtime": "an off-schedule bedtime",
                "noisy": "a noisy night", "snoring": "snoring", "warm_room": "a warmer room",
                "short_before": "a short night before", "stress": "a stressful day",
                "low_daylight": "little daylight", "low_mood": "a low-mood day",
                "illness": "feeling ill", "travel": "travel", "late_night_work": "late work"}


def _meta(key):
    return nm.NIGHT_METRICS.get(key) or nm.DAY_METRICS.get(key)


def _pct(vals: List[float], q: float) -> float:
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def baselines(table: Dict[str, dict]) -> Dict[str, dict]:
    out = {}
    for key in list(nm.NIGHT_METRICS) + list(nm.DAY_METRICS):
        vals = [x[key] for x in table.values() if x.get(key) is not None]
        band = nm.robust_band(vals)
        if band is None:
            continue
        label, unit, better = _meta(key)
        nd = 0 if key in ("steps", "caffeine_mg") else 2 if key in ("mood", "awakenings_per_h") else 1
        out[key] = {"label": label, "unit": unit, "better": better, "n": band["n"],
                    "median": round(band["median"], nd), "low": round(band["low"], nd),
                    "high": round(band["high"], nd),
                    "typical": [round(_pct(vals, 0.1), nd), round(_pct(vals, 0.9), nd)]}
    return out


def _deviation(key: str, v: float, band: dict) -> Optional[str]:
    label, unit, better = _meta(key)
    diff = v - band["median"]
    if band["spread"] <= 1e-9 or abs(diff) < band["spread"]:
        return None
    word = "above" if diff > 0 else "below"
    amt = f"{abs(diff):.0f}" if abs(diff) >= 10 else f"{abs(diff):.1f}"
    return f"{label.lower() if key != 'hrv' else 'HRV'} {amt}{(' ' + unit) if unit else ''} {word} your usual"


def score_nights(table: Dict[str, dict]) -> List[dict]:
    bands = {k: nm.robust_band([x[k] for x in table.values() if x.get(k) is not None])
             for k in SCORE}
    out = []
    for d, x in table.items():
        z, used, devs = 0.0, 0, []
        for k, w in SCORE.items():
            v, b = x.get(k), bands.get(k)
            if v is None or not b or b["n"] < 5 or b["spread"] <= 1e-9:
                continue
            better = _meta(k)[2]
            zk = max(-3.0, min(3.0, (v - b["median"]) / b["spread"])) * better
            z += w * zk
            used += 1
            dev = _deviation(k, v, b)
            if dev:
                devs.append((abs(zk), zk, dev))
        if used >= MIN_SCORED_METRICS:
            devs.sort(reverse=True)
            out.append({"date": d, "score": round(z / used, 2), "metrics": used, "devs": devs})
    return out


def _streak(flags: List[Optional[bool]]) -> dict:
    cur = best = run = 0
    for f in flags:
        if f is None:
            continue
        run = run + 1 if f else 0
        best = max(best, run)
    for f in reversed(flags):
        if f is None:
            continue
        if not f:
            break
        cur += 1
    return {"current": cur, "best": best}


def build(conn, today: Optional[date] = None, findings: Optional[List[dict]] = None,
          monthly: Optional[dict] = None) -> dict:
    today = today or datetime.now().date()
    table = nm.table(conn, days=DAYS, today=today)
    out: dict = {"days": DAYS, "from": (today - timedelta(days=DAYS)).isoformat(),
                 "to": today.isoformat(), "baselines": baselines(table),
                 "best_nights": [], "worst_nights": [], "streaks": {}, "monthly": None}
    # factors present per night (the drivers frame)
    flags: Dict[str, dict] = {}
    try:
        from sleepctl.learning import drivers
        for r in drivers.frame(conn, today=today, days=DAYS):
            flags[r["date"]] = r
    except Exception:
        pass
    harmful = {f["factor"] for f in (findings or []) if f.get("worse")}
    scored = score_nights(table)
    scored.sort(key=lambda s: s["score"])

    def reasons(s: dict, best: bool) -> List[str]:
        why = [dev for _, zk, dev in s["devs"] if (zk > 0) == best][:2]
        r = flags.get(s["date"]) or {}
        present = [k for k in FACTOR_WORDS if r.get(k) in (1, True)]
        if not best:
            present.sort(key=lambda k: k not in harmful)
            for k in present[:2]:
                why.append(("likely " if k in harmful else "") + FACTOR_WORDS[k])
        elif not present:
            why.append("none of the usual disruptors logged")
        return why

    # ONE definition of a good night (sleepctl.insight.outcomes): when enough nights have a
    # usable night-outcome score, best / worst are ranked by it and nights below the coverage
    # threshold are not judged. ``score`` stays the composite z (the reasons come from it);
    # ``night_score`` is the 0-100 outcome score. Otherwise the composite z ranks, as before.
    night_score: Dict[str, float] = {}
    try:
        from sleepctl.insight import outcomes, tunables
        if tunables.get(conn, "outcomes_for_records"):
            night_score = {d: o["score"] for d, o in
                           outcomes.table(conn, days=DAYS, today=today).items() if o["usable"]}
    except Exception:
        night_score = {}
    judged = [s for s in scored if s["date"] in night_score]
    out["ranked_by"] = "composite_z"
    mid = 0.0
    rank = lambda s: s["score"]                                    # noqa: E731
    if len(judged) >= MIN_OUTCOME_NIGHTS:
        scored = sorted(judged, key=lambda s: (night_score[s["date"]], s["score"]))
        out["ranked_by"] = "night_score"
        mid = statistics.median(night_score[s["date"]] for s in scored)
        rank = lambda s: night_score[s["date"]]                    # noqa: E731

    def row(s: dict, best: bool) -> dict:
        return {"date": s["date"], "score": s["score"],
                "night_score": night_score.get(s["date"]),
                "sleep_min": table[s["date"]].get("sleep_min"), "reasons": reasons(s, best)}

    for s in scored[-TOP:][::-1]:
        out["best_nights"].append(row(s, True))
    for s in scored[:TOP]:
        if rank(s) >= mid or any(b["date"] == s["date"] for b in out["best_nights"]):
            continue
        out["worst_nights"].append(row(s, False))
    # streaks over consecutive calendar nights (a night with no record breaks nothing)
    dates = []
    d = date.fromisoformat(out["from"])
    while d < today:
        dates.append(d.isoformat())
        d += timedelta(days=1)
    rows = [table.get(x) or {} for x in dates]
    beds = [r["bedtime_min"] for r in rows if r.get("bedtime_min") is not None]
    usual = statistics.median(beds) if len(beds) >= 5 else None
    any_drinks = any((r.get("alcohol_drinks") or 0) > 0 for r in rows)
    out["streaks"] = {
        "sleep_7h": dict(_streak([None if r.get("sleep_min") is None
                                  else r["sleep_min"] >= SLEEP_GOAL_MIN for r in rows]),
                         label="Nights with 7 h+ asleep"),
        "regular_bedtime": dict(_streak([None if usual is None or r.get("bedtime_min") is None
                                         else abs(r["bedtime_min"] - usual) <= REGULAR_BEDTIME_MIN
                                         for r in rows]),
                                label="Nights asleep within 30 min of your usual time"),
        "alcohol_free": dict(_streak([None if not any_drinks or r.get("sleep_min") is None
                                      else (r.get("alcohol_drinks") or 0) <= 0 for r in rows]),
                             label="Alcohol-free nights"),
    }
    if monthly is not None:
        out["monthly"] = {"path": "/reports/monthly", "month": monthly.get("month"),
                          "headline": monthly.get("headline"),
                          "focus": (monthly.get("focus") or {}).get("title")}
    else:
        out["monthly"] = {"path": "/reports/monthly"}
    out["nights_scored"] = len(scored)
    return out


__all__ = ["build", "baselines", "score_nights"]
