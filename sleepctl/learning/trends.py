"""Trends for the data center (GET /datacenter/trends?days=7|30|90).

Every night / day metric of ``learning.night_metrics`` as a series over the window, against YOUR
baseline (median ± robust spread over the last ``BASELINE_DAYS``, so a 7-day view is still read
against the normal range of the season), with a robust trend slope (Theil-Sen, per week) and a
plain direction word that respects which way is better. Biomarker series join in when the
biomarker module is installed (``sleepctl.biomarkers``; guarded import, see ``biomarker_series``).

Read-only, pure arithmetic over the stored tables. Private.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from sleepctl.learning import night_metrics as nm

WINDOWS = (7, 30, 90, 365)
BASELINE_DAYS = 90
#: A slope is a real trend when it moves the metric by at least this share of its robust
#: spread over the window (and there are enough points to fit it).
TREND_SPREAD_FRAC = 0.5
MIN_TREND_POINTS = 4
ORDER = ("sleep_min", "efficiency", "deep_min", "rem_min", "awakenings_per_h", "hr_nadir",
         "hrv", "resp_rate", "bed_temp_f", "room_temp_f", "steps", "daylight_min",
         "caffeine_mg", "alcohol_drinks", "mood", "readiness")


def _meta(key: str):
    return nm.NIGHT_METRICS.get(key) or nm.DAY_METRICS.get(key)


def _round(key: str, v: Optional[float]) -> Optional[float]:
    if v is None:
        return None
    if key in ("steps", "caffeine_mg"):
        return round(v)
    if key in ("mood", "awakenings_per_h", "alcohol_drinks"):
        return round(v, 2)
    return round(v, 1)


def direction(slope_per_day: Optional[float], spread: Optional[float], days: int,
              better: int, n: int) -> Optional[str]:
    """improving / worsening (or rising / falling where neither is better) / steady."""
    if slope_per_day is None or n < MIN_TREND_POINTS:
        return None
    change = slope_per_day * days
    if spread is None or spread <= 1e-9:
        spread = abs(change) * 2 or 1.0
    if abs(change) < TREND_SPREAD_FRAC * spread:
        return "steady"
    if better == 0:
        return "rising" if change > 0 else "falling"
    return "improving" if change * better > 0 else "worsening"


def _metric(key: str, label: str, unit: str, better: int, window: List[tuple],
            history: List[float], days: int) -> dict:
    """``window`` = [(date, value, src)], ``history`` = baseline values."""
    band = nm.robust_band(history)
    d0 = date.fromisoformat(window[0][0]) if window else None
    pts = [((date.fromisoformat(d) - d0).days, v) for d, v, _ in window] if window else []
    slope = nm.theil_sen(pts)
    vals = [v for _, v, _ in window]
    return {
        "key": key, "label": label, "unit": unit, "better": better,
        "series": [{"date": d, "value": _round(key, v), "src": s} for d, v, s in window],
        "n": len(window),
        "latest": _round(key, vals[-1]) if vals else None,
        "mean": _round(key, statistics.fmean(vals)) if vals else None,
        "baseline": None if band is None else {
            "median": _round(key, band["median"]), "low": _round(key, band["low"]),
            "high": _round(key, band["high"]), "spread": _round(key, band["spread"]),
            "n": band["n"], "days": BASELINE_DAYS},
        "slope_per_week": None if slope is None else round(slope * 7, 3),
        "direction": direction(slope, band and band["spread"], days, better, len(window)),
    }


# ------------------------------------------------------------------ biomarkers (optional)
def _norm_series(obj) -> Dict[str, float]:
    """{date: value} from the shapes a series may come in."""
    out: Dict[str, float] = {}
    if isinstance(obj, dict):
        if "series" in obj or "history" in obj:
            return _norm_series(obj.get("series") or obj.get("history"))
        for k, v in obj.items():
            f = nm.finite(v if not isinstance(v, dict) else v.get("value"))
            if f is not None and len(str(k)) >= 10:
                out[str(k)[:10]] = f
        return out
    for p in obj or []:
        if isinstance(p, dict):
            d, v = p.get("date") or p.get("day") or p.get("t"), p.get("value")
        elif isinstance(p, (list, tuple)) and len(p) >= 2:
            d, v = p[0], p[1]
        else:
            continue
        f = nm.finite(v)
        if d is not None and f is not None:
            out[str(d)[:10]] = f
    return out


def biomarker_series(conn, days: int, today: date) -> Dict[str, dict]:
    """Daily biomarker series from ``sleepctl.biomarkers`` when it is installed (built in
    parallel; not required). Tries ``trend_series(conn, days=)``, ``daily_series``,
    ``series`` or ``history``; accepts ``{key: [{date, value}]}``, ``{key: {date: value}}``,
    ``{key: [[date, value]]}`` or ``[{key, label, unit, series|history}]``. Anything else, or
    any error, is no biomarkers."""
    try:
        import importlib
        bm = importlib.import_module("sleepctl.biomarkers")
    except Exception:
        return {}
    raw = None
    for name in ("trend_series", "daily_series", "series", "history"):
        fn = getattr(bm, name, None)
        if not callable(fn):
            continue
        for call in (lambda: fn(conn, days=days), lambda: fn(conn)):
            try:
                raw = call()
                break
            except TypeError:
                continue
            except Exception:
                raw = None
                break
        if raw:
            break
    if not raw:
        return {}
    items: List[tuple] = []
    if isinstance(raw, dict):
        raw = raw.get("biomarkers", raw) if isinstance(raw.get("biomarkers"), (dict, list)) else raw
    if isinstance(raw, dict):
        for k, v in raw.items():
            meta = v if isinstance(v, dict) else {}
            items.append((str(k), meta.get("label") or str(k), meta.get("unit") or "",
                          int(meta.get("better") or 0), _norm_series(v)))
    elif isinstance(raw, list):
        for v in raw:
            if isinstance(v, dict) and v.get("key"):
                items.append((str(v["key"]), v.get("label") or str(v["key"]), v.get("unit") or "",
                              int(v.get("better") or 0), _norm_series(v)))
    out = {}
    for key, label, unit, better, series in items:
        if series:
            out[f"bio_{key}" if not key.startswith("bio_") else key] = {
                "label": label, "unit": unit, "better": better, "series": series}
    return out


# ------------------------------------------------------------------ event marks
EVENT_KINDS = ("alcohol", "late_meal", "caffeine_late", "workout", "illness", "travel", "note")


def events(conn, table: Dict[str, dict], lo: str, today: date, days: int) -> List[dict]:
    """What happened on the days of the window (the app marks them under each chart): drinks,
    a late meal, late caffeine, a workout, being ill, travelling. Oldest first, at most one per
    kind per date. A source that is missing is simply absent; never raises. There is no free-text
    note source on the box today, so ``note`` is never produced."""
    out: List[dict] = []
    try:
        from sleepctl.learning import drivers
        rows = {r["date"]: r for r in drivers.frame(conn, today=today, days=days)}
    except Exception:
        rows = {}
    for d in sorted(set(rows) | set(table)):
        if d < lo or d >= today.isoformat():
            continue
        r, t = rows.get(d) or {}, table.get(d) or {}
        found: List[Tuple[str, str]] = []
        drinks = nm.finite(t.get("alcohol_drinks"))
        if drinks and drinks > 0:
            found.append(("alcohol", f"{drinks:.0f} drink{'s' if round(drinks) != 1 else ''}"))
        elif r.get("alcohol"):
            found.append(("alcohol", "Alcohol"))
        if r.get("late_meal"):
            found.append(("late_meal", "Late meal"))
        if r.get("caffeine"):
            found.append(("caffeine_late", "Late caffeine"))
        wk = nm.finite(t.get("workout_min"))
        if wk and wk >= 10:
            found.append(("workout", f"Workout, {wk:.0f} min"))
        if r.get("illness"):
            found.append(("illness", "Ill"))
        if r.get("travel"):
            found.append(("travel", "Travel"))
        out += [{"date": d, "kind": k, "label": lbl} for k, lbl in found]
    return out


# ------------------------------------------------------------------ build
def build(conn, days: int = 30, today: Optional[date] = None) -> dict:
    days = int(days) if int(days) in WINDOWS else min(WINDOWS, key=lambda w: abs(w - int(days)))
    today = today or datetime.now().date()
    lo = (today - timedelta(days=days)).isoformat()
    table = nm.table(conn, days=max(days, BASELINE_DAYS), today=today)
    metrics: Dict[str, dict] = {}
    for key in ORDER:
        label, unit, better = _meta(key)
        window = [(d, x[key], (x.get("src") or {}).get(key)) for d, x in table.items()
                  if d >= lo and x.get(key) is not None]
        history = [x[key] for x in table.values() if x.get(key) is not None]
        metrics[key] = _metric(key, label, unit, better, window, history, days)
    bio = biomarker_series(conn, max(days, BASELINE_DAYS), today)
    for key, b in bio.items():
        s = b["series"]
        window = [(d, v, "biomarkers") for d, v in sorted(s.items()) if lo <= d < today.isoformat()]
        history = [v for d, v in s.items()
                   if d >= (today - timedelta(days=BASELINE_DAYS)).isoformat()]
        metrics[key] = _metric(key, b["label"], b["unit"], b["better"], window, history, days)
    order = list(ORDER) + sorted(bio)
    have = sum(1 for k in order if metrics[k]["n"])
    try:
        marks = events(conn, table, lo, today, max(days, BASELINE_DAYS))
    except Exception:
        marks = []
    return {"days": days, "from": lo, "to": today.isoformat(), "order": order,
            "events": marks, "metrics": metrics, "biomarkers_available": bool(bio),
            "nights_with_data": sum(1 for d, x in table.items()
                                    if d >= lo and x.get("sleep_min") is not None),
            "metrics_with_data": have}


__all__ = ["build", "direction", "biomarker_series", "WINDOWS", "ORDER"]
