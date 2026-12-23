"""Each temperature signal does the job it is physically suited to (docs/THERMAL_STRATEGY.md).

The bed already follows ONE number (your comfort temperature, ``comfort_revealed``) nudged by the
room (``room_comfort``: ``bias = slope * (usual_room - room)``). This module adds the terms the
other signals are good for, each bounded, each failing soft to today's behaviour (0) when its
signal is missing, and -- for a cold-sensitive sleeper -- each WARM-ONLY unless explicitly gated.
The controller decides exactly as it would without this module; the strategy's offset is added
to the command it decided, on the way to the bed (``offset_target``), so no hold, relief or slew
inside the controller can turn a warmer start into a colder hour later.

* **Wrist temperature (night-to-night).** Apple's sleeping wrist temperature arrives the next
  morning, so it cannot steer the night it was measured. Last night's deviation from your own
  baseline sets TONIGHT's starting offset: below baseline (vasoconstriction: this sleeper was
  cold) starts warmer, up to ``WRIST_MAX_WARM_F``. Until ``comfort_correlates`` has validated the
  wrist term on held-out nights, only the warmer direction runs, at half strength. Above baseline
  does not cool the bed by default: a raised wrist with raised resting heart rate / breathing
  rate is the fever path (below); a mild cooling term runs only once the wrist term is
  validated, at half strength, and never below the comfort band's cool edge
  (``offset_target``).
* **Room trend (feed-forward).** ``room_comfort`` answers the room as it IS; a room that is
  FALLING (the small hours) will be colder by the time the bed's water has moved, and the
  Pod's own room reading is 35-70 min late on top. The trend over the last
  ``TREND_WINDOW_MIN`` is projected ``TREND_HORIZON_H`` (+ the reading's age) ahead and the bed
  is raised for the drop by the learned room slope, up to ``TREND_MAX_F``. Rising rooms add 0.
* **Wake ramp by room.** A colder room makes the morning warm-up feel weaker: the warm-up starts
  up to ``WAKE_LEAD_MAX_MIN`` before the smart-wake window and is up to ``WAKE_EXTRA_MAX_F``
  stronger, scaled by how far the room is below usual (``room_cold_scale``).
* **Onset pre-warm by room.** The bed's pre-bed hold starts up to ``PREBED_LEAD_MAX_MIN`` earlier
  in a cold room, and the in-bed warm-up toward your sleep dial runs up to ``RAMP_SPEEDUP_MAX``
  sooner (the curve rises, so sooner is warmer at every minute).
* **Fever.** Wrist up together with resting heart rate or breathing rate up
  (``morning.readiness``' illness signals): the comfort band's warm side is widened by
  ``FEVER_WARM_WIDEN_F`` (fever chills want warmth), the wrist term stands down, and the night
  (and the night that flagged it) is EXCLUDED from comfort learning -- ``comfort_revealed``,
  ``room_comfort``'s slope and ``comfort_correlates`` -- so a fever night does not teach a wrong
  preference.

Staging never reads any of this. Private per-night values live in ``settings_kv``
(``thermal_strategy_nights``, ``thermal_fever_nights``); the public health snapshot gets
``snapshot``: counts, gates and bounds only.
"""

from __future__ import annotations

import json
import math
import statistics
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- bounds
WRIST_DEADBAND_C = 0.15        # Apple's nightly value wanders this much on an ordinary night
WRIST_GAIN_F_PER_C = 3.0       # °F of bed per °C of wrist below your baseline
WRIST_MAX_WARM_F = 1.5
WRIST_MAX_COOL_F = 0.75        # validated only, and already half strength
WRIST_UNVALIDATED_SCALE = 0.5  # warm-only, half strength, until validated
WRIST_BASELINE_DAYS = 28
WRIST_MIN_BASELINE = 7

TREND_WINDOW_MIN = 150.0
TREND_MIN_POINTS = 3
TREND_MIN_SPAN_MIN = 45.0
TREND_HORIZON_H = 1.0          # the bed's water needs about this long to move the felt surface
TREND_MAX_F = 1.0
TREND_MAX_RATE_F_H = 4.0       # a "trend" steeper than this is a door/window, not the night

ROOM_DEADBAND_F = 0.5
ROOM_COLD_SPAN_F = 6.0         # this far below your usual room = the full cold-room scale
WAKE_LEAD_MAX_MIN = 30.0
WAKE_EXTRA_MAX_F = 1.0
PREBED_LEAD_MAX_MIN = 60.0
RAMP_SPEEDUP_MAX = 0.5

FEVER_WARM_WIDEN_F = 2.0
STRATEGY_MAX_EXTRA_F = 2.5     # all warm terms together, on top of the controller's command

KV_NIGHTS = "thermal_strategy_nights"
KV_FEVER = "thermal_fever_nights"
KEEP_NIGHTS = 400

FEVER_SIGNAL_WORDS = {"wrist": "wrist temperature", "rhr": "resting heart rate",
                      "resp": "breathing"}


def _kv_get(conn, key, default=None):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else default
    except Exception:
        return default


def _kv_set(conn, key, value) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                 "DO UPDATE SET value = excluded.value", (key, json.dumps(value)))
    conn.commit()


def _clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _finite(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


# --------------------------------------------------------------------------- wrist
def wrist_deviation(conn, night_date: str) -> Optional[dict]:
    """Last night's sleeping wrist temperature against your own baseline, for the evening of
    ``night_date``: ``{"night", "dev_c", "value_c", "baseline_c", "baseline_nights"}``, or None
    when last night has no value or the baseline is under ``WRIST_MIN_BASELINE`` nights (the
    same baseline rule as the morning readiness)."""
    try:
        from sleepctl.learning.morning import _nightly
        today = date.fromisoformat(str(night_date)[:10])
        series = _nightly(conn, "apple_sleeping_wrist_temperature", today, WRIST_BASELINE_DAYS)
    except Exception:
        return None
    last = today - timedelta(days=1)
    v = _finite(series.get(last))
    if v is None or not (25.0 <= v <= 45.0):
        return None
    base = [float(x) for d, x in series.items()
            if d < last - timedelta(days=1) and _finite(x) is not None and 25.0 <= float(x) <= 45.0]
    if len(base) < WRIST_MIN_BASELINE:
        return None
    med = statistics.median(base)
    return {"night": last.isoformat(), "dev_c": round(v - med, 3), "value_c": round(v, 2),
            "baseline_c": round(med, 2), "baseline_nights": len(base)}


def wrist_validation(cached: Optional[dict]) -> dict:
    """Has ``comfort_correlates`` validated the wrist term on held-out nights, with the sign this
    module assumes (a colder wrist goes with wanting / choosing a warmer bed)? Reads the cached
    nightly analysis only."""
    res = cached if isinstance(cached, dict) else {}
    pm = ((res.get("personal_model") or {}).get("terms") or {}).get("wrist") or {}
    if pm.get("validated") and (_finite(pm.get("coef")) or 0.0) < 0:
        return {"validated": True, "by": "personal model (leave-one-night-out)",
                "n": pm.get("n")}
    for framing, good, sign_key in (("comfort_error", ("better than bed temp alone",
                                                       "tracks your comfort"), "rho"),
                                    ("chosen_temperature", ("explains your choices",), "slope")):
        for row in ((res.get(framing) or {}).get("ranking") or []):
            if row.get("metric") != "wrist_dev":
                continue
            s = _finite(row.get(sign_key))
            if row.get("verdict") in good and s is not None and s < 0:
                return {"validated": True, "by": f"{framing} ranking", "n": row.get("n")}
    return {"validated": False, "by": None, "n": pm.get("n")}


def wrist_offset(dev: Optional[dict], validated: bool, fever: bool = False) -> dict:
    """Tonight's starting offset (°F, + warmer) from last night's wrist deviation.

    0 with no deviation. Below baseline: warmer, ``WRIST_GAIN_F_PER_C`` per °C past the deadband,
    at most ``WRIST_MAX_WARM_F`` (validated) or half of it (not yet). Above baseline: 0 unless
    validated (then a half-strength cool, at most ``WRIST_MAX_COOL_F``; ``offset_target`` keeps
    the bed above the comfort band's cool edge), and always 0 on a fever night."""
    if not dev or _finite(dev.get("dev_c")) is None:
        return {"offset_f": 0.0, "direction": None, "why": "no wrist temperature from last night"}
    d = float(dev["dev_c"])
    if abs(d) <= WRIST_DEADBAND_C:
        return {"offset_f": 0.0, "direction": None,
                "why": "last night's wrist temperature was at your usual"}
    if d < 0:
        raw = WRIST_GAIN_F_PER_C * (-d - WRIST_DEADBAND_C)
        full = _clip(raw, 0.0, WRIST_MAX_WARM_F)
        off = full if validated else WRIST_UNVALIDATED_SCALE * full
        return {"offset_f": round(off, 2), "direction": "warmer",
                "why": (f"wrist {abs(d):.2f}°C below your baseline last night (cold): starting "
                        f"{off:.1f}°F warmer" + ("" if validated else
                                                 " (half strength until validated)"))}
    if fever:
        return {"offset_f": 0.0, "direction": None,
                "why": ("wrist above baseline with other vitals up: the fever path, not a cooler "
                        "bed")}
    if not validated:
        return {"offset_f": 0.0, "direction": None,
                "why": ("wrist above baseline; not cooling the bed until the wrist term is "
                        "validated")}
    raw = 0.5 * WRIST_GAIN_F_PER_C * (d - WRIST_DEADBAND_C)
    off = -_clip(raw, 0.0, WRIST_MAX_COOL_F)
    return {"offset_f": round(off, 2), "direction": "cooler",
            "why": (f"wrist {d:.2f}°C above your baseline (validated): a half-strength "
                    f"{abs(off):.1f}°F cooler start, never below your cool edge")}


# --------------------------------------------------------------------------- fever
def fever_from_readiness(readiness: Optional[dict]) -> dict:
    """``{"fever", "signals"}``: wrist temperature up together with resting heart rate or
    breathing rate up, from ``morning.readiness``' illness signals (its thresholds)."""
    sig = [str(s) for s in ((readiness or {}).get("illness_signals") or [])]
    has = {k: any(w in s for s in sig) for k, w in FEVER_SIGNAL_WORDS.items()}
    fever = bool(has["wrist"] and (has["rhr"] or has["resp"]))
    return {"fever": fever, "signals": sorted(k for k, v in has.items() if v)}


def fever_tonight(conn, night_date: str) -> dict:
    try:
        from sleepctl.learning.morning import readiness
        r = readiness(conn, today=date.fromisoformat(str(night_date)[:10]))
    except Exception:
        return {"fever": False, "signals": [], "error": True}
    return fever_from_readiness(r)


def mark_fever(conn, night_date: str, signals: Sequence[str]) -> None:
    """Remember tonight AND last night (the night the vitals were measured on) as fever nights:
    both are kept out of comfort learning."""
    try:
        d = date.fromisoformat(str(night_date)[:10])
    except ValueError:
        return
    rec = _kv_get(conn, KV_FEVER, {}) or {}
    for n in (d - timedelta(days=1), d):
        rec[n.isoformat()] = {"signals": sorted(set(signals))}
    _kv_set(conn, KV_FEVER, dict(sorted(rec.items())[-KEEP_NIGHTS:]))


def excluded_nights(conn) -> set:
    """Nights kept out of comfort learning: fever nights, and nights the bed did not do what it
    was told (``bed_faults``). Never raises."""
    from sleepctl.learning import bed_faults
    try:
        fever = {str(k) for k in (_kv_get(conn, KV_FEVER, {}) or {})}
    except Exception:
        fever = set()
    return fever | bed_faults.nights(conn)


# --------------------------------------------------------------------------- room trend
def room_trend(points: Iterable[Tuple[datetime, float]], now: datetime,
               window_min: float = TREND_WINDOW_MIN) -> Optional[float]:
    """Least-squares room trend (°F per hour) over the last ``window_min``, or None with too few
    points or too short a span. ``points`` are ``(when, °F)`` in one clock."""
    pts = []
    for t, f in points:
        v = _finite(f)
        try:
            age = (now - t).total_seconds() / 60.0
        except TypeError:
            continue
        if v is not None and -5.0 <= age <= window_min:
            pts.append(((t - now).total_seconds() / 3600.0, v))
    if len(pts) < TREND_MIN_POINTS:
        return None
    xs = [p[0] for p in pts]
    if (max(xs) - min(xs)) * 60.0 < TREND_MIN_SPAN_MIN:
        return None
    xm = sum(xs) / len(xs)
    ym = sum(p[1] for p in pts) / len(pts)
    sxx = sum((x - xm) ** 2 for x in xs)
    if sxx < 1e-9:
        return None
    slope = sum((x - xm) * (y - ym) for x, y in pts) / sxx
    return round(_clip(slope, -TREND_MAX_RATE_F_H, TREND_MAX_RATE_F_H), 3)


def trend_bias(slope_f_per_h: Optional[float], age_min: Optional[float],
               k_slope: float) -> Tuple[float, str]:
    """Warmth ahead of a FALLING room: the drop projected (horizon + the reading's age) times
    the learned room slope, bounded by ``TREND_MAX_F``. A steady or rising room adds 0."""
    s = _finite(slope_f_per_h)
    if s is None:
        return 0.0, "room trend unknown"
    if s >= -0.1:
        return 0.0, f"room steady or rising ({s:+.1f}°F/h): nothing ahead to warm for"
    horizon = TREND_HORIZON_H + max(0.0, float(age_min or 0.0)) / 60.0
    drop = -s * horizon
    k = _clip(float(k_slope if k_slope is not None else 0.3), 0.0, 0.8)
    b = _clip(k * drop, 0.0, TREND_MAX_F)
    return round(b, 2), (f"room falling {abs(s):.1f}°F/h: about {drop:.1f}°F colder in "
                         f"{horizon:.1f} h, bed {b:.1f}°F warmer ahead of it")


# --------------------------------------------------------------------------- cold-room scale
def room_cold_scale(room_f: Optional[float], usual_f: Optional[float]) -> float:
    """0 (room at or above usual) .. 1 (``ROOM_COLD_SPAN_F`` or more below it)."""
    r, u = _finite(room_f), _finite(usual_f)
    if r is None or u is None:
        return 0.0
    return round(_clip((u - r - ROOM_DEADBAND_F) / ROOM_COLD_SPAN_F, 0.0, 1.0), 3)


def wake_pre_ramp(now: datetime, wake_at: Optional[datetime], window_min: float,
                  scale: float) -> Tuple[float, float, str]:
    """(bias °F, lead minutes, why): the morning warm-up starts up to ``WAKE_LEAD_MAX_MIN`` before
    the smart-wake window and runs up to ``WAKE_EXTRA_MAX_F`` stronger, both by ``scale``. The
    warmth rises linearly over the lead, holds through the window, and is 0 with no wake time."""
    s = _clip(float(scale or 0.0), 0.0, 1.0)
    if wake_at is None or s <= 0.0:
        return 0.0, 0.0, "no cold-room wake warm-up"
    lead = WAKE_LEAD_MAX_MIN * s
    extra = WAKE_EXTRA_MAX_F * s
    try:
        opens = wake_at - timedelta(minutes=float(window_min or 0.0))
        start = opens - timedelta(minutes=lead)
        if now < start or now > wake_at + timedelta(minutes=60):
            return 0.0, round(lead, 1), "cold-room wake warm-up not due yet"
        if now >= opens or lead <= 0:
            frac = 1.0
        else:
            frac = (now - start).total_seconds() / 60.0 / lead
    except TypeError:
        return 0.0, 0.0, "no cold-room wake warm-up"
    b = round(extra * _clip(frac, 0.0, 1.0), 2)
    return b, round(lead, 1), (f"cold room: the wake warm-up starts {lead:.0f} min early and "
                               f"runs up to {extra:.1f}°F warmer (now +{b:.1f}°F)")


def prewarm_plan(scale: float, warm_offset_f: float = 0.0) -> dict:
    """The onset pre-warm for tonight: how much earlier the pre-bed hold starts, how much sooner
    the in-bed warm-up runs, and the (warm-only) offset the bedtime curve carries."""
    s = _clip(float(scale or 0.0), 0.0, 1.0)
    return {"lead_min": round(PREBED_LEAD_MAX_MIN * s, 1),
            "ramp_speedup": round(RAMP_SPEEDUP_MAX * s, 3),
            "curve_warm_f": round(max(0.0, float(warm_offset_f or 0.0)), 2)}


# --------------------------------------------------------------------------- composition
def sum_terms(terms: Dict[str, float]) -> float:
    """Tonight's strategy offset (°F): the terms added, warm side at most
    ``STRATEGY_MAX_EXTRA_F``, cool side (a validated wrist only) at most ``WRIST_MAX_COOL_F``."""
    extra = sum(float(v) for v in terms.values() if _finite(v) is not None)
    return round(_clip(extra, -WRIST_MAX_COOL_F, STRATEGY_MAX_EXTRA_F), 3)


def offset_target(today_f: float, extra_f: float, cool_edge_f: Optional[float] = None,
                  warm_hi_f: Optional[float] = None, floor_f: Optional[float] = None) -> float:
    """The command the bed gets: the controller's own (``today_f``, exactly what it would command
    without this module) plus the strategy offset. The controller never sees the offset, so its
    trajectory -- holds, reliefs, slews -- is today's, and the bed is never colder than that:

    * a warm offset is capped at the comfort band's warm side (``warm_hi_f``) but never below
      ``today_f`` (a wake ramp already above the band keeps its value);
    * a cool offset (validated wrist only) never goes below the band's cool edge or the session
      floor, nor below ``today_f`` when that is already under them; with no band known it cools
      nothing."""
    t = float(today_f)
    e = float(extra_f or 0.0)
    if e > 0:
        hi = t + e if warm_hi_f is None else max(t, float(warm_hi_f))
        return round(max(t, min(t + e, hi)), 3)
    if e < 0:
        if cool_edge_f is None:
            return t
        lo = float(cool_edge_f)
        if floor_f is not None:
            lo = max(lo, float(floor_f))
        return round(max(t + e, min(t, lo)), 3)
    return t


# --------------------------------------------------------------------------- per-night record
def record_night(conn, night_date: str, **fields) -> None:
    """Merge fields into tonight's private record. ``room_trend_f_h`` and ``surface_f`` given here
    are ACCUMULATED (sum/n) rather than replaced. Never raises."""
    if not night_date:
        return
    try:
        rec = _kv_get(conn, KV_NIGHTS, {}) or {}
        r = dict(rec.get(night_date) or {})
        for key in ("room_trend_f_h", "surface_f"):
            v = _finite(fields.pop(key, None))
            if v is not None:
                r[f"{key}_sum"] = round(float(r.get(f"{key}_sum", 0.0)) + v, 3)
                r[f"{key}_n"] = int(r.get(f"{key}_n", 0)) + 1
        for k, v in fields.items():
            if v is not None:
                r[k] = v
        rec[night_date] = r
        _kv_set(conn, KV_NIGHTS, dict(sorted(rec.items())[-KEEP_NIGHTS:]))
    except Exception:
        pass


def _mean(r: dict, key: str) -> Optional[float]:
    try:
        n = int(r.get(f"{key}_n", 0))
        return round(float(r[f"{key}_sum"]) / n, 3) if n > 0 else None
    except Exception:
        return None


def night_values(conn) -> Dict[str, dict]:
    """{night: {"room_trend_f_h", "surface_f", "wrist_dev_f", ...}} for the learners (private)."""
    out: Dict[str, dict] = {}
    for n, r in (_kv_get(conn, KV_NIGHTS, {}) or {}).items():
        if not isinstance(r, dict):
            continue
        out[str(n)] = {"room_trend_f_h": _mean(r, "room_trend_f_h"),
                       "surface_f": _mean(r, "surface_f"),
                       **{k: v for k, v in r.items() if not k.endswith(("_sum", "_n"))}}
    return out


# --------------------------------------------------------------------------- reports
SWITCH_CRITERIA = (
    "At least 7 nights with 60+ shadow ticks each while occupied",
    "Occupied surface calibration from 3+ nights (surface minus water is stable, MAD < 1.5 F)",
    "On nights you rated cold or turned the bed up, the shadow loop would have been warmer more "
    "often than cooler; on nights rated warm or turned down, the reverse",
    "Mean |shadow - actual| under 1.5 F and never at the 2 F correction bound for a whole hour",
    "No night where the shadow loop would have gone below your cool edge (it cannot by design; "
    "this checks the design held)",
)


def report(conn) -> dict:
    """Everything private the dashboard shows: per-night terms, the shadow summaries, the fever
    nights and the personal model's fitted terms."""
    from sleepctl.controller import surface_loop
    from sleepctl.controller import steady_hold
    out = {"nights": night_values(conn), "fever_nights": sorted(str(k) for k in (_kv_get(conn, KV_FEVER, {}) or {})),
           "steady_hold": steady_hold.nights(conn),
           "steady_hold_aggregate": steady_hold.aggregate(conn),
           "shadow": surface_loop.nights(conn), "shadow_aggregate": surface_loop.aggregate(conn),
           "calibration": surface_loop.load_calibration(conn),
           "switch_live_criteria": list(SWITCH_CRITERIA),
           "bounds": bounds()}
    try:
        from sleepctl.learning import comfort_correlates
        cc = comfort_correlates.cached(conn) or {}
        out["personal_model"] = cc.get("personal_model")
        out["wrist_validation"] = wrist_validation(cc)
    except Exception:
        out["personal_model"] = None
    return out


def bounds() -> dict:
    return {"wrist_max_warm_f": WRIST_MAX_WARM_F, "wrist_max_cool_f": WRIST_MAX_COOL_F,
            "wrist_unvalidated_scale": WRIST_UNVALIDATED_SCALE,
            "trend_max_f": TREND_MAX_F, "wake_lead_max_min": WAKE_LEAD_MAX_MIN,
            "wake_extra_max_f": WAKE_EXTRA_MAX_F, "prebed_lead_max_min": PREBED_LEAD_MAX_MIN,
            "ramp_speedup_max": RAMP_SPEEDUP_MAX, "fever_warm_widen_f": FEVER_WARM_WIDEN_F,
            "strategy_max_extra_f": STRATEGY_MAX_EXTRA_F}


def _hold_aggregate(conn) -> dict:
    from sleepctl.controller import steady_hold
    return steady_hold.aggregate(conn)


def snapshot(conn) -> dict:
    """For the PUBLIC health snapshot: counts, gates and bounds only -- no night, no temperature,
    no wrist value, no fever flag for any date."""
    try:
        from sleepctl.controller import surface_loop
        nv = night_values(conn)
        cc = None
        try:
            from sleepctl.learning import comfort_correlates
            cc = comfort_correlates.cached(conn)
        except Exception:
            pass
        wv = wrist_validation(cc)
        pm = ((cc or {}).get("personal_model") or {}).get("terms") or {}
        return {
            "nights_recorded": len(nv),
            "nights_wrist_term": sum(1 for r in nv.values()
                                     if abs(float(r.get("wrist_offset_f") or 0.0)) > 0),
            "nights_room_trend": sum(1 for r in nv.values() if r.get("room_trend_f_h") is not None),
            "nights_surface": sum(1 for r in nv.values() if r.get("surface_f") is not None),
            "nights_excluded_from_learning": len(excluded_nights(conn)),
            "wrist_validated": bool(wv.get("validated")),
            "personal_model_terms": {k: {"validated": bool(v.get("validated")), "n": v.get("n")}
                                     for k, v in pm.items() if isinstance(v, dict)},
            "surface_loop": surface_loop.aggregate(conn),          # Auto's steering: SHADOW
            "steady_hold": _hold_aggregate(conn),                  # your chosen level: LIVE
            "bounds": bounds(),
        }
    except Exception as exc:
        return {"error": type(exc).__name__}


__all__ = ["excluded_nights", "fever_from_readiness", "fever_tonight", "mark_fever",
           "night_values", "offset_target", "prewarm_plan", "record_night", "report",
           "room_cold_scale", "room_trend", "snapshot", "sum_terms", "trend_bias",
           "wake_pre_ramp", "wrist_deviation", "wrist_offset", "wrist_validation", "KV_FEVER",
           "KV_NIGHTS"]
