"""What the modules read from the spine (docs/INSIGHT_SPINE.md, "Module wiring").

Every function here is ADVISORY and read-only: nothing steers the bed or arms an alarm.

* ``readiness_drivers``   which biomarkers moved the morning call (readiness + day plan);
* ``illness_support``     supporting signals for the illness watch (never sole triggers);
* ``tonight_advice``      suggested bedtime / wake window from sleep regularity + body clock;
* ``tonight_context``     tonight's factors, their confirmed effects and a controller-neutral
                          suggested adjustment (``GET /tonight/context``);
* ``attention``           the one marker out of your range (Watch / widgets);
* ``airway_markers``      breathing disturbances, SpO2, snoring, breathing-rate trend for the
                          doctor report.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.insight import baselines, evidence
from sleepctl.learning import night_metrics as nm

# ---------------------------------------------------------------- readiness: marker drivers
#: marker -> (points when it sits on the unfavourable side, which side that is, what to say)
READINESS_MARKERS = {
    "hrv_night_rmssd": (0.0, "low", "night HRV below your usual"),
    "resting_hr": (0.0, "high", "resting heart rate above your usual"),
    "hrv_stability": (-4.0, "any", "HRV unusually {side} in its day-to-day swing this week"),
    "nadir_timing": (-3.0, "high", "heart rate reached its low late in the night"),
    "resp_rate_night": (-3.0, "high", "breathing rate above your usual"),
    "wrist_temp_deviation": (-3.0, "high", "wrist temperature above your usual"),
}
#: A marker older than this many days says nothing about this morning.
FRESH_DAYS = 2


def _fresh(when: Optional[str], today: date, days: int = FRESH_DAYS) -> bool:
    try:
        return 0 <= (today - date.fromisoformat(str(when)[:10])).days <= days
    except (TypeError, ValueError):
        return False


def readiness_drivers(conn, today: Optional[date] = None,
                      ctx: Optional[baselines.Context] = None) -> List[dict]:
    """The biomarkers behind the morning call, each judged by ``insight.baselines``:
    ``[{key, name, status, value, unit, median, low, high, n, z, points, moved, text}]``.
    ``points`` is what the marker adds to the readiness score (0 or negative); ``moved`` says
    whether it changed the call's inputs. A marker without a value in the last two days or
    without a baseline is listed as ``insufficient`` with 0 points."""
    today = today or datetime.now().date()
    ctx = ctx or baselines.Context(conn, today)
    out = []
    for key, (pts, bad, text) in READINESS_MARKERS.items():
        j = baselines.judge(conn, key, on=today, ctx=ctx)
        status = j["status"] if _fresh(j.get("date"), today) else "insufficient"
        off = status in ("high", "low") and (bad == "any" or status == bad)
        out.append({"key": key, "name": j["label"], "status": status,
                    "value": None if j["value"] is None else round(j["value"], 2),
                    "unit": j["unit"], "date": j.get("date"),
                    "median": None if j["median"] is None else round(j["median"], 2),
                    "low": None if j["low"] is None else round(j["low"], 2),
                    "high": None if j["high"] is None else round(j["high"], 2),
                    "n": j["n"], "z": j["z"] if status != "insufficient" else None,
                    "points": pts if off else 0.0, "moved": bool(off),
                    "text": text.format(side="high" if status == "high" else "low") if off
                    else None})
    return out


# ---------------------------------------------------------------- illness watch: supporting
#: marker -> (the side that supports an illness reading, what to say)
ILLNESS_SUPPORT = {
    "breathing_disturbances": ("high", "more breathing disturbances than usual"),
    "deceleration_capacity": ("low", "deceleration capacity below your usual"),
    "hrv_stability": ("high", "HRV swinging more than usual"),
}


def illness_support(conn, today: Optional[date] = None,
                    ctx: Optional[baselines.Context] = None) -> List[dict]:
    """Supporting signals for the illness watch: ``[{key, name, status, text}]`` for the markers
    off your baseline on the side that goes with illness. They can raise a single primary
    signal's standing; alone they never trigger anything (``learning.morning.readiness``)."""
    today = today or datetime.now().date()
    ctx = ctx or baselines.Context(conn, today)
    out = []
    for key, (side, text) in ILLNESS_SUPPORT.items():
        j = baselines.judge(conn, key, on=today, ctx=ctx)
        if j["status"] == side and _fresh(j.get("date"), today):
            out.append({"key": key, "name": j["label"], "status": j["status"], "text": text})
    return out


# ---------------------------------------------------------------- tonight: advice fields
REGULAR_SRI = 75.0            # below this the note asks for a steadier schedule
PULL_REGULAR_MIN = 30         # how far from your usual onset the suggestion may sit when irregular
PULL_CLOCK_MIN = 45           # ... and from the body clock's own bedtime
WAKE_WINDOW_MIN = 20


def _to_min(hhmm) -> Optional[int]:
    try:
        hh, mm = str(hhmm)[:5].split(":")
        h, m = int(hh), int(mm)
    except Exception:
        return None
    return h * 60 + m if 0 <= h < 24 and 0 <= m < 60 else None


def _evening(m: Optional[float]) -> Optional[float]:
    """Minutes since midnight with the small hours counted as the next day."""
    return None if m is None else (m + 1440 if m < 12 * 60 else m)


def _fmt(m: float) -> str:
    m = int(round(m)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _recent_bio(ctx: baselines.Context, key: str, today: date, days: int) -> List[float]:
    lo = (today - timedelta(days=days)).isoformat()
    return [v for d, v, *_ in ctx.bio_rows(key) if lo <= d <= today.isoformat()]


def tonight_advice(conn, audit: Optional[dict] = None, today: Optional[date] = None,
                   body_clock: Optional[dict] = None,
                   ctx: Optional[baselines.Context] = None) -> dict:
    """``{"suggested_bed", "suggested_wake_window": {"from", "to"} | None, "regularity_note",
    "basis": {...}}`` -- advice fields for ``/watch/today`` and the sleep audit. Advisory only.

    * the plan's in-bed time (``audit.tonight.in_bed_by``) is the starting point;
    * **sleep regularity** (the Sleep Regularity Index biomarker, else the audit's): when it is
      low, the suggestion is held within 30 min of your usual time -- a steady schedule beats
      an extra half hour;
    * **body-clock phase**: the circadian model's melatonin onset (in bed no earlier than about
      1.5 h after it), else the 24-h heart-rate rhythm's peak (the fitted trough, 12 h later,
      is taken as the middle of your sleep): the suggestion is pulled to within 45 min of it.
    """
    today = today or datetime.now().date()
    ctx = ctx or baselines.Context(conn, today)
    a = audit or {}
    t = a.get("tonight") or {}
    plan_bed = _evening(_to_min(t.get("in_bed_by")))
    wake = _to_min(t.get("wake"))
    latency = float(a.get("latency_min") or 15.0)
    need_min = float(a.get("need_h") or 8.0) * 60.0
    basis: dict = {"plan_bed": t.get("in_bed_by"), "wake": t.get("wake")}

    sri_vals = _recent_bio(ctx, "sleep_regularity", today, 3)
    sri = sri_vals[-1] if sri_vals else a.get("sri")
    basis["sleep_regularity"] = None if sri is None else round(float(sri), 1)
    usual_onset = _evening(_to_min(a.get("onset_mean")))
    usual_bed = None if usual_onset is None else usual_onset - latency
    basis["usual_bed"] = None if usual_bed is None else _fmt(usual_bed)

    clock_bed = None
    bc = body_clock or {}
    dlmo = _evening(_to_min(bc.get("dlmo_clock") or bc.get("dlmo")))
    if dlmo is not None:
        clock_bed = dlmo + 90.0
        basis["phase_source"] = "circadian_model"
        basis["dlmo"] = _fmt(dlmo)
    else:
        acro = _recent_bio(ctx, "hr_acrophase", today, 7)
        if len(acro) >= 3:
            peak_h = statistics.median(acro)
            mid_sleep = (peak_h * 60.0 + 720.0) % 1440.0
            clock_bed = _evening((mid_sleep - need_min / 2.0 - latency) % 1440.0)
            basis["phase_source"] = "hr_cosinor"
            basis["hr_peak"] = _fmt(peak_h * 60.0)
    basis["body_clock_bed"] = None if clock_bed is None else _fmt(clock_bed)

    irregular = sri is not None and float(sri) < REGULAR_SRI
    suggested = plan_bed if plan_bed is not None else (usual_bed if usual_bed is not None
                                                       else clock_bed)
    notes = []
    if suggested is not None and clock_bed is not None \
            and abs(suggested - clock_bed) > PULL_CLOCK_MIN:
        early = suggested < clock_bed
        suggested = clock_bed - PULL_CLOCK_MIN if early else clock_bed + PULL_CLOCK_MIN
        notes.append(("Your body clock is not ready for sleep much before "
                      f"{_fmt(clock_bed)}; earlier than {_fmt(suggested)} mostly adds time "
                      "awake.") if early else
                     (f"Your body clock is ready for sleep around {_fmt(clock_bed)}; later "
                      f"than {_fmt(suggested)} cuts into your night."))
    if suggested is not None and irregular and usual_bed is not None \
            and abs(suggested - usual_bed) > PULL_REGULAR_MIN:
        suggested = usual_bed - PULL_REGULAR_MIN if suggested < usual_bed \
            else usual_bed + PULL_REGULAR_MIN
    if sri is None:
        reg = None
    elif irregular:
        reg = (f"Regularity {float(sri):.0f}/100: your sleep times move around. Tonight within "
               f"30 min of your usual {_fmt(usual_bed)} matters more than an earlier night."
               if usual_bed is not None else
               f"Regularity {float(sri):.0f}/100: your sleep times move around; the same "
               "bedtime every night is the strongest lever.")
    else:
        reg = f"Regularity {float(sri):.0f}/100: a steady schedule. Keep tonight on time."
    window = None
    nat = _to_min(bc.get("natural_wake_clock") or bc.get("natural_wake"))
    if wake is not None:
        lo = wake - WAKE_WINDOW_MIN
        if nat is not None and 0 < wake - nat <= 60:
            lo = nat                     # the body clock's own wake, when it is inside the hour
        window = {"from": _fmt(lo), "to": _fmt(wake)}
    elif nat is not None:
        window = {"from": _fmt(nat - WAKE_WINDOW_MIN), "to": _fmt(nat + WAKE_WINDOW_MIN)}
    note = " ".join([reg] + notes) if reg else (" ".join(notes) or None)
    return {"suggested_bed": None if suggested is None else _fmt(suggested),
            "suggested_wake_window": window, "regularity_note": note, "basis": basis,
            "advisory": True}


# ---------------------------------------------------------------- tonight's context
#: Controller-neutral adjustment per factor, offered ONLY for a confirmed personal effect.
#: Never a cooler bed (the owner sleeps cold-sensitive): values are warmer / steadier / longer.
SUGGESTIONS: Dict[str, dict] = {
    "alcohol": {"protect_second_half": True, "no_explore": True},
    "late_caffeine": {"warmer_start_f": 0.5, "longer_wind_down_min": 10},
    "late_meal": {"longer_wind_down_min": 10},
    "hard_evening_workout": {"longer_wind_down_min": 10, "no_explore": True},
    "short_sleep": {"protect_second_half": True, "no_explore": True},
    "illness_watch": {"warmer_night_f": 0.5, "no_explore": True},
}
#: The adjustment vocabulary and its hard limits (docs/INSIGHT_SPINE.md).
ADJUSTMENT_LIMITS = {"warmer_start_f": (0.0, 1.0), "warmer_night_f": (0.0, 1.0),
                     "longer_wind_down_min": (0, 20)}
ADJUSTMENT_FLAGS = ("protect_second_half", "no_explore")
#: tonight's factor -> (label, the drivers factor that judges it or None)
CONTEXT_FACTORS = {
    "alcohol": ("Alcohol tonight", "alcohol"),
    "late_caffeine": ("Caffeine after 14:00", "caffeine"),
    "late_meal": ("A late meal", "late_meal"),
    "hard_evening_workout": ("A hard evening workout", "late_workout"),
    "short_sleep": ("Short sleep / sleep debt", "short_before"),
    "illness_watch": ("Illness watch", None),
}
LATE_CAFFEINE_HOUR, LATE_CAFFEINE_MG = 14, 40.0
LATE_WORKOUT_HOUR, HARD_WORKOUT_MIN = 19, 20.0
LATE_MEAL_HOUR = 21
SHORT_SLEEP_MIN, DEBT_H = 390.0, 2.0


def _health_since(conn, metric: str, lo: datetime, hi: datetime) -> List[tuple]:
    from sleepctl.learning import workouts
    if metric in workouts.METRICS:
        return workouts.rows(conn, metric, lo, hi)
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? AND ts >= ?",
                            (metric, (lo - timedelta(days=1)).date().isoformat())).fetchall()
    except Exception:
        return []
    out = []
    for ts, v in rows:
        d, f = nm.parse_local(ts), nm.finite(v)
        if d is not None and f is not None and lo <= d <= hi:
            out.append((d, f))
    return out


def _active(conn, now: datetime, debt_h: Optional[float], illness_level: Optional[str]) -> dict:
    """Which factors are in play tonight, with the detail that says why."""
    day0 = (now - timedelta(hours=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    hi = now + timedelta(minutes=10)
    out: Dict[str, dict] = {}
    drinks = sum(v for _, v in _health_since(conn, "alcoholic_beverages",
                                             day0 + timedelta(hours=12), hi))
    out["alcohol"] = {"active": drinks > 0,
                      "detail": f"{drinks:g} drink{'s' if drinks != 1 else ''} logged"
                      if drinks > 0 else None}
    caf = sum(v for _, v in _health_since(conn, "dietary_caffeine",
                                          day0 + timedelta(hours=LATE_CAFFEINE_HOUR), hi))
    out["late_caffeine"] = {"active": caf >= LATE_CAFFEINE_MG,
                            "detail": f"{caf:.0f} mg after {LATE_CAFFEINE_HOUR}:00"
                            if caf >= LATE_CAFFEINE_MG else None}
    late_meal = None
    try:
        for (ts,) in conn.execute("SELECT ts FROM events WHERE code = 'meal' AND ts >= ?",
                                  ((day0 + timedelta(hours=LATE_MEAL_HOUR)).isoformat(),)):
            d = nm.parse_local(ts)
            if d is not None and day0 + timedelta(hours=LATE_MEAL_HOUR) <= d <= hi:
                late_meal = d if late_meal is None or d > late_meal else late_meal
    except Exception:
        pass
    out["late_meal"] = {"active": late_meal is not None,
                        "detail": f"last meal {late_meal.strftime('%H:%M')}" if late_meal
                        else None}
    wk = sum(v for _, v in _health_since(conn, "workout_minutes",
                                         day0 + timedelta(hours=LATE_WORKOUT_HOUR), hi))
    out["hard_evening_workout"] = {"active": wk >= HARD_WORKOUT_MIN,
                                   "detail": f"{wk:.0f} min from {LATE_WORKOUT_HOUR}:00"
                                   if wk >= HARD_WORKOUT_MIN else None}
    last = None
    try:
        tab = nm.table(conn, days=2, today=day0.date())
        if tab:
            last = tab[max(tab)].get("sleep_min")
    except Exception:
        last = None
    short = last is not None and last < SHORT_SLEEP_MIN
    debt = debt_h is not None and float(debt_h) >= DEBT_H
    bits = []
    if short:
        bits.append(f"{last / 60.0:.1f} h asleep last night")
    if debt:
        bits.append(f"{float(debt_h):.1f} h of sleep debt")
    out["short_sleep"] = {"active": bool(short or debt), "detail": ", ".join(bits) or None}
    out["illness_watch"] = {"active": illness_level == "likely",
                            "detail": "two or more vitals off your baseline"
                            if illness_level == "likely" else None}
    return out


def merge_adjustments(parts: List[dict]) -> dict:
    """One adjustment from several factors': the largest number, any flag; inside the limits."""
    out: dict = {}
    for p in parts:
        for k, v in (p or {}).items():
            if k in ADJUSTMENT_FLAGS:
                out[k] = bool(out.get(k)) or bool(v)
            elif k in ADJUSTMENT_LIMITS:
                lo, hi = ADJUSTMENT_LIMITS[k]
                out[k] = max(lo, min(hi, max(out.get(k, lo), v)))
    return out


def tonight_context(conn, now: Optional[datetime] = None, *, debt_h: Optional[float] = None,
                    illness_level: Optional[str] = None, use_cache: bool = True) -> dict:
    """``GET /tonight/context`` (the shape the controller wiring will read; see
    docs/INSIGHT_SPINE.md)::

        {"generated", "night", "advisory": true,
         "factors": [{"factor", "label", "active_tonight": bool, "detail": str | null,
                      "confirmed_effect": {"effect", "ci": [lo, hi], "n", "outcome", "unit",
                                           "sentence", "source"} | null,
                      "evidence_status": "confirmed" | "refuted" | "unknown",
                      "suggestion": {...} | null}],
         "adjustments": {...}}        # merged over factors that are BOTH active and confirmed

    ``suggestion`` is present only for a CONFIRMED personal effect. Always the six factors, in
    a fixed order. Nothing here is applied to the bed."""
    now = now or datetime.now()
    active = _active(conn, now, debt_h, illness_level)
    try:
        from sleepctl.learning import drivers
        analysis = drivers.analyse(conn, today=now.date(), use_cache=use_cache)
    except Exception:
        analysis = None
    factors, merged = [], []
    for key, (label, dfac) in CONTEXT_FACTORS.items():
        v = None
        if dfac is not None and analysis is not None:
            try:
                v = evidence.confirmed(conn, dfac, today=now.date(), analysis=analysis)
            except Exception:
                v = None
        ok = bool(v and v.get("confirmed"))
        eff = None
        if ok:
            eff = {"effect": v.get("effect"), "ci": v.get("ci"), "n": v.get("n"),
                   "outcome": v.get("outcome"), "unit": v.get("unit"),
                   "sentence": v.get("reason"), "source": v.get("source")}
        sug = dict(SUGGESTIONS[key]) if ok else None
        a = active[key]
        if a["active"] and sug:
            merged.append(sug)
        factors.append({"factor": key, "label": label, "active_tonight": bool(a["active"]),
                        "detail": a["detail"], "confirmed_effect": eff,
                        "evidence_status": (v or {}).get("status", "unknown"),
                        "suggestion": sug})
    return {"generated": now.replace(microsecond=0).isoformat(),
            "night": (now - timedelta(hours=6)).date().isoformat(), "advisory": True,
            "factors": factors, "adjustments": merge_adjustments(merged)}


# ---------------------------------------------------------------- the one marker (Watch)
#: Which marker wins when several are out of range (first = most worth a glance).
ATTENTION_ORDER = ("resp_rate_night", "wrist_temp_deviation", "resting_hr", "hrv_night_rmssd",
                   "spo2_min", "spo2_below90", "breathing_disturbances", "hrv_stability",
                   "nadir_hr", "nocturnal_hr_dip", "nadir_timing", "sleep_regularity",
                   "deceleration_capacity", "hr_fragmentation", "cpc_hfc_fraction")


def out_of_range(conn, today: Optional[date] = None, fresh_days: int = FRESH_DAYS) -> List[dict]:
    """Biomarkers whose latest value (within ``fresh_days``) sits outside your usual range:
    the marker views of ``biomarkers.engine.summary`` plus ``unfavourable`` (True / False /
    None when neither side is better)."""
    today = today or datetime.now().date()
    try:
        from sleepctl.biomarkers import engine
        markers = engine.summary(conn, today=today)["markers"]
    except Exception:
        return []
    out = []
    for m in markers:
        latest = m.get("latest") or {}
        if m.get("status") not in ("high", "low") or not _fresh(latest.get("date"), today,
                                                               fresh_days):
            continue
        better = {"higher": 1, "lower": -1}.get(m.get("good_direction"), 0)
        fav = baselines.favourable(m["status"], better)
        out.append(dict(m, unfavourable=None if fav is None else (not fav)))
    return out


def attention(conn, today: Optional[date] = None, markers: Optional[List[dict]] = None
              ) -> Optional[dict]:
    """``{key, title, value, status}`` (plus ``unit`` and ``text``) for the ONE marker out of
    your range that most deserves a glance, else None. A marker out on its favourable side
    (HRV above your usual) is never raised."""
    cands = [m for m in (markers if markers is not None else out_of_range(conn, today))
             if m.get("unfavourable") is not False]
    if not cands:
        return None
    rank = {k: i for i, k in enumerate(ATTENTION_ORDER)}
    m = min(cands, key=lambda x: rank.get(x["key"], len(rank)))
    v = (m.get("latest") or {}).get("value")
    word = "above" if m["status"] == "high" else "below"
    return {"key": m["key"], "title": m["name"],
            "value": None if v is None else round(float(v), 2), "status": m["status"],
            "unit": m.get("unit") or "", "text": f"{m['name']} {word} your usual range"}


# ---------------------------------------------------------------- the airway report
AIRWAY_KEYS = ("breathing_disturbances", "spo2_min", "spo2_below90", "resp_rate_night")


def airway_markers(conn, today: Optional[date] = None) -> dict:
    """The breathing biomarkers for the doctor report, each with its usual range and 30-day
    trend: ``{"markers": [{key, name, unit, latest, baseline, status, trend_30d}],
    "resp_rate_trend": {...} | None}``."""
    today = today or datetime.now().date()
    try:
        from sleepctl.biomarkers import engine
        views = {m["key"]: m for m in engine.summary(conn, today=today)["markers"]}
    except Exception:
        return {"markers": [], "resp_rate_trend": None}
    out = []
    for k in AIRWAY_KEYS:
        m = views.get(k)
        if not m:
            continue
        out.append({"key": k, "name": m["name"], "unit": m["unit"], "latest": m.get("latest"),
                    "baseline": m.get("baseline"), "status": m.get("status"),
                    "trend_30d": m.get("trend_30d"), "limits": m.get("limits")})
    tr = (views.get("resp_rate_night") or {}).get("trend_30d")
    trend = None
    if tr:
        clear = tr.get("p") is not None and tr["p"] < 0.05
        trend = dict(tr, direction=("rising" if tr["slope_per_week"] > 0 else "falling")
                     if clear else "steady")
    return {"markers": out, "resp_rate_trend": trend}


__all__ = ["readiness_drivers", "illness_support", "tonight_advice", "tonight_context",
           "attention", "out_of_range", "airway_markers", "merge_adjustments", "SUGGESTIONS",
           "ADJUSTMENT_LIMITS", "ADJUSTMENT_FLAGS", "CONTEXT_FACTORS"]
