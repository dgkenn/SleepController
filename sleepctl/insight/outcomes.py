"""ONE definition of a good night: the outcome vector, the night score, the coverage flag.

``night_outcomes(conn, date)`` (``date`` = the night date, the evening the night started)
returns, for one night::

    {"date", "vector": {component: value | None},          # the documented outcome vector
     "components": {component: {"value", "score" 0-1, "weight", "label", "unit"}},
     "score": 0-100 | None,                                 # the composite night score
     "coverage": {"score" 0-1, "quality": good|partial|low, "components", "reliability",
                  "signal", "core_source", "missing": [...]},
     "usable": bool,                                        # judged by learners / records?
     "sources": {component: source}, "weights": "default" | "thermal"}

The outcome vector
------------------
===================== ====== ======================================================= =======
component             weight what it is                                               scored
===================== ====== ======================================================= =======
``awakenings_per_h``  0.20   awakenings of a minute or more per hour asleep           0 -> 1, 2/h -> 0
``waso_min``          0.15   minutes awake after sleep onset                          10 -> 1, 90 -> 0
``efficiency``        0.12   asleep / in bed, %                                       95 -> 1, 70 -> 0
``stable_sleep_frac`` 0.08   stable NREM share (cardiopulmonary coupling, when the    0.6 -> 1, 0.1 -> 0
                             night has beats + a breathing waveform)
``hr_nadir``          0.07   lowest sleeping heart rate, against YOUR baseline        z -2 -> 1, +2 -> 0
``hr_nadir_timing``   0.03   when the nadir came (0 = onset, 1 = final wake)          0.5 -> 1, 0.9 -> 0
``hrv``               0.08   night HRV, against YOUR baseline                         z +2 -> 1, -2 -> 0
``comfort_band_frac`` 0.07   share of the night the bed sat inside your comfort band  0.95 -> 1, 0.5 -> 0
``onset_latency_min`` 0.05   minutes to fall asleep                                   10 -> 1, 60 -> 0
``rating``            0.07   the next morning's "rested" (0-10), when given           10 -> 1, 0 -> 0
``sleep_min``         0.04   minutes asleep                                           450 -> 1, 300 -> 0
``deep_min``          0.02   deep-sleep minutes (LOW weight: wearable stage labels    70 -> 1, 20 -> 0
``rem_min``           0.02   are weak)   / REM minutes                                100 -> 1, 40 -> 0
===================== ====== ======================================================= =======

Scores are linear between the two anchors and clipped to 0-1. The night score is the weighted
mean of the components the night HAS (weights renormalised), times 100; it needs at least two
of the three continuity components (awakenings, time awake, efficiency), otherwise it is None.
The two "against YOUR baseline" components use ``insight.baselines`` (the 90 nights before,
never the night itself) and are left out until that baseline has 7 nights.

Corrections by hand (2026-12-31). Each time you had to change the temperature yourself in the
night (``insight.night_facts``; a burst of taps is one) takes ``HAND_POINTS`` off the night
score, up to ``HAND_MAX``: 42 of the 48 awakenings on record came with a hand on the dial, and it
is the one thing no sensor has to guess. It is a deduction, not a weighted component, so a night
from before the record is scored exactly as it was. Not applied to ``THERMAL_WEIGHTS``: Autopilot
already takes each hand change as its own evidence, with its direction.

``THERMAL_WEIGHTS`` is the same vector restricted to what the bed's overnight temperature can
move (no time-to-fall-asleep, duration, nadir timing or stage minutes): Autopilot's reward.

Coverage
--------
``coverage.score`` = (share of the CORE components present: the three continuity ones, HR nadir
and HRV, by weight) x (how far the source can be trusted over the whole night: Apple's staging
1.0, Eight Sleep's record 0.9, our own live stager the share of the session's minutes that the
Watch or the nightstand phone covered, from ``night_coverage``; 0.7 when that is unknown).
``usable`` is False below the ``coverage_min`` tunable (default 0.5): modules skip judging such
nights.

Read-only, private. Values come from ``learning.night_metrics`` (Apple's reference first, then
ours, then Eight Sleep's), the biomarker store and the check-in.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional

from sleepctl.insight import baselines, night_facts, tunables
from sleepctl.learning import night_metrics as nm

#: component -> (label, unit, weight, value scored 0, value scored 1, kind)
#: kind "abs": the two anchors are values; "rel": they are robust z against your baseline.
COMPONENTS = {
    "awakenings_per_h": ("Awakenings per hour", "/h", 0.20, 2.0, 0.0, "abs"),
    "waso_min": ("Awake in the night", "min", 0.15, 90.0, 10.0, "abs"),
    "efficiency": ("Sleep efficiency", "%", 0.12, 70.0, 95.0, "abs"),
    "stable_sleep_frac": ("Stable sleep", "", 0.08, 0.1, 0.6, "abs"),
    "hr_nadir": ("Lowest heart rate", "bpm", 0.07, 2.0, -2.0, "rel"),
    "hr_nadir_timing": ("Heart-rate nadir timing", "", 0.03, 0.9, 0.5, "abs"),
    "hrv": ("HRV", "ms", 0.08, -2.0, 2.0, "rel"),
    "comfort_band_frac": ("Time in comfort band", "", 0.07, 0.5, 0.95, "abs"),
    "onset_latency_min": ("Time to fall asleep", "min", 0.05, 60.0, 10.0, "abs"),
    "rating": ("Rested (morning rating)", "/10", 0.07, 0.0, 10.0, "abs"),
    "sleep_min": ("Sleep duration", "min", 0.04, 300.0, 450.0, "abs"),
    "deep_min": ("Deep sleep", "min", 0.02, 20.0, 70.0, "abs"),
    "rem_min": ("REM sleep", "min", 0.02, 40.0, 100.0, "abs"),
}
WEIGHTS: Dict[str, float] = {k: v[2] for k, v in COMPONENTS.items()}
#: What the bed's overnight temperature can move (Autopilot's reward).
THERMAL_WEIGHTS: Dict[str, float] = {
    "awakenings_per_h": 0.30, "waso_min": 0.22, "efficiency": 0.15, "stable_sleep_frac": 0.08,
    "hr_nadir": 0.06, "hrv": 0.06, "comfort_band_frac": 0.08, "rating": 0.05}
#: points off the night score per correction by hand, and the most a night can lose
HAND_POINTS, HAND_MAX = 4.0, 12.0
CONTINUITY = ("awakenings_per_h", "waso_min", "efficiency")
CORE = CONTINUITY + ("hr_nadir", "hrv")
MIN_CONTINUITY = 2
RELIABILITY = {"apple": 1.0, "eightsleep": 0.9}
RELIABILITY_UNKNOWN = 0.7
GOOD_COVERAGE = 0.8
_BIO = {"cpc_hfc_fraction": "stable_sleep_frac", "nadir_timing": "hr_nadir_timing",
        "nadir_hr": "hr_nadir", "hrv_night_rmssd": "hrv"}
_SLEEP_STAGES = ("light", "deep", "rem", "core")


def _clip01(x: float) -> float:
    return 0.0 if x < 0.0 else 1.0 if x > 1.0 else x


def component_score(key: str, value: Optional[float],
                    base: Optional[baselines.Baseline] = None) -> Optional[float]:
    """0-1 for one component (None when it cannot be scored)."""
    v = nm.finite(value)
    if v is None or key not in COMPONENTS:
        return None
    _, _, _, at0, at1, kind = COMPONENTS[key]
    if kind == "rel":
        z = base.z_of(v) if base is not None else None
        if z is None:
            return None
        v = z
    return round(_clip01((v - at0) / (at1 - at0)), 3)


# ------------------------------------------------------------------ inputs beyond the table
def _biomarkers(conn, lo: str) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    try:
        rows = conn.execute(
            "SELECT date, key, value FROM biomarkers WHERE date >= ? AND key IN (%s)"
            % ",".join("?" * len(_BIO)), (lo, *_BIO)).fetchall()
    except Exception:
        return out
    for d, k, v in rows:
        f = nm.finite(v)
        if f is not None:
            out.setdefault(str(d), {})[_BIO[k]] = f
    return out


def _ratings(conn, lo: str) -> Dict[str, float]:
    try:
        return {str(d): float(v) for d, v in conn.execute(
            "SELECT date, subjective_quality FROM context WHERE subjective_quality IS NOT NULL "
            "AND date >= ?", (lo,)).fetchall() if nm.finite(v) is not None}
    except Exception:
        return {}


def comfort_band(conn) -> Optional[tuple]:
    """(cool edge, warm edge) of the comfort band in force (read-only), or None."""
    try:
        from sleepctl.learning import comfort_in_force
        b = comfort_in_force.load(conn) or {}
        cool, warm = nm.finite(b.get("cool_edge_f")), nm.finite(b.get("warm_edge_f"))
        return (cool, warm) if cool is not None and warm is not None and warm > cool else None
    except Exception:
        return None


def _in_band(conn, lo: str, band: Optional[tuple]) -> Dict[str, float]:
    """Share of each night's sleeping samples with the bed inside the band (needs 30)."""
    if not band:
        return {}
    try:
        rows = conn.execute(
            "SELECT night_date, SUM(CASE WHEN bed_temp_f >= ? AND bed_temp_f <= ? THEN 1 ELSE 0 "
            "END), COUNT(bed_temp_f) FROM raw_samples WHERE night_date >= ? AND bed_temp_f IS "
            "NOT NULL AND stage IN ('light','deep','rem','core') GROUP BY night_date",
            (band[0], band[1], lo)).fetchall()
    except Exception:
        return {}
    return {str(d): a / n for d, a, n in rows if n and n >= 30}


def signal_coverage(conn, night_date: str) -> Optional[float]:
    """Share of the night's session minutes covered by the Watch or the phone
    (``app.night_coverage``, where the API package is importable), else None."""
    try:
        from app import night_coverage  # type: ignore
    except Exception:
        return None
    try:
        cov = night_coverage.for_night(conn, night_date)
    except Exception:
        return None
    if not cov or not cov.get("total_min"):
        return None
    return round(1.0 - (cov.get("neither_min") or 0) / float(cov["total_min"]), 3)


# ------------------------------------------------------------------ one night
def _judge(d: str, vector: Dict[str, Optional[float]], sources: Dict[str, str],
           bases: Dict[str, baselines.Baseline], weights: Dict[str, float], which: str,
           coverage_min: float, signal: Optional[float], by_hand: Optional[int] = None) -> dict:
    comps: Dict[str, dict] = {}
    for key, w in weights.items():
        s = component_score(key, vector.get(key), bases.get(key))
        if s is None:
            continue
        label, unit = COMPONENTS[key][0], COMPONENTS[key][1]
        comps[key] = {"value": round(vector[key], 3), "score": s, "weight": w, "label": label,
                      "unit": unit}
    have = sum(1 for k in CONTINUITY if k in comps)
    score = None
    if have >= MIN_CONTINUITY:
        wsum = sum(c["weight"] for c in comps.values())
        score = round(100.0 * sum(c["weight"] * c["score"] for c in comps.values()) / wsum, 1)
    off = 0.0
    if score is not None and by_hand and which == "default":
        off = min(HAND_MAX, HAND_POINTS * by_hand)
        score = round(max(0.0, score - off), 1)
    # coverage: core components present x how far the source is trusted over the whole night
    core_w = sum(WEIGHTS[k] for k in CORE)
    present = sum(WEIGHTS[k] for k in CORE if vector.get(k) is not None)
    core_src = next((sources.get(k) for k in ("awakenings_per_h", "waso_min", "efficiency",
                                              "sleep_min") if sources.get(k)), None)
    if core_src in RELIABILITY:
        rel = RELIABILITY[core_src]
    else:
        rel = signal if signal is not None else RELIABILITY_UNKNOWN
    cov = round((present / core_w) * rel, 3) if core_src else 0.0
    quality = "good" if cov >= GOOD_COVERAGE else "partial" if cov >= coverage_min else "low"
    return {"date": d, "vector": {k: (None if vector.get(k) is None else round(vector[k], 3))
                                  for k in COMPONENTS},
            "components": comps, "score": score, "hand_changes": by_hand, "hand_points_off": off,
            "coverage": {"score": cov, "quality": quality,
                         "components": round(present / core_w, 3), "reliability": round(rel, 3),
                         "signal": signal, "core_source": core_src, "threshold": coverage_min,
                         "missing": [k for k in CORE if vector.get(k) is None]},
            "usable": bool(score is not None and cov >= coverage_min),
            "sources": {k: sources[k] for k in COMPONENTS if k in sources}, "weights": which}


def table(conn, days: int = 90, today: Optional[date] = None,
          weights: Optional[Dict[str, float]] = None,
          coverage_fn: Optional[Callable] = None,
          coverage_min: Optional[float] = None) -> Dict[str, dict]:
    """``{night_date: outcome}`` for the ``days`` nights before ``today``, oldest first."""
    today = today or datetime.now().date()
    which = "thermal" if weights is THERMAL_WEIGHTS else "default" if weights is None else "custom"
    weights = weights or WEIGHTS
    if coverage_min is None:
        coverage_min = float(tunables.get(conn, "coverage_min"))
    coverage_fn = coverage_fn or signal_coverage
    lo = (today - timedelta(days=days)).isoformat()
    hist_lo = (today - timedelta(days=days + baselines.METRIC_DAYS)).isoformat()
    tab = nm.table(conn, days=days + baselines.METRIC_DAYS, today=today)
    bio = _biomarkers(conn, hist_lo)
    ratings = _ratings(conn, lo)
    in_band = _in_band(conn, lo, comfort_band(conn))
    by_hand = {d: f["hand_changes"] for d, f in night_facts.load(conn, lo).items()
               if f.get("hand_changes") is not None}
    rel_keys = [k for k, v in COMPONENTS.items() if v[5] == "rel"]
    # one vector per night over the whole history (the relative components need it)
    vectors: Dict[str, dict] = {}
    srcs: Dict[str, dict] = {}
    for d in sorted(set(tab) | {x for x in bio if x >= hist_lo}):
        x = tab.get(d) or {}
        b = bio.get(d) or {}
        src = dict(x.get("src") or {})
        v = {k: x.get(k) for k in ("awakenings_per_h", "waso_min", "efficiency",
                                   "onset_latency_min", "sleep_min", "deep_min", "rem_min")}
        v["hr_nadir"] = x.get("hr_nadir") if x.get("hr_nadir") is not None else b.get("hr_nadir")
        v["hrv"] = x.get("hrv") if x.get("hrv") is not None else b.get("hrv")
        for k in ("hr_nadir", "hrv"):
            if x.get(k) is None and b.get(k) is not None:
                src[k] = "biomarkers"
        for k in ("stable_sleep_frac", "hr_nadir_timing"):
            v[k] = b.get(k)
            if v[k] is not None:
                src[k] = "biomarkers"
        v["comfort_band_frac"] = in_band.get(d)
        if v["comfort_band_frac"] is not None:
            src["comfort_band_frac"] = "ours"
        v["rating"] = ratings.get(d)
        if v["rating"] is not None:
            src["rating"] = "checkin"
        vectors[d], srcs[d] = v, src
    dates = sorted(vectors)
    out: Dict[str, dict] = {}
    for d in dates:
        if d < lo:
            continue
        v = vectors[d]
        if all(v.get(k) is None for k in COMPONENTS):
            continue
        cut = (date.fromisoformat(d) - timedelta(days=baselines.METRIC_DAYS)).isoformat()
        bases = {k: baselines.of_values([vectors[p][k] for p in dates if cut <= p < d],
                                        key=k, kind="metric",
                                        window_days=baselines.METRIC_DAYS) for k in rel_keys}
        core_src = next((srcs[d].get(k) for k in ("awakenings_per_h", "waso_min", "efficiency",
                                                  "sleep_min") if srcs[d].get(k)), None)
        signal = None
        if core_src not in RELIABILITY and core_src is not None:
            try:
                signal = coverage_fn(conn, d)
            except Exception:
                signal = None
        out[d] = _judge(d, v, srcs[d], bases, weights, which, coverage_min, signal, by_hand.get(d))
    return out


def night_outcomes(conn, night_date, weights: Optional[Dict[str, float]] = None,
                   coverage_fn: Optional[Callable] = None) -> dict:
    """The outcome vector, score and coverage of one night (see the module docstring). A night
    the box knows nothing about comes back with an empty vector, ``score`` None and
    ``usable`` False."""
    d = night_date if isinstance(night_date, date) and not isinstance(night_date, datetime) \
        else date.fromisoformat(str(night_date)[:10])
    try:
        got = table(conn, days=1, today=d + timedelta(days=1), weights=weights,
                    coverage_fn=coverage_fn).get(d.isoformat())
    except Exception:
        got = None
    if got is not None:
        return got
    return {"date": d.isoformat(), "vector": {k: None for k in COMPONENTS}, "components": {},
            "score": None, "hand_changes": None, "hand_points_off": 0.0,
            "coverage": {"score": 0.0, "quality": "low", "components": 0.0, "reliability": 0.0,
                         "signal": None, "core_source": None, "threshold": None,
                         "missing": list(CORE)},
            "usable": False, "sources": {}, "weights": "default"}


def scores(conn, dates: List[str], usable_only: bool = True,
           weights: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    """``{night_date: night score}`` for the given nights (an experiment's or a report's)."""
    ds = sorted({str(d)[:10] for d in dates})
    if not ds:
        return {}
    try:
        hi = date.fromisoformat(ds[-1]) + timedelta(days=1)
        span = (hi - date.fromisoformat(ds[0])).days
        tab = table(conn, days=span, today=hi, weights=weights)
    except Exception:
        return {}
    return {d: tab[d]["score"] for d in ds
            if d in tab and tab[d]["score"] is not None and (tab[d]["usable"] or not usable_only)}


def summary(tab: Dict[str, dict]) -> dict:
    """Counts and the usual score of a table (private; for reports)."""
    usable = [o["score"] for o in tab.values() if o["usable"]]
    return {"nights": len(tab), "scored": sum(1 for o in tab.values() if o["score"] is not None),
            "usable": len(usable),
            "median": round(statistics.median(usable), 1) if usable else None}


def period_compare(conn, today: date, days: int, before_days: int) -> Optional[dict]:
    """The night score over the last ``days`` nights against the ``before_days`` before them
    (weekly: 7 vs 28; monthly: 30 vs 30), from usable nights only::

        {"now", "before", "change", "nights", "nights_before", "not_judged",
         "best_night": {"date", "score"}, "worst_night": {"date", "score"}}

    None when no night of the period has a usable score."""
    tab = table(conn, days=days + before_days, today=today)
    cut = (today - timedelta(days=days)).isoformat()
    cur = {d: o["score"] for d, o in tab.items() if d >= cut and o["usable"]}
    prev = [o["score"] for d, o in tab.items() if d < cut and o["usable"]]
    if not cur:
        return None
    now_ = statistics.fmean(cur.values())
    before = statistics.fmean(prev) if prev else None
    best = max(cur, key=lambda d: (cur[d], d))
    worst = min(cur, key=lambda d: (cur[d], d))
    return {"now": round(now_, 1), "before": None if before is None else round(before, 1),
            "change": None if before is None else round(now_ - before, 1),
            "nights": len(cur), "nights_before": len(prev),
            "not_judged": sum(1 for d, o in tab.items() if d >= cut and not o["usable"]),
            "best_night": {"date": best, "score": cur[best]},
            "worst_night": {"date": worst, "score": cur[worst]}}


def describe() -> List[dict]:
    """The outcome vector's definition (for the API and the docs)."""
    return [{"key": k, "label": v[0], "unit": v[1], "weight": v[2], "scores_0_at": v[3],
             "scores_1_at": v[4], "against": "your baseline (robust z)" if v[5] == "rel"
             else "fixed anchors", "thermal_weight": THERMAL_WEIGHTS.get(k)}
            for k, v in COMPONENTS.items()]


__all__ = ["night_outcomes", "table", "scores", "summary", "describe", "period_compare", "component_score",
           "COMPONENTS", "WEIGHTS", "THERMAL_WEIGHTS", "CORE", "CONTINUITY", "signal_coverage",
           "comfort_band"]
