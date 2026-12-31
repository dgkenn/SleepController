"""Service helpers: status assembly, analytics, ML surfacing, alerts, data-source health.

All read through the sleepctl ``Repository`` + the dashboard tables, reusing engine logic
(config objective rules, ML recommender, phenotype). Kept in one module for v1 simplicity.
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone

from sleepctl.benchmarks import NightMode, perfect_sleep_index
from sleepctl.config import AppConfig
from sleepctl.controller import warm_limit
from sleepctl.controller.sleep_plan import plan_night
from sleepctl.ml.confounders import clean_rows
from sleepctl.ml.dataset import build_feature_rows
from sleepctl.ml.model import SetpointModel
from sleepctl.ml.phenotype import correlate_with_outcome
from sleepctl.ml.recommend import recommend_action

from app import bridge
from app import night_source
from app.config import settings

CFG = AppConfig.default()


# ------------------------------------------------------------------ sleep plan
def _wake_dt(wake_time: str | None):
    """Resolve an 'HH:MM' wake string to the next datetime it occurs."""
    from datetime import timedelta
    if not wake_time:
        return None
    try:
        hh, mm = (int(x) for x in str(wake_time).split(":"))
        if not (0 <= hh < 24 and 0 <= mm < 60):       # reject impossible clocks (e.g. "25:99")
            return None
        now = datetime.now()
        w = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    except Exception:
        return None
    if w <= now:
        w += timedelta(days=1)
    return w


def current_plan(repo):
    """Tonight's wake-aware plan from the stored wake settings + recent history."""
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    extra = rt.get("extra") or {}
    wake = extra.get("wake") or {}
    wake_dt = _wake_dt(wake.get("wake_time"))
    hint = wake.get("night_type") or "auto"
    window = wake.get("window_min") or 30
    from sleepctl.learning.recovery import watch_measured_nights
    recent = watch_measured_nights(repo.conn, repo.recent_nights(14))
    return plan_night(datetime.now(), wake_dt, recent, hint=hint, base_window_min=window,
                      repo=repo)


def sleep_plan(repo) -> dict:
    plan = current_plan(repo)
    nights = repo.recent_nights(1)
    last_index = None
    if nights:
        # Score against the night's PERSONALIZED ideal (the same targets the plan/controller
        # chase), so the displayed score and the objective are one and the same.
        last_index = perfect_sleep_index(nights[-1], plan.mode, targets=plan.targets,
                                         history=_history(repo))
    d = plan.to_dict()
    d["last_night_index"] = last_index
    return d


def current_mode(repo) -> NightMode:
    return current_plan(repo).mode


def nap_preview(duration_min=None, wake_time=None) -> dict:
    """Preview the nap strategy (power/cycle/trap + advice) for a given length, without
    starting it — drives the Nap card's live explanation."""
    from datetime import timedelta
    from sleepctl.controller.nap import nap_strategy
    now = datetime.now()
    if wake_time:
        try:
            hh, mm = (int(x) for x in str(wake_time).split(":"))
            deadline = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if deadline <= now:
                deadline += timedelta(days=1)
            window = max(5, int((deadline - now).total_seconds() // 60))
        except Exception:
            window = 20
    else:
        window = int(duration_min or 20)
    return nap_strategy(window, now_hour=now.hour, cfg=CFG).to_dict()


# ------------------------------------------------------ sleep maintenance
def maintenance_summary(repo) -> dict:
    """The proactive + reactive sleep-maintenance picture: the learned awakening pattern
    used to PREVENT wakeups, plus how recent nights' awakenings were handled."""
    from sleepctl.learning.lead_time import build_lead_time_profile
    from sleepctl.ml.wake_profile import build_wake_profile
    profile = build_wake_profile(repo)
    lead = build_lead_time_profile(repo)  # also resolves pending pre-cool efficacy labels
    try:
        efficacy = repo.precool_efficacy()
    except Exception:
        efficacy = {}

    def _hhmm(m):
        return f"{m // 60:02d}:{m % 60:02d}"

    nights = repo.recent_nights(14)
    recent = [{"date": n.date, "wake_events": n.wake_events, "waso_min": n.waso_min}
              for n in nights[-7:]]
    avg_wakes = (sum((n.wake_events or 0) for n in nights) / len(nights)) if nights else None
    avg_waso = None
    wasos = [n.waso_min for n in nights if n.waso_min is not None]
    if wasos:
        avg_waso = sum(wasos) / len(wasos)
    return {
        "recurring_wake_times": [_hhmm(m) for m in profile.awakening_minutes],
        "personal_warm_threshold_f": profile.warm_temp_threshold_f,
        "avg_wake_events": round(avg_wakes, 1) if avg_wakes is not None else None,
        "avg_waso_min": round(avg_waso, 1) if avg_waso is not None else None,
        "recent": recent,
        "profile_source": profile.source,
        "response_lag_min": lead.response_lag_min,
        "lead_times_min": lead.leads,
        "lead_source": lead.source,
        "precool_efficacy": efficacy,
        "strategy": (
            "Prevent: watches for wake precursors (rising heart rate, restlessness, the bed "
            "running warm, and your recurring wake times) and pre-emptively cools in light "
            "sleep — never disturbing deep sleep. Handle: a detected awakening triggers a "
            "gentle cooling assist to re-settle you fast, then holds steady. Both are tuned "
            "to your own awakening pattern and rewarded for fewer, shorter wakeups."
        ),
    }


# ------------------------------------------------------- wake-up exit survey
def checkin_status(repo) -> dict:
    """Whether a morning check-in is due for the most recent night, + that night's
    objective benchmark score to compare the survey against."""
    nights = repo.recent_nights(1)
    date = _checkin_night_date(repo, nights)
    if date is None:
        return {"due": False, "date": None, "last_night": None, "perfect_sleep": None}
    last = next((n for n in nights if n.date == date), None)
    ctx = repo.get_context(date)
    done = ctx is not None and getattr(ctx, "subjective_quality", None) is not None
    mode = current_mode(repo)
    return {
        "due": not done,
        "date": date,
        # None while the night is recorded but not closed out yet (still in bed, or the
        # close-out failed): the rating still belongs to that night, not the one before.
        "last_night": _night_brief(last) if last is not None else None,
        "perfect_sleep": (perfect_sleep_index(last, mode, history=_history(repo))
                          if last is not None else None),
    }


def _checkin_night_date(repo, nights) -> "str | None":
    """The night a morning check-in is about: the newest night the controller actually ran a
    session for (a non-idle ``raw_samples`` tick), when that is newer than the last CLOSED
    night summary. Using the last summary alone filed the rating under the night BEFORE
    whenever this morning's close-out had not run yet (still in bed, or it failed)."""
    last = nights[-1].date if nights else None
    try:
        row = repo.conn.execute(
            "SELECT MAX(night_date) FROM raw_samples WHERE night_date IS NOT NULL "
            "AND controller_state IS NOT NULL AND controller_state != 'idle'").fetchone()
        recorded = str(row[0]) if row and row[0] else None
    except Exception:
        recorded = None
    if recorded and (last is None or recorded > str(last)):
        return recorded
    return last


#: Check-in factor chips: (key the card sends, ContextRecord field). Stress is separate (0-10).
_CHECKIN_CHIPS = (("caffeine", "caffeine"), ("alcohol", "alcohol"),
                  ("late_work", "late_night_work"), ("illness", "illness"),
                  ("travel", "travel"))


def submit_checkin(repo, payload: dict) -> dict:
    """Persist the wake-up survey into the night's context (so the ML reward + confounder
    handling use it) and return a felt-vs-measured comparison against the benchmarks."""
    from sleepctl.models import ContextRecord
    from sleepctl.ml.reward import night_outcome_score

    nights = repo.recent_nights(60)
    date = (payload.get("date") or _checkin_night_date(repo, nights)
            or datetime.now().date().isoformat())
    ctx = repo.get_context(date) or ContextRecord(date=date)

    rested = payload.get("rested")
    grog = payload.get("grogginess")
    energy = payload.get("daytime_energy")
    ctx.subjective_quality = rested
    ctx.grogginess = grog
    ctx.daytime_performance = energy
    f = payload.get("factors")
    if isinstance(f, dict):
        # The card sends its whole chip set: a chip that is not ticked is a "no", so an
        # earlier tick is cleared on a re-submit. Explicit False / 0.0, never None --
        # save_context keeps the stored value for a None (COALESCE), so None never un-ticks.
        for key, attr in _CHECKIN_CHIPS:
            setattr(ctx, attr, bool(f.get(key)))
        ctx.stress = 8.0 if f.get("stress") else 0.0
    repo.save_context(ctx)
    try:
        from sleepctl.learning import felt
        felt.remember_extra(repo.conn, date, payload.get("awakenings_felt"),
                            payload.get("onset_feel"))
    except Exception:
        pass

    night = next((n for n in nights if n.date == date), None)
    mode = current_mode(repo)
    comparison = {"date": date, "subjective": {
        "rested": rested, "grogginess": grog, "daytime_energy": energy,
        "awakenings_felt": payload.get("awakenings_felt"),
        "onset_feel": payload.get("onset_feel"),
    }}
    if night is not None:
        # Re-score the night with the subjective signal + mode so the ML reward reflects it.
        night.outcome_score = night_outcome_score(
            night, CFG, subjective_quality=rested, grogginess=grog, mode=mode)
        repo.save_night_summary(night)
        psi = perfect_sleep_index(night, mode, history=_history(repo))
        total = max(1.0, night.total_sleep_min or 0)
        comparison["perfect_sleep"] = psi
        comparison["objective"] = {
            "wake_events": night.wake_events,
            "sleep_efficiency": night.sleep_efficiency,
            "deep_pct": (night.deep_min or 0) / total,
            "rem_pct": (night.rem_min or 0) / total,
            "sleep_onset_latency_min": night.sleep_onset_latency_min,
            "avg_hrv": night.avg_hrv,
        }
        comparison["insights"] = _checkin_insights(payload, night, psi)
    return comparison


def _checkin_insights(payload: dict, night, psi: dict) -> list:
    """Plain-language comparisons of how the user FELT vs what was MEASURED."""
    out = []
    rested = payload.get("rested")
    grog = payload.get("grogginess")
    felt_awak = payload.get("awakenings_felt")
    onset = payload.get("onset_feel")
    score = psi.get("score", 0)

    if felt_awak is not None and night.wake_events is not None:
        if felt_awak > night.wake_events + 1:
            out.append("You remember more awakenings than were detected — light, fragmented "
                       "sleep. We'll bias toward steadier temperatures to protect maintenance.")
        elif felt_awak < night.wake_events:
            out.append("You slept through awakenings the sensors caught — good sleep depth.")
    if grog is not None and grog >= 6 and score >= 70:
        out.append("High grogginess despite a strong night suggests sleep inertia — the smart "
                   "wake will aim to catch you in lighter sleep.")
    if rested is not None and rested <= 4 and score >= 70:
        out.append("Measured sleep was strong but you feel unrested — likely a confounder "
                   "(alcohol, stress, illness). Logged so it won't skew the learning.")
    if rested is not None and rested >= 7 and score < 55:
        out.append("You feel rested even though the metrics were modest — your personal "
                   "benchmark is being learned from how you actually feel.")
    if onset == "slow":
        out.append("Slow to fall asleep — we'll cool a little faster at lights-out to speed "
                   "onset.")
    if not out:
        out.append("Logged. Your subjective rating is now part of the reward the learner "
                   "optimises — personalising the benchmarks to you.")
    return out


# ----------------------------------------------------------------------- status
#: The Watch's stream is "live" when it sent anything (heart rate or movement) this recently. One
#: number for the phone/Watch (``build_status``), the diagnostics and the wearable pipeline.
WATCH_LIVE_S = 180.0


def _watch_stream(repo) -> dict:
    """Is the Apple Watch's overnight stream arriving (POST /watch/ingest)? The phone and the
    Watch read this: a night running without it makes them start the Watch's stream (a night
    begun on the box, the Pod or the web never told the Watch, 2026-12-14), and the nightstand
    phone covers for it (its sonar, ``sonar_directive``).

    ``worn`` is the Watch's own word (``note_watch_worn``): False while it says it is off the
    wrist. Windows it sent off the wrist are not "live" -- a Watch on the nightstand measures
    nothing about the sleeper -- and ``age_s`` is the age of the last worn window."""
    worn = None
    try:
        off = bridge.read_wearable_off_arm(repo.conn, source="apple_watch")
        worn = False if off else None
    except Exception:
        pass
    try:
        cut = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        ts = None
        for table, worn_only in (("sensor_samples", " AND COALESCE(not_worn, 0) = 0"),
                                 ("actigraphy", "")):     # heart rate, or movement alone
            sql = f"SELECT MAX(ts) FROM {table} WHERE ts >= ? AND source = ?"
            try:
                row = repo.conn.execute(sql + worn_only, (cut, "apple_watch")).fetchone()
            except sqlite3.OperationalError:              # a table without the not_worn column
                row = repo.conn.execute(sql, (cut, "apple_watch")).fetchone()
            if row and row[0] and (ts is None or str(row[0]) > str(ts)):
                ts = row[0]
        if not ts:
            return {"live": False, "age_s": None, "worn": worn}
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(ts))).total_seconds()
        if worn is None and age < WATCH_LIVE_S:
            worn = True
        return {"live": age < WATCH_LIVE_S and worn is not False, "age_s": round(age),
                "worn": worn}
    except Exception:
        return {"live": False, "age_s": None, "worn": worn}


#: A bed-surface reading older than this says nothing about the bed now.
BED_SURFACE_MAX_AGE_MIN = 180.0


def bed_surface(rt: dict) -> "dict | None":
    """``{"f", "at", "age_min"}``: Eight Sleep's measured bed surface (the daemon publishes it
    only with somebody in bed on your side). None when old, or when the box is stale."""
    extra = rt.get("extra") or {}
    got = extra.get("bed_surface")
    if rt.get("stale") or extra.get("bed_presence") is False or not isinstance(got, dict):
        return None
    try:
        at = datetime.fromisoformat(str(got["at"]))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - at).total_seconds() / 60.0
        if not 0 <= age <= BED_SURFACE_MAX_AGE_MIN:
            return None
        return {"f": float(got["f"]), "at": at.isoformat(), "age_min": round(age, 1)}
    except Exception:
        return None


def build_status(repo) -> dict:
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    nights = repo.recent_nights(1)
    last = nights[-1] if nights else None
    # Read-only: NEVER recompute the ML recommendation here (see ``cached_ml_recommendation``) --
    # build_status is hit every 5s by the SSE loop + by /status, and the real computation is an
    # O(all-history) ridge refit meant to run once per night.
    rec = cached_ml_recommendation(repo)
    extra = rt.get("extra") or {}
    return {
        "state": rt.get("state") or "IDLE",
        "objective": rt.get("objective"),
        "mode": rt.get("mode", "auto"),
        "target_temp_f": rt.get("target_temp_f"),
        "bed_temp_f": rt.get("bed_temp_f"),
        "room_temp_f": rt.get("room_temp_f"),
        "stage": rt.get("stage"),
        "confidence": rt.get("confidence"),
        "power_on": extra.get("power_on", True),
        "away": extra.get("away", False),
        # Your phone's own home / away (its geofence; null = not set up): the Watch has none and
        # must not open by itself for a night you are not in
        "owner_home": presence_state(repo).get("at_home"),
        "wake": extra.get("wake"),
        "target_level": rt.get("target_level"),                    # commanded device level
        "device_level": extra.get("device_level"),                 # bed's reported actual level
        "device_target_level": extra.get("device_target_level"),   # level the bed accepted
        "bed_now": bed_now(rt),                                    # now -> heading, in °F
        "room": _room_brief(extra.get("room")),                    # bedroom + its bed bias
        "wake_alert": extra.get("wake_alert"),                     # ringing / snoozed
        "simple_control": bool(extra.get("simple_control")),       # docs/SIMPLE_MODE.md
        # your chosen level held steady on the measured surface: "holding 85.2 F"
        # (docs/THERMAL_STRATEGY.md, steady hold)
        "hold": extra.get("hold"),
        # Your own temperature: sending | on | not_following, until when (daemon app_hold.py)
        "app_hold": extra.get("app_hold"),
        # Preheat / pre-cool before you get in (daemon bed_prep.py); null until the daemon has it
        "bed_prep": extra.get("bed_prep"),
        # You switched the bed off and it still reads on (daemon off_owed.py keeps trying)
        "off_pending": extra.get("off_pending"),
        "bed_delivery": extra.get("bed_delivery"),
        # Auto's "never warmer than" limit (the setting itself, so a change shows at once)
        "auto_limit": _auto_limit(repo, extra),
        "curve": extra.get("curve"),                                # docs/NO_SIGNAL_CURVE.md
        "watch_stream": _watch_stream(repo),                       # is the Watch sending?
        # What is reading tonight, in one calm object (app/night_source.py):
        # {source, since, works, missing, line}
        "night_source": night_source.status(repo, rt),
        "comfort_f": (extra.get("comfort_revealed") or {}).get("neutral_f"),
        "bed_surface": bed_surface(rt),                            # measured, minutes old
        "bed_presence": extra.get("bed_presence"),
        "device": extra.get("device"),                             # online/water/priming/alarm
        "session_mode": extra.get("session_mode"),
        # Tonight's n-of-1 thermal dose-response arm, when the (opt-in) trial assigned one.
        # None whenever the trial is off, the night is ineligible, or it was skipped to avoid
        # confounding an efficacy-trial sham night -- so the UI can say WHY there's no arm.
        "thermal_trial": extra.get("thermal_trial"),
        "device_error": extra.get("device_error"),
        "live": extra.get("live", False),
        "daemon_alive": rt.get("daemon_alive", False),
        "stale": rt.get("stale", True),
        "updated": rt.get("updated"),
        "recommendation": {"action": rec.get("action"), "reason": rec.get("reason"),
                           "confidence": rec.get("confidence"), "mode": rec.get("mode")},
        "last_night": _last_night_brief(repo, last) if last else None,
        "alerts": _status_alerts(repo),
        "schedule": schedule_brief(repo),
    }



def _auto_limit(repo, extra: dict) -> dict:
    max_f = warm_limit.read(repo.conn)
    al = extra.get("auto_limit") or {}
    return {"max_f": max_f, "on": bool(max_f),
            # toward morning (03:30 on, a night running) Auto may go up to this
            "morning_max_f": warm_limit.read_morning(repo.conn),
            "in_force_f": al.get("max_f") if al.get("max_f") is not None else max_f,
            "limiting": bool(max_f and (extra.get("auto_limit") or {}).get("limiting"))}


def bed_now(rt: dict) -> dict:
    """What the bed is doing right now, the way the Eight Sleep app shows it: where the Pod is
    (its current level as °F) and where it is heading (the level it accepted as °F).

    The Pod ramps slowly, so these two differ for minutes after any change; "warming" /
    "cooling" says which way it is going. A measured bed-surface temperature (``bed_temp_f``)
    is preferred for "now" when the daemon has one. Never raises: an unknown level reads null."""
    from sleepctl.controller.calibration import level_to_fahrenheit
    extra = rt.get("extra") or {}

    def _f(level):
        try:
            if level is None:
                return None
            lv = float(level)
            if not math.isfinite(lv):
                return None
            return round(level_to_fahrenheit(int(round(lv))), 1)
        except Exception:
            return None

    def _lvl(v):
        try:
            if v is None or isinstance(v, bool):
                return None
            fv = float(v)
            return int(round(fv)) if math.isfinite(fv) and -100 <= fv <= 100 else None
        except Exception:
            return None

    now_level = _lvl(extra.get("device_level"))
    to_level = _lvl(extra.get("device_target_level"))
    if to_level is None:
        to_level = _lvl(rt.get("target_level"))
    measured = rt.get("bed_temp_f")
    is_measured = isinstance(measured, (int, float)) and not isinstance(measured, bool) \
        and math.isfinite(float(measured))
    now_f = round(float(measured), 1) if is_measured else _f(now_level)
    to_f = _f(to_level)
    trend = None
    try:
        if now_level is not None and to_level is not None:
            gap = float(to_level) - float(now_level)
            trend = "warming" if gap >= 2 else "cooling" if gap <= -2 else "steady"
    except Exception:
        trend = None
    return {"now_f": now_f, "now_level": now_level, "now_measured": bool(is_measured),
            "heading_f": to_f, "heading_level": to_level, "trend": trend}


def _room_brief(room) -> Optional[dict]:
    """The bedroom temperature and what the bed is doing about it (finite numbers only)."""
    if not isinstance(room, dict):
        return None

    def num(v, lo, hi):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return round(f, 1) if math.isfinite(f) and lo <= f <= hi else None

    out = {"f": num(room.get("f"), 40, 100), "usual_f": num(room.get("usual_f"), 40, 100),
           "bias_f": num(room.get("bias_f"), -10, 10),
           "age_min": num(room.get("age_min"), 0, 10000),
           "raw_f": num(room.get("raw_f"), 40, 100),
           "offset_f": num(room.get("offset_f"), -30, 30),
           "calibrated_n": int(room.get("calibrated_n") or 0)
           if isinstance(room.get("calibrated_n"), (int, float)) else 0,
           "source": room.get("source") if room.get("source") in
           ("sensor", "pod", "water", "saved", "pod_unreliable", "hue") else None,
           "reason": str(room.get("reason"))[:200] if room.get("reason") else None}
    if out["f"] is None and out["source"] != "pod_unreliable":
        return None
    return out


def _status_alerts(repo) -> list[dict]:
    """Alerts for the ``/status``/SSE payload: piggy-backs the health-monitor sync onto
    this already-frequently-polled path (see ``evaluate_and_sync_health_alerts`` for why
    this is "the least-invasive periodic check that works" — no extra process, just a
    few indexed lookups on a request that already happens every few seconds while the
    app is open). Never let a health-monitor hiccup break the core status response."""
    try:
        evaluate_and_sync_health_alerts(repo)
    except Exception:
        pass
    return active_alerts(repo)


def _history(repo, n: int = 15):
    """Recent nights for the score's regularity and personal-HRV components (best-effort)."""
    try:
        return repo.recent_nights(n)
    except Exception:
        return None


def _last_night_brief(repo, last) -> dict:
    """Last-night summary with its mode-appropriate perfect-sleep score attached."""
    d = _night_brief(last)
    try:
        d["perfect_sleep"] = perfect_sleep_index(last, current_mode(repo),
                                                 history=_history(repo))
    except Exception:
        d["perfect_sleep"] = None
    return d


def _night_brief(n) -> dict:
    return {
        "date": n.date, "total_sleep_min": n.total_sleep_min, "deep_min": n.deep_min,
        "rem_min": n.rem_min, "wake_events": n.wake_events,
        "sleep_efficiency": n.sleep_efficiency, "avg_hrv": n.avg_hrv,
        "outcome_score": n.outcome_score,
    }


def schedule_brief(repo) -> dict:
    today = datetime.now().date().isoformat()
    ctx = repo.get_context(today)
    return {
        "required_wake_time": ctx.required_wake_time.isoformat()
        if ctx and ctx.required_wake_time else None,
        "sleep_opportunity_min": getattr(ctx, "sleep_opportunity_min", None),
        "is_short_sleep_day": getattr(ctx, "is_short_sleep_day", None),
    }


# -------------------------------------------------------------------------- ml
# ``ml_recommendation`` drives ``recommend_action`` -> ``build_feature_rows`` (per-night queries
# over ALL history) -> ``SetpointModel().fit()`` (a pure-Python ridge regression) -- an
# O(all-history) refit that's meant to run once per night (see ``NightlyUpdater.run`` /
# ``sleepctl/loop/nightly.py``), NOT on every poll. ``build_status`` is hit every 5s by the SSE
# loop and by ``/status``, so it must never call this directly -- see ``cached_ml_recommendation``
# below, which it uses instead. Everything else (``/ml/recommendation``, ``/ml/overview``,
# ``/tonight`` -- all much less frequently polled) still gets a live recommendation here, and
# write-through refreshes the shared cache so ``cached_ml_recommendation`` benefits too.
_ML_REC_CACHE_KEY = "ml_recommendation_cache"


def ml_recommendation(repo, mode: NightMode | None = None) -> dict:
    profile = repo.latest_setpoints() or CFG.default_setpoints()
    if mode is None:
        try:
            mode = current_mode(repo)
        except Exception:
            mode = NightMode.NORMAL
    # The ML optimises for tonight's situation-specific benchmark (work vs off-day).
    chosen = recommend_action(repo, profile, CFG, mode=mode)
    if chosen is None:
        result = {"action": "rule-policy", "reason": "deferring to safe rule policy (insufficient "
                  "data or confidence)", "confidence": 0.0, "source": "fallback",
                  "low_confidence": True, "mode": mode.value}
    else:
        result = {
            "action": chosen.name, "reason": chosen.reason, "confidence": chosen.confidence,
            "predicted": chosen.predicted, "source": "ml", "mode": mode.value,
            "low_confidence": chosen.confidence < CFG.ml.conf_min,
        }
    _write_ml_recommendation_cache(repo, result)
    return result


def _write_ml_recommendation_cache(repo, result: dict) -> None:
    """Persist the freshly-computed recommendation so ``cached_ml_recommendation`` can serve it
    without recomputing. Repo-backed (not just a module-level dict) because the nightly refit
    that MUST refresh this runs in the daemon process, a separate OS process from the API --
    the two only share the SQLite file. Best-effort: caching must never break the caller's
    (already-computed) result."""
    import json as _json
    payload = {"result": result, "computed_at": datetime.now(timezone.utc).isoformat()}
    try:
        repo.conn.execute(
            "INSERT INTO settings_kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_ML_REC_CACHE_KEY, _json.dumps(payload)),
        )
        repo.conn.commit()
    except Exception:
        pass


def cached_ml_recommendation(repo) -> dict:
    """Read-only last-computed ML recommendation -- NEVER triggers ``recommend_action`` /
    ``build_feature_rows`` / ``SetpointModel.fit()``. This is what ``build_status`` uses so the
    O(all-history) ridge refit never runs on the SSE/poll hot path; the tradeoff is the shown
    recommendation is "last computed", not "recomputed every poll" (refreshed once per night by
    the nightly close-out, and opportunistically whenever anything -- ``/ml/recommendation``,
    ``/ml/overview``, ``/tonight`` -- computes a fresh one; see ``ml_recommendation``)."""
    import json as _json
    try:
        row = repo.conn.execute(
            "SELECT value FROM settings_kv WHERE key=?", (_ML_REC_CACHE_KEY,)).fetchone()
    except Exception:
        row = None
    if row:
        try:
            cached = _json.loads(row["value"])
            result = cached.get("result")
            if result:
                return result
        except Exception:
            pass
    # Nothing computed yet (e.g. brand-new DB, no night has closed out) -- a safe default in the
    # same shape ``ml_recommendation`` returns on insufficient data, without doing any of the
    # expensive work.
    try:
        mode = current_mode(repo)
    except Exception:
        mode = NightMode.NORMAL
    return {"action": "rule-policy", "reason": "no recommendation computed yet",
            "confidence": 0.0, "source": "fallback", "low_confidence": True, "mode": mode.value}


def refresh_ml_recommendation_cache(repo, mode: NightMode | None = None) -> dict:
    """Force a fresh computation + cache write. Called (1) once per night right after
    ``NightlyUpdater.run`` closes out (see ``live_daemon._maybe_close_out``) and (2) periodically
    (every few minutes) by the API's background health-watchdog thread -- both OFF the
    request/SSE hot path, so ``build_status`` still never triggers the refit itself."""
    return ml_recommendation(repo, mode=mode)


def ml_overview(repo) -> dict:
    baselines = repo.latest_baselines()
    sp = repo.latest_setpoints()
    rows = build_feature_rows(repo)
    clean = clean_rows(rows)
    confidence = 0.0
    if len(clean) >= 3:
        confidence = SetpointModel(lam=CFG.ml.ridge_lambda).fit(clean).confidence()
    actions = [
        {"date": a.date, "action": a.action_name, "source": a.source,
         "confidence": a.confidence, "reward": a.reward_observed}
        for a in repo.recent_actions(10)
    ]
    return {
        "baselines": baselines.metrics if baselines else {},
        "setpoint": _setpoint_dict(sp) if sp else None,
        "model_confidence": confidence,
        "clean_nights": len(clean),
        "min_nights": CFG.ml.min_nights,
        "recommendation": ml_recommendation(repo),
        "actions": actions,
        "phenotype": [{"feature": f, "r": r, "n": n}
                      for f, r, n in correlate_with_outcome(repo)[:6]],
    }


def _setpoint_dict(sp) -> dict:
    return {"version": sp.version, "source": sp.source, "neutral_f": sp.neutral_f,
            "deep_bias_f": sp.deep_bias_f, "rem_warm_offset_f": sp.rem_warm_offset_f,
            "wake_ramp_f": sp.wake_ramp_f, "composite_bed_weight": sp.composite_bed_weight}


# ------------------------------------------------------------------- analytics
_METRIC_FIELDS = {
    "wake_events": "wake_events", "deep_min": "deep_min", "rem_min": "rem_min",
    "avg_hrv": "avg_hrv", "total_sleep_min": "total_sleep_min",
    "sleep_efficiency": "sleep_efficiency", "outcome_score": "outcome_score",
}


def trends(repo, metric: str, window: int = 30) -> dict:
    field = _METRIC_FIELDS.get(metric)
    if field is None:
        return {"metric": metric, "points": []}
    nights = repo.recent_nights(window)
    points = [{"date": n.date, "value": getattr(n, field)} for n in nights]
    return {"metric": metric, "points": points}


def effectiveness(repo) -> dict:
    """Mean reward by action, from the action ledger (intervention effectiveness)."""
    rows = repo.conn.execute(
        """SELECT action_name, COUNT(*) c, AVG(reward_observed) r
           FROM actions WHERE reward_observed IS NOT NULL GROUP BY action_name"""
    ).fetchall()
    return {"by_action": [{"action": x["action_name"], "n": x["c"],
                           "mean_reward": x["r"]} for x in rows]}


# ---------------------------------------------------------------------- alerts
def active_alerts(repo) -> list[dict]:
    rows = repo.conn.execute(
        "SELECT * FROM alerts WHERE acknowledged=0 ORDER BY id DESC LIMIT 20"
    ).fetchall()
    return [dict(r) for r in rows]


def generate_alerts(repo) -> int:
    """Rule-based alerts from the latest night + runtime; returns count created."""
    created = 0
    nights = repo.recent_nights(1)
    if nights:
        n = nights[-1]
        b = CFG.benchmarks
        if n.wake_events is not None and n.wake_events > b.wake_events_max:
            created += _add_alert(repo, "wake_events", "warning",
                                  f"{n.wake_events} wake events last night (target ≤{b.wake_events_max}).")
        if n.avg_hrv is not None and n.avg_hrv < b.hrv_target_ms * 0.8:
            created += _add_alert(repo, "low_hrv", "warning",
                                  f"HRV {n.avg_hrv:.0f} ms is low vs target {b.hrv_target_ms}.")
        if n.total_sleep_min is not None and n.total_sleep_min < 360:
            created += _add_alert(repo, "short_sleep", "info",
                                  f"Short sleep: {n.total_sleep_min:.0f} min.")
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    if rt.get("stale"):
        created += _add_alert(repo, "stale_data", "critical",
                              "Controller data is stale / daemon not reporting.")
    if rt.get("confidence") is not None and rt["confidence"] < CFG.ml.conf_min:
        created += _add_alert(repo, "low_confidence", "info",
                              "Model confidence low — using safe rule policy.")
    return created


def _add_alert(repo, atype: str, severity: str, message: str) -> int:
    # de-dupe: skip if an identical unacknowledged alert already exists today. "Today" is the
    # UTC date, because alerts.ts is written in UTC: comparing a LOCAL date against it missed
    # every existing row whenever the two dates differed (evenings west of UTC, mornings east),
    # and each poll of /alerts then inserted another copy.
    now_utc = datetime.now(timezone.utc)
    exists = repo.conn.execute(
        "SELECT 1 FROM alerts WHERE type=? AND acknowledged=0 AND substr(ts,1,10)=? LIMIT 1",
        (atype, now_utc.date().isoformat()),
    ).fetchone()
    if exists:
        return 0
    repo.conn.execute(
        "INSERT INTO alerts (ts, type, severity, message, acknowledged) VALUES (?,?,?,?,0)",
        (now_utc.isoformat(), atype, severity, message),
    )
    repo.conn.commit()
    return 1


# -------------------------------------------------------------- data-source health
def data_health(repo) -> dict:
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    rows = repo.conn.execute("SELECT * FROM data_sync").fetchall()
    sources = {r["source"]: dict(r) for r in rows}
    extra = rt.get("extra") or {}
    # Phone/independent-sensor freshness, so the user can confirm their iPhone is streaming and
    # being fused (movement is the trustworthy phone signal; HR/HRV are best-effort).
    phone = bridge.read_sensor_sample(repo.conn)
    if phone is not None:
        age = phone.get("age_seconds")
        in_bed = (extra.get("bed_presence") is True)
        fresh = bool(age is not None and age < 90)
        phone = {"updated": phone.get("updated"), "source": phone.get("source"),
                 "age_seconds": round(age, 1) if age is not None else None,
                 "movement": phone.get("movement"), "hr": phone.get("hr"),
                 "hrv": phone.get("hrv"),
                 "streaming": bool(age is not None and age < 120),
                 # actually fused = fresh AND the Pod senses you in bed (presence-gated).
                 "fusing": bool(extra.get("phone_fused")) or (fresh and in_bed),
                 "in_bed": in_bed}
    # Dedicated cardiac sensor (Polar Verity Sense armband) freshness — the authoritative HR/HRV
    # channel merged with the phone's movement. Metadata only; no raw biometric values leak here.
    cardiac = bridge.read_cardiac_sample(repo.conn)
    if cardiac is not None:
        c_age = cardiac.get("age_seconds")
        cardiac = {"updated": cardiac.get("updated"), "source": cardiac.get("source"),
                   "age_seconds": round(c_age, 1) if c_age is not None else None,
                   "hr": cardiac.get("hr"), "hrv": cardiac.get("hrv"),
                   "streaming": bool(c_age is not None and c_age < 120)}
    # The Verity's OWN accelerometer (Polar PMD ACC) — actigraphy WITHOUT the phone. Counterpart
    # to the cardiac block above. PIM is also mapped onto the controller's unitless 0..1 movement
    # index so it reads on the same scale as the phone card's "Movement".
    actigraphy = bridge.read_actigraphy_sample(repo.conn)
    if actigraphy is not None:
        a_age = actigraphy.get("age_seconds")
        actigraphy = {"age_seconds": round(a_age, 1) if a_age is not None else None,
                      "source": actigraphy.get("source"),
                      "pim": actigraphy.get("pim"),
                      "movement_index": bridge.actigraphy_movement_index(actigraphy.get("pim")),
                      "n": actigraphy.get("n"), "fs": actigraphy.get("fs"),
                      "streaming": bool(a_age is not None and a_age < 120)}
    # Which channel is ACTUALLY steering the controller right now — not merely which sensors are
    # online. Read through bridge.read_fused_sensor so this can never disagree with the priority
    # the daemon itself applied (dedicated cardiac > phone BCG for hr/hrv; phone > wearable ACC
    # for movement).
    fused = bridge.read_fused_sensor(repo.conn)
    sensor_fusion = {
        "hr_source": (fused or {}).get("hr_source"),
        "movement_source": (fused or {}).get("movement_source"),
        "movement_index": (fused or {}).get("movement"),
        # stage_source: "sensor" = a real Pod stage; "model"/"heuristic" = derived from the
        # wearable's vitals because no Pod stage is available (see docs/VERITY_RESEARCH.md).
        "stage": rt.get("stage"),
        "stage_confidence": rt.get("confidence"),
        "stage_source": extra.get("stage_source"),
        "bed_presence": extra.get("bed_presence"),
        "phone_fused": bool(extra.get("phone_fused")),
    }
    return {
        "cardiac": cardiac,
        "actigraphy": actigraphy,
        "sensor_fusion": sensor_fusion,
        "daemon": {"alive": rt.get("daemon_alive", False), "updated": rt.get("updated"),
                   "stale": rt.get("stale", True),
                   "live": bool(extra.get("live", False)),
                   "dry_run": bool(extra.get("dry_run", False))},
        "sources": sources,
        "phone_sensor": phone,
        "pending_commands": repo.conn.execute(
            "SELECT COUNT(*) c FROM commands WHERE status='pending'").fetchone()["c"],
    }


# ======================================================================================
# High-leverage features: predictive pre-emption, readiness, weather pre-comp, forensics,
# n-of-1 experiments. Each reads engine logic + the daemon runtime_state.
# ======================================================================================

def _hhmm_min(m: int) -> str:
    return f"{int(m) // 60:02d}:{int(m) % 60:02d}"


def _prevention_summary(repo) -> dict:
    try:
        from sleepctl.learning.prevention import summary
        return summary(repo.conn)
    except Exception:
        return {}


def preemption_status(repo) -> dict:
    """Live predictive-pre-emption state for the Tonight page."""
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    extra = rt.get("extra") or {}
    pre = extra.get("preemption") or {}
    recurring = []
    efficacy = {}
    try:
        from sleepctl.ml.wake_profile import build_wake_profile
        recurring = [_hhmm_min(m) for m in build_wake_profile(repo).awakening_minutes]
    except Exception:
        pass
    try:
        efficacy = repo.precool_efficacy()
    except Exception:
        pass
    steer = extra.get("steering") or {}
    steer_efficacy = {}
    try:
        steer_efficacy = repo.steer_efficacy()
    except Exception:
        pass
    return {
        "preempting": bool(pre.get("preempting", False)),
        "wake_risk": pre.get("wake_risk"),
        "risk_reasons": pre.get("risk_reasons", []),
        "precursor_score": pre.get("precursor_score"),
        "precursor_reasons": pre.get("precursor_reasons", []),
        "recurring_wake_times": recurring,
        "precool_efficacy": efficacy,
        # Wake prevention: acted vs withheld episodes, the learned dose, the trigger's reach.
        "prevention": _prevention_summary(repo),
        # In-night architecture steering ("nudge me deeper"): live maneuver + how far off the
        # ideal deep curve we are, plus the learned per-maneuver deepen/wake rates.
        "steering": {
            "active": bool(steer.get("active", False)),       # nudging deeper (acquire)
            "defending": bool(steer.get("defending", False)),  # holding a favorable state
            "maneuver": steer.get("maneuver", "hold"),
            "deep_deficit_min": steer.get("deep_deficit_min"),
            "deep_min_so_far": steer.get("deep_min_so_far"),
            "rem_min_so_far": steer.get("rem_min_so_far"),
            "reason": steer.get("reason"),
            "efficacy": steer_efficacy,
        },
        "stale": rt.get("stale", True),
    }


def morning_readiness_summary(repo) -> dict:
    """Composite morning readiness / clinical-safety score for the Home page."""
    from sleepctl.readiness import morning_readiness
    from sleepctl.learning.recovery import watch_measured_nights
    nights = watch_measured_nights(repo.conn, repo.recent_nights(14))
    if not nights:
        return {"available": False}
    last = nights[-1]
    mode = current_mode(repo)
    hrvs = sorted(n.avg_hrv for n in nights[:-1] if n.avg_hrv is not None)
    baseline = hrvs[len(hrvs) // 2] if hrvs else None
    # Score against the user's revealed-preference personalized weights (evidence prior when thin).
    from sleepctl.learning.perfect_weights import personalized_targets
    tgt = personalized_targets(repo, mode)
    out = morning_readiness(last, nights, mode, baseline_hrv=baseline, targets=tgt).to_dict()
    out["available"] = True
    out["date"] = last.date
    out["mode"] = mode.value
    return out


def wake_catalog(repo) -> dict:
    """Each recent mid-sleep awakening with the converging-signal vector that flagged it — the
    record for honing the personalized wake-trajectory."""
    from sleepctl.controller.sleep_wake import catalog_awakening_signals
    return {"awakenings": catalog_awakening_signals(repo)}


def perfect_weights_view(repo) -> dict:
    """The user's personalized perfect-sleep weights vs the evidence prior, per mode — so the
    objective the controller optimizes toward is visible and explainable."""
    from sleepctl.benchmarks import NightMode, targets_for
    from sleepctl.learning.ideal_architecture import is_personalized, learn_ideal_architecture
    from sleepctl.learning.perfect_weights import learn_perfect_weights
    out = {"active_mode": current_mode(repo).value, "modes": {}}
    for mode in NightMode:
        t = targets_for(mode)
        prior = t.weights
        learned = learn_perfect_weights(repo, mode)
        lvl = learn_ideal_architecture(repo, mode)        # learned from the morning survey
        out["modes"][mode.value] = {
            # the EVIDENCE targets (the literature "what good looks like" for this mode)
            "targets": {
                "deep_pct": [round(t.deep_pct_min, 3), round(t.deep_pct_ideal, 3)],
                "rem_pct": [round(t.rem_pct_min, 3), round(t.rem_pct_ideal, 3)],
                "efficiency_min": round(t.efficiency_min, 3),
                "sol_max_min": t.sol_max_min,
                "waso_max_min": t.waso_max_min,
                "awakenings_max": t.awakenings_max,
                "total_sleep_target_min": t.total_sleep_target_min,
            },
            # YOUR learned ideal architecture (deep/REM levels), from the heavily-weighted morning
            # subjective survey, shrunk to + bounded around the evidence prior.
            "learned_ideal": {
                "deep_pct": [lvl["deep_pct_min"], lvl["deep_pct_ideal"]],
                "rem_pct": [lvl["rem_pct_min"], lvl["rem_pct_ideal"]],
                "is_personalized": is_personalized(lvl, mode),
            },
            "prior": {k: round(v, 4) for k, v in prior.items()},
            "personalized": learned,
            "is_personalized": learned != prior,
            "rationale": t.rationale,
        }
    # ONE definition of a good night (sleepctl.insight.outcomes), beside the index
    try:
        from sleepctl.insight import outcomes, tunables
        if tunables.get(repo.conn, "outcomes_for_perfect_weights"):
            tab = outcomes.table(repo.conn, days=30)
            last = tab[max(tab)] if tab else None
            out["night_score"] = {
                "latest": None if last is None else {k: last[k] for k in (
                    "date", "score", "usable", "components", "coverage")},
                "summary": outcomes.summary(tab), "definition": outcomes.describe()}
    except Exception:
        out["night_score"] = None
    return out


def weather_forecast(repo) -> dict:
    """Environmental pre-compensation: overnight forecast + feed-forward bias."""
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    pc = (rt.get("extra") or {}).get("precompensation")
    if pc and pc.get("trend") is not None:
        return {"source": "daemon", **pc}
    try:
        from sleepctl.adapters.weather import OpenMeteoWeather
        from sleepctl.precompensation import compute_precompensation
        w = OpenMeteoWeather()
        fc = w.overnight_forecast()
        out = compute_precompensation(fc, CFG)
        out["forecast"] = fc
        out["source"] = "on_demand"
        return out
    except Exception:
        return {"bias_f": 0.0, "pre_cool": False, "trend": None,
                "reason": "forecast unavailable", "source": "error"}


def awakening_forensics_summary(repo, limit: int = 20) -> dict:
    from sleepctl.forensics import awakening_forensics, forensics_summary, suggest_experiment
    profile = None
    try:
        from sleepctl.ml.wake_profile import build_wake_profile
        profile = build_wake_profile(repo)
    except Exception:
        pass
    events = awakening_forensics(repo, limit=limit, profile=profile)
    summary = forensics_summary(events)
    return {"events": events, "summary": summary,
            "suggested_experiment": suggest_experiment(summary)}


def experiments_list(repo) -> dict:
    from sleepctl.experiments import list_experiments
    return {"experiments": list_experiments(repo)}


def experiment_create(repo, spec: dict) -> dict:
    from sleepctl.experiments import create_experiment
    return create_experiment(repo, spec)


def experiment_templates(repo) -> dict:
    """Curated one-tap n-of-1 templates + a power estimate for each (vs the user's own variance)."""
    from sleepctl.experiment_templates import estimate_nights_needed, list_templates
    out = []
    for t in list_templates():
        effect = 1.0 if t["metric"] == "wake_events" else 5.0
        t = dict(t)
        t["power"] = estimate_nights_needed(repo, t["metric"], target_effect=effect)
        out.append(t)
    return {"templates": out}


def experiment_analyze(repo, exp_id: int) -> dict:
    from sleepctl.experiments import analyze_experiment, get_experiment
    exp = get_experiment(repo, exp_id)
    if exp is None:
        return {"error": "not found"}
    return {"experiment": exp, "analysis": analyze_experiment(repo, exp_id)}


def experiment_stop(repo, exp_id: int) -> dict:
    from sleepctl.experiments import stop_experiment
    out = stop_experiment(repo, exp_id)
    return out or {"error": "not found"}


# ------------------------------------------------------------------ standing efficacy trial
# "Does the controller help?" — the standing CONTROLLED vs HELD (do-no-harm neutral baseline)
# comparison. Opt-in (default OFF); see sleepctl.eval.efficacy for the arm-assignment/analysis
# logic this just exposes over HTTP.

def efficacy_status(repo) -> dict:
    from sleepctl.eval.efficacy import (
        analyze_efficacy, backfill_from_nightly_summaries, get_efficacy_config)
    # Best-effort catch-up: resolve any efficacy_nights row whose night has since produced a
    # nightly_summaries row but wasn't recorded at close-out (e.g. daemon restarted mid-flush,
    # or the simulator daemon, which has no nightly close-out wiring at all).
    try:
        backfill_from_nightly_summaries(repo)
    except Exception:
        pass
    return {"config": get_efficacy_config(repo), "analysis": analyze_efficacy(repo)}


def efficacy_config_view(repo) -> dict:
    from sleepctl.eval.efficacy import get_efficacy_config
    return get_efficacy_config(repo)


def efficacy_config_update(repo, values: dict) -> dict:
    from sleepctl.eval.efficacy import set_efficacy_config
    return set_efficacy_config(repo, values)


# ------------------------------------------------------------------ phone/iPhone BCG ingest
import threading  # noqa: E402

# A rolling BCG processor fed by the phone's accelerometer stream. Module-level so batches
# POSTed every few seconds accumulate into a window long enough for HRV; guarded by a lock
# because FastAPI dispatches sync handlers across threadpool threads. (Single-worker deploy.)
_BCG_LOCK = threading.Lock()
_BCG_STATE: dict = {"proc": None, "fs": None}


def _bcg_processor(fs: float):
    """Lazily build/rebuild the rolling processor; rebuild only if the sample rate changes
    meaningfully (>5%) — the window length is fs-dependent, but small jitter in an auto-detected
    rate shouldn't keep clearing the accumulated buffer."""
    from sleepctl.adapters.bcg import BCGProcessor
    st = _BCG_STATE
    cur = st["fs"]
    if st["proc"] is None or cur is None or abs(fs - cur) / cur > 0.05:
        st["proc"] = BCGProcessor(fs=fs)
        st["fs"] = fs
    return st["proc"]


def _fs_from_times(times_ns: list) -> "float | None":
    """Estimate the sample rate (Hz) from a batch of per-sample UTC-epoch-nanosecond timestamps
    (Sensor Logger's ``time`` field), so the user never has to hand-match it. None if unusable."""
    ts = []
    for t in times_ns or []:
        # One malformed timestamp ("zz", a bool, an overflow) must not 500 the whole batch:
        # skip it and estimate from the rest.
        if t is None or isinstance(t, bool):
            continue
        try:
            v = float(t)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(v):
            ts.append(v)
    ts.sort()
    if len(ts) < 2:
        return None
    span_s = (ts[-1] - ts[0]) / 1e9
    if span_s <= 0:
        return None
    fs = (len(ts) - 1) / span_s
    return fs if 1.0 <= fs <= 1000.0 else None


def _get_gym_config(repo):
    from sleepctl.gym_advisor import GymConfig
    row = repo.conn.execute("SELECT value FROM settings_kv WHERE key='gym_config'").fetchone()
    import json as _json
    return GymConfig.from_dict(_json.loads(row["value"]) if row else None)


def gym_config_view(repo) -> dict:
    return {"config": _get_gym_config(repo).to_dict()}


def gym_config_update(repo, values: dict) -> dict:
    import json as _json
    from sleepctl.gym_advisor import GymConfig
    merged = {**_get_gym_config(repo).to_dict(), **(values or {})}
    cfg = GymConfig.from_dict(merged)            # validates/clamps (e.g. lean)
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES ('gym_config', ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (_json.dumps(cfg.to_dict()),))
    repo.conn.commit()
    return {"config": cfg.to_dict()}


def _get_shift_config(repo) -> dict:
    """Next-shift hint stored in settings_kv — either typed by hand or auto-synced from the work
    calendar (see ``sync_calendar_to_shift``). ``source`` distinguishes the two so a manual entry
    is never silently overwritten once the calendar is turned off."""
    import json as _json
    row = repo.conn.execute("SELECT value FROM settings_kv WHERE key='shift_config'").fetchone()
    d = _json.loads(row["value"]) if row else {}
    return {"enabled": bool(d.get("enabled", False)),
            "next_shift": d.get("next_shift"),               # ISO datetime of the shift start
            "kind": d.get("kind", "night"),                  # 'night' | 'call' | 'day'
            "source": d.get("source", "manual"),             # 'manual' | 'calendar'
            "shift_end": d.get("shift_end")}                 # ISO datetime of the shift end


def shift_config_view(repo) -> dict:
    return _get_shift_config(repo)


def shift_config_update(repo, values: dict) -> dict:
    import json as _json
    merged = {**_get_shift_config(repo), **(values or {})}
    if merged.get("kind") not in ("night", "call", "day"):
        merged["kind"] = "night"
    if merged.get("source") not in ("manual", "calendar"):
        merged["source"] = "manual"
    # A manual edit (no explicit source="calendar" in this update) takes the config back under
    # the user's control, so the next calendar sync won't silently overwrite it unless the
    # calendar legitimately produces a new next-shift event.
    if "source" not in (values or {}) and any(k in (values or {}) for k in
                                              ("enabled", "next_shift", "kind")):
        merged["source"] = "manual"
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES ('shift_config', ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (_json.dumps(merged),))
    repo.conn.commit()
    return merged


def sync_calendar_to_shift(repo) -> dict:
    """Bridge the OAuth-free calendar feed into the shift planner: the resident dedicates ONE
    calendar to work shifts only, so each event IS the shift itself (start->end), not a separate
    "first commitment of the day". When the calendar is ENABLED, take the next upcoming shift
    event, classify it day/night by its start hour, and write it into ``shift_config`` (tagged
    ``source: "calendar"`` so it's clearly distinguishable from a manually-typed hint). When the
    calendar is DISABLED, this is a no-op — any manually-set shift_config (source != "calendar")
    is left completely alone, so turning the calendar off never clobbers a manual override.

    Returns the (possibly updated) shift_config dict."""
    from sleepctl.adapters.calendar import classify_shift, upcoming_events
    cal_cfg = _get_calendar_config(repo)
    if not cal_cfg["enabled"]:
        return _get_shift_config(repo)

    src = _get_ics_source(repo)
    if src is None:
        return _get_shift_config(repo)

    events = src.refresh(force=False)
    upcoming = upcoming_events(events)
    if not upcoming:
        return _get_shift_config(repo)

    nxt = upcoming[0]
    kind = classify_shift(nxt.start)
    return shift_config_update(repo, {
        "enabled": True,
        "next_shift": nxt.start.isoformat(),
        "kind": kind,
        "source": "calendar",
        "shift_end": nxt.end.isoformat() if nxt.end else None,
    })


def calendar_effective_wake(repo, for_night_date=None):
    """The auto-wake target implied by the next calendar shift, or None.

    DAY shift: return ``shift_start - shift_prep_buffer_min`` (time to get up, ready, and out
    the door before the shift starts). NIGHT shift: return None — no morning alarm; the
    daytime-sleep/banking side of the shift planner (``plan_shift_sleep``) handles those. Also
    None when the calendar is disabled/unconfigured or there's no upcoming shift."""
    from datetime import datetime, timedelta
    cal_cfg = _get_calendar_config(repo)
    if not cal_cfg["enabled"]:
        return None
    cfg = _get_shift_config(repo)
    if not cfg.get("enabled") or not cfg.get("next_shift") or cfg.get("source") != "calendar":
        return None
    if cfg.get("kind") == "night":
        return None
    try:
        start = datetime.fromisoformat(cfg["next_shift"])
    except Exception:
        return None
    buffer_min = CFG.tunables.shift_prep_buffer_min
    return start - timedelta(minutes=buffer_min)


def shift_plan_view(repo) -> dict:
    """The strategic cross-shift sleep plan: live debt, tonight's target, banking before a night
    block, prophylactic/recovery/anchor naps, and safety warnings. Computed on demand from the
    user's recent nights + the next shift (auto-synced from the work calendar when connected,
    else the manual next-shift hint)."""
    from datetime import datetime, timedelta

    from sleepctl.shift_manager import Shift, plan_shift_sleep
    sync_calendar_to_shift(repo)
    cfg = _get_shift_config(repo)
    shifts = []
    if cfg["enabled"] and cfg["next_shift"]:
        try:
            start = datetime.fromisoformat(cfg["next_shift"])
            end = None
            if cfg.get("shift_end"):
                try:
                    end = datetime.fromisoformat(cfg["shift_end"])
                except Exception:
                    end = None
            shifts = [Shift(start=start, end=end or start + timedelta(hours=12), kind=cfg["kind"])]
        except Exception:
            shifts = []
    from sleepctl.learning.recovery import watch_measured_nights
    plan = plan_shift_sleep(watch_measured_nights(repo.conn, repo.recent_nights(14)), shifts,
                            datetime.now())
    out = plan.to_dict()
    out["shift_enabled"] = cfg["enabled"]
    out["next_shift"] = cfg["next_shift"] if cfg["enabled"] else None
    out["next_shift_kind"] = cfg["kind"]
    out["next_shift_source"] = cfg.get("source", "manual") if cfg["enabled"] else None
    out["shift_end"] = cfg.get("shift_end") if cfg["enabled"] else None
    recommended_wake = None
    if cfg["enabled"] and cfg["kind"] != "night":
        wake = calendar_effective_wake(repo)
        recommended_wake = wake.isoformat() if wake else None
    out["recommended_wake"] = recommended_wake
    return out


def gym_advice(repo) -> dict:
    """Tonight/this-morning's GO-train vs SLEEP-IN call, from the stored gym config + the user's
    own recent sleep (debt, recovery) and typical bedtime. Uses live in-bed onset when the daemon
    has it; otherwise plans from the median recent bedtime."""
    from datetime import datetime, timedelta

    from sleepctl.gym_advisor import gym_decision
    cfg = _get_gym_config(repo)
    now = datetime.now()
    from sleepctl.learning.recovery import watch_measured_nights
    recent = watch_measured_nights(repo.conn, repo.recent_nights(14))
    last_night = recent[-1] if recent else None      # oldest-first: the last one is last night

    # normal wake time: the stored wake setting, else 07:00 tomorrow.
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    wake_hhmm = ((rt.get("extra") or {}).get("wake") or {}).get("wake_time") or "07:00"
    try:
        hh, mm = (int(x) for x in str(wake_hhmm).split(":"))
        if not (0 <= hh < 24 and 0 <= mm < 60):       # reject impossible clocks
            hh, mm = 7, 0
    except Exception:
        hh, mm = 7, 0
    normal_wake = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if normal_wake <= now:
        normal_wake += timedelta(days=1)

    # planned bedtime: median recent bedtime-of-day, projected onto tonight.
    planned_bed = None
    beds = [n.bedtime for n in recent if getattr(n, "bedtime", None)]
    if beds:
        mins = sorted((b.hour * 60 + b.minute) for b in beds)
        med = mins[len(mins) // 2]
        planned_bed = now.replace(hour=med // 60, minute=med % 60, second=0, microsecond=0)
        if planned_bed > normal_wake:
            planned_bed -= timedelta(days=1)

    baseline_hrv = None
    hrvs = sorted(float(n.avg_hrv) for n in recent if getattr(n, "avg_hrv", None))
    if hrvs:
        baseline_hrv = hrvs[len(hrvs) // 2]

    day_demanding = bool((rt.get("extra") or {}).get("shift_plan", {}) and
                         (rt.get("extra") or {}).get("is_short_sleep_day"))

    d = gym_decision(now, normal_wake, recent, cfg=cfg, planned_bedtime=planned_bed,
                     last_night=last_night, baseline_hrv=baseline_hrv,
                     day_demanding=day_demanding)
    out = d.to_dict()
    out["enabled"] = cfg.enabled
    return out


def _get_hue_config(repo) -> dict:
    import json as _json
    row = repo.conn.execute("SELECT value FROM settings_kv WHERE key='hue_config'").fetchone()
    d = _json.loads(row["value"]) if row else {}
    ids = d.get("target_ids")
    if ids is None and d.get("target_id"):     # migrate the old single-target shape
        ids = [d["target_id"]]
    return {"enabled": bool(d.get("enabled", False)), "bridge_ip": d.get("bridge_ip"),
            "token": d.get("token"), "target_ids": ids or [],
            "therapy_ids": d.get("therapy_ids") or [],   # smart-plug light ids (10k-lux lamp)
            "kind": d.get("kind", "lights"),
            # evening: dim + warm the room lights that are on, an hour before bedtime
            "wind_down": bool(d.get("wind_down", True)),
            # night: the dimmest warm light when you get out of bed, off when you are back
            "path_light": bool(d.get("path_light", True)),
            # bedtime: "Going to sleep" fades the room lights off and the wake lamp off
            "lights_out": bool(d.get("lights_out", True))}


# --------------------------------------------------------------------- wake therapy smart plug
# A NON-Hue Wi-Fi plug driving the bright wake lamp. The Hue path above can only reach plugs
# paired to a Hue bridge; this is the same "therapy plug" role for an ordinary Wi-Fi plug, fired
# from the identical wake-orchestrator decision. See sleepctl/adapters/smart_plug.py.
#: The therapy lamp's hard on-time cap, minutes. It can be lowered, never disabled or raised.
PLUG_MAX_ON_MIN_LO, PLUG_MAX_ON_MIN_HI = 1.0, 45.0


def _plug_max_on_min(value) -> float:
    """The lamp's on-time cap clamped to 1-45 min. Missing, <= 0, NaN/Infinity or not a number
    means the default 45 -- never "no cap" (-5 / 0 / NaN used to disable it, 1e9 to defeat it)."""
    import math
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return PLUG_MAX_ON_MIN_HI
    if isinstance(value, bool) or not math.isfinite(f) or f <= 0:
        return PLUG_MAX_ON_MIN_HI
    return max(PLUG_MAX_ON_MIN_LO, min(PLUG_MAX_ON_MIN_HI, f))


def _get_plug_config(repo) -> dict:
    import json as _json
    row = repo.conn.execute(
        "SELECT value FROM settings_kv WHERE key='wake_plug_config'").fetchone()
    try:
        d = _json.loads(row["value"]) if row else {}
    except (TypeError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    cfg = d.get("config")
    return {
        "enabled": bool(d.get("enabled", False)),
        "backend": d.get("backend") or "tuya",      # "tuya" (local LAN) | "http" (on/off URLs)
        "max_on_min": _plug_max_on_min(d.get("max_on_min")),
        "config": cfg if isinstance(cfg, dict) else {},   # backend-specific; holds the local key
    }


def plug_config_view(repo) -> dict:
    c = _get_plug_config(repo)
    cfg = dict(c["config"] or {})
    # Never hand the local key back to a client -- it is the credential that controls the plug.
    if "local_key" in cfg:
        cfg["local_key"] = "***" if cfg["local_key"] else ""
    return {"enabled": c["enabled"], "backend": c["backend"],
            "max_on_min": c["max_on_min"], "config": cfg,
            "configured": bool(c["config"])}


def plug_config_update(repo, values: dict) -> dict:
    import json as _json
    cur = _get_plug_config(repo)
    new_cfg = values.get("config")
    if isinstance(new_cfg, dict) and new_cfg.get("local_key") in ("***", None) \
            and (cur.get("config") or {}).get("local_key"):
        # The view masks the key as "***"; a client echoing the config back must not erase it.
        values = dict(values)
        values["config"] = {**new_cfg, "local_key": cur["config"]["local_key"]}
    for k in ("enabled", "backend", "max_on_min", "config"):
        if k in values and values[k] is not None:
            cur[k] = values[k]
    cur["max_on_min"] = _plug_max_on_min(cur.get("max_on_min"))   # the safety cap, always
    repo.conn.execute(
        "INSERT INTO settings_kv (key, value) VALUES ('wake_plug_config', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_json.dumps(cur),))
    repo.conn.commit()
    return plug_config_view(repo)


def plug_test(repo, on: bool) -> dict:
    """Fire the plug once, right now, so setup can be verified without waiting for an alarm."""
    from sleepctl.adapters.smart_plug import switch
    c = _get_plug_config(repo)
    ok = switch(c["backend"], c["config"], bool(on))
    return {"ok": bool(ok), "backend": c["backend"], "commanded": bool(on)}


def _tinytuya():
    try:
        import tinytuya  # optional: installed on the box by the watchdog (Ensure-WakePlugDeps)
        return tinytuya
    except Exception:
        return None


_TUYA_MISSING = ("the plug library (tinytuya) is not installed on the computer yet -- it installs "
                 "itself within a few minutes of this update; try again shortly")


def plug_scan(repo) -> dict:
    """Look for the plug on the LAN and remember what answered: WiZ plugs first (a 3 s broadcast,
    nothing to install), then Tuya-protocol devices (~18 s, when tinytuya is installed).

    A WiZ plug needs no key, so when nothing is configured yet and exactly ONE WiZ plug answers,
    it is set up and switched on as the wake lamp right here -- the only setup left is the WiZ
    app itself. (A Tuya plug still needs its local key; the YX-WS01 label has shipped as ESP- and
    BL602-based Tuya plugs and later as Matter devices, and only a Tuya one answers that scan.)"""
    import json as _json
    from sleepctl.adapters.smart_plug import wiz_discover
    devices: list = []
    errors: list = []
    wiz = [d for d in wiz_discover() if d.get("is_plug")]
    devices += [{"kind": "wiz", "ip": d["ip"], "mac": d["mac"], "module": d.get("module")}
                for d in wiz]
    tt = _tinytuya()
    if tt is not None:
        try:
            found = tt.deviceScan(False, 20) or {}
            devices += [{"kind": "tuya", "ip": ip, "device_id": d.get("gwId") or d.get("id"),
                         "version": d.get("version"), "product_key": d.get("productKey")}
                        for ip, d in found.items()]
        except Exception as exc:
            errors.append(f"Tuya scan failed: {exc!r}")
    record = {"ts": datetime.now(timezone.utc).isoformat(), "devices": devices}
    repo.conn.execute(
        "INSERT INTO settings_kv (key, value) VALUES ('wake_plug_scan', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_json.dumps(record),))
    repo.conn.commit()
    configured = False
    cur = _get_plug_config(repo)
    if len(wiz) == 1 and not cur["config"]:
        plug_config_update(repo, {"enabled": True, "backend": "wiz",
                                  "config": {"ip": wiz[0]["ip"], "mac": wiz[0]["mac"],
                                             "module": wiz[0].get("module")}})
        configured = True
    if configured:
        hint = "Found your WiZ plug and set it up as the wake lamp. Tap “Test: turn on”."
    elif devices:
        hint = None
    else:
        hint = ("Nothing answered. Set the plug up in its app (WiZ or Smart Life) on the same "
                "Wi-Fi as the computer, then try again. A WiZ plug also needs “Allow local "
                "communication” left on in the WiZ app (Settings → Security).")
    return {"ok": True, "devices": devices, "configured": configured, "hint": hint,
            "errors": errors or None}


def wiz_relocate(repo) -> "str | None":
    """Re-find the configured WiZ plug by its MAC; store and return its new address if it
    moved (home routers re-assign addresses), else None."""
    from sleepctl.adapters.smart_plug import wiz_discover
    c = _get_plug_config(repo)
    cfg = dict(c.get("config") or {})
    mac = (cfg.get("mac") or "").lower()
    if c.get("backend") != "wiz" or not mac:
        return None
    for d in wiz_discover():
        if d["mac"].lower() == mac and d["ip"] != cfg.get("ip"):
            cfg["ip"] = d["ip"]
            plug_config_update(repo, {"config": cfg})
            return d["ip"]
    return None


def _last_scan(repo) -> list:
    import json as _json
    try:
        row = repo.conn.execute(
            "SELECT value FROM settings_kv WHERE key='wake_plug_scan'").fetchone()
        return (_json.loads(row["value"]) or {}).get("devices") or [] if row else []
    except Exception:
        return []


def plug_tuya_cloud_setup(repo, region: str, api_key: str, api_secret: str,
                          device_id: str | None = None) -> dict:
    """Fetch the plug's local key from the Tuya developer cloud ONCE, then run it locally.

    The key is what lets the computer switch the plug over your own Wi-Fi with no cloud in the
    path. The developer credentials are used for this one request and never stored. Returns
    the list of plugs to choose from when there is more than one."""
    tt = _tinytuya()
    if tt is None:
        return {"ok": False, "error": _TUYA_MISSING}
    try:
        cloud = tt.Cloud(apiRegion=(region or "us").strip().lower(), apiKey=api_key.strip(),
                         apiSecret=api_secret.strip())
        devs = cloud.getdevices(False)
    except Exception as exc:
        return {"ok": False, "error": f"Tuya cloud request failed: {exc!r}"}
    if isinstance(devs, dict):          # tinytuya reports errors as {"Error": ...}
        return {"ok": False, "error": str(devs.get("Error") or devs.get("Payload") or devs)[:300]}
    devs = [d for d in (devs or []) if isinstance(d, dict) and d.get("id") and d.get("key")]
    if not devs:
        return {"ok": False, "error": "the Tuya account has no devices -- link your Smart Life "
                                      "app to the cloud project (Devices > Link App Account)"}
    scanned = {d["device_id"]: d for d in _last_scan(repo) if d.get("device_id")}
    if device_id:
        pick = [d for d in devs if d["id"] == device_id]
    else:
        plugs = [d for d in devs if str(d.get("category") or "") in ("cz", "pc")] or devs
        on_lan = [d for d in plugs if d["id"] in scanned]
        pick = on_lan if len(on_lan) == 1 else plugs
    if len(pick) != 1:
        return {"ok": False, "choose": [{"device_id": d["id"], "name": d.get("name"),
                                         "on_lan": d["id"] in scanned} for d in pick],
                "error": "more than one device -- pick the lamp's plug"}
    d = pick[0]
    lan = scanned.get(d["id"]) or {}
    if not lan:
        # Not in the last scan (or never scanned): look for it now.
        try:
            hit = tt.find_device(d["id"]) or {}
            if hit.get("ip"):
                lan = {"ip": hit.get("ip"), "version": hit.get("version")}
        except Exception:
            lan = {}
    cfg = {"device_id": d["id"], "local_key": d["key"], "ip": lan.get("ip") or "",
           "version": str(lan.get("version") or "3.3"), "name": d.get("name") or ""}
    view = plug_config_update(repo, {"enabled": True, "backend": "tuya", "config": cfg})
    return {"ok": True, "plug": {"name": cfg["name"], "device_id": cfg["device_id"],
                                 "ip": cfg["ip"] or None, "version": cfg["version"]},
            "found_on_lan": bool(cfg["ip"]), "config": view}


def hue_config_view(repo) -> dict:
    c = _get_hue_config(repo)
    return {"enabled": c["enabled"], "bridge_ip": c["bridge_ip"], "target_ids": c["target_ids"],
            "therapy_ids": c["therapy_ids"], "kind": c["kind"],
            "wind_down": c["wind_down"], "path_light": c["path_light"],
            "lights_out": c["lights_out"],
            "paired": bool(c["token"])}     # token never returned to the client


def hue_config_update(repo, values: dict) -> dict:
    import json as _json
    cur = _get_hue_config(repo)
    for k in ("enabled", "bridge_ip", "target_ids", "therapy_ids", "kind", "token",
              "wind_down", "path_light", "lights_out"):
        if k in values and values[k] is not None:
            cur[k] = values[k]
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES ('hue_config', ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_json.dumps(cur),))
    repo.conn.commit()
    return hue_config_view(repo)


def hue_pair(repo, bridge_ip: str | None = None) -> dict:
    """Press-the-link-button pairing. Stores the token (server-side only) on success."""
    from sleepctl.adapters import hue
    if not bridge_ip:
        bridges = hue.discover_bridges()
        bridge_ip = bridges[0]["internalipaddress"] if bridges else None
    if not bridge_ip:
        return {"ok": False, "error": "no Hue bridge found on the network"}
    try:
        token = hue.create_token(bridge_ip)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "bridge_ip": bridge_ip}
    hue_config_update(repo, {"bridge_ip": bridge_ip, "token": token})
    return {"ok": True, "bridge_ip": bridge_ip, "paired": True}


def hue_lights(repo) -> dict:
    from sleepctl.adapters import hue
    c = _get_hue_config(repo)
    if not (c["bridge_ip"] and c["token"]):
        return {"error": "not paired"}
    return hue.list_targets(c["bridge_ip"], c["token"])


def hue_test(repo, level: float = 0.8) -> dict:
    from sleepctl.adapters import hue
    c = _get_hue_config(repo)
    if not (c["bridge_ip"] and c["token"] and c["target_ids"]):
        return {"ok": False, "error": "set a bridge, pair, and pick your light(s) first"}
    ok = hue.apply(c["bridge_ip"], c["token"], c["target_ids"], level, c["kind"])
    return {"ok": ok}


def gym_effective_wake(repo, normal_wake):
    """The deadline the daemon should actually arm given the gym advisor: earlier on a GO call,
    otherwise the user's set wake time. Safe no-op (returns normal_wake) when gym is off."""
    from datetime import datetime, timedelta

    from sleepctl.gym_advisor import gym_decision, wake_target_from_decision
    cfg = _get_gym_config(repo)
    if not cfg.enabled:
        return normal_wake
    from sleepctl.learning.recovery import watch_measured_nights
    recent = watch_measured_nights(repo.conn, repo.recent_nights(14))
    beds = [n.bedtime for n in recent if getattr(n, "bedtime", None)]
    planned = None
    if beds:
        mins = sorted(b.hour * 60 + b.minute for b in beds)
        med = mins[len(mins) // 2]
        planned = normal_wake.replace(hour=med // 60, minute=med % 60, second=0, microsecond=0)
        if planned > normal_wake:
            planned -= timedelta(days=1)
    d = gym_decision(datetime.now(), normal_wake, recent, cfg=cfg, planned_bedtime=planned,
                     last_night=recent[-1] if recent else None)
    return wake_target_from_decision(d, normal_wake, cfg.early_offset_min)


def backtest_summary(nights: int = 8, scenario: str = "normal") -> dict:
    """Run the validation backtest on demand (controller vs no-control on the response-aware
    model) so the dashboard can show the closed loop is working + safe before trusting it live."""
    from sleepctl.eval.backtest import backtest
    rep = backtest(nights=nights, scenario=scenario)
    d = rep["delta"]
    rep["improved"] = bool(d["wake_events"] < 0 and d["outcome_score"] > 0)
    return rep


def wake_tuning_view(repo) -> dict:
    """The alarm's learned-to-you settings (window + lift bar + thermal maneuver) from your
    grogginess check-ins."""
    from sleepctl.config import AppConfig
    from sleepctl.learning.thermal_wake import learn_thermal_wake, thermal_wake_records
    from sleepctl.learning.wake_tuning import learn_wake_tuning, wake_tuning_records
    cfg = AppConfig.default()
    out = learn_wake_tuning(wake_tuning_records(repo), base_window=cfg.tunables.wake_window_min).to_dict()
    out["thermal"] = learn_thermal_wake(thermal_wake_records(repo),
                                        base_f=cfg.tunables.wake_ramp_temp_f).to_dict()
    return out


def _hhmm_delta_min(earlier: str, later: str) -> int:
    """Minutes that ``earlier`` precedes ``later`` (both 'HH:MM'), wrapping a day. Best-effort."""
    try:
        eh, em = (int(x) for x in earlier.split(":"))
        lh, lm = (int(x) for x in later.split(":"))
        d = (lh * 60 + lm) - (eh * 60 + em)
        return d if d >= 0 else d + 1440
    except Exception:
        return 0


def wake_readiness(repo, normal: str | None, effective: str | None) -> dict:
    """Post-wake guidance grounded in the sleep-inertia literature, tuned to a resident who may
    do something safety-critical right after waking.

    Inertia is worst waking out of deep sleep and near the core-temperature trough — i.e. when
    you wake well before your habitual time or deep in sleep debt — and usually clears within
    ~30 min (Tassi & Muzet 2000, doi:10.1053/smrv.2000.0098). A 100 mg caffeine dose at wake
    measurably shortens it, kicking in from ~10–20 min (Newman 2013,
    doi:10.2466/29.22.25.PMS.116.1.280-293)."""
    from sleepctl.benchmarks import sleep_debt_min
    debt = 0.0
    try:
        from sleepctl.learning.recovery import watch_measured_nights
        debt = float(sleep_debt_min(watch_measured_nights(repo.conn, repo.recent_nights(14))))
    except Exception:
        pass
    early_min = _hhmm_delta_min(effective, normal) if (normal and effective) else 0

    # Readiness buffer before anything critical: a 15-min floor (typical inertia), widened when
    # waking far before habitual time or in heavy debt (deeper sleep -> stronger inertia).
    buffer_min = 15
    reasons = []
    if early_min >= 45:
        buffer_min = 30
        reasons.append(f"~{early_min} min before your usual wake (near your core-temp low)")
    elif early_min >= 20:
        buffer_min = 25
        reasons.append(f"~{early_min} min earlier than usual")
    if debt >= 240:
        buffer_min = max(buffer_min, 30)
        reasons.append(f"~{round(debt / 60, 1)} h sleep debt (deeper sleep, stronger inertia)")
    note = ("Expect a groggier wake — " + "; ".join(reasons) +
            f". Allow ~{buffer_min} min before anything safety-critical."
            if reasons else
            "Low expected grogginess — a normal-timed, well-rested wake.")

    strong = bool(early_min >= 20 or debt >= 240)
    caffeine = {
        "recommend": True,
        "dose_mg": 100,
        "onset": "~10–20 min",
        "strength": "stronger" if strong else "optional",
        "note": ("100 mg caffeine the moment you're up clears inertia fastest"
                 + (" — worth it on a short/early wake like this." if strong
                    else "; skip it if you're heading back to bed soon.")),
    }
    return {"buffer_min": buffer_min, "minutes_earlier_than_usual": early_min,
            "sleep_debt_min": round(debt), "note": note, "caffeine": caffeine}


def wake_plan(repo) -> dict:
    """The unified smart-alarm plan: the gym-aware effective wake time + the smart-wake window
    and silent escalation ladder, plus the live wake-action if the daemon is mid-wake. This is
    where the gym advisor and the smart alarm meet — GO moves the alarm earlier."""
    from sleepctl.controller.wake_orchestrator import WakeConfig
    cfg = _get_gym_config(repo)
    adv = gym_advice(repo)
    wc = WakeConfig.from_tunables(CFG.tunables)
    normal = adv.get("normal_wake_time")
    effective = (adv.get("early_wake_time") if adv.get("recommend") == "go"
                 and adv.get("early_wake_time") else normal)
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    extra = rt.get("extra") or {}
    live = extra.get("wake_action")
    # Prefer the per-night window the daemon actually chose (context-adaptive); else the default.
    chosen_window = ((extra.get("wake") or {}).get("window_min")) or wc.window_min
    hue = _get_hue_config(repo)
    return {
        "gym_enabled": cfg.enabled,
        "recommend": adv.get("recommend"),
        "normal_wake": normal,
        "effective_wake": effective,
        "moved_earlier": bool(effective and normal and effective != normal),
        "smart_window_min": chosen_window,
        "thermal_dawn_min": wc.thermal_dawn_min,
        "silent_only": wc.silent_only,
        "vibration_ladder": [wc.gentle_vibration, wc.strong_vibration, wc.max_vibration],
        "headline": adv.get("headline") if cfg.enabled else None,
        "live": live,
        # Hue lights ride the same wake logic: a sunrise ramp through the dawn window + a bright
        # therapy lamp that snaps on at the wake moment (keyed off the orchestrator's should_wake).
        "dawn_light": {
            "enabled": bool(hue["enabled"]),
            "sunrise": bool(hue["enabled"] and hue["target_ids"]),
            "therapy": bool(hue["enabled"] and hue["therapy_ids"]),
            "dawn_ramp_min": wc.thermal_dawn_min,
            "post_wake_hold_min": wc.post_wake_light_min,   # bright dose held this long past wake
        },
        # Opt-in post-wake cool snap: surfaced as an available option but NOT yet active (the
        # cooling maneuver isn't wired). `active` stays False until implemented even if enabled.
        "cold_snap": {
            "available": True,
            "enabled": bool(wc.cold_snap_enabled),
            "active": False,
            "note": "Planned: a brief cool drop right after wake to shake off sleepiness "
                    "(suits a hot sleeper). Not wired up yet — toggle is a placeholder.",
        },
        # Post-wake readiness: inertia buffer + caffeine timing, grounded in the literature.
        "readiness": wake_readiness(repo, normal, effective),
        "learned": wake_tuning_view(repo),    # personalized window + lift bar from your grogginess
    }


def learning_phases(repo) -> dict:
    """The unified picture of what the controller has learned, per sleep PHASE
    (onset / maintenance / wake), so the user can watch all three converge over months.

    Each phase reports its learned value, whether it's personalized yet, the nights of data, and a
    plain-language rationale — and the thermal learners are reported per night-MODE (normal vs short
    vs recovery) since the optimum differs by constraint."""
    from sleepctl.config import AppConfig
    from sleepctl.learning.onset_tuning import learn_onset, onset_records
    from sleepctl.learning.settle import learn_settle_nudge
    from sleepctl.learning.thermal_wake import learn_thermal_wake, thermal_wake_records
    from sleepctl.learning.wake_tuning import learn_wake_tuning, wake_tuning_records
    cfg = AppConfig.default()
    t = cfg.tunables
    modes = ["normal", "constrained", "recovery"]

    onset_recs = onset_records(repo)
    wake_recs = wake_tuning_records(repo)
    thermal_recs = thermal_wake_records(repo)

    def per_mode(learn_fn, recs, **kw):
        out = {"pooled": learn_fn(recs, **kw).to_dict()}
        for m in modes:
            out[m] = learn_fn(recs, mode=m, **kw).to_dict()
        return out

    settle = learn_settle_nudge(repo, cfg)
    try:
        eff = repo.precool_efficacy() or {}
        precool_n = sum(int(v.get("n", 0) or 0) for v in eff.values())
    except Exception:
        precool_n = 0

    # Architecture-steering learners (in-night): the deepen + lighten causal response policies, and
    # the personalized awakening-precursor trajectory that drives earlier pre-emption.
    from sleepctl.learning.deepening import (
        deepening_records, learn_deepening, lightening_records, learn_lightening)
    from sleepctl.learning.wake_causation import awakening_precursor_profile, wake_causation_audit
    # Read once: every per-mode policy is learned from the same rows (the learner only filters).
    deepen_recs = deepening_records(repo)
    deepen_pol = {"pooled": learn_deepening(deepen_recs).to_dict()}
    for m in modes:
        deepen_pol[m] = learn_deepening(deepen_recs, mode=m).to_dict()
    lighten_pol = learn_lightening(lightening_records(repo)).to_dict()
    precursor = awakening_precursor_profile(repo)
    wake_audit = wake_causation_audit(repo)

    return {
        "onset": {
            "label": "Going to sleep",
            "knob": "induction warmth",
            "per_mode": per_mode(learn_onset, onset_recs, base_f=t.onset_warm_nudge_f),
            "n": len(onset_recs),
        },
        "maintenance": {
            "label": "Staying asleep",
            "knob": "settle nudge + pre-cool",
            "settle_nudge_f": round(settle, 2),
            "settle_direction": ("cooler" if settle < 0 else "warmer" if settle > 0 else "neutral"),
            "precool_events": precool_n,
            "is_personalized": bool(precool_n >= 6),
            # the learned trajectory that PREDICTS your awakenings (drives earlier pre-emption)
            "awakening_precursors": precursor,
            # the failure-mode audit: which adjustments wake you, base-rate-controlled
            "wake_causation_audit": wake_audit,
        },
        "architecture": {
            "label": "Right depth (in-night steering)",
            "knob": "deepen / lighten thermal nudge",
            # does cool-to-deepen actually move YOUR architecture, learned via the n-of-1 control?
            "deepening": deepen_pol,
            "lightening": lighten_pol,
        },
        "wake": {
            "label": "Waking up",
            "knob": "window + lift bar + wake ramp",
            "window_per_mode": per_mode(learn_wake_tuning, wake_recs,
                                        base_window=t.wake_window_min),
            "thermal_per_mode": per_mode(learn_thermal_wake, thermal_recs,
                                         base_f=t.wake_ramp_temp_f),
            "n": len(wake_recs),
        },
    }


def bcg_should_record(repo) -> dict:
    """Whether the phone should be recording right now, driven by the Pod's bed presence (so an
    optional iOS Shortcuts automation can poll this and start/stop Sensor Logger on bed-in/out).

    record=True while the Pod senses you in bed (or presence is unknown but the daemon is live
    and powered — fail-open so we never miss data); False once you've left the bed."""
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    extra = rt.get("extra") or {}
    presence = extra.get("bed_presence")
    powered = bool(extra.get("power_on", True)) and not rt.get("stale", True)
    if presence is True:
        record = True
    elif presence is False:
        record = False
    else:  # unknown presence: record while the daemon is live + powered
        record = powered
    return {"record": bool(record), "presence": presence,
            "daemon_alive": rt.get("daemon_alive", False), "stale": rt.get("stale", True)}


# A batch is normally ~1s of phone accel at 50Hz (~50 samples); this is a generous ceiling
# (~400s at 50Hz) that still rejects a malicious/misbehaving client trying to hand us an
# unbounded array (memory blowup / worker stall). Mirrored by the ``Field(max_length=...)``
# caps on ``BCGBody`` in ``app/main.py`` -- kept here too since ``ingest_bcg`` can in principle
# be called with a raw dict that never passed through that model.
BCG_MAX_SAMPLES = 20_000


def _finite_or_none(x):
    """``x`` if it's a real (non-NaN/Inf) number, else ``None`` -- so a corrupt/adversarial
    non-finite value can never reach a persisted column (sensor_samples / live_sensor)."""
    try:
        return x if x is not None and math.isfinite(x) else None
    except TypeError:
        return None


def _rmssd(rr_ms: list) -> "float | None":
    """RMSSD (ms) — root-mean-square of successive RR-interval differences, the standard
    short-window HRV metric. Needs ≥2 usable intervals; returns None otherwise / if non-finite."""
    clean = [float(x) for x in rr_ms
             if isinstance(x, (int, float)) and math.isfinite(x) and 250.0 <= float(x) <= 2000.0]
    if len(clean) < 2:
        return None
    diffs = [clean[i + 1] - clean[i] for i in range(len(clean) - 1)]
    val = math.sqrt(sum(d * d for d in diffs) / len(diffs))
    return val if math.isfinite(val) else None


# HRV window. Short-term RMSSD is conventionally read over minutes, not seconds; the standard
# short recording is 5 min, and ~2 min is the usual floor for a stable ultra-short estimate.
# 3 min balances stability against tracking a real physiological change during the night.
HRV_WINDOW_MINUTES = 3.0
HRV_WINDOW_MIN_INTERVALS = 20   # below this the estimate is still noise; keep the batch value


def _windowed_respiration(conn, source: str = "verity",
                          minutes: float = 2.0) -> "float | None":
    """RSA-derived breaths/min over the last ``minutes`` of persisted RR intervals, or None.

    2 minutes is the measured optimum, not a guess: sweeping 2/3/5/10/15/30-min windows over a
    real uninterrupted sleep stretch gave medians 14.0/13.0/13.0/13.0/14.0/14.0 brpm with the
    TIGHTEST spread and the best peak concentration at 2 min (IQR 2.0, conc 0.56). Shorter than
    that and the respiratory peak is not resolvable; longer and genuine physiological drift
    widens it without improving the estimate.

    Best-effort and quality-gated inside ``respiration.estimate`` -- any read failure or an
    unconvincing spectrum degrades to None, never raises, on the real-time ingest path.
    """
    try:
        from sleepctl.controller import respiration
        pairs = bridge.recent_rr_intervals(conn, minutes=minutes)
    except Exception:
        return None
    if not pairs:
        return None
    try:
        est = respiration.estimate([rr for _ts, rr in pairs])
    except Exception:
        return None
    return est.breaths_per_min if est is not None else None


def _windowed_respiration_estimate(conn, source: str = "verity", minutes: float = 2.0):
    """The full RSA estimate (rate + spectral concentration) over the last ``minutes``, or None.
    Same window and gates as ``_windowed_respiration``; the concentration is what lets the
    fused breathing rate weigh this estimate against the accelerometer's."""
    try:
        from sleepctl.controller import respiration
        pairs = bridge.recent_rr_intervals(conn, minutes=minutes)
        if not pairs:
            return None
        return respiration.estimate([rr for _ts, rr in pairs])
    except Exception:
        return None


def _windowed_rmssd(conn, source: str = "verity",
                    minutes: float = HRV_WINDOW_MINUTES) -> "float | None":
    """RMSSD over the last ``minutes`` of PERSISTED RR intervals, not just the current POST batch.

    Returns None when the window is too sparse to beat the batch estimate (a fresh connection, a
    gap, or the armband just went on), so the caller keeps the per-batch value rather than
    publishing something worse. Best-effort: any read failure degrades to None, never raises --
    this sits on the real-time ingest path.

    Successive differences are taken only WITHIN the window's ordered series; a gap in the middle
    (dropped BLE frames) inflates one difference, which the plausibility filter in ``_rmssd``
    does not catch, so keep the window short enough that a long dropout ages out quickly.
    """
    try:
        pairs = bridge.recent_rr_intervals(conn, minutes=minutes)
    except Exception:
        return None
    if not pairs:
        return None
    try:
        series = [rr for _ts, rr in pairs]
    except Exception:
        return None
    if len(series) < HRV_WINDOW_MIN_INTERVALS:
        return None
    return _finite_or_none(_rmssd(series))


# ---------------------------------------------------- Verity Sense data-quality guards
# Two behaviours documented in Polar's official Verity Sense documentation will silently corrupt
# both the live controller and the personal-model training data we accumulate from this sensor:
#
#  1. "If movement is detected, the heart rate is fixed to the last reliable value." The device
#     FREEZES HR during movement rather than reporting bad data. A frozen HR has near-zero
#     variability, and low HR variability is itself a strong SLEEP signal to our stager -- so
#     movement (i.e. likely wakefulness) can masquerade as deep sleep. This is the more dangerous
#     of the two failure modes, because it looks like clean, good data.
#  2. "Skin contact detection is very unreliable... it might be possible for the device to output
#     a heart rate that is not 0 even when the device is not worn." So the device's own
#     skin-contact bit cannot be trusted; a Verity sitting on a nightstand can emit a
#     plausible-looking HR that would otherwise be ingested as if it were the user's physiology.
#
# Also documented: with PPI streaming enabled, HR updates only every ~5s, and the FIRST PPI batch
# can take ~25s to arrive. So "HR unchanged for a few seconds" is completely NORMAL and must NOT
# trip the frozen-HR guard.

# How long the SAME hr value may repeat before it's suspicious. Comfortably above the documented
# ~5s PPI-mode HR cadence (and the ~25s first-batch delay only ever affects one single value, not
# a repeating run) so normal streaming never trips this, while still catching a freeze well within
# a minute of it starting.
HR_FROZEN_MIN_DURATION_S = 20.0

# Actigraphy PIM (movement energy; same units as scripts/reduce_motion_activity.py) at/above this
# is treated as "moving" for the frozen-HR check. Deliberately coarse -- this only needs to tell
# "clearly moving" from "essentially still", not finely grade activity level.
#
# Below it, PIM at/under STILLNESS_PIM_FLOOR is "essentially motionless" for the not-worn
# stillness check -- set BELOW MOVEMENT_PIM_THRESHOLD so a settled sleeper's residual
# micro-movement is never mistaken for "not worn".
#
# Both live in bridge.py, which also maps these two anchors onto the controller's 0..1 movement
# index (see bridge.actigraphy_movement_index). Imported rather than redefined so the quality
# guards here and that conversion can never drift apart.
MOVEMENT_PIM_THRESHOLD = bridge.MOVEMENT_PIM_THRESHOLD
STILLNESS_PIM_FLOOR = bridge.STILLNESS_PIM_FLOOR

# How long stillness (+ absent/implausible RR) must persist before suspecting the device is off
# the body. Deliberately long: a genuinely motionless deep-sleep stretch is completely normal and
# common, and NOT_WORN gates whether training data gets discarded, so this errs conservative (see
# the false-negative note below) rather than flagping every quiet stretch of sleep.
NOT_WORN_MIN_DURATION_S = 300.0

# A real human at rest always has SOME beat-to-beat variability. RMSSD this low is far more
# consistent with a sensor reading electrical/optical noise off a bare, unworn window than with an
# actual sleeping pulse.
RMSSD_IMPLAUSIBLY_LOW_MS = 2.0

# ...and the SAME failure has an upper tail, which is what an unworn band actually does in
# practice. A Verity sitting on its charger keeps emitting RR intervals derived from optical
# noise: they are "present" and nowhere near the floor above, so the low-RMSSD corroboration
# never fires and 6 hours of charger noise sailed through as usable. Measured on 2026-08-05
# (band confirmed on the charger 07:00-13:00 local) the two populations are cleanly disjoint:
#
#     worn, asleep   RMSSD median  21.2 ms, range  12.2 - 136.2
#     on the charger RMSSD median 236.9 ms, range 184.0 - 335.8
#
# Nothing near 200 ms is a physiological resting RMSSD -- even high-HRV endurance athletes sit
# far below it -- so this ceiling is set in the empty gap between the two, closer to the observed
# worn maximum than to the charger minimum so it stays conservative about discarding real data.
RMSSD_IMPLAUSIBLY_HIGH_MS = 160.0

# ...and a heart rate that cannot coexist with that stillness. On 2026-09-22 the band sat on
# its charger from ~09:40 with its accelerometer motionless (PIM ~0.39, orientation unchanged
# to three decimals) while the optical sensor reported 100-140 bpm. Its beat intervals passed
# through artifact cleaning at an RMSSD of 33-145 ms -- INSIDE the physiological range -- so
# the RMSSD ceiling above never fired and two-plus hours of charger noise were stored and shown
# as the user's heart rate. A body that has not moved for five minutes is not running at
# 105 bpm: that night the sleeping median was 78.
STILL_HR_IMPLAUSIBLY_HIGH_BPM = 105.0

# ...and without stillness at all. 2026-09-22 19:30-20:50 the band was on its charger and the
# guards above let it through: whatever the accelerometer reported did not read as five minutes
# of dead stillness, so none of the stillness-gated tests ran, and HR 72-151 bpm with a
# windowed RMSSD of 207-303 ms was stored as the user's heart rate. A windowed RMSSD that
# high is not a human in any state: worn and asleep it has never exceeded 136 ms here, and
# the two charger episodes measured sit at 184-335 ms. Set just under the charger minimum and
# well above anything worn, so it holds even while "moving" -- and the window, not one 2-second
# batch, is what it judges.
WINDOW_RMSSD_NEVER_HUMAN_MS = 180.0


def _parse_epoch(ts) -> "float | None":
    """``ts`` (an epoch-seconds number or an ISO8601 string) -> epoch seconds, or None if
    unparseable. Tolerant so a malformed history entry can't crash the quality check."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts) if math.isfinite(ts) else None
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except Exception:
        return None


def _frozen_run_start(hr: float, history: list) -> "float | None":
    """Walk ``history`` (oldest -> newest, NOT including the current sample) backward from the
    newest entry, accumulating a contiguous run of samples whose hr matches ``hr``. Returns the
    epoch-seconds timestamp of the OLDEST sample in that unbroken run, or None if the very last
    history entry doesn't already match (i.e. there is no run at all)."""
    run_start = None
    for entry in reversed(history):
        h = entry.get("hr")
        t = _parse_epoch(entry.get("ts"))
        if h is None or t is None or abs(float(h) - float(hr)) > 0.5:
            break
        run_start = t
    return run_start


def _stillness_run_start(history: list) -> "float | None":
    """Mirror of ``_frozen_run_start`` for actigraphy PIM: the epoch-seconds start of the newest
    unbroken run of history entries with PIM at/below ``STILLNESS_PIM_FLOOR``, or None."""
    run_start = None
    for entry in reversed(history):
        p = entry.get("pim")
        t = _parse_epoch(entry.get("ts"))
        if p is None or t is None or float(p) > STILLNESS_PIM_FLOOR:
            break
        run_start = t
    return run_start


def assess_cardiac_quality(hr, rr: list | None, acc: dict | None, history: list,
                           now: float | None = None, *, recent_rr_n: int | None = None,
                           window_rmssd: float | None = None,
                           ppi_expected: bool | None = None) -> dict:
    """Pure, deterministic Verity Sense data-quality guard -- see the module comments above the
    threshold constants for the documented Polar behaviours this defends against.

    Args:
      hr: the current batch's heart rate (bpm), or None.
      rr: the current batch's RR intervals (ms), or None/[].
      acc: the current batch's actigraphy block (``{"pim":..,...}``), or None.
      history: recent PRIOR samples for this same source, OLDEST -> NEWEST, as dicts
        ``{"ts": epoch_seconds|ISO8601 str, "hr": bpm|None, "pim": PIM|None}``. Does NOT include
        the current sample. ``[]`` is always safe -- no flag can fire without at least one prior
        sample corroborating a sustained run.
      now: epoch seconds for "the current sample's time"; defaults to the real current time.
      recent_rr_n: beat intervals persisted for this source over the last
        ``NOT_WORN_MIN_DURATION_S``. When given, "no RR" means none for that whole span rather
        than none in this 2-second batch -- PPI frames arrive every few seconds, so most batches
        of a perfectly worn, sleeping band carry no intervals at all.
      window_rmssd: RMSSD over the persisted window (``_windowed_rmssd``). Preferred over the
        batch's own two or three intervals, where one artefact swings RMSSD past either bound.
      ppi_expected: whether beat intervals SHOULD be arriving (``_ppi_expected``). False means
        the band is streaming without PPI (the forwarder's "ACC ok, PPI refused -> generic HR
        service" mode), where absent RR is the normal state of a worn band and so is no
        evidence of anything. None (unknown) keeps the old behaviour.

    Returns ``{"hr_frozen": bool, "not_worn": bool, "usable": bool, "reason": str}``. No hidden
    global state -- same inputs always produce the same output, so this is trivially unit-testable
    independent of the DB/ingest path.
    """
    now_ts = float(now) if now is not None else datetime.now(timezone.utc).timestamp()
    pim = None
    if isinstance(acc, dict):
        try:
            pim = float(acc.get("pim"))
        except (TypeError, ValueError):
            pim = None
        else:
            if not math.isfinite(pim):
                pim = None

    reasons = []

    # ---- hr_frozen: repeated HR value spanning > threshold, WHILE moving. Both conditions
    # required -- see the docstring above: repeating HR alone is normal resting HR (or normal PPI
    # cadence), and movement alone (with fresh HR) is normal wakeful activity.
    hr_frozen = False
    if hr is not None and pim is not None and pim >= MOVEMENT_PIM_THRESHOLD:
        run_start = _frozen_run_start(hr, history)
        if run_start is not None:
            duration = now_ts - run_start
            if duration >= HR_FROZEN_MIN_DURATION_S:
                hr_frozen = True
                reasons.append(
                    f"hr stuck at {hr:g} bpm for ~{duration:.0f}s while moving "
                    f"(pim={pim:g} >= {MOVEMENT_PIM_THRESHOLD:g}) -- Verity freezes HR on motion")

    # ---- not_worn: dead-flat actigraphy for a SUSTAINED period AND (no RR or implausibly low
    # RR variability). Conservative by design: we would rather MISS a genuinely off-body reading
    # (false negative) than wrongly discard real, motionless deep-sleep training data (false
    # positive) -- hence requiring BOTH a long stillness run and corroborating absent/flat RR,
    # not actigraphy stillness alone (which, by itself, describes ordinary deep sleep).
    not_worn = False
    if window_rmssd is not None and window_rmssd > WINDOW_RMSSD_NEVER_HUMAN_MS:
        not_worn = True
        reasons.append(f"windowed RMSSD {window_rmssd:.0f}ms is not a human heartbeat "
                       f"(> {WINDOW_RMSSD_NEVER_HUMAN_MS:g}ms) -- device likely not worn")
    elif pim is not None and pim <= STILLNESS_PIM_FLOOR:
        still_start = _stillness_run_start(history)
        # the current sample extends the run even if it's the first still reading seen
        run_start = still_start if still_start is not None else now_ts
        duration = now_ts - run_start
        if duration >= NOT_WORN_MIN_DURATION_S:
            rmssd = (window_rmssd if window_rmssd is not None
                     else (_rmssd(rr) if rr else None))
            no_rr = (not rr and (recent_rr_n is None or int(recent_rr_n) <= 0)
                     and ppi_expected is not False)
            implausible_rr = rmssd is not None and rmssd < RMSSD_IMPLAUSIBLY_LOW_MS
            implausible_high = rmssd is not None and rmssd > RMSSD_IMPLAUSIBLY_HIGH_MS
            racing_still = hr is not None and float(hr) >= STILL_HR_IMPLAUSIBLY_HIGH_BPM
            if no_rr or implausible_rr or implausible_high or racing_still:
                not_worn = True
                if no_rr:
                    rr_note = "no RR intervals"
                elif implausible_rr:
                    rr_note = f"RMSSD {rmssd:.1f}ms implausibly low"
                elif implausible_high:
                    rr_note = f"RMSSD {rmssd:.1f}ms implausibly high"
                else:
                    rr_note = f"heart rate {float(hr):.0f} bpm on a motionless band"
                reasons.append(
                    f"actigraphy flat for ~{duration:.0f}s (pim={pim:g} <= "
                    f"{STILLNESS_PIM_FLOOR:g}) with {rr_note} -- device likely not worn")

    return {
        "hr_frozen": hr_frozen,
        "not_worn": not_worn,
        "usable": not (hr_frozen or not_worn),
        "reason": "; ".join(reasons) if reasons else "ok",
    }


#: RR seen this recently means the band IS delivering beat intervals, whatever the link said.
PPI_RECENT_RR_S = 60 * 60.0


def _ppi_expected(repo, source: str) -> bool:
    """Should beat intervals be arriving from this band right now?

    Never for the Apple Watch: its stream carries no beat intervals (its wrist heartbeat
    windows come every few minutes, by design), and watchOS stops reporting heart rate itself
    when the Watch is off the wrist. "No RR + still" blanked a sleeping wearer's heart rate as
    "not worn" (2026-12-15 audit).

    True when the forwarder's link report lists a PPI stream, or when any RR interval landed
    in the last ``PPI_RECENT_RR_S``. Otherwise the band is streaming heart rate without PPI --
    the forwarder's fallback when the PMD PPI start is refused -- and "no RR" is simply what a
    worn, sleeping band looks like in that mode, not a sign it is off the arm. Never raises
    (an unreadable answer is True: the old, stricter behaviour)."""
    if str(source) == "apple_watch":
        return False
    try:
        for key in (f"{_WEARABLE_LINK_KEY}:{source}", _WEARABLE_LINK_KEY):
            rec = _kv_get_json(repo, key)
            if isinstance(rec, dict) and rec.get("streams") is not None:
                if any("PPI" in str(x).upper() for x in (rec.get("streams") or [])):
                    return True
                break
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=PPI_RECENT_RR_S)).isoformat()
        row = repo.conn.execute(
            "SELECT 1 FROM rr_intervals WHERE ts >= ? LIMIT 1", (cutoff,)).fetchone()
        return row is not None
    except Exception:
        return True


#: settings_kv key holding the wearable's last reported battery percent.
_WEARABLE_BATTERY_KEY = "wearable_battery"

#: At/below this percent the band is unlikely to survive a full night (~20 h streaming full).
WEARABLE_BATTERY_LOW_PCT = 40


#: --- wearable link state -> a push the user can actually see ---------------------------------
#: On 2026-09-05 the user put the band on, said "about to go to bed", and went to sleep. The
#: forwarder had been failing to connect for two hours and kept failing all night; the night
#: recorded nothing. Everything that knew this -- the forwarder log, the health page -- lived on
#: a box the user does not look at before bed. The one channel that reaches them in bed is a
#: push to the phone, so the link state now produces one: a confirmation when the band connects
#: (naming which streams came up, because "HR only, no accelerometer" is a different night from
#: "ACC + PPI"), and a loss alert when a band that WAS streaming drops during the evening or the
#: night. Both are rate-limited so a flapping link cannot page every 25 seconds.
_WEARABLE_LINK_KEY = "wearable_link"
_WEARABLE_LINK_REASSERT_S = 15 * 60   # a same-state "connected" inside this window is a refresh
_WEARABLE_LINK_PUSH_KEY = "wearable_link_last_push"
_WEARABLE_LINK_PUSH_MIN_GAP_S = 30 * 60
#: A "lost" only matters if the band was streaming recently -- taking it off at lunch is not
#: an outage. Longer than a normal reconnect cycle, shorter than a deliberate removal.
_WEARABLE_LINK_LOSS_RECENT_S = 15 * 60


def _record_wearable_link(repo, state: str, streams: list, source: str = "verity") -> None:
    """Store the link state and page the user when it is worth their attention. Never raises."""
    now = datetime.now(timezone.utc)
    try:
        prev = _kv_get_json(repo, _WEARABLE_LINK_KEY) or {}
        rec = {"state": state, "streams": list(streams), "ts": now.isoformat(), "source": source}
        _kv_set_json(repo, _WEARABLE_LINK_KEY, rec)
        # ...and PER RECEIVER, so two radios sharing the band (Windows box + bedside Pi) are
        # each visible and the API can referee which one holds the PMD streams.
        _kv_set_json(repo, f"{_WEARABLE_LINK_KEY}:{source}", rec)
    except Exception:
        prev = {}
    # The forwarder re-asserts "connected" every couple of minutes so a post lost to an API
    # restart is not lost for the night. A repeat of the same state and streams is a refresh of
    # the timestamp above, not a new link event and not another notification.
    if state == "connected" and prev.get("state") == "connected" \
            and list(prev.get("streams") or []) == list(streams):
        try:
            age = (now - datetime.fromisoformat(str(prev.get("ts")))).total_seconds()
        except Exception:
            age = None
        if age is not None and 0 <= age <= _WEARABLE_LINK_REASSERT_S:
            return
    try:
        repo.log_event("sensor", "info", f"wearable_link_{state}",
                       f"wearable link {state}" + (f" ({', '.join(streams)})" if streams else ""),
                       {"streams": list(streams)})
    except Exception:
        pass

    if state in ("charging", "off_arm"):
        return          # logged above; the daemon reads it to end the session, nothing to page
    try:
        from app import armband_backup
        if armband_backup.standing_by(repo):
            return      # the backup coming and going while the Watch reads you is not news
    except Exception:
        pass
    if state == "connected":
        title = "Armband connected"
        names = [str(x) for x in streams]
        has_acc = any("ACC" in n.upper() for n in names)
        has_ppi = any("PPI" in n.upper() for n in names)
        if has_acc and has_ppi:
            body = "Streaming heart rate, beat-to-beat intervals and movement. You're good."
        elif has_acc or has_ppi:
            missing = "movement (accelerometer)" if not has_acc else "beat-to-beat intervals"
            body = f"Streaming, but WITHOUT {missing} -- a power-cycle usually brings it back."
        else:
            body = ("Heart rate only -- no accelerometer, so wake detection is running blind "
                    "tonight. Hold the button until it re-advertises to get the full stream.")
        _push_wearable_link(repo, "connected", title, body, now)
        return

    # LOST: only page when it was actually streaming a moment ago, and only when losing it
    # costs a night -- the evening run-up or the night itself.
    try:
        prev_ts = datetime.fromisoformat(str(prev.get("ts")))
        was_live = (prev.get("state") == "connected"
                    and (now - prev_ts).total_seconds() <= _WEARABLE_LINK_LOSS_RECENT_S)
    except Exception:
        was_live = False
    if not was_live:
        return
    if not (_prebed_window(now) or _in_night_window(now)):
        return
    _push_wearable_link(
        repo, "lost", "Armband dropped",
        f"The band stopped streaming at {now.astimezone().strftime('%H:%M')} -- nothing is "
        f"recording. Hold its button until it re-advertises; if it keeps dropping, make sure "
        f"the Polar app isn't connected to it.", now)


def note_watch_worn(repo, worn: bool, source: str = "apple_watch") -> bool:
    """The Apple Watch's own word on whether it is on the wrist (``worn`` in each /watch/ingest
    window; ios/Shared/NightCoverage.swift ``WristCheck``: no heart rate for 10 min and nothing
    moved). Kept in the Watch's OWN link record only (``wearable_link:<source>``), read back by
    ``bridge.read_wearable_off_arm(..., source=...)`` in ``ingest_hr``: its windows are stored as
    not worn, so a Watch lying on the nightstand is not read as a sleeper lying deeply still.

    Deliberately NOT the shared record the daemon reads to end a session on a band's charger
    report: the phone relaunches the Watch app every 10 min on a night without it, and a Watch
    on its charger at bedtime would then have ended the night. Returns True when the state
    changed. Never raises."""
    key = f"{_WEARABLE_LINK_KEY}:{source}"
    try:
        prev = _kv_get_json(repo, key) or {}
        now = datetime.now(timezone.utc)
        was_off = prev.get("state") in ("charging", "off_arm")
        if worn:
            if not was_off:
                return False
            _kv_set_json(repo, key, {"state": "connected", "streams": list(prev.get("streams") or []),
                                     "ts": now.isoformat(), "source": source})
        else:
            _kv_set_json(repo, key, {"state": "off_arm", "streams": [], "ts": now.isoformat(),
                                     "source": source, "why": "watch reports it is off the wrist"})
            if was_off:
                return False            # a refresh: stays fresh while the Watch keeps saying so
        try:
            code = "watch_on_wrist" if worn else "watch_off_wrist"
            repo.log_event("sensor", "info", code,
                           "Apple Watch back on the wrist" if worn
                           else "Apple Watch off the wrist (no heart rate, nothing moving)", {})
        except Exception:
            pass
        return True
    except Exception:
        return False


def note_watch_problem(repo, note: str) -> None:
    """The Watch says why it is not recording: kept for the health report and the log."""
    text = " ".join(str(note).split())[:200]
    try:
        _kv_set_json(repo, "watch_problem", {"note": text,
                                             "at": datetime.now(timezone.utc).isoformat()})
        repo.log_event("sensor", "warn", "watch_not_recording",
                       f"Apple Watch is not recording: {text}", {})
    except Exception:
        pass


def _push_wearable_link(repo, kind: str, title: str, body: str, now: datetime) -> None:
    try:
        last = _kv_get_json(repo, _WEARABLE_LINK_PUSH_KEY) or {}
        last_ts = last.get(kind)
        if last_ts:
            gap = (now - datetime.fromisoformat(str(last_ts))).total_seconds()
            if gap < _WEARABLE_LINK_PUSH_MIN_GAP_S:
                return
        last[kind] = now.isoformat()
        _kv_set_json(repo, _WEARABLE_LINK_PUSH_KEY, last)
        _phone_push(repo, title, body, tag=f"sleepctl-wearable-{kind}")
    except Exception:
        pass


# --------------------------------------------------------------------- wearable pipeline
#: Freshness thresholds per stage, in seconds. HR arrives every ~2 s and PPI in ~5 s batches;
#: ACC batches land every few seconds; two minutes is "this stream is alive" with margin, and it
#: matches the forwarder's own stall guard.
_PIPE_FRESH_S = 120.0


def _recent_respiration_count(repo, minutes: float = 15.0) -> int:
    """How many breathing estimates the pipeline produced recently. Never raises."""
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=float(minutes))).isoformat()
        row = repo.conn.execute(
            "SELECT COUNT(*) FROM sensor_samples WHERE ts >= ? AND respiratory_rate IS NOT NULL",
            (cutoff,)).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def wearable_receivers(repo, max_age_s: float = 3600.0) -> list:
    """Every receiver that has reported a link within ``max_age_s``, newest first:
    ``[{"source", "state", "streams", "age_s"}]``. Never raises."""
    import json as _json     # services.py has no module-level json import
    out = []
    try:
        rows = repo.conn.execute(
            "SELECT key, value FROM settings_kv WHERE key LIKE ?",
            (f"{_WEARABLE_LINK_KEY}:%",)).fetchall()
    except Exception:
        return out
    now = datetime.now(timezone.utc)
    for key, value in rows:
        try:
            rec = _json.loads(value) if value else None
        except Exception:
            rec = None
        if not rec:
            continue
        try:
            age = (now - datetime.fromisoformat(str(rec.get("ts")))).total_seconds()
        except Exception:
            continue
        if age < 0 or age > max_age_s:
            continue
        out.append({"source": rec.get("source") or str(key).split(":", 1)[-1],
                    "state": rec.get("state"), "streams": list(rec.get("streams") or []),
                    "age_s": round(age, 1)})
    out.sort(key=lambda r: r["age_s"])
    return out


def wearable_stream_ages(repo) -> dict:
    """Freshness and source of each wearable stream, plus who holds the PMD channel.

    ``GET /hr/streams`` -- the referee for two receivers sharing one band. ``pmd_holder`` is
    the receiver whose most recent link report (under 5 min old) lists ACC or PPI; the
    per-stream ages say whether that holder is actually delivering. A standby receiver reads
    this before every session and every couple of minutes during one."""
    from app import bridge
    now = datetime.now(timezone.utc)

    def _age(ts):
        try:
            return round(max(0.0, (now - datetime.fromisoformat(str(ts))).total_seconds()), 1)
        except Exception:
            return None

    out: dict = {"hr": {"age_s": None, "source": None}, "ppi": {"age_s": None, "source": None},
                 "acc": {"age_s": None, "source": None}, "pmd_holder": None, "receivers": []}
    try:
        card = bridge.read_cardiac_sample(repo.conn) or {}
        if card.get("updated"):
            out["hr"] = {"age_s": _age(card.get("updated")), "source": card.get("source")}
    except Exception:
        pass
    try:
        row = repo.conn.execute(
            "SELECT ts, source FROM rr_intervals ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            out["ppi"] = {"age_s": _age(row[0]), "source": row[1]}
    except Exception:
        pass
    try:
        row = repo.conn.execute(
            "SELECT ts, source FROM actigraphy ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            out["acc"] = {"age_s": _age(row[0]), "source": row[1]}
    except Exception:
        pass
    rx = wearable_receivers(repo, max_age_s=3600.0)
    out["receivers"] = rx
    for r in rx:
        age = r.get("age_s")
        if r.get("state") == "connected" and age is not None and age <= 300 and any(
                ("ACC" in x.upper() or "PPI" in x.upper()) for x in (r.get("streams") or [])):
            out["pmd_holder"] = r["source"]
            break
    out["generated_utc"] = now.isoformat()
    return out


def wearable_pipeline(repo, run_dir: str | None = None) -> dict:
    """Is the armband connected, is it streaming, and is what it streams being USED?

    Three different questions that were being answered with one word. The health page said
    "streaming" when a socket was open; on 2026-09-07 a socket was open for sixteen hours while
    every batch was rejected and nothing downstream saw a sample. This walks the actual path:

        link  -> hr (live_cardiac) -> ppi (rr_intervals) -> acc (actigraphy) -> the controller's
        last decision, which records what the stager and the wake detector were given.

    Each stage carries its own age and an ``ok``. The verdict is the first thing that is wrong,
    in pipeline order, so the card can say WHERE it stops rather than merely THAT it stopped.
    """
    from app import bridge
    now = datetime.now(timezone.utc)

    def _age(iso):
        """Seconds since ``iso``. Aware strings are compared as-is; a NAIVE string is the
        engine's local-time convention (decisions.ts, raw_samples.ts -- see storage/schema.py)
        and is resolved against the box's own clock rather than misread as UTC."""
        try:
            t = datetime.fromisoformat(str(iso))
            if t.tzinfo is None:
                t = t.astimezone()
            return max(0.0, (now - t).total_seconds())
        except Exception:
            return None

    # ---- link (what the forwarder last told us, and what its log says now) ----------------
    link = _kv_get_json(repo, _WEARABLE_LINK_KEY) or {}
    link_age = _age(link.get("ts")) if link else None
    shape = detail = None
    if run_dir:
        try:
            from app.diagnostics import _verity_link_shape
            shape, detail = _verity_link_shape(run_dir)
        except Exception:
            shape = detail = None

    # ---- which wearable ---------------------------------------------------------------------
    # The Apple Watch (strap switched off, or the Watch sent something in the last hour) streams
    # in batches, so it is judged by the same < WATCH_LIVE_S test the phone and the Watch use,
    # and none of the band's link/charger/advertising verdicts or remedies apply to it.
    try:
        from app.diagnostics import wearable_source
        source = wearable_source(repo)["source"]
    except Exception:
        source = "verity"
    watch = source == "apple_watch"
    fresh_s = WATCH_LIVE_S if watch else _PIPE_FRESH_S
    # ...unless a band forwarder is reporting its link right now (on its charger, off the arm):
    # then it is in use after all and its own verdicts say more than "Watch idle".
    band_reporting = (str(link.get("source") or "") not in ("", "apple_watch")
                      and link_age is not None and link_age < 1200)
    try:    # a backup band on standby does not turn a quiet Watch into a band fault
        from app import armband_backup
        band_reporting = band_reporting and not armband_backup.backup_only()
    except Exception:
        pass

    # ---- hr -------------------------------------------------------------------------------
    card = bridge.read_cardiac_sample(repo.conn) or {}
    hr_age = card.get("age_seconds")
    hr_ok = hr_age is not None and hr_age < fresh_s

    # ---- ppi / rr -------------------------------------------------------------------------
    rr_age = None
    rr_recent = 0
    try:
        row = repo.conn.execute("SELECT ts FROM rr_intervals ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            rr_age = _age(row[0])
        cutoff = (now - timedelta(minutes=5)).isoformat()
        rr_recent = int(repo.conn.execute(
            "SELECT COALESCE(SUM(n), 0) FROM rr_intervals WHERE ts >= ?", (cutoff,)).fetchone()[0] or 0)
    except Exception:
        pass
    rr_ok = rr_age is not None and rr_age < _PIPE_FRESH_S

    # ---- acc ------------------------------------------------------------------------------
    acti = bridge.read_actigraphy_sample(repo.conn) or {}
    acc_age = acti.get("age_seconds")
    acc_ok = acc_age is not None and acc_age < fresh_s

    # ---- battery --------------------------------------------------------------------------
    batt = wearable_battery(repo) or {}

    # ---- used: the controller's own account of its last tick --------------------------------
    used: dict = {"decision_age_s": None, "controller_state": None, "stage_source": None,
                  "hr_source": None, "movement_source": None,
                  "hr_history_n": 0, "activity_history_n": 0, "activity_units": None,
                  "rr_history_n": 0, "rr_history_recorded": False, "respiratory_rate_conf": None,
                  "respiratory_source": None, "autonomic": False}
    try:
        row = repo.conn.execute(
            "SELECT ts, state, log_payload FROM decisions ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            used["decision_age_s"] = _age(row[0])
            used["controller_state"] = row[1]
            import json as _json     # services.py has no module-level json import; the bare
            pl = _json.loads(row[2]) if row[2] else {}   # name raised NameError into the except
            used["stage_source"] = pl.get("stage_source")
            wi = pl.get("wearable_inputs") or {}
            used["hr_history_n"] = int(wi.get("hr_history_n") or 0)
            used["activity_history_n"] = int(wi.get("activity_history_n") or 0)
            used["activity_units"] = wi.get("activity_units")
            used["rr_history_n"] = int(wi.get("rr_history_n") or 0)
            used["rr_history_recorded"] = "rr_history_n" in wi
            used["respiratory_rate_conf"] = pl.get("respiratory_rate_conf")
            used["respiratory_source"] = pl.get("respiratory_rate_source")
            used["autonomic"] = bool(pl.get("stage_autonomic"))
    except Exception:
        pass
    try:
        fused = bridge.read_fused_sensor(repo.conn) or {}
        used["hr_source"] = fused.get("hr_source")
        used["movement_source"] = fused.get("movement_source")
    except Exception:
        pass
    ticking = used["decision_age_s"] is not None and used["decision_age_s"] < 180.0
    in_session = str(used["controller_state"] or "").lower() not in ("", "idle", "none")

    # What SHOULD be true if each live stream were consumed. Only judged while the controller is
    # ticking inside a session -- an idle daytime tick legitimately uses nothing.
    checks = []
    if ticking and in_session:
        if hr_ok:
            checks.append(("stager_hr", used["hr_history_n"] > 0,
                           f"stager received {used['hr_history_n']} dense HR samples"
                           if used["hr_history_n"] else "HR is landing but the stager got none"))
            checks.append(("fusion_hr", used["hr_source"] not in (None, "phone"),
                           f"controller HR source: {used['hr_source']}"))
        if acc_ok:
            checks.append(("wake_detector_acc", used["activity_units"] == "counts",
                           "accelerometer counts reach the wake detector"
                           if used["activity_units"] == "counts"
                           else f"ACC is landing but the controller has units={used['activity_units']!r}"
                                " -- the actigraphy wake detector is OFF"))
        if rr_ok:
            checks.append(("hrv", card.get("hrv") is not None,
                           "beat-to-beat intervals produce HRV" if card.get("hrv") is not None
                           else "PPI is landing but no HRV is being computed"))
            # HRV alone does not prove the beat series REACHED the stager: the windowed RMSSD
            # is computed at ingest, while the autonomic rescorer (REM vs deep from RMSSD and
            # LF/HF) reads frame.rr_history. Starve that and every other signal still looks
            # healthy while a whole staging channel silently never runs.
            # Only judge this when the RUNNING build records it. Straight after a deploy the
            # newest decision was written by the previous build, whose payload has no such key,
            # and reading that absence as zero reported a healthy pipeline as broken for one
            # snapshot (2026-09-20 00:42, green again at 00:45).
            if used["rr_history_recorded"]:
                n_rr = used["rr_history_n"]
                checks.append(("autonomic_rr", n_rr > 0,
                               f"{n_rr} beat intervals reached the stage estimator"
                               if n_rr else "PPI is landing but no beat intervals reach the "
                                            "estimator -- the autonomic REM/deep rescorer cannot run"))
            # Breathing, fused from the same beats (RSA) and the accelerometer. It feeds two of
            # the seven sleep-onset signals and the respiration-irregularity wake precursor.
            # Judged over a WINDOW, not one tick: a per-tick gap is normal (movement, weak RSA --
            # 262 of 1970 ticks carried a rate on 2026-09-18), so a single empty tick is not a
            # fault, and only a window with nothing at all in it is.
            n_resp = _recent_respiration_count(repo, minutes=15.0)
            conf = used["respiratory_rate_conf"]
            detail = (f"{n_resp} breathing estimate(s) in the last 15 min"
                      + (f"; latest confidence {conf}, source "
                         f"{used['respiratory_source'] or 'unknown'}" if conf is not None
                         else "; none on the latest tick, which is normal between estimates"))
            checks.append(("respiration", n_resp > 0, detail if n_resp else
                           "no breathing rate in the last 15 min -- the two respiration onset "
                           "signals and the irregularity precursor are off"))
    used["checks"] = [{"id": i, "ok": bool(ok), "detail": d} for i, ok, d in checks]
    used["ticking"] = ticking
    used["in_session"] = in_session

    # ---- verdict, in pipeline order ---------------------------------------------------------
    streams = [n for n, ok in (("HR", hr_ok), ("PPI", rr_ok), ("ACC", acc_ok)) if ok]
    # Without a strap the Watch is the wearable: heart rate and movement are its whole live
    # stream (its beats come as wrist windows every few minutes, not as a PPI stream), so a
    # missing PPI is not a fault and "power-cycle the band" is not the remedy.
    try:
        from app.diagnostics import strap_enabled
        strap = strap_enabled()
    except Exception:
        strap = True
    expected = ("HR", "PPI", "ACC") if (strap and not watch) else ("HR", "ACC")
    if hr_ok or rr_ok or acc_ok:
        if all(n in streams for n in expected):
            verdict, headline = "streaming_full", (
                "Streaming heart rate, intervals and movement" if (strap and not watch)
                else "Streaming heart rate and movement from the Watch")
        else:
            missing = [n for n in expected if n not in streams]
            verdict = "streaming_partial"
            headline = f"Streaming {' + '.join(streams)} -- no {' / '.join(missing)}"
        bad = [c for c in used["checks"] if not c["ok"]]
        if bad:
            verdict, headline = "streaming_unused", bad[0]["detail"]
    elif watch and not band_reporting:
        # The Watch streams only inside its overnight session. Outside a night that is the
        # normal state, not "Not connected"; inside one, the controller is steering blind.
        if ticking and in_session:
            verdict, headline = "not_connected", "The Watch is not streaming during tonight's session"
        else:
            verdict, headline = "watch_idle", "Watch idle -- its stream starts with tonight's session"
    elif link.get("state") in ("charging", "off_arm") and link_age is not None and link_age < 1200:
        verdict = "off_arm"
        headline = ("Band on its charger" if link.get("state") == "charging"
                    else "Band off the arm (not worn)")
    elif shape == "refusing":
        verdict, headline = "refusing", "Band found, but every connection times out -- something else is holding it"
    elif link.get("state") == "connected" and link_age is not None and link_age < 3600:
        verdict, headline = "connected_silent", "Linked, but no data is arriving"
    elif shape == "absent":
        verdict, headline = "absent", "Band not advertising -- off, flat, or out of range"
    else:
        verdict, headline = "not_connected", "Not connected"

    remedy = {
        "refusing": "close the Polar app (or turn the phone's Bluetooth off), then hold the band's button until it re-advertises",
        "connected_silent": "hold the band's button until it re-advertises; check it is on the wrist with skin contact",
        "absent": "power the band on (hold the button); if it is on the charger, it stays disconnected by design",
        "not_connected": "power the band on and keep it within range of the box",
        "streaming_partial": "a power-cycle usually brings the missing stream back (the PMD service is re-discovered on a fresh connect)",
        "streaming_unused": "see the failing check -- the data is arriving but the controller is not consuming it",
        # 2026-09-25: the band kept answering "in charger" (PMD code 13) for 70 h while worn,
        # until it was power-cycled with the phone's Bluetooth off. Say so, not just "put it on".
        "off_arm": ("put the band on before bed; the forwarder reconnects on its own once it is "
                    "worn. If it IS on your arm and still shows as on the charger, it is stuck in "
                    "charger mode: hold its button until it switches off, turn it back on, and "
                    "close the Polar phone app (or turn the phone's Bluetooth off) until it "
                    "streams"),
    }.get(verdict)
    if watch or not strap:
        if verdict == "streaming_partial":
            remedy = ("check the Watch is on your wrist and its overnight session is running "
                      "(\"Going to sleep\" on the Watch or the phone)")
        elif verdict == "not_connected":
            from app.diagnostics import WATCH_STREAM_REMEDY
            remedy = WATCH_STREAM_REMEDY
        elif verdict == "watch_idle":
            remedy = ("nothing to do now; at bedtime start \"Going to sleep\" on the Watch, or "
                      "the Home Base app starts the Watch stream when the night begins")

    return {
        "verdict": verdict, "headline": headline, "remedy": remedy,
        "strap": strap,
        "source": source,
        "streams": streams,
        "link": {"state": link.get("state"), "streams": link.get("streams") or [],
                 "age_s": None if link_age is None else round(link_age, 1),
                 "shape": shape, "shape_detail": detail},
        "hr": {"ok": hr_ok, "age_s": None if hr_age is None else round(hr_age, 1),
               "bpm": card.get("hr"), "hrv_ms": card.get("hrv")},
        "ppi": {"ok": rr_ok, "age_s": None if rr_age is None else round(rr_age, 1),
                "intervals_5min": rr_recent},
        "acc": {"ok": acc_ok, "age_s": None if acc_age is None else round(acc_age, 1),
                "pim": acti.get("pim"), "fs": acti.get("fs"), "n": acti.get("n")},
        "battery": {"pct": batt.get("pct"), "age_h": batt.get("age_h")},
        "used": used,
        "receivers": wearable_receivers(repo, max_age_s=3600.0),
        "generated_utc": now.isoformat(),
    }


#: Battery readings kept for the discharge-rate estimate. The band reports once per connection,
#: so this is a handful of points per day, not a time series.
_WEARABLE_BATTERY_HISTORY_KEY = "wearable_battery_history"
_WEARABLE_BATTERY_HISTORY_MAX = 40


def _append_battery_history(repo, pct: int, ts: str,
                            key: str = _WEARABLE_BATTERY_HISTORY_KEY) -> None:
    """Append one reading, oldest-first, capped. Never raises -- a telemetry nicety must not be
    able to fail an ingest that is otherwise carrying real physiology."""
    try:
        hist = _kv_get_json(repo, key) or []
        if not isinstance(hist, list):
            hist = []
        if hist and hist[-1].get("pct") == pct:
            return                                  # unchanged; nothing to learn from it
        hist.append({"pct": pct, "ts": ts})
        _kv_set_json(repo, key, hist[-_WEARABLE_BATTERY_HISTORY_MAX:])
    except Exception:
        pass


#: Measured full-charge runtime, from the night it died: 25.5 h of continuous streaming from a
#: full charge to flat on 2026-08-06. Used only until the history yields a real discharge rate.
WEARABLE_FULL_RUNTIME_H = 25.5


def wearable_runtime_left_h(repo) -> tuple:
    """``(hours_left, basis)`` -- how long the band can keep streaming, and where that came from.

    Prefers a rate MEASURED from this band's own recent readings; falls back to scaling the
    documented full-charge runtime. Returns ``(None, reason)`` when neither is available.
    """
    b = wearable_battery(repo)
    pct = (b or {}).get("pct")
    if pct is None:
        return None, "no battery reading"
    try:
        hist = _kv_get_json(repo, _WEARABLE_BATTERY_HISTORY_KEY) or []
    except Exception:
        hist = []
    # Only a MONOTONIC DECLINE measures discharge. A rise means it was charged in between, and
    # averaging across a charge would report a band that gains capacity by being worn.
    best = None
    for older, newer in zip(hist, hist[1:]):
        try:
            drop = float(older["pct"]) - float(newer["pct"])
            hrs = ((datetime.fromisoformat(newer["ts"])
                    - datetime.fromisoformat(older["ts"])).total_seconds() / 3600.0)
        except Exception:
            continue
        if drop > 0 and hrs >= 0.5:
            rate = drop / hrs                       # percent per hour
            best = rate if best is None else (0.5 * best + 0.5 * rate)
    # The band reports once per CONNECTION, and most connections happen while it is sitting
    # idle rather than streaming ACC at 52 Hz plus PPI. So a rate measured between two readings
    # is a floor on the real drain, not an estimate of it -- and taken at face value it produced
    # "100% -- about 374.5h of streaming left (measured 0.3%/h)", which is fifteen days from a
    # band that has been measured flat in 25.5.
    #
    # Both bounds are computed and the SMALLER wins. Under-promising is the right direction for
    # a device whose failure costs a night, and the reported basis says which bound applied.
    scaled = WEARABLE_FULL_RUNTIME_H * pct / 100.0
    if best and best > 0:
        measured = pct / best
        if measured <= scaled:
            return round(measured, 1), f"measured {best:.1f}%/h"
        return (round(scaled, 1),
                f"capped at the measured {WEARABLE_FULL_RUNTIME_H:.1f}h full-charge runtime; "
                f"the {best:.1f}%/h seen between readings was not measured under streaming load")
    return (round(scaled, 1),
            f"scaled from the measured {WEARABLE_FULL_RUNTIME_H:.1f}h full-charge runtime")


def wearable_battery(repo) -> dict:
    """Last reported wearable battery, as ``{"pct", "ts", "age_h", "low"}`` (empty if unknown)."""
    d = _kv_get_json(repo, _WEARABLE_BATTERY_KEY) or {}
    pct = d.get("pct")
    if pct is None:
        return {}
    age_h = None
    try:
        age_h = (datetime.now(timezone.utc)
                 - datetime.fromisoformat(d["ts"])).total_seconds() / 3600.0
    except Exception:
        pass
    return {"pct": pct, "ts": d.get("ts"), "age_h": age_h,
            "low": pct <= WEARABLE_BATTERY_LOW_PCT}


def ingest_hr(repo, payload: dict) -> dict:
    """Ingest a cardiac batch from a DEDICATED BLE HR sensor — e.g. a Polar Verity Sense armband
    forwarded by ``scripts/verity_forwarder.py``: an instantaneous ``hr`` (bpm) plus optional
    beat-to-beat ``rr`` intervals (milliseconds). Computes HRV (RMSSD) from the RR intervals and
    publishes to the bridge's cardiac channel (``live_cardiac``), which ``read_fused_sensor``
    treats as the AUTHORITATIVE HR/HRV source and MERGES with — never clobbering — the phone
    accelerometer's movement. Also appends to the ``sensor_samples`` history (source-tagged) for
    later model training. Zero device risk: an independent sensor; the Pod is never touched.

    Accepted body (query ``?token=`` + ``?source=`` optional, header-less friendly):
      {"hr": 58, "rr": [1010, 1032, 998, ...], "source": "verity"}
    ``hr`` and ``rr`` are both optional individually but at least one must yield a value; with RR
    but no HR, HR is derived from the mean RR interval."""
    source = payload.get("source") or "verity"
    rr = payload.get("rr") or []
    if len(rr) > BCG_MAX_SAMPLES:
        return {"ok": False, "error": f"rr batch too large ({len(rr)} > {BCG_MAX_SAMPLES})",
                "ingested": 0}

    hr = _finite_or_none(payload.get("hr"))
    # WEARABLE LINK STATE. Same shape as the battery report below: a data-free POST the
    # forwarder sends when the BLE link opens or closes, handled before the "no hr/rr" rejection.
    # This is how the person wearing the band gets told it is working -- see
    # ``_record_wearable_link`` for why that needed to exist.
    link = payload.get("link")
    if link in ("connected", "lost", "charging", "off_arm"):
        _record_wearable_link(repo, link, payload.get("streams") or [], source)
        if not payload.get("hr") and not rr:
            return {"ok": True, "link": link, "ingested": 0}
    # WEARABLE BATTERY. A battery-only POST carries no hr/rr, so it must be handled before the
    # "no usable hr/rr in batch" rejection below. Recorded because NOT knowing the charge level
    # cost a full night: the band ran 25.5 h unattended and died flat at 00:01 mid-sleep.
    batt = payload.get("battery_pct")
    if isinstance(batt, (int, float)) and 0 <= batt <= 100:
        _now_iso = datetime.now(timezone.utc).isoformat()
        _kv_set_json(repo, _WEARABLE_BATTERY_KEY,
                     {"pct": int(batt), "ts": _now_iso,
                      "source": payload.get("source", "verity")})
        # ...and keep a short HISTORY alongside the latest value. A single reading can only be
        # compared against a fixed threshold, which is why the check could say "32% -- unlikely
        # to last the night" and nothing more useful. Two readings give a discharge RATE, and a
        # rate answers the question that actually matters: will it still be running at wake time.
        _append_battery_history(repo, int(batt), _now_iso)
        if source == "apple_watch":
            # The Watch has its own figures (app/battery_reminder.py): never mixed with the
            # armband's, whose runtime was measured on a different device.
            _kv_set_json(repo, "wearable_battery:apple_watch",
                         {"pct": int(batt), "ts": _now_iso, "source": source})
            _append_battery_history(repo, int(batt), _now_iso,
                                    "wearable_battery_history:apple_watch")
        if not payload.get("hr") and not payload.get("rr"):
            return {"ok": True, "battery_pct": int(batt), "ingested": 0}

    # THE ARMBAND AS A BACKUP (app/armband_backup.py): with the setting on "auto" its samples are
    # used only while the Watch has no fresh heart rate. On standby they are dropped here, so the
    # two devices are never fused into one stream and the live channel has one writer. Off (the
    # default), nothing changes.
    if source in ("verity", "ble_hr"):
        try:
            from app import armband_backup
            if not armband_backup.gate(repo, source)["use"]:
                return {"ok": True, "standby": True, "ingested": 0, "usable": False,
                        "source": source}
        except Exception:
            pass

    # BATCH RMSSD -- kept for the data-quality guards below, which are deliberately about THIS
    # batch (an implausibly low per-batch RMSSD is the not-worn signature). NOT what gets
    # published as the HRV the controller consumes; see the windowed value after the insert.
    hrv_batch = _finite_or_none(_rmssd(rr))
    hrv = hrv_batch
    # RR present but no explicit HR → derive HR from the mean interval (60000 ms / mean_rr_ms).
    if hr is None and rr:
        clean = [float(x) for x in rr
                 if isinstance(x, (int, float)) and math.isfinite(x) and 250.0 <= float(x) <= 2000.0]
        if clean:
            hr = _finite_or_none(60000.0 / (sum(clean) / len(clean)))
    # sanity-clamp HR to a physiological band so a corrupt reading can't poison the fusion
    if hr is not None and not (25.0 <= hr <= 240.0):
        hr = None

    acc = payload.get("acc")
    # When the sample was MEASURED (the Watch stamps each 2-s window): a 30-s batch, or a backlog
    # after the box was unreachable, used to land at the upload instant (2026-12-15 audit).
    sample_ts = None
    try:
        t = float(payload["t"]) if payload.get("t") is not None else None
        if t is not None and math.isfinite(t):
            now_s = datetime.now(timezone.utc).timestamp()
            if now_s - 3 * 3600 <= t <= now_s + 60:
                sample_ts = datetime.fromtimestamp(min(t, now_s), timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        sample_ts = None
    # The Watch says it is OFF THE WRIST (``worn: false``, see ``note_watch_worn``): whatever its
    # accelerometer measured is a table's stillness, not a sleeper's, and any heart rate is stale.
    # Kept as a not-worn row (the night's coverage counts it), never as actigraphy or live HR.
    if payload.get("worn") is False:
        bridge.append_sensor_sample(repo.conn, {
            "hr": None, "hrv": None, "movement": None, "source": source, "ts": sample_ts,
            "fs": None, "n_samples": 0, "hr_frozen": False, "not_worn": True,
            "quality_reason": "watch reports it is off the wrist"})
        try:
            card = bridge.read_cardiac_sample(repo.conn)
            # blank only this sensor's own (now stale) heart rate, never another band's
            if card and card.get("source") == source and card.get("hr") is not None:
                bridge.write_cardiac_sample(repo.conn, {"hr": None, "hrv": None, "source": source})
        except Exception:
            pass
        return {"ok": True, "source": source, "ingested": 1, "not_worn": True, "usable": False,
                "quality_reason": "watch reports it is off the wrist"}
    if hr is None and hrv is None:
        # Accelerometer-only batches are real data: PPI takes ~25 s to warm up after a connect
        # and the ACC frames from those seconds were being thrown away as "no usable hr/rr".
        if isinstance(acc, dict):
            bridge.append_actigraphy(repo.conn, acc, source, ts=sample_ts)
            return {"ok": True, "acc_only": True, "source": source, "ingested": 1}
        return {"ok": False, "error": "no usable hr/rr in batch", "ingested": 0}

    # Persist the RAW beat-to-beat intervals, not just the derived RMSSD scalar. Every other HRV
    # metric (SDNN, pNN50, Poincare SD1/SD2, LF/HF) is computable only from these, and they cannot
    # be reconstructed after the fact -- so for a model personalized to this user each night's raw
    # series is irreplaceable training data. Done BEFORE computing the windowed HRV below so this
    # batch's own beats are included in the window.
    bridge.append_rr_intervals(repo.conn, rr, source)

    # WINDOWED HRV. The forwarder POSTs every --batch-seconds (default 2.0), which is only ~6
    # beats -- and RMSSD over 6 beats is not an HRV measurement, it is noise. Measured live:
    # per-batch RMSSD had sd 3.3 ms over a 10-23 ms range while the same intervals over a proper
    # window gave a steady 24.7 ms, i.e. the batch value was both jittery AND ~34% biased LOW
    # (a 2 s window captures beat-to-beat jitter but misses the slower respiratory variation that
    # makes up most of real RMSSD).
    #
    # That noise had a concrete cost: SleepOnsetDetector's `hrv_rise` signal compares the current
    # HRV against a baseline built from the same series, so pure noise made it flicker -- it fired
    # in only 18 of 55 frames on a real night. Onset needs >= min_signals sustained for 10 unbroken
    # minutes, and with respiration paywalled (0 of 17k samples) only `asleep_stage` and
    # `stillness` were dependable, so a flickering third signal meant sleep onset could never
    # confirm at all. Publishing a windowed RMSSD is the root-cause fix for that.
    hrv_windowed = _windowed_rmssd(repo.conn, source)
    if hrv_windowed is not None:
        hrv = hrv_windowed

    # RESPIRATORY RATE from respiratory sinus arrhythmia in the same RR window (see
    # sleepctl.controller.respiration). The Pod's own respiration is paywalled here, and the
    # Verity does not report it -- but breathing modulates the beat-to-beat intervals, so it is
    # recoverable. This restores `respiration_slowed` and `respiration_regular`, two of the seven
    # sleep-onset signals, which could otherwise NEVER fire (0 of 17k samples had a respiration).
    # None is a normal outcome (movement, weak RSA, dropout) and must stay None rather than
    # become a guess: a wrong rate would make those two signals fire on noise and manufacture
    # false sleep onsets, which is worse than having no respiration at all.
    resp_est = _windowed_respiration_estimate(repo.conn, source)
    resp = resp_est.breaths_per_min if resp_est is not None else None

    # Data-quality guard (see assess_cardiac_quality above), run BEFORE the live sample is
    # published. It used to run after, so its not-worn verdict reached the history table and
    # nothing else: the daemon's frame and the app's live readout took the charger's noise as
    # the user's heart rate (2026-09-22, band on its charger from ~09:40, "HRV" shown all
    # afternoon). Needs recent history for THIS source to judge a sustained run. Best-effort --
    # a lookup hiccup degrades to "no flags", never breaks the real-time ingest path.
    now_ts = datetime.now(timezone.utc).timestamp()
    try:
        lookback_s = NOT_WORN_MIN_DURATION_S + 60.0  # margin past the longer of the two windows
        history = bridge.recent_cardiac_history(repo.conn, source, lookback_s=lookback_s)
    except Exception:
        history = []
    # Sustained RR absence and windowed RMSSD, not this batch's: a worn band asleep posts
    # most 2-second batches with no intervals (PPI frames land every few seconds), and judging
    # "not worn" per batch would blank real heart rate through every still stretch of sleep.
    try:
        recent_rr_n = len(bridge.recent_rr_intervals(
            repo.conn, minutes=NOT_WORN_MIN_DURATION_S / 60.0))
    except Exception:
        recent_rr_n = None
    quality = assess_cardiac_quality(hr, rr, acc if isinstance(acc, dict) else None,
                                     history, now=now_ts, recent_rr_n=recent_rr_n,
                                     window_rmssd=hrv_windowed,
                                     ppi_expected=_ppi_expected(repo, source))
    # The band's own word: a fresh "charging" / "off the arm" report from the forwarder means
    # whatever the optical sensor says is not the user's heart.
    try:
        off = bridge.read_wearable_off_arm(repo.conn)
    except Exception:
        off = None
    # ...its OWN word: a Verity on its charger says nothing about the Watch on the wrist (the
    # shared link key marked Watch samples "not worn" and could end the night).
    if off and str(off.get("source") or "") not in ("", str(source)):
        off = None
    # ...and the Watch's own record (its "off the wrist" lives only there), unless this very
    # window says it is worn again.
    if not off and str(source) == "apple_watch" and payload.get("worn") is not True:
        try:
            off = bridge.read_wearable_off_arm(repo.conn, source=str(source))
        except Exception:
            off = None
    if off and not quality["not_worn"]:
        quality = {**quality, "not_worn": True, "usable": False,
                   "reason": f"band reports {off['state']} -- not worn"}
    worn = not quality["not_worn"]

    bridge.write_cardiac_sample(repo.conn, {"hr": hr if worn else None,
                                            "hrv": hrv if worn else None,
                                            "source": source,
                                            "respiratory_rate": resp if worn else None,
                                            "respiratory_conc": (resp_est.concentration
                                                                 if (resp_est is not None and worn)
                                                                 else None)})
    # Actigraphy counts from the wearable's OWN accelerometer (Polar PMD ACC stream). Same
    # PIM/ZCM/MAD definitions as the training-set reduction, so these are unit-comparable with
    # training data -- unlike the iPhone's unitless 0..1 movement index, which stays separate.
    if isinstance(acc, dict):
        bridge.append_actigraphy(repo.conn, acc, source, ts=sample_ts)

    # Accumulate into the same overnight time-series as the phone samples (source-tagged so the
    # two channels stay distinguishable for model training). Best-effort; never fails the ingest.
    bridge.append_sensor_sample(repo.conn, {
        "hr": hr, "hrv": hrv, "movement": None, "source": source, "ts": sample_ts,
        "fs": None, "n_samples": len(rr),
        "hr_frozen": quality["hr_frozen"], "not_worn": quality["not_worn"],
        "quality_reason": quality["reason"],
        # RSA-derived respiration, so the per-sample history carries it too. It was already
        # computed and written to live_cardiac, but never into this table -- which is the one
        # the accelerometer-vs-RSA respiration comparison reads from.
        "respiratory_rate": resp,
    })
    return {"ok": True, "hr": hr, "hrv": hrv, "rr_count": len(rr), "source": source,
            "hr_frozen": quality["hr_frozen"], "not_worn": quality["not_worn"],
            "usable": quality["usable"], "quality_reason": quality["reason"]}


def ingest_bcg(repo, payload: dict) -> dict:
    """Ingest a raw accelerometer batch from the phone (kept in bed), derive sub-minute
    movement (+ best-effort HR/HRV from the ballistocardiogram), and publish it to the bridge
    so the daemon fuses it onto the Pod frame. Zero device risk — the phone never touches the Pod.

    Accepted batch shapes (all in native units; ``fs`` = sample rate in Hz):
      {"fs": 50, "ax": [...], "ay": [...], "az": [...]}   3-axis accel (collapsed to magnitude)
      {"fs": 50, "mag": [...]}                            pre-computed 1-D magnitude / single axis
      {"fs": 50, "payload": [{"x":..,"y":..,"z":..}, ...]} list of samples (Sensor Logger style)
    Movement is the trustworthy phone signal; HR/HRV are returned only when the BCG is clean
    enough, and are advisory (the Pod cloud HR stays the cardiac source of record).

    Rejects oversized batches outright (see ``BCG_MAX_SAMPLES``); silently drops individual
    non-finite (NaN/Inf) values rather than failing the whole batch, since one bad accel sample
    shouldn't discard an otherwise-good second of data -- but a non-finite value must never
    reach ``proc.ingest``/the fusion path or get persisted."""
    from sleepctl.adapters.bcg import accel_magnitude

    for key in ("ax", "ay", "az", "mag", "payload"):
        n = len(payload.get(key) or [])
        if n > BCG_MAX_SAMPLES:
            return {"ok": False, "error": f"{key} batch too large ({n} > {BCG_MAX_SAMPLES})",
                    "ingested": 0}

    explicit_fs = payload.get("fs")
    source = payload.get("source") or "phone"

    samples: list = []
    times: list = []
    if isinstance(payload.get("mag"), list):
        for v in payload["mag"]:
            try:
                samples.append(float(v))
            except (TypeError, ValueError):
                continue
    elif isinstance(payload.get("ax"), list):
        samples = accel_magnitude(payload.get("ax") or [], payload.get("ay") or [],
                                  payload.get("az") or [])
    elif isinstance(payload.get("payload"), list):
        # Sensor Logger streams every enabled sensor in one list, each tagged by "name"; keep
        # only accelerometer-family entries (gyro/magnetometer also carry x/y/z and would
        # corrupt the magnitude). Entries with no "name" (our simple format) are all accepted.
        ax, ay, az = [], [], []
        for s in payload["payload"]:
            if not isinstance(s, dict):
                continue
            name = str(s.get("name", "")).lower()
            if name and "celerati" not in name and "celerometer" not in name:
                continue  # not accelerometer / userAcceleration
            vals = s.get("values", s)
            try:
                ax.append(float(vals["x"])); ay.append(float(vals["y"])); az.append(float(vals["z"]))
            except (KeyError, TypeError, ValueError):
                continue
            if s.get("time") is not None:
                times.append(s["time"])
        samples = accel_magnitude(ax, ay, az)

    # Drop non-finite (NaN/Inf) samples -- e.g. from a NaN accel reading or an overflowed
    # magnitude -- so they never reach the BCG processor or get persisted downstream.
    samples = [s for s in samples if math.isfinite(s)]

    if not samples:
        return {"ok": False, "error": "no usable samples", "ingested": 0}

    # Sample rate: explicit ?fs= wins; else auto-detect from the per-sample timestamps Sensor
    # Logger sends (so the user never has to match it); else a sane 50 Hz default.
    fs = float(explicit_fs) if explicit_fs else (_fs_from_times(times) or 50.0)
    if not math.isfinite(fs) or fs <= 0:
        fs = 50.0

    with _BCG_LOCK:
        proc = _bcg_processor(fs)
        proc.ingest(samples)
        v = proc.vitals()
        buffered = len(proc._buf)

    if v is not None:
        # Movement always published; HR/HRV only when the waveform yielded them. Coerced through
        # _finite_or_none so a NaN/Inf can never land in sensor_samples/live_sensor even if it
        # somehow survived the input-side filtering above (e.g. a processor edge case).
        hr = _finite_or_none(v.get("hr"))
        hrv = _finite_or_none(v.get("hrv"))
        movement = _finite_or_none(v.get("movement"))
        bridge.write_sensor_sample(repo.conn, {
            "hr": hr, "hrv": hrv, "movement": movement, "source": source,
        })
        # Also append to the time-series history (singleton above is for the daemon's real-time
        # fusion; this accumulates overnight so there's a dataset for later model training).
        bridge.append_sensor_sample(repo.conn, {
            "hr": hr, "hrv": hrv, "movement": movement, "source": source,
            "fs": round(fs, 1), "n_samples": len(samples),
        })
        v = {**v, "hr": hr, "hrv": hrv, "movement": movement}

    return {"ok": True, "ingested": len(samples), "buffered": buffered,
            "fs": round(fs, 1), "fs_source": "explicit" if explicit_fs else (
                "detected" if times else "default"),
            "source": source, "vitals": v}


# ================================================================================
# Interpretability surface: "why did the controller just do that?" / "what's it learned?"
# Entirely read-only — joins the decision/intervention ledgers for a human-readable
# timeline, and surfaces the currently-active learned parameters + their source/confidence.
# ================================================================================

def insights_decisions(repo, limit: int = 50) -> dict:
    """Recent controller decisions as a human-readable "why it did that" timeline: each entry
    joins the per-tick decision log (state/intent/target/reason/confidence) with the nearest
    intervention (an actual commanded level CHANGE) so the reader can see both what the
    controller was thinking and whether it actually moved the bed."""
    decisions = repo.recent_decisions(limit)
    interventions = repo.recent_interventions(limit * 2)
    # Index interventions by timestamp for an exact-match device-level/magnitude lookup; decisions
    # log every tick, interventions only log on a level change, so most ticks won't have a match —
    # that's expected (it means "held" rather than "moved").
    by_ts: dict[str, list] = {}
    for iv in interventions:
        key = iv.timestamp.isoformat() if iv.timestamp else None
        if key:
            by_ts.setdefault(key, []).append(iv)

    out = []
    for d in decisions:
        ts = d.get("ts")
        matched = by_ts.get(ts, [])
        moved = bool(matched)
        out.append({
            "ts": ts,
            "night_date": d.get("night_date"),
            "state": d.get("state"),
            "objective": d.get("objective"),
            "intent": d.get("thermal_intent"),
            "action": d.get("action"),
            "target_temp_f": d.get("target_temp_f"),
            "target_level": d.get("target_level"),
            "confidence": d.get("confidence"),
            "reason": d.get("reason"),
            "moved": moved,
            "magnitude_f": matched[0].magnitude_f if matched else None,
        })
    return {"decisions": out, "n": len(out)}


def insights_parameters(repo) -> dict:
    """A table of the currently-learned control parameters: value + source/confidence + a plain
    "what it does" note, pulled from the setpoint profile, the thermal/comfort/resting-baseline
    singletons, and a couple of easily-available learner summaries. Read-only — this mirrors
    the knobs the controller actually reads, so "what's it learned" matches "why did it do that"."""
    rows: list[dict] = []

    sp = repo.latest_setpoints()
    if sp is not None:
        rows.append({
            "name": "neutral_f", "value": sp.neutral_f, "source": sp.source or "default",
            "confidence": None, "version": sp.version,
            "what": "Baseline bed temperature the controller treats as thermally neutral.",
        })
        rows.append({
            "name": "deep_bias_f", "value": sp.deep_bias_f, "source": sp.source or "default",
            "confidence": None, "version": sp.version,
            "what": "How much cooler to run during deep-sleep-seeking windows.",
        })
        rows.append({
            "name": "rem_warm_offset_f", "value": sp.rem_warm_offset_f,
            "source": sp.source or "default", "confidence": None, "version": sp.version,
            "what": "Warm offset applied to protect/encourage REM sleep.",
        })
        rows.append({
            "name": "wake_ramp_f", "value": sp.wake_ramp_f, "source": sp.source or "default",
            "confidence": None, "version": sp.version,
            "what": "Warmth added during the wake ramp to help you surface gently.",
        })
        rows.append({
            "name": "composite_bed_weight", "value": sp.composite_bed_weight,
            "source": sp.source or "default", "confidence": None, "version": sp.version,
            "what": "How much weight the ML setpoint model gives the bed (vs room) temperature.",
        })
    else:
        d = CFG.default_setpoints()
        rows.append({
            "name": "neutral_f", "value": d.neutral_f, "source": "default", "confidence": None,
            "version": None, "what": "Baseline bed temperature (no learned setpoint yet).",
        })

    cal = repo.get_thermal_calibration()
    if cal:
        rows.append({
            "name": "cool_f_per_min", "value": cal.get("cool_f_per_min"),
            "source": cal.get("source") or "self_test", "confidence": None, "version": None,
            "what": "Measured cooling rate — how fast the bed actually cools (feeds pre-cool timing).",
        })
        rows.append({
            "name": "heat_f_per_min", "value": cal.get("heat_f_per_min"),
            "source": cal.get("source") or "self_test", "confidence": None, "version": None,
            "what": "Measured heating rate — how fast the bed actually warms (feeds wake warm-up timing).",
        })

    comfort = repo.get_comfort_profile()
    if comfort:
        rows.append({
            "name": "comfort_neutral_f", "value": comfort.get("neutral_f"),
            "source": comfort.get("source") or "comfort_cal", "confidence": None, "version": None,
            "what": "The temperature YOU rated \"just right\" on this mattress from the comfort sweep.",
        })
        if comfort.get("cool_edge_f") is not None and comfort.get("warm_edge_f") is not None:
            rows.append({
                "name": "comfort_band_f", "value": [comfort.get("cool_edge_f"), comfort.get("warm_edge_f")],
                "source": comfort.get("source") or "comfort_cal", "confidence": None, "version": None,
                "what": "Coolest/warmest temperatures you still rated comfortable.",
            })
    try:
        from sleepctl.learning.comfort_in_force import band_in_force
        in_force = band_in_force(repo)
    except Exception:
        in_force = None
    if in_force and in_force.get("recorded"):
        rows.append({
            "name": "comfort_band_in_force_f",
            "value": [in_force.get("cool_edge_f"), in_force.get("neutral_f"),
                      in_force.get("warm_edge_f")],
            "source": in_force.get("source") or "comfort_cal", "confidence": None,
            "version": None,
            "what": ("The band the bed is steering by tonight (cool / neutral / warm): the "
                     "sweep moved by your mornings and re-centred on what you choose in bed."),
        })

    baseline = repo.get_resting_baseline()
    if baseline:
        rows.append({
            "name": "resting_hr_hrv", "value": [baseline.get("hr"), baseline.get("hrv")],
            "source": baseline.get("source") or "self_test", "confidence": None, "version": None,
            "what": "Your quiet-awake-in-bed HR/HRV baseline — anchors arousal/wake-risk detection.",
        })

    # A couple of easily-available learner summaries: settle-nudge (maintenance) + model confidence.
    try:
        from sleepctl.learning.settle import learn_settle_nudge
        settle = learn_settle_nudge(repo, CFG)
        rows.append({
            "name": "settle_nudge_f", "value": round(settle, 2), "source": "learned",
            "confidence": None, "version": None,
            "what": "Learned nudge applied after an awakening to help you re-settle (cooler/warmer).",
        })
    except Exception:
        pass

    try:
        rows_ml = build_feature_rows(repo)
        clean = clean_rows(rows_ml)
        if len(clean) >= 3:
            conf = SetpointModel(lam=CFG.ml.ridge_lambda).fit(clean).confidence()
            rows.append({
                "name": "model_confidence", "value": round(conf, 3), "source": "ml",
                "confidence": conf, "version": None,
                "what": "The setpoint model's confidence, from nights of clean revealed-preference data.",
            })
    except Exception:
        pass

    return {"parameters": rows, "n": len(rows)}
# ------------------------------------------------------------- meta-learning ledger
def learning_ledger_view(repo) -> dict:
    """The cross-learner confidence ledger: what EVERY learner currently reports (value,
    maturity, confidence, source), plus an advisory (never enforced) check for learners quietly
    pulling the same phase's temperature in opposite directions. Pure read-model — never
    retrains anything and never changes controller behavior."""
    from sleepctl.learning.coordinator import build_ledger_report
    return build_ledger_report(repo, CFG).to_dict()
# ============================================================================
# Goal #2: detect controller/bed failures and push them to the phone so a silent
# multi-hour outage becomes a 2-minute fix. ``health_monitor.evaluate_health`` is the
# pure decision layer (see that module for the full rationale); everything below wires
# it to the existing ``alerts`` table/endpoint and the Web Push sender.
# ============================================================================
from app import health_monitor, push_sender  # noqa: E402
from app import apns  # noqa: E402


def _apns_quiet(reason: str) -> bool:
    return reason in ("apns_not_configured", "no_devices")


def _phone_push(repo, title: str, body: str, tag: str, level: str = "active",
                subscriptions: list[dict] | None = None):
    """Every alert to every phone: Web Push (``push_sender``) AND Apple push to the iPhone
    app (``apns``). Returns a ``push_sender.PushResult`` with the counts of both, so callers
    that read ``.ok``/``.sent`` work unchanged. ``level`` is the iPhone interruption level:
    "time-sensitive" (breaks through Focus; night failures, tonight-will-not-work), "active"
    (normal), or "passive" (silent, e.g. the routine morning report).

    The notification centre is asked first (``notification_prefs.gate``: the kind's switch,
    quiet hours, the coaching cap, the digest). A push it keeps back comes back as not sent,
    with the reason; with the default settings it keeps nothing back."""
    try:
        from app import notification_prefs
        kept = notification_prefs.gate(repo, title, body, tag, level)
    except Exception:
        kept = None             # the settings can never stop an alert by failing
    if kept is not None:
        return push_sender.PushResult(ok=False, reason=f"notification settings: {kept}")
    return _phone_push_now(repo, title, body, tag, level, subscriptions)


def _phone_push_now(repo, title: str, body: str, tag: str, level: str = "active",
                    subscriptions: list[dict] | None = None):
    """``_phone_push`` without asking the notification centre (it calls this itself for what
    quiet hours held and for the summaries)."""
    subs = list_push_subscriptions(repo) if subscriptions is None else subscriptions
    web = push_sender.deliver_custom(title=title, body=body, subscriptions=subs, tag=tag)
    try:
        ios = apns.send_all(repo.conn, title, body, tag=tag, level=level)
    except Exception as exc:  # send_all never raises; belt and braces
        ios = apns.SendResult(False, f"error: {type(exc).__name__}")
    ok = bool(getattr(web, "ok", False)) or ios.ok
    if ok:
        reason = ""
    elif _apns_quiet(ios.reason):
        reason = getattr(web, "reason", "")
    else:
        reason = f"{getattr(web, 'reason', '')}; apns {ios.reason}".strip("; ")
    return push_sender.PushResult(
        ok=ok, reason=reason,
        sent=int(getattr(web, "sent", 0) or 0) + ios.sent,
        failed=int(getattr(web, "failed", 0) or 0) + ios.failed,
        stale_removed=int(getattr(web, "stale_removed", 0) or 0) + ios.removed)


def phone_push_targets(repo) -> int:
    """How many places an alert can go: Web Push subscriptions + registered iPhones."""
    n = len(list_push_subscriptions(repo))
    try:
        n += apns.device_count(repo.conn)
    except Exception:
        pass
    return n


# Health-monitor alert types are namespaced with "health_" so they never collide with
# the pre-existing per-day-deduped alert types above (e.g. "stale_data") — they use a
# different lifecycle (raise-on-appear, auto-clear-on-resolve) rather than one-per-day.
_HEALTH_ALERT_PREFIX = "health_"


def _health_alert_type(code: str) -> str:
    return f"{_HEALTH_ALERT_PREFIX}{code}"


def active_health_alert_codes(repo) -> set[str]:
    """Codes (bare, without the ``health_`` prefix) with a currently-open alert row —
    used both to avoid re-pushing every poll and to know what to auto-clear."""
    rows = repo.conn.execute(
        "SELECT type FROM alerts WHERE acknowledged=0 AND type LIKE ?",
        (f"{_HEALTH_ALERT_PREFIX}%",),
    ).fetchall()
    return {r["type"][len(_HEALTH_ALERT_PREFIX):] for r in rows}


def _raise_health_alert(repo, issue: dict) -> bool:
    """Insert an open alert row for ``issue`` if one isn't already open. Returns True if
    a NEW row was inserted (i.e. this is a newly-appearing issue, not a repeat)."""
    atype = _health_alert_type(issue["code"])
    exists = repo.conn.execute(
        "SELECT 1 FROM alerts WHERE type=? AND acknowledged=0 LIMIT 1", (atype,)
    ).fetchone()
    if exists:
        return False
    repo.conn.execute(
        "INSERT INTO alerts (ts, type, severity, message, acknowledged) VALUES (?,?,?,?,0)",
        (datetime.now(timezone.utc).isoformat(), atype, issue["severity"], issue["message"]),
    )
    repo.conn.commit()
    return True


def _clear_health_alert(repo, code: str) -> None:
    """Auto-acknowledge the open alert for a health-monitor code whose condition has
    resolved — this is what makes the alert list reflect CURRENT state rather than
    accumulating stale entries forever."""
    repo.conn.execute(
        "UPDATE alerts SET acknowledged=1 WHERE type=? AND acknowledged=0",
        (_health_alert_type(code),),
    )
    repo.conn.commit()


#: settings_kv key holding the health codes the user acknowledged while still true. An ack
#: marks the alert row acknowledged, and without this the next tick saw "no open row" for a
#: still-active code and raised (and pushed) it again -- dismissing a critical alert re-buzzed
#: the phone within a poll. A code leaves this set once its condition clears, so a genuinely
#: new occurrence still alerts.
_HEALTH_ACKED_KEY = "health_alert_acked"


def _acked_health_codes(repo) -> set[str]:
    import json as _json
    try:
        row = repo.conn.execute(
            "SELECT value FROM settings_kv WHERE key=?", (_HEALTH_ACKED_KEY,)).fetchone()
        codes = _json.loads(row["value"]) if row and row["value"] else []
    except Exception:
        return set()
    return {str(c) for c in codes} if isinstance(codes, list) else set()


def _store_acked_health_codes(repo, codes: set[str]) -> None:
    import json as _json
    if codes:
        repo.conn.execute(
            "INSERT INTO settings_kv (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_HEALTH_ACKED_KEY, _json.dumps(sorted(codes))))
    else:
        repo.conn.execute("DELETE FROM settings_kv WHERE key=?", (_HEALTH_ACKED_KEY,))
    repo.conn.commit()


def acknowledge_alert(repo, alert_id: int) -> dict:
    """User dismissal of one alert. A health-monitor alert additionally stays suppressed
    (not re-raised, not re-pushed) until its condition clears."""
    row = repo.conn.execute("SELECT type FROM alerts WHERE id=?", (alert_id,)).fetchone()
    repo.conn.execute("UPDATE alerts SET acknowledged=1 WHERE id=?", (alert_id,))
    repo.conn.commit()
    atype = str(row["type"]) if row and row["type"] else ""
    if atype.startswith(_HEALTH_ALERT_PREFIX):
        _store_acked_health_codes(
            repo, _acked_health_codes(repo) | {atype[len(_HEALTH_ALERT_PREFIX):]})
    return {"ok": True}


def evaluate_and_sync_health_alerts(repo, recent_errors: list[str] | None = None) -> dict:
    """Run the health evaluator against the live runtime_state, raise alerts for newly
    appearing issues, clear alerts for issues that resolved, and push newly-appearing
    CRITICAL issues to any subscribed phones. Returns a small summary dict (useful for
    tests/diagnostics); safe to call on every ``/status``/``/alerts`` request — it's a
    handful of indexed SQLite lookups, not a background job, so there's no extra process
    to keep alive (see the module docstring in health_monitor.py for why that's enough).

    ``recent_errors``, when not given explicitly by the caller, is read from the live
    daemon's own persisted signal: ``runtime_state.extra["recent_errors"]`` (a rolling
    window of tick-error reprs the daemon writes every tick — see
    ``live_daemon.LiveDashboardDaemon._recent_errors``/``_snapshot``). That's what wires up
    the previously-dead "3 consecutive errors -> critical push" path: a sustained daytime
    Eight Sleep cloud outage now actually crosses ``health_monitor``'s repeated-error
    threshold and pushes, instead of every real caller passing ``None`` forever."""
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    try:    # is something other than the Watch reading the night? (app/night_source.py)
        from app import night_source
        _inp = night_source.gather(repo, rt)
        if isinstance(rt.get("extra"), dict):
            rt["extra"]["night_fallback_ok"] = night_source.extra_fallback_ok(
                _inp["extra"], _inp["runtime_fresh"])
            rt["extra"]["night_watch_dropped"] = night_source.watch_dropped(_inp)
    except Exception:
        pass
    if recent_errors is None:
        extra = rt.get("extra") or {}
        if isinstance(extra, dict):
            recent_errors = extra.get("recent_errors")
    issues = health_monitor.evaluate_health(rt, recent_errors=recent_errors,
                                            stale_seconds=settings.runtime_stale_seconds)
    current_codes = {i["code"] for i in issues}
    previously_active = active_health_alert_codes(repo)
    # Acknowledged-while-active codes stay quiet until the condition clears; then they are
    # forgotten, so the next occurrence raises and pushes like any new issue.
    acked = _acked_health_codes(repo)
    suppressed = acked & current_codes
    if suppressed != acked:
        _store_acked_health_codes(repo, suppressed)

    newly_raised = []
    for issue in issues:
        if issue["code"] in suppressed:
            continue
        if _raise_health_alert(repo, issue):
            newly_raised.append(issue)

    for code in previously_active - current_codes:
        _clear_health_alert(repo, code)

    pushed = 0
    to_push = push_sender.select_new_critical(newly_raised, previously_active | suppressed)
    try:    # the notification centre's switch for "the bed's computer needs attention"
        from app import notification_prefs
        if to_push and not notification_prefs.enabled(repo, "system_down"):
            to_push = []
    except Exception:
        pass
    if to_push:
        subs = list_push_subscriptions(repo)
        for issue in to_push:
            result = push_sender.deliver(issue, subs)
            ios = apns.send_all(repo.conn, "SleepCtl alert",
                                issue.get("message", "A controller issue needs attention."),
                                tag=str(issue.get("code", "sleepctl-alert")),
                                level="time-sensitive")
            if result.ok or ios.ok:
                pushed += 1
            if result.stale_removed:
                # best-effort cleanup of dead subscriptions surfaced by the transport
                pass

    return {"issues": issues, "newly_raised": [i["code"] for i in newly_raised],
            "cleared": sorted(previously_active - current_codes), "pushed": pushed,
            "suppressed": sorted(suppressed)}


# ---------------------------------------------------------------------- push subscriptions
def add_push_subscription(repo, endpoint: str, p256dh: str, auth: str) -> dict:
    repo.conn.execute(
        """INSERT INTO push_subscriptions (endpoint, p256dh, auth, created) VALUES (?,?,?,?)
        ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh, auth=excluded.auth""",
        (endpoint, p256dh, auth, datetime.now(timezone.utc).isoformat()),
    )
    repo.conn.commit()
    return {"ok": True}


def remove_push_subscription(repo, endpoint: str) -> dict:
    repo.conn.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))
    repo.conn.commit()
    return {"ok": True}


def list_push_subscriptions(repo) -> list[dict]:
    rows = repo.conn.execute("SELECT endpoint, p256dh, auth FROM push_subscriptions").fetchall()
    return [dict(r) for r in rows]


def vapid_public_key() -> dict:
    return {"public_key": settings.vapid_public_key or None,
            "configured": push_sender.vapid_configured()}
def shift_plan_build(repo, shift_h: float, depart, sleep_h: float = 8.0, save: bool = True) -> dict:
    """The travel plan from the body clock: CBTmin and the natural wake from the model when it
    has run, else the median wake of recent nights (07:00 with no history)."""
    import statistics as _st
    from sleepctl.learning import shift_plan
    from sleepctl.learning.circadian_model import latest
    m = None
    try:
        m = latest(repo.conn, fresh_h=72.0)
    except Exception:
        m = None
    wake = (m or {}).get("natural_wake_clock")
    if not wake:
        mins = [n.wake_time.hour * 60 + n.wake_time.minute for n in repo.recent_nights(14)
                if getattr(n, "wake_time", None) is not None and 3 <= n.wake_time.hour < 13]
        med = _st.median(mins) if len(mins) >= 3 else 7 * 60
        wake = f"{int(med // 60):02d}:{int(med % 60):02d}"
    p = shift_plan.plan(shift_h, depart, wake, sleep_h, cbtmin_clock=(m or {}).get("cbtmin_clock"))
    if save and p.get("days"):
        shift_plan.save(repo.conn, p)
    return p


# ------------------------------------------------------------------ circadian phase (#10)
def circadian_view(repo) -> dict:
    """The circadian phase estimate + wake-maintenance zone, from recent sleep history.

    Thin wrapper over ``sleepctl.controller.circadian.estimate_circadian`` — the pure,
    unit-tested model — so the dashboard can surface it directly.
    """
    from sleepctl.controller.circadian import estimate_circadian
    est = estimate_circadian(repo)
    out = est.to_dict()
    # The body-clock model (Hannay 2019 on your light history; learning.circadian_model):
    # DLMO, CBTmin and the natural wake the no-alarm late phase uses. None until it has run.
    try:
        from sleepctl.learning.circadian_model import latest
        m = latest(repo.conn, fresh_h=72.0)
        out["model"] = ({k: m.get(k) for k in ("model", "computed", "dlmo_clock", "cbtmin_clock",
                                               "natural_wake_clock", "gap_h", "n_days")}
                        if m else None)
    except Exception:
        out["model"] = None
    return out


# ------------------------------------------------------------------ OAuth-free calendar (#10)
def _get_calendar_config(repo) -> dict:
    """ICS calendar ingest config (secret read-only ICS URL), stored in settings_kv.

    The URL is user data, not a secret we generate — never hardcoded, never logged. Kept
    server-side in the same settings_kv table the shift/gym/hue configs already use.
    """
    import json as _json
    row = repo.conn.execute(
        "SELECT value FROM settings_kv WHERE key='calendar_config'").fetchone()
    d = _json.loads(row["value"]) if row else {}
    return {"enabled": bool(d.get("enabled", False)), "ics_url": d.get("ics_url")}


def calendar_config_view(repo) -> dict:
    cfg = _get_calendar_config(repo)
    # Never echo the raw URL back in full once set — enough to confirm it's configured
    # without re-displaying the secret path on every poll.
    url = cfg.get("ics_url")
    masked = None
    if url:
        masked = url if len(url) <= 24 else f"{url[:16]}...{url[-8:]}"
    return {"enabled": cfg["enabled"], "configured": bool(url), "ics_url_masked": masked}


def calendar_config_update(repo, values: dict) -> dict:
    import json as _json
    merged = {**_get_calendar_config(repo), **(values or {})}
    repo.conn.execute(
        "INSERT INTO settings_kv (key, value) VALUES ('calendar_config', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_json.dumps(merged),))
    repo.conn.commit()
    return calendar_config_view(repo)


def seed_calendar_from_env(repo) -> bool:
    """Connect the work-shift calendar from a ``CALENDAR_ICS_URL`` env var (put in deploy/.env) so
    it can be configured WITHOUT the dashboard UI. Runs once at startup: seeds the config only if
    the env var is set AND no URL is configured yet, so a later change/disconnect made in the UI is
    never clobbered on the next boot. The URL is user config (kept in settings_kv, masked on
    read-back, never logged) — do NOT hardcode it in the repo; it belongs in the gitignored
    deploy/.env. Returns True if it seeded."""
    import os
    url = (os.environ.get("CALENDAR_ICS_URL") or "").strip()
    if not url:
        return False
    if _get_calendar_config(repo).get("ics_url"):
        return False  # already configured (e.g. via the UI) — respect it
    calendar_config_update(repo, {"enabled": True, "ics_url": url})
    return True


_ICS_SOURCE_CACHE: dict = {}


def _get_ics_source(repo):
    """Build (or reuse) an ``IcsCalendarSource`` for the configured URL. None if unset."""
    from sleepctl.adapters.calendar import IcsCalendarSource
    cfg = _get_calendar_config(repo)
    url = cfg.get("ics_url")
    if not cfg["enabled"] or not url:
        return None
    cached = _ICS_SOURCE_CACHE.get(repo.path)
    if cached is not None and cached.ics_url == url:
        return cached
    src = IcsCalendarSource(url)
    _ICS_SOURCE_CACHE[repo.path] = src
    return src


def calendar_refresh(repo) -> dict:
    """Force a re-fetch of the configured ICS feed; returns upcoming events + any fetch error.

    Also syncs the freshly-fetched feed into ``shift_config`` (see ``sync_calendar_to_shift``)
    so the shift plan reflects the real next shift immediately after a refresh, not just on the
    next ``/shift/plan`` poll."""
    from sleepctl.adapters.calendar import next_wake_time_from_events, upcoming_events
    src = _get_ics_source(repo)
    if src is None:
        return {"ok": False, "configured": False, "events": [], "next_wake_time": None}
    events = src.refresh(force=True)
    upcoming = upcoming_events(events, within_days=14)
    nxt = next_wake_time_from_events(events)
    try:
        sync_calendar_to_shift(repo)
    except Exception:
        pass
    return {
        "ok": src._last_error is None,
        "configured": True,
        "error": src._last_error,
        "events": [e.to_dict() for e in upcoming],
        "next_wake_time": nxt.isoformat() if nxt else None,
    }


CALENDAR_PREP_MIN = 75      # from waking to the first commitment (get ready + get there)


def calendar_morning(repo, now: datetime | None = None, usual_wake: str | None = None) -> dict | None:
    """Tomorrow morning's first commitment from the calendar feed (the cached fetch; no network
    hit) and the wake it implies: ``{"first", "title", "suggested_wake", "earlier_than_usual"}``,
    or None (no feed, or nothing before noon). Times are local HH:MM."""
    from sleepctl.adapters.calendar import first_morning_event
    try:
        src = _get_ics_source(repo)
        if src is None:
            return None
        events = src.refresh(force=False)
    except Exception:
        return None
    now = now or datetime.now()
    morning = (now + timedelta(days=1)).date() if now.hour >= 12 else now.date()
    ev = first_morning_event(events, morning)
    if ev is None:
        return None
    start = ev.start.replace(tzinfo=None) if ev.start.tzinfo is None else \
        ev.start.astimezone().replace(tzinfo=None)
    wake = start - timedelta(minutes=CALENDAR_PREP_MIN)
    earlier = True
    if usual_wake:
        try:
            hh, mm = (int(x) for x in usual_wake[:5].split(":"))
            earlier = wake.hour * 60 + wake.minute < hh * 60 + mm
        except Exception:
            earlier = True
    return {"first": start.strftime("%H:%M"), "title": (ev.summary or "")[:60],
            "suggested_wake": wake.strftime("%H:%M"), "earlier_than_usual": earlier}


def calendar_events_view(repo) -> dict:
    """Upcoming parsed events from the last (cached) fetch, without forcing a network hit."""
    from sleepctl.adapters.calendar import next_wake_time_from_events, upcoming_events
    src = _get_ics_source(repo)
    if src is None:
        return {"ok": False, "configured": False, "events": [], "next_wake_time": None}
    events = src.refresh(force=False)
    upcoming = upcoming_events(events, within_days=14)
    nxt = next_wake_time_from_events(events)
    return {
        "ok": src._last_error is None,
        "configured": True,
        "error": src._last_error,
        "events": [e.to_dict() for e in upcoming],
        "next_wake_time": nxt.isoformat() if nxt else None,
    }


# ======================================================================================
# Safety/quality surfacing: data-quality gate (Feature #6) + decision guardrail (Feature #8).
# Both read the daemon's ``runtime_state.extra`` the same way ``preemption_status`` above
# reads "preemption"/"steering" -- additive, so until a daemon is updated to publish these
# keys the endpoints just report the neutral "unavailable" defaults below (no daemon changes
# were made for this feature; the daemon side is a small future follow-up: publish
# ``controller.data_quality_summary()`` / ``controller.guardrail_summary()`` into ``extra``).
# ======================================================================================
def data_quality_status(repo) -> dict:
    """Live data-quality-gate state for the dashboard: current trust score, top reason, and
    whether it's currently forcing a conservative HOLD."""
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    extra = rt.get("extra") or {}
    dq = extra.get("data_quality") or {}
    return {
        "score": dq.get("score"),
        "reasons": dq.get("reasons", []),
        "top_reason": dq.get("top_reason"),
        "gating": bool(dq.get("gating", False)),
        "stale": rt.get("stale", True),
    }


def guardrail_status(repo) -> dict:
    """Live decision-guardrail state for the dashboard: any current findings and whether a
    CRITICAL one is forcing a safe hold this tick."""
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    extra = rt.get("extra") or {}
    gr = extra.get("guardrail") or {}
    return {
        "triggered": bool(gr.get("triggered", False)),
        "critical": bool(gr.get("critical", False)),
        "findings": gr.get("findings", []),
        "stale": rt.get("stale", True),
    }


# ======================================================================================
# Feature #6: daily health + last-night push ("morning report"). Reuses the SAME diagnostics
# battery /diag uses (``app.diagnostics.run_diagnostics``) so the phone and the maintainer's
# /diag never disagree, plus the SAME last-night summary /status already shows. Delivery reuses
# the existing Web Push infra (``push_sender`` + ``push_subscriptions`` above) -- nothing new to
# set up on the client side, the same "Enable alerts" subscription covers this too.
# ======================================================================================
_MORNING_REPORT_LAST_SENT_KEY = "morning_report_last_sent_date"   # settings_kv: "YYYY-MM-DD"
_MORNING_REPORT_LAST_CRITICAL_KEY = "morning_report_last_critical_push"  # settings_kv: ISO ts
_MORNING_REPORT_CRITICAL_COOLDOWN_S = 3600  # an out-of-band DOWN push fires at most once/hour


def build_morning_report(repo) -> dict:
    """{health_verdict, headline, body} for the daily push + the ``GET /diag/morning-report``
    dashboard view. ``health_verdict``/the underlying checks come straight from
    ``run_diagnostics`` (the exact same battery ``/diag`` renders as text); the sleep summary
    comes from the same night-brief ``/status`` uses. Never raises -- diagnostics/night lookups
    are individually guarded so a bad night row or a diagnostics hiccup degrades the wording
    instead of breaking the push."""
    from app.diagnostics import run_diagnostics

    try:
        report = run_diagnostics(repo, run_dir=bridge.run_dir())
    except Exception:
        report = {"verdict": "UNKNOWN", "headline": "diagnostics unavailable", "primary_remedy": None}
    verdict = report.get("verdict", "UNKNOWN")

    night = None
    try:
        nights = repo.recent_nights(1)
        if nights:
            night = _night_brief(nights[-1])
    except Exception:
        night = None

    if night:
        parts = []
        if night.get("total_sleep_min") is not None:
            parts.append(f"{night['total_sleep_min'] / 60.0:.1f}h sleep")
        if night.get("wake_events") is not None:
            parts.append(f"{night['wake_events']} wake-ups")
        if night.get("sleep_efficiency") is not None:
            parts.append(f"{night['sleep_efficiency']:.0f}% efficiency")
        sleep_summary = ", ".join(parts) if parts else "no sleep metrics logged"
    else:
        sleep_summary = "no sleep data yet"

    if verdict == "HEALTHY":
        headline = f"All systems nominal. Last night: {sleep_summary}."
    else:
        headline = f"{verdict}: {report.get('headline', 'see /diag')}"

    body_lines = [f"System: {verdict}", f"Last night: {sleep_summary}"]
    coverage = None
    try:
        nights = repo.recent_nights(1)
        if nights:
            from app import night_coverage
            coverage = night_coverage.for_night(repo.conn, str(nights[-1].date))
            line = night_coverage.sentence(coverage)
            if line:
                body_lines.append(f"Sensors: {line}")
    except Exception:
        coverage = None
    if verdict != "HEALTHY" and report.get("primary_remedy"):
        body_lines.append(f"Fix: {report['primary_remedy']}")

    return {
        "health_verdict": verdict,
        "headline": headline,
        "body": "\n".join(body_lines),
        "night": night,
        "coverage": coverage,
        "generated_at": report.get("generated_at"),
    }


def _kv_get_json(repo, key: str):
    import json as _json
    row = repo.conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
    if not row:
        return None
    try:
        return _json.loads(row["value"])
    except Exception:
        return None


def _kv_set_json(repo, key: str, value) -> None:
    import json as _json
    repo.conn.execute(
        "INSERT INTO settings_kv (key, value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, _json.dumps(value)))
    repo.conn.commit()


def maybe_send_morning_report(repo, force: bool = False) -> dict:
    """Send the morning-report push, self-throttled so it's safe to call this often (e.g. from
    a Scheduled Task hitting ``POST /diag/morning-report/send`` every 15-30 min, not just once
    at dawn): at most ONE routine push per calendar day, PLUS at most one immediate push per
    hour whenever the live health verdict is DOWN (so a real outage doesn't have to wait for
    morning) -- covers "allow an immediate push...rate-limited to once per hour" without a
    second code path. ``force=True`` (an explicit maintainer call) bypasses the throttle, e.g.
    for testing that push delivery itself works.

    This IS the "once-per-day send" scheduling hook: call it from any external timer that hits
    the token-gated endpoint; no daemon/background-thread change was needed because the
    self-throttle makes frequent polling safe and correct."""
    report = build_morning_report(repo)
    verdict = report["health_verdict"]
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    is_critical = verdict == "DOWN"

    if force:
        should_send, reason = True, "forced"
    elif is_critical:
        last_critical = _kv_get_json(repo, _MORNING_REPORT_LAST_CRITICAL_KEY)
        age = _MORNING_REPORT_CRITICAL_COOLDOWN_S + 1
        if last_critical:
            try:
                age = (now - datetime.fromisoformat(last_critical)).total_seconds()
            except Exception:
                pass
        should_send, reason = age >= _MORNING_REPORT_CRITICAL_COOLDOWN_S, "critical_now"
    else:
        last_sent = _kv_get_json(repo, _MORNING_REPORT_LAST_SENT_KEY)
        should_send, reason = last_sent != today, "daily"

    if not should_send:
        return {"sent": False, "reason": "throttled", "trigger": reason, "report": report}

    subs = list_push_subscriptions(repo)
    title = "SleepCtl: system needs attention" if is_critical else "Last night's report is ready"
    result = _phone_push(repo, title, report["body"], tag="sleepctl-morning-report",
                         level="time-sensitive" if is_critical else "active",
                         subscriptions=subs)

    if is_critical:
        _kv_set_json(repo, _MORNING_REPORT_LAST_CRITICAL_KEY, now.isoformat())
    else:
        _kv_set_json(repo, _MORNING_REPORT_LAST_SENT_KEY, today)

    return {
        "sent": result.ok, "reason": result.reason or "sent", "trigger": reason,
        "push": {"sent": result.sent, "failed": result.failed},
        "report": report,
    }


# ============================================================================
# Nighttime failure push: a device gone offline, an empty water reservoir, a wedged
# command queue, or the daemon's own data going stale while someone is actually in bed
# are exactly the failures a resident must not discover by lying there uncomfortable at
# 3am. Fired from the DAEMON TICK (both live_daemon.py and run_daemon.py) rather than
# piggy-backed on an API request like the health-monitor alerts above -- nobody has the
# web app open to generate a request at 3am, so a request-driven-only check would
# silently never fire overnight. Delivery/throttle mirror the morning report above:
# ``push_sender.deliver_custom`` + a settings_kv last-sent timestamp per condition,
# auto-cleared the moment the condition resolves so a recurrence re-alerts instead of
# waiting out the rest of the hour.
# ============================================================================
_STUCK_COMMAND_THRESHOLD_S = 600     # oldest pending command older than this -> queue looks wedged
_STALE_AT_NIGHT_THRESHOLD_S = 300    # runtime_state older than this WHILE someone's in bed -> quiet loop
_NIGHT_FAILURE_RATE_LIMIT_S = 3600   # at most one push per condition per hour
_NIGHT_WINDOW_START_HOUR = 21        # fallback "probably asleep" window (21:00-09:00) for when
_NIGHT_WINDOW_END_HOUR = 9           # bed presence isn't (yet) known, e.g. right at lights-out
# Water-loop/capacity + frozen-telemetry device-health conditions (see
# ``_detect_thermal_failure_conditions`` below) are pushed under a WIDER gate than the
# original four -- a stuck prime or an air-bound loop is a device-health problem, not just a
# 3am comfort issue, so they alert whenever the bed is actively being driven, not only at
# night/with confirmed presence (see ``check_and_alert_failures``).
_THERMAL_FAILURE_CODES = {"stuck_prime", "reduced_capacity", "low_water", "frozen_telemetry"}
_NIGHT_FAILURE_CODES = ({"device_offline", "reservoir_empty", "stuck_commands", "bed_not_following",
                        "data_stale_at_night", "hold_temperature"} | _THERMAL_FAILURE_CODES)
_NIGHT_FAILURE_LAST_SENT_PREFIX = "night_failure_last_sent__"  # + code -> settings_kv: ISO ts
# Night INFORMATION pushes (not failures): the bed is coping, but you'd want to know. Their
# throttle is sticky (not cleared when the condition ends) and long, so a Watch that drops
# in and out, or a Pod schedule that keeps trying, is one notification, not a stream.
_NIGHT_INFO_CODES = {"no_hr_source", "external_cold_blocked"}
_NIGHT_FAILURE_CODES = _NIGHT_FAILURE_CODES | _NIGHT_INFO_CODES
_NO_HR_RATE_LIMIT_S = 10 * 3600          # once a night
_COLD_BLOCKED_RATE_LIMIT_S = 3 * 3600
_COLD_BLOCKED_LOOKBACK_S = 15 * 60
_THERMAL_HISTORY_HOURS = 1           # state_history window fed to the thermal detectors
_THERMAL_HISTORY_LIMIT = 200


def _in_night_window(now: datetime) -> bool:
    """True during the configured night hours (default 21:00-09:00, wrapping past midnight) --
    the fallback "probably asleep" signal for when bed presence isn't available (e.g. right at
    lights-out, before the Pod has detected anyone lying down). A standalone, monkeypatchable
    seam so tests can force day/night context deterministically instead of depending on the
    wall clock at whatever moment the suite happens to run."""
    h = now.hour
    if _NIGHT_WINDOW_START_HOUR <= _NIGHT_WINDOW_END_HOUR:
        return _NIGHT_WINDOW_START_HOUR <= h < _NIGHT_WINDOW_END_HOUR
    return h >= _NIGHT_WINDOW_START_HOUR or h < _NIGHT_WINDOW_END_HOUR


def _oldest_pending_command_age_s(repo, now: datetime) -> "float | None":
    row = repo.conn.execute(
        "SELECT ts FROM commands WHERE status='pending' ORDER BY id ASC LIMIT 1"
    ).fetchone()
    if not row or not row["ts"]:
        return None
    try:
        ts = datetime.fromisoformat(row["ts"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (now - ts).total_seconds()
    except Exception:
        return None


def _detect_failure_conditions(rt: dict, repo, now: datetime) -> list[dict]:
    """Detection of the four nighttime-failure conditions from ``runtime_state`` (+ one indexed
    read of the pending-commands queue) -- independent of whether it's currently "night" or
    live; that gating belongs to the caller (``check_and_alert_failures``) so this stays simple
    to unit test against a hand-built runtime_state, the same way
    ``health_monitor.evaluate_health`` does. Returns ``{code, severity, title, body}`` dicts."""
    extra = rt.get("extra") or {}
    device = extra.get("device") or {}
    if not isinstance(device, dict):
        device = {}
    out: list[dict] = []

    if device.get("online") is False or extra.get("device_error"):
        detail = extra.get("device_error") or "the bed/hub is reporting offline"
        out.append({
            "code": "device_offline", "severity": "critical",
            "title": "Bed alert: device offline",
            "body": f"The controller can't reach the bed ({detail}). It won't heat or cool "
                    "until this clears.",
        })

    if device.get("has_water") is False:
        out.append({
            "code": "reservoir_empty", "severity": "critical",
            "title": "Bed alert: water reservoir empty",
            "body": "The water reservoir is empty — the bed can't heat/cool. Refill and prime.",
        })

    # The bed is online but does not take its temperatures (sleepctl.controller.bed_delivery):
    # on 2026-12-21/22 that went two nights without a word. Not said twice when it is offline.
    owed = _off_alert(extra.get("off_pending"), now)
    if owed:
        out.append(owed)
    dv = extra.get("bed_delivery")
    ah = extra.get("app_hold")
    # A temperature you set speaks for itself (below), once per temperature.
    lost = isinstance(dv, dict) and dv.get("state") == "failed" and not isinstance(ah, dict)
    if isinstance(ah, dict) and not out:
        alert = _hold_alert(ah)
        if alert:
            out.append(alert)
    if lost and not out:
        off = isinstance(dv, dict) and dv.get("side_off") is True
        out.append({
            "code": "bed_not_following", "severity": "critical",
            "title": "Bed alert: temperature not changing",
            "body": ("The bed has not taken its temperature after several tries"
                     + (" — your side reads switched off" if off else "")
                     + ". In the Eight Sleep app, check that your side is on and that you are "
                       "set to the side you sleep on."),
        })

    stuck_age = _oldest_pending_command_age_s(repo, now)
    if stuck_age is not None and stuck_age >= _STUCK_COMMAND_THRESHOLD_S:
        out.append({
            "code": "stuck_commands", "severity": "critical",
            "title": "Bed alert: commands not applying",
            "body": f"A command has been queued for {int(stuck_age // 60)} min without being "
                    "applied — the controller may be wedged.",
        })

    bed_presence = bool(extra.get("bed_presence"))
    data_age = None
    if rt.get("updated"):
        try:
            ts = datetime.fromisoformat(rt["updated"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            data_age = (now - ts).total_seconds()
        except Exception:
            data_age = None
    if bed_presence and data_age is not None and data_age >= _STALE_AT_NIGHT_THRESHOLD_S:
        out.append({
            "code": "data_stale_at_night", "severity": "critical",
            "title": "Bed alert: controller gone quiet",
            "body": f"You're in bed but the controller hasn't reported in {int(data_age // 60)} "
                    "min — the loop may have stalled.",
        })

    return out


_OFF_ALERT_AFTER_S = 60.0


def _off_alert(owed, now: datetime) -> "dict | None":
    """You switched the bed off, and a minute later it still has not confirmed it."""
    try:
        since = datetime.fromisoformat(str(owed["since"]))
        since = since if since.tzinfo else since.astimezone()
        if (now - since).total_seconds() < _OFF_ALERT_AFTER_S:
            return None
        return {"code": "bed_not_off", "severity": "critical",
                "title": "Your bed is still on",
                "body": "You switched it off, but the bed has not confirmed it. It is still being "
                        "tried. To be sure, switch your side off in the Eight Sleep app or unplug "
                        "the hub.", "once": str(owed["since"])}
    except (KeyError, TypeError, ValueError):
        return None


def _hold_alert(ah: dict) -> "dict | None":
    """The one push for a temperature you set (daemon app_hold.py decides ``problem``)."""
    kind = ah.get("problem") or ("not_taken" if ah.get("state") == "not_following" else None)
    if kind == "not_taken" and ah.get("state") == "on":
        return None                             # it took it after all
    if kind not in ("not_taken", "slow", "drift") or ah.get("target_f") is None:
        return None
    want = f"{float(ah['target_f']):.0f}°F"
    bed = ah.get("bed_f")
    now = f" (it is at {float(bed):.0f}°F)" if isinstance(bed, (int, float)) else ""
    title, body = {
        "not_taken": ("Your bed temperature was not taken",
                      f"The bed has not taken your {want}. In the Eight Sleep app, check that "
                      "your side is on and that you are set to the side you sleep on."),
        "slow": ("Your bed is slow to get there",
                 f"The bed has not reached your {want} in the usual time{now}. Check the water "
                 "level and the hose; in the Eight Sleep app, check that your side is on."),
        "drift": ("Your bed moved off your temperature",
                  f"The bed has been away from your {want} for 10 minutes{now}. Check in the "
                  "Eight Sleep app that your side is on, and check the water level."),
    }[kind]
    return {"code": "hold_temperature", "severity": "critical", "title": title,
            "body": body + " It is still being sent.", "once": str(ah.get("at")), "kind": kind}


def _detect_thermal_failure_conditions(rt: dict, repo, now: datetime) -> list[dict]:
    """Water-loop/capacity + frozen-telemetry device-health conditions, from the pure
    ``sleepctl.diagnostics_thermal`` engine fed by ``state_history`` (already-recorded trend
    data -- no new sampling needed, see ``Repository.record_state_snapshot``). Independent of
    gating, mirroring ``_detect_failure_conditions`` above: never raises, degrades to an empty
    list on any error so a bad history row can never break the daemon tick that calls this."""
    extra = rt.get("extra") or {}
    device = extra.get("device") or {}
    if not isinstance(device, dict):
        device = {}
    out: list[dict] = []
    try:
        from sleepctl.diagnostics_thermal import analyze_thermal_capacity, detect_frozen_telemetry
        history = repo.state_history(hours=_THERMAL_HISTORY_HOURS, limit=_THERMAL_HISTORY_LIMIT)
        capacity = analyze_thermal_capacity(device, history, now.isoformat())
        status = capacity.get("status")
        if status == "stuck_prime":
            out.append({
                "code": "stuck_prime", "severity": "critical",
                "title": "Bed alert: prime stuck",
                "body": capacity.get("remedy") or capacity.get("reason") or
                        "Priming has been running far longer than it should.",
            })
        elif status == "reduced_capacity":
            out.append({
                "code": "reduced_capacity", "severity": "critical",
                "title": "Bed alert: reduced thermal capacity",
                "body": capacity.get("remedy") or capacity.get("reason") or
                        "The bed isn't responding to strong thermal commands.",
            })
        elif status == "low_water":
            out.append({
                "code": "low_water", "severity": "warning",
                "title": "Bed alert: low water",
                "body": capacity.get("remedy") or capacity.get("reason") or
                        "The reservoir is reporting low.",
            })

        frozen = detect_frozen_telemetry(history)
        if frozen.get("status") == "frozen_telemetry":
            out.append({
                "code": "frozen_telemetry", "severity": "critical",
                "title": "Bed alert: telemetry frozen",
                "body": frozen.get("remedy") or frozen.get("reason") or
                        "bed_temp_f/device_level haven't changed in a while despite active control.",
            })
    except Exception:
        pass
    return out


def _detect_night_info_conditions(rt: dict, repo, now: datetime) -> list[dict]:
    """"No heart-rate source tonight" (the session is running on the learned no-signal curve)
    and "Pod schedule tried to cool you -- blocked" (the daemon refused an outside cold change).
    Both are handled already, so they never break through Focus: an evening one makes a sound
    (you're probably still awake and can put the Watch on), one after midnight is silent and
    waits in Notification Center."""
    extra = rt.get("extra") or {}
    out: list[dict] = []
    local = datetime.now()
    level = "active" if 19 <= local.hour <= 23 else "passive"
    try:
        curve = extra.get("curve") or {}
        if curve.get("active"):
            out.append({
                "code": "no_hr_source", "severity": "info", "level": level,
                "rate_limit_s": _NO_HR_RATE_LIMIT_S,
                "title": "No heart-rate source tonight",
                "body": ("The bed is following your learned bedtime curve because no heart rate "
                         "is coming in. Put the Watch on (or start it from the phone) to steer "
                         "live."),
            })
    except Exception:
        pass
    try:
        since = (local - timedelta(seconds=_COLD_BLOCKED_LOOKBACK_S)).isoformat()
        hits = [e for e in repo.recent_events(limit=20, category="device", since_iso=since)
                if e.get("code") == "external_cold_refused"]
        if hits:
            data = hits[0].get("data") or {}
            obs = data.get("observed_f")
            what = f" to {float(obs):.0f}°F" if isinstance(obs, (int, float)) else ""
            out.append({
                "code": "external_cold_blocked", "severity": "info", "level": "passive",
                "rate_limit_s": _COLD_BLOCKED_RATE_LIMIT_S,
                "title": "Pod schedule tried to cool you — blocked",
                "body": (f"Something outside SleepCtl (the Eight Sleep app or its schedule) set "
                         f"the bed{what} at night. It was put back to your level"
                         f"{f' ({len(hits)} times)' if len(hits) > 1 else ''}."),
            })
    except Exception:
        pass
    return out


def check_and_alert_failures(repo) -> list[dict]:
    """The nighttime-failure detector + pusher. Meant to be called on every daemon tick (both
    daemons) so a silent failure gets a phone push even with no browser tab open to drive the
    request-based health monitor above -- and it's cheap/idempotent enough to also back
    ``GET /alerts/active`` for the web app's banner.

    Gated on it actually mattering, LIVE mode (not the simulator/dry-run) always required, plus
    one of two applicability gates depending on the condition:
      * the original four (``device_offline``, ``reservoir_empty``, ``stuck_commands``,
        ``data_stale_at_night``) need "night context" (bed presence, or within the configured
        night window -- see ``_in_night_window``) -- they're comfort/safety issues that matter
        most while someone's actually trying to sleep.
      * the water-loop/capacity + frozen-telemetry conditions (``_THERMAL_FAILURE_CODES``) are
        DEVICE-HEALTH problems, not just a 3am comfort issue -- a stuck prime or an air-bound
        loop matters whenever the bed is actively being driven, so they also fire while the
        controller is powered on and not in away mode, even mid-day with nobody (yet) detected
        in bed (bed-presence sensing is itself unreliable -- see eightsleep_cloud.py).
    Outside its gate a condition is still logged via ``repo.log_event`` for forensics, but
    NOTHING is pushed for it.

    Each condition pushes at most once per hour (persisted via the same settings_kv
    last-sent-timestamp pattern the morning report throttle uses) and that throttle is cleared
    the instant the condition is no longer active, so a recurrence re-alerts immediately instead
    of waiting out the rest of the hour."""
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    extra = rt.get("extra") or {}
    now = datetime.now(timezone.utc)

    conditions = _detect_failure_conditions(rt, repo, now)
    conditions += _detect_thermal_failure_conditions(rt, repo, now)
    conditions += _detect_night_info_conditions(rt, repo, now)
    active_codes = {c["code"] for c in conditions}

    # Auto-clear any per-condition throttle whose condition is no longer active, so the NEXT
    # time it appears it re-alerts right away rather than waiting out the rest of the hour.
    # (Not the information pushes: theirs is sticky on purpose, see _NIGHT_INFO_CODES.)
    for code in _NIGHT_FAILURE_CODES - active_codes - _NIGHT_INFO_CODES - {"hold_temperature"}:
        key = _NIGHT_FAILURE_LAST_SENT_PREFIX + code
        if _kv_get_json(repo, key):
            _kv_set_json(repo, key, None)

    live = bool(extra.get("live", False))
    dry_run = bool(extra.get("dry_run", False))
    bed_presence = bool(extra.get("bed_presence"))
    night_context = bed_presence or _in_night_window(now)
    device_active = bool(extra.get("power_on", True)) and not bool(extra.get("away", False))
    comfort_matters = live and not dry_run and night_context
    device_health_matters = live and not dry_run and (night_context or device_active)

    if not (comfort_matters or device_health_matters
            or (live and not dry_run and any(c.get("once") for c in conditions))):
        for cond in conditions:
            try:
                repo.log_event("alert", "info", cond["code"],
                               f"(not paging: outside live/night gate) {cond['body']}", cond)
            except Exception:
                pass
        return []

    subs = None
    result: list[dict] = []
    for cond in conditions:
        code_matters = (device_health_matters if cond["code"] in _THERMAL_FAILURE_CODES
                        else comfort_matters)
        if cond.get("once"):            # you set it just now: whatever the hour
            code_matters = live and not dry_run
        if not code_matters:
            try:
                repo.log_event("alert", "info", cond["code"],
                               f"(not paging: outside live/night gate) {cond['body']}", cond)
            except Exception:
                pass
            continue
        result.append(cond)
        key = _NIGHT_FAILURE_LAST_SENT_PREFIX + cond["code"]
        last_sent = _kv_get_json(repo, key)
        should_push = True
        if cond.get("once"):
            should_push = last_sent != cond["once"]
        elif last_sent:
            try:
                age = (now - datetime.fromisoformat(last_sent)).total_seconds()
                should_push = age >= cond.get("rate_limit_s", _NIGHT_FAILURE_RATE_LIMIT_S)
            except Exception:
                should_push = True
        try:
            if not cond.get("once"):
                repo.log_event("alert",
                               "warn" if should_push and cond["code"] not in _NIGHT_INFO_CODES
                               else "info", cond["code"], cond["body"], cond)
            elif should_push:                      # listed in the morning's bed report
                repo.log_event("alert", "warn", "bed_temp_alert", cond["body"], cond)
        except Exception:
            pass
        if should_push:
            if subs is None:
                subs = list_push_subscriptions(repo)
            _phone_push(repo, cond["title"], cond["body"],
                        tag=f"sleepctl-night-{cond['code']}",
                        level=cond.get("level", "time-sensitive"), subscriptions=subs)
            _kv_set_json(repo, key, cond.get("once") or now.isoformat())

    return result


# ---------------------------------------------------------------- pre-bed readiness alert
# The preflight only helps if somebody runs it, and nobody remembers to run a health check before
# bed. Worse, the failure detector above is deliberately a NIGHTTIME pager: it fires once you're
# already in bed, which is the point for "the reservoir just ran dry" and exactly the wrong time
# for "the daemon has been dead since this afternoon" -- by then the night is already lost and
# there is nothing to do but sleep through it.
#
# So: check ONCE in the evening, before the night window opens, while there is still time to fix
# something. Runs at most once per calendar day (the full battery is far too expensive for a
# per-tick path) and only pages on NO_GO -- a degraded night still goes ahead.
_PREBED_LAST_RUN_KEY = "prebed_readiness_last_run"      # settings_kv -> ISO date string
_PREBED_LAST_VERDICT_KEY = "prebed_readiness_last_verdict"
_PREBED_LEAD_HOURS = 2                                  # how long before the night window to check

#: ...and how far INTO the night window to keep re-checking. A single check two hours out cannot
#: see a failure that arrives afterwards, and that is the failure that actually happened: on
#: 2026-09-05 the band was still streaming at 18:52, so the evening check said GO; it dropped
#: shortly after, and the user went to bed at 21:40 with a dead feed, no page, and no data at all
#: from the night. Nothing re-evaluated between the check and lights-out.
_PREBED_TRAIL_HOURS = 2


def _prebed_window(now: datetime) -> bool:
    """True from a couple of hours before the night window until a couple of hours into it."""
    start = (_NIGHT_WINDOW_START_HOUR - _PREBED_LEAD_HOURS) % 24
    end = (_NIGHT_WINDOW_START_HOUR + _PREBED_TRAIL_HOURS) % 24
    h = now.hour
    return start <= h < end if start <= end else (h >= start or h < end)


def check_pre_bed_readiness(repo, now: datetime | None = None, force: bool = False) -> dict | None:
    """Run the preflight once each evening; page if tonight is a NO_GO.

    Returns the pushed condition dict, or None when nothing was pushed (outside the window,
    already run today, or the verdict was GO/GO_DEGRADED). ``force`` bypasses the window and the
    once-a-day guard, for ``POST /diag/action/preflight-alert`` and tests.

    Best-effort throughout: this is called from the control tick, and no failure here may affect
    the loop."""
    now = now or datetime.now(timezone.utc)
    if not force:
        if not _prebed_window(now):
            return None
        # ONE PAGE PER NIGHT, BUT KEEP LOOKING UNTIL LIGHTS-OUT.
        #
        # The once-a-day guard used to stop the check running again at all, which meant a GO at
        # 19:00 silenced everything for the rest of the evening -- including the band dying at
        # 19:30. What must not repeat is the PAGE, not the evaluation. So a stored NO_GO ends it
        # for the night; a stored GO leaves the door open for the verdict to get worse.
        already = _kv_get_json(repo, _PREBED_LAST_RUN_KEY) == now.date().isoformat()
        if already and _kv_get_json(repo, _PREBED_LAST_VERDICT_KEY) == "NO_GO":
            return None
        _kv_set_json(repo, _PREBED_LAST_RUN_KEY, now.date().isoformat())

    try:
        from sleepctl.preflight import evaluate
        rep = evaluate(repo, want_sensor=True)
    except Exception as exc:
        try:
            repo.log_event("alert", "info", "prebed_readiness",
                           f"pre-bed readiness check failed to run: {exc!r}", None)
        except Exception:
            pass
        return None

    try:
        _kv_set_json(repo, _PREBED_LAST_VERDICT_KEY, rep.verdict)
    except Exception:
        pass
    if rep.verdict != "NO_GO":
        try:
            repo.log_event("alert", "info", "prebed_readiness",
                           f"pre-bed readiness: {rep.verdict}", {"verdict": rep.verdict})
        except Exception:
            pass
        return None

    reasons = "; ".join(b.title for b in rep.blocking) or "unknown"
    cond = {
        "code": "prebed_not_ready",
        "title": "Tonight will not work",
        "body": (f"Preflight says NO-GO: {reasons}. There is still time to fix it — "
                 f"see the Alerts tab or run scripts\\doctor.ps1."),
        "verdict": rep.verdict,
        "blocking": [b.id for b in rep.blocking],
    }
    try:
        repo.log_event("alert", "warn", cond["code"], cond["body"], cond)
    except Exception:
        pass
    try:
        _phone_push(repo, cond["title"], cond["body"], tag="sleepctl-prebed",
                    level="time-sensitive")
    except Exception:
        pass
    return cond


def send_test_night_alert(repo) -> dict:
    """Send a single TEST nighttime-failure push end-to-end (bypassing the live/night gate and
    the per-condition throttle) so delivery can be verified without waiting for a real failure
    or faking runtime_state -- same delivery path (``push_sender.deliver_custom``) real
    conditions use. Backs ``POST /diag/action/test-alert``."""
    subs = list_push_subscriptions(repo)
    result = _phone_push(
        repo, "SleepCtl test alert",
        "Test of the nighttime failure push — if this arrived, delivery works.",
        tag="sleepctl-night-test", level="time-sensitive", subscriptions=subs)
    try:
        repo.log_event("alert", "info", "test_alert", "test nighttime failure push sent",
                       {"sent": result.sent, "failed": result.failed, "ok": result.ok})
    except Exception:
        pass
    return {"ok": result.ok, "sent": result.sent}


# ================================================================================
# Daytime pushes: "Last night's report is ready" and "Remote access is down".
# Called every daemon tick next to the pre-bed check; self-throttled through settings_kv.
# ================================================================================
_REPORT_AUTO_KEY = "morning_report_auto_for_night"     # settings_kv -> the night date it covered
_REPORT_HOURS = (5, 13)                                 # local hours a morning report may go out
_REMOTE_DOWN_SINCE_KEY = "remote_access_down_since"     # settings_kv -> ISO ts first seen down
_REMOTE_DOWN_SENT_KEY = "remote_access_down_push_date"  # settings_kv -> local date pushed
_REMOTE_DOWN_GRACE_S = 30 * 60
_ILLNESS_SENT_KEY = "illness_watch_push_date"
_REMOTE_PUSH_HOURS = (8, 22)


def _session_idle(rt: dict) -> bool:
    extra = rt.get("extra") or {}
    state = str(extra.get("state") or rt.get("state") or "").upper()
    return state in ("", "IDLE", "OFF", "NONE")


def check_daytime_alerts(repo, now: datetime | None = None) -> list[str]:
    """Returns the codes pushed this call (for tests/logging). Never raises."""
    local = now or datetime.now()
    pushed: list[str] = []
    try:
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    except Exception:
        rt = {}

    # 1. Last night's report, once the night is closed out (the summary row is written when
    # you get up) and the bed is idle -- never mid-session, never for a nap.
    try:
        if _REPORT_HOURS[0] <= local.hour < _REPORT_HOURS[1] and _session_idle(rt):
            nights = repo.recent_nights(1)
            night = nights[-1] if nights else None
            nd = str(getattr(night, "date", "") or "")
            fresh = False
            if nd:
                try:
                    age_days = (local.date() - datetime.fromisoformat(nd[:10]).date()).days
                    fresh = 0 <= age_days <= 1
                except Exception:
                    fresh = False
            if fresh and _kv_get_json(repo, _REPORT_AUTO_KEY) != nd:
                _kv_set_json(repo, _REPORT_AUTO_KEY, nd)
                res = maybe_send_morning_report(repo)
                if res.get("sent"):
                    pushed.append("report_ready")
    except Exception as exc:
        try:
            repo.log_event("alert", "info", "report_ready", f"morning report push skipped: {exc!r}",
                           None)
        except Exception:
            pass

    # 1b. The illness watch (learning.morning.readiness): once a day, in the morning.
    try:
        if 6 <= local.hour < 12 and _kv_get_json(repo, _ILLNESS_SENT_KEY) != local.date().isoformat():
            from sleepctl.learning import morning
            r = morning.readiness(repo.conn, local.date())
            if r.get("illness_watch"):
                _kv_set_json(repo, _ILLNESS_SENT_KEY, local.date().isoformat())
                _phone_push(repo, "Take it easy today", r.get("illness_text") or "",
                            tag="sleepctl-illness", level="active")
                pushed.append("illness_watch")
    except Exception:
        pass

    # 2. Remote access (Tailscale funnel) down for 30+ minutes: one push a day, daytime only.
    # It never affects sleep control, so it waits for waking hours and never breaks Focus.
    try:
        from app.diagnostics import _check_remote_access
        chk = _check_remote_access(bridge.run_dir())
        if chk.get("status") == "warn":
            since = _kv_get_json(repo, _REMOTE_DOWN_SINCE_KEY)
            if not since:
                _kv_set_json(repo, _REMOTE_DOWN_SINCE_KEY, local.isoformat())
            else:
                down_s = (local - datetime.fromisoformat(since)).total_seconds()
                today = local.date().isoformat()
                if (down_s >= _REMOTE_DOWN_GRACE_S
                        and _REMOTE_PUSH_HOURS[0] <= local.hour < _REMOTE_PUSH_HOURS[1]
                        and _kv_get_json(repo, _REMOTE_DOWN_SENT_KEY) != today):
                    _kv_set_json(repo, _REMOTE_DOWN_SENT_KEY, today)
                    body = ("You can't reach the bed from outside your home network. The bed "
                            "itself is fine.")
                    if chk.get("remedy"):
                        body += f" Fix: {chk['remedy']}"
                    _phone_push(repo, "Remote access is down", body[:400],
                                tag="sleepctl-remote-access", level="active")
                    try:
                        repo.log_event("alert", "info", "remote_access_down", body[:400], None)
                    except Exception:
                        pass
                    pushed.append("remote_access_down")
        elif chk.get("status") == "ok":
            if _kv_get_json(repo, _REMOTE_DOWN_SINCE_KEY):
                _kv_set_json(repo, _REMOTE_DOWN_SINCE_KEY, None)
    except Exception:
        pass
    return pushed


# ================================================================================
# The night on the iPhone's lock screen / Dynamic Island / StandBy (a Live Activity the app
# starts; ios/Widgets/NightLiveActivity.swift). The box keeps it current with liveactivity
# pushes on change (at most every 2 min, at least every 15 min so it never goes stale while the
# night runs) and ends it once the session is over. Keys match the Swift ContentState.
# ================================================================================
_LA_KEY = "live_activity_last"
_LA_MIN_GAP_S = 120.0
_LA_HEARTBEAT_S = 900.0
_LA_PHASES = {"induction": "Falling asleep", "maintenance": "Asleep",
              "wake_recovery": "Back to sleep", "wake_window": "Wake window",
              "calibration": "Calibrating"}


def _dial_of(level) -> float | None:
    try:
        return round(float(level) / 10.0, 1)
    except (TypeError, ValueError):
        return None


def live_activity_state(rt: dict) -> dict:
    extra = rt.get("extra") or {}
    state = str(rt.get("state") or "").lower()
    wake = extra.get("wake") or {}
    w = str(wake.get("wake_time") or "")
    alarm = (w[11:16] if "T" in w else w[:5]) or None
    snz = str(((extra.get("wake_alert") or {}).get("snoozed_until")) or "")
    snoozed = (snz[11:16] if "T" in snz else snz[:5]) or None
    out = {"dial": _dial_of(extra.get("device_level")),
           "headingDial": _dial_of(rt.get("target_level")),
           "bedF": (round(float(rt["bed_temp_f"]), 1)
                    if isinstance(rt.get("bed_temp_f"), (int, float)) else None),
           "stage": (str(rt.get("stage")) if rt.get("stage") not in (None, "unknown") else None),
           "phase": _LA_PHASES.get(state), "alarm": alarm, "snoozedUntil": snoozed}
    return {k: v for k, v in out.items() if v is not None}


def update_live_activity(repo, now: datetime | None = None, transport=None) -> str | None:
    """Push the night's state to any running Live Activity. Returns what it did, or None."""
    try:
        if not apns.live_activity_tokens(repo.conn):
            return None
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
        state = str(rt.get("state") or "").lower()
        running = state in _LA_PHASES and not rt.get("stale")
        cs = live_activity_state(rt)
        sig = json.dumps({k: cs.get(k) for k in ("dial", "headingDial", "stage", "phase",
                                                  "alarm", "snoozedUntil")}, sort_keys=True)
        last = _kv_get_json(repo, _LA_KEY) or {}
        t = (now or datetime.now(timezone.utc)).timestamp()
        age = t - float(last.get("at") or 0.0)
        if running:
            if (sig != last.get("sig") and age >= _LA_MIN_GAP_S) or age >= _LA_HEARTBEAT_S:
                res = apns.send_live_activity(repo.conn, cs, "update", transport=transport)
                _kv_set_json(repo, _LA_KEY, {"sig": sig, "at": t, "running": True})
                return "update" if res.ok else f"update failed: {res.reason}"
            return None
        if last.get("running") or (state in ("idle", "off") and age >= _LA_HEARTBEAT_S):
            res = apns.send_live_activity(repo.conn, cs, "end", transport=transport)
            _kv_set_json(repo, _LA_KEY, {"sig": sig, "at": t, "running": False})
            return "end" if res.ok else f"end failed: {res.reason}"
    except Exception:
        return None
    return None


# ================================================================================
# The Watch's (and the phone Home's) day at a glance: one small payload the Watch fetches every
# ~15 min, then picks its screen from the clock and from whether it is home (ios/Shared/
# DayContext.swift). Everything optional; any part that fails is left out.
# ================================================================================
DAYLIGHT_GOAL_MIN = 30          # minutes outdoors a day (morning best for the body clock)
CAFFEINE_CLEAR_H = 8            # last caffeine this long before bed
CAFFEINE_CUTOFF_LATEST_H = 14   # ...and never later than this hour (the disruptor analysis' line)


def _health_today(repo, metric: str, now: datetime) -> tuple[float, str | None]:
    """(sum today, local HH:MM of the latest sample) for an apple_health metric."""
    total, last = 0.0, None
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        rows = repo.conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? AND ts >= ?",
                                 (metric, (start - timedelta(days=1)).isoformat())).fetchall()
    except Exception:
        return total, last
    latest = None
    for ts, v in rows:
        try:
            d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            d = d.astimezone().replace(tzinfo=None) if d.tzinfo else d
        except Exception:
            continue
        if d >= start and v is not None:
            total += float(v)
            if latest is None or d > latest:
                latest = d
    return total, (latest.strftime("%H:%M") if latest else None)


# ================================================================================
# Home / away (the phone's geofence, or the Watch / phone reaching the box at home):
# arriving home in the evening lets the wind-down fire on the lights you switch on, and a
# night away (not home by 21:00-03:00 for 2+ h, or leaving on a planned trip day) turns the bed's
# away mode on, off again when you are back. docs/HOME_BASE.md.
# ================================================================================
_PRESENCE_KEY = "presence"
AWAY_AFTER_H = 2.0


def presence_state(repo) -> dict:
    return _kv_get_json(repo, _PRESENCE_KEY) or {}


def presence_update(repo, at_home: bool, source: str = "phone", now: datetime | None = None) -> dict:
    now = now or datetime.now()
    prev = presence_state(repo)
    changed = prev.get("at_home") is None or bool(prev.get("at_home")) != bool(at_home)
    st = dict(prev)
    st.update({"at_home": bool(at_home), "source": str(source)[:20],
               "seen": now.isoformat(timespec="seconds")})
    if changed:
        st["since"] = now.isoformat(timespec="seconds")
    actions: list[str] = []
    if changed and at_home:
        bridge.enqueue_command(repo.conn, "arrived_home", {"source": source})
        actions.append("arrived_home")
        if st.pop("auto_away", False):
            bridge.enqueue_command(repo.conn, "away_off", {"source": "presence"})
            actions.append("away_off")
    elif changed and not at_home:
        # leaving on the departure day of a saved travel plan: away mode now
        try:
            from sleepctl.learning import shift_plan
            p = shift_plan.active(repo.conn) or {}
            dep = next((d for d in p.get("days") or [] if d.get("phase") == "travel"), None)
            if dep and dep.get("date") == now.date().isoformat() and not st.get("auto_away"):
                bridge.enqueue_command(repo.conn, "away_on", {"source": "presence"})
                st["auto_away"] = True
                actions.append("away_on (trip)")
        except Exception:
            pass
    _kv_set_json(repo, _PRESENCE_KEY, st)
    if actions:
        try:
            repo.log_event("presence", "info", "presence_change",
                           f"{'home' if at_home else 'away'} ({source}): {', '.join(actions)}",
                           {"at_home": at_home, "actions": actions})
        except Exception:
            pass
    return {"at_home": bool(at_home), "changed": changed, "actions": actions}


def check_presence_automation(repo, now: datetime | None = None) -> str | None:
    """Away mode for a night you are not home: not home for 2+ h during 21:00-03:00 and no
    session running. Called every daemon tick; returns what it did."""
    now = now or datetime.now()
    st = presence_state(repo)
    if st.get("auto_away"):
        # someone is in the bed after all (a geofence that missed the way home): undo it
        try:
            rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
            if (rt.get("extra") or {}).get("bed_presence"):
                bridge.enqueue_command(repo.conn, "away_off", {"source": "presence"})
                st.update({"auto_away": False, "at_home": True,
                           "since": now.isoformat(timespec="seconds"), "source": "bed"})
                _kv_set_json(repo, _PRESENCE_KEY, st)
                repo.log_event("presence", "info", "auto_away_undone",
                               "someone is in bed: away mode off", None)
                return "away_off"
        except Exception:
            pass
        return None
    if not st or st.get("at_home") is not False:
        return None
    if not (now.hour >= 21 or now.hour < 3):
        return None
    try:
        since = datetime.fromisoformat(st["since"])
    except Exception:
        return None
    if (now - since).total_seconds() < AWAY_AFTER_H * 3600:
        return None
    try:
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
        extra = rt.get("extra") or {}
        if extra.get("away") or str(rt.get("state") or "").lower() in _LA_PHASES:
            return None
    except Exception:
        return None
    bridge.enqueue_command(repo.conn, "away_on", {"source": "presence"})
    st["auto_away"] = True
    _kv_set_json(repo, _PRESENCE_KEY, st)
    try:
        repo.log_event("presence", "info", "auto_away",
                       "not home tonight: away mode on until you are back", None)
    except Exception:
        pass
    return "away_on"


def morning_card(repo, audit: dict | None = None, now: datetime | None = None) -> dict:
    """{"why": ..., "readiness": ...} for the most recent night (learning.morning)."""
    from sleepctl.learning import morning
    now = now or datetime.now()
    out: dict = {}
    nights = repo.recent_nights(1)
    night = nights[-1] if nights else None
    extra = {}
    try:
        extra = (bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
                 .get("extra") or {})
    except Exception:
        pass
    rev = extra.get("comfort_revealed") or {}
    cool = None
    if isinstance(rev.get("neutral_f"), (int, float)):
        cool = float(rev["neutral_f"]) - 2.0
    else:
        try:
            from sleepctl.learning.comfort_in_force import band_in_force
            cool = (band_in_force(repo) or {}).get("cool_edge_f")
        except Exception:
            cool = None
    note = None
    try:
        n, prev = rev.get("neutral_f"), rev.get("prev_neutral_f")
        if isinstance(n, (int, float)) and isinstance(prev, (int, float)) and abs(n - prev) >= 0.5:
            note = f"your usual temperature moves to {float(n):.0f}°F"
    except Exception:
        note = None
    if night is not None:
        try:
            out["why"] = morning.why(repo.conn, str(night.date), extra.get("autopilot"), note, cool)
        except Exception:
            out["why"] = None
    debt = (audit or {}).get("debt_h")
    sleep_h = (night.total_sleep_min / 60.0) if night is not None and night.total_sleep_min else None
    try:
        from sleepctl.learning import biosignals
        check = biosignals.latest_check(repo.conn)
    except Exception:
        check = None
    try:
        out["readiness"] = morning.readiness(repo.conn, now.date(), debt_h=debt, sleep_h=sleep_h,
                                             check=check)
    except Exception:
        out["readiness"] = None
    if night is not None:
        # minutes with the Watch, with the phone standing in, with neither (night_coverage)
        try:
            from app import night_coverage
            out["coverage"] = night_coverage.for_night(repo.conn, str(night.date))
        except Exception:
            out["coverage"] = None
    if night is not None and out.get("why"):
        # the night's breathing, pauses and positions from the new signals
        try:
            from sleepctl.learning import biosignals, night_events
            lo, hi = morning.night_window(str(night.date))
            snores = [t for t, k, _ in night_events.events_between(
                repo.conn, lo.timestamp(), hi.timestamp(), kinds=("snore",))]
            ns = biosignals.night_summary(repo.conn, lo.timestamp(), hi.timestamp(), snores)
            out["signals"] = ns
            extra_bits = []
            if ns.get("breathing_pauses"):
                extra_bits.append(f"your breathing paused {ns['breathing_pauses']} times")
            if ns.get("turns") is not None:
                extra_bits.append(f"you changed position {ns['turns']} times")
            if extra_bits:
                out["why"]["sentence"] += " " + "; ".join(extra_bits).capitalize() + "."
        except Exception:
            pass
        # which sensors covered the night: a Watch that missed hours is said, with the gap
        try:
            from app import night_coverage
            line = night_coverage.sentence(out.get("coverage"))
            if line:
                out["why"]["sentence"] += " " + line
        except Exception:
            pass
        # stale air (HomeKit CO2)
        try:
            from sleepctl.learning import room_climate
            rm = room_climate.night_means(repo.conn, days=3).get(str(night.date)) or {}
            if rm.get("co2_ppm") is not None and rm["co2_ppm"] >= room_climate.STUFFY_PPM:
                out["air"] = rm
                out["why"]["sentence"] += (f" The bedroom air was stale (CO2 about "
                                           f"{rm['co2_ppm']:.0f} ppm, up to {rm['co2_max']:.0f}): "
                                           f"a window open a crack or a fan helps.")
        except Exception:
            pass
    return out


# ================================================================================
# When the beat-to-beat detail matters most. The Watch takes 30-s 800 Hz heartbeat windows
# (wrist ballistocardiography) every few minutes while still; the box asks for them more often
# at the moments they change a decision. (A morning ECG adds little over the camera pulse
# check, so it is not prompted; any ECG taken in the ECG app is still read and used.)
# ================================================================================
BCG_EVERY_DEFAULT_S = 600
BCG_EVERY_KEY_S = 180


#: The phone's sonar takes over once the Watch has not covered the night for this long (fix #5,
#: 2026-12-15: the Watch streamed only 01:37-06:28 of a 23:00-07:21 night).
SONAR_AFTER_WATCH_GAP_S = 300.0


def sonar_directive(repo) -> bool:
    """Whether the nightstand phone should run its sonar (an inaudible 19 kHz tone whose echo
    shows breathing): in a night session whenever the Watch isn't covering it -- no worn Watch
    window for 5 min (``_watch_stream``: off the wrist counts as not covering), or no wrist
    motion (the breathing input) in the last 10 minutes. Back off once the Watch is live again.
    docs/BIOSIGNALS.md."""
    try:
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
        if str(rt.get("state") or "").lower() not in _LA_PHASES:
            return False
        ws = _watch_stream(repo)
        age = ws.get("age_s")
        if ws.get("worn") is False or age is None or float(age) > SONAR_AFTER_WATCH_GAP_S:
            return True
        from sleepctl.learning import biosignals
        biosignals.ensure_schema(repo.conn)
        r = repo.conn.execute("SELECT MAX(t0) FROM signal_chunks WHERE kind = 'wrist_acc_lf'"
                              ).fetchone()
        last = r[0] if r else None
        return last is None or datetime.now(timezone.utc).timestamp() - float(last) > 600
    except Exception:
        return False


#: The Watch's continuous 5-min heartbeat runs (ios/Watch/HeartStreamer.swift): one every 30
#: min asleep, for the beat-pattern biomarkers (docs/BIOSIGNALS.md)
BCG_RUN_EVERY_S = 1800


def bcg_directive(repo, now: datetime | None = None) -> dict:
    """``{"bcg_every_s", "reason", "bcg_run_every_s", "run_reason"}`` for the Watch (returned by
    /watch/ingest): how often to take a 30-s heartbeat window, and a continuous 5-min run."""
    out = _bcg_window_directive(repo, now)
    every, why = BCG_RUN_EVERY_S, "asleep: continuous beats for the biomarkers"
    if out.get("reason") == "no session":
        every, why = 0, "no session"
    elif out.get("reason") == "beat stream from a strap":
        every, why = 0, "the strap's beats are continuous already"
    else:
        try:
            rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
            if str(rt.get("state") or "").lower() == "induction":
                every, why = 0, "falling asleep: runs start once asleep"
        except Exception:
            pass
    out["bcg_run_every_s"], out["run_reason"] = every, why
    return out


def _bcg_window_directive(repo, now: datetime | None = None) -> dict:
    """``{"bcg_every_s", "reason"}``: the 30-s heartbeat windows."""
    now = now or datetime.now()
    every, reason = BCG_EVERY_DEFAULT_S, "routine"
    try:
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
        extra = rt.get("extra") or {}
        state = str(rt.get("state") or "").lower()
        if state not in _LA_PHASES:
            return {"bcg_every_s": 0, "reason": "no session"}
        # a real beat stream (Verity / H10) already flowing: the wrist windows add little
        try:
            cut = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
            r = repo.conn.execute("SELECT source FROM rr_intervals WHERE ts >= ? ORDER BY id DESC "
                                  "LIMIT 1", (cut,)).fetchone()
            if r is not None and r[0] not in ("watch_bcg", "apple_hrv"):
                return {"bcg_every_s": 1800, "reason": "beat stream from a strap"}
        except Exception:
            pass
        w = str((extra.get("wake") or {}).get("wake_time") or "")
        alarm = None
        if w:
            hh, mm = (int(x) for x in (w[11:16] if "T" in w else w[:5]).split(":"))
            alarm = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if alarm < now - timedelta(hours=1):
                alarm += timedelta(days=1)
        causes = extra.get("wake_causes") or []
        last_wake = None
        if causes:
            try:
                last_wake = datetime.fromisoformat(str(causes[-1].get("ts")))
            except Exception:
                last_wake = None
        onset = (extra.get("curve") or {}).get("onset_assumed")
        if state == "wake_window" or (alarm and timedelta(0) <= alarm - now <= timedelta(minutes=50)):
            every, reason = BCG_EVERY_KEY_S, "before the alarm: finding light sleep"
        elif state == "wake_recovery" or (last_wake and now - last_wake <= timedelta(minutes=20)):
            every, reason = BCG_EVERY_KEY_S, "after an awakening: is it settling?"
        elif state == "induction":
            every, reason = BCG_EVERY_KEY_S, "falling asleep: tonight's baseline"
        elif onset:
            every, reason = 300, "no live heart rate: beats from the wrist"
    except Exception:
        pass
    return {"bcg_every_s": every, "reason": reason}


def watch_today(repo, audit: dict | None = None, now: datetime | None = None) -> dict:
    now = now or datetime.now()
    out: dict = {"generated": now.replace(microsecond=0).isoformat()}
    try:
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
        extra = rt.get("extra") or {}
        out["away"] = bool(extra.get("away"))
        out["session_running"] = str(rt.get("state") or "").lower() in _LA_PHASES
    except Exception:
        pass
    t = (audit or {}).get("tonight") or {}
    if (audit or {}).get("calendar"):
        out["calendar"] = audit["calendar"]
    if t:
        out["tonight"] = {k: t.get(k) for k in ("in_bed_by", "asleep_by", "lights_down_by", "wake")}
        # advice fields from sleep regularity + body-clock phase (advisory; insight.wiring)
        for k in ("suggested_bed", "suggested_wake_window", "regularity_note"):
            if k in t:
                out["tonight"][k] = t.get(k)
        out["wake_is_usual"] = bool(t.get("wake_is_usual"))
        try:
            hh, mm = (int(x) for x in str(t["in_bed_by"]).split(":"))
            bed_min = hh * 60 + mm + (1440 if hh < 12 else 0)
            cut = min(bed_min - CAFFEINE_CLEAR_H * 60, CAFFEINE_CUTOFF_LATEST_H * 60)
            out["caffeine_cutoff"] = f"{int(cut // 60) % 24:02d}:{int(cut % 60):02d}"
        except Exception:
            out["caffeine_cutoff"] = f"{CAFFEINE_CUTOFF_LATEST_H:02d}:00"
    for k in ("debt_h", "sleep_debt_h"):
        if (audit or {}).get(k) is not None:
            out["debt_h"] = audit[k]
            break
    try:
        st = checkin_status(repo)
        out["checkin_due"] = bool(st.get("due"))
        ln = st.get("last_night") or {}
        if ln:
            out["last_night"] = {"date": ln.get("date"),
                                 "sleep_h": (round(ln["total_sleep_min"] / 60.0, 1)
                                             if ln.get("total_sleep_min") else None),
                                 "wake_ups": ln.get("wake_events"),
                                 "deep_min": ln.get("deep_min"), "rem_min": ln.get("rem_min")}
    except Exception:
        pass
    # your experiment's arm tonight (learning.experiments): a caffeine cutoff or an earlier bed
    try:
        from sleepctl.experiments import tonight_params
        arm = tonight_params(repo, (now - timedelta(hours=6)).date().isoformat())
        if arm and arm.get("arm") in ("a", "b"):
            prm = arm.get("params") or {}
            out["experiment"] = {"title": arm.get("name"), "arm": arm["arm"].upper(),
                                 "label": arm.get("label")}
            if prm.get("caffeine_cutoff"):
                out["caffeine_cutoff"] = prm["caffeine_cutoff"]
            shift = int(prm.get("bedtime_shift_min") or 0)
            if shift and (out.get("tonight") or {}).get("in_bed_by"):
                hh, mm = (int(x) for x in out["tonight"]["in_bed_by"].split(":"))
                m = (hh * 60 + mm + shift) % 1440
                out["tonight"]["in_bed_by"] = f"{m // 60:02d}:{m % 60:02d}"
                if out["tonight"].get("lights_down_by"):
                    m2 = (m - 60) % 1440
                    out["tonight"]["lights_down_by"] = f"{m2 // 60:02d}:{m2 % 60:02d}"
    except Exception:
        pass
    try:
        from sleepctl.learning import room_climate
        rc = room_climate.latest(repo.conn, max_age_min=120)
        if rc:
            out["room"] = {"temp_f": rc.get("temp_f"), "humidity": rc.get("humidity"),
                           "co2_ppm": rc.get("co2_ppm")}
    except Exception:
        pass
    caf, caf_last = _health_today(repo, "dietary_caffeine", now)
    out["caffeine_mg"] = round(caf)
    out["caffeine_last"] = caf_last
    # caffeine on board now and projected at bedtime (the one-compartment model, #11), for the
    # Watch glance line; the full curve/cutoff is GET /day/caffeine.
    try:
        from sleepctl.learning import caffeine_model
        doses = caffeine_model.doses_on(repo.conn, now.date().isoformat())
        if doses:
            out["caffeine_on_board_mg"] = round(caffeine_model.on_board(
                doses, now.hour * 60.0 + now.minute))
            bm = caffeine_model.bed_minute((out.get("tonight") or {}).get("in_bed_by"))
            if bm is not None:
                out["caffeine_bedtime_mg"] = round(caffeine_model.projected_at(doses, bm))
    except Exception:
        pass
    dl, _ = _health_today(repo, "time_in_daylight", now)
    out["daylight_min"] = round(dl)
    out["daylight_goal_min"] = DAYLIGHT_GOAL_MIN
    alc, _ = _health_today(repo, "alcoholic_beverages", now)
    out["drinks"] = round(alc, 1)
    try:
        from sleepctl.learning.circadian_model import latest
        m = latest(repo.conn, fresh_h=72.0)
        if m:
            out["body_clock"] = {"dlmo": m.get("dlmo_clock"), "cbtmin": m.get("cbtmin_clock"),
                                 "natural_wake": m.get("natural_wake_clock")}
    except Exception:
        pass
    try:
        mc = morning_card(repo, audit, now)
        if mc.get("why"):
            out["why"] = mc["why"].get("sentence")
        r = mc.get("readiness") or {}
        if r:
            out["readiness"] = {k: r.get(k) for k in ("score", "call", "advice", "reasons",
                                                      "illness_watch", "illness_text")}
            # which markers moved the call (insight.wiring.readiness_drivers)
            out["readiness"]["drivers"] = [
                {k: d.get(k) for k in ("key", "name", "status", "value", "unit", "points",
                                       "text")}
                for d in r.get("drivers") or [] if d.get("moved")]
    except Exception:
        pass
    # the one marker out of your range, else null (Watch face / widgets)
    try:
        from sleepctl.insight import wiring
        out["attention"] = wiring.attention(repo.conn, now.date())
    except Exception:
        out["attention"] = None
    try:
        from sleepctl.learning import shift_plan
        p = shift_plan.active(repo.conn)
        day = next((d for d in (p or {}).get("days") or []
                    if d.get("date") == now.date().isoformat()), None)
        if day:
            out["travel_today"] = {"phase": day.get("phase"), "home": day.get("home"),
                                   "destination": day.get("destination"),
                                   "shifted_h": day.get("shifted_h"),
                                   "shift_h": (p or {}).get("shift_h")}
    except Exception:
        pass
    try:   # the morning's day plan + energy headline (app/day_features.py)
        from app import day_features
        day_features.add_to_watch_today(repo, out, audit, now)
    except Exception:
        pass
    return out


# ================================================================================
# Advisory CBT-I sleep-window guidance (sleepctl.cbti)
#
# PURELY ADVISORY. Sleep restriction is the first-line evidence-based treatment for the
# maintenance insomnia this user reports, with effect sizes well above thermal manipulation --
# but the user has been explicit that thermal control is the centrepiece and CBT-I is a side
# feature, so this only ever COMPUTES and EXPLAINS a recommendation. It never changes controller
# behaviour, never forces a schedule, and never gates anything.
# ================================================================================

def cbti_advice(repo, nights_back: int = 21) -> dict:
    """Sleep-window recommendation from recent nights, with its reasoning.

    Time-in-bed is derived from bedtime->wake_time when both are present, else reconstructed from
    total sleep and efficiency (TIB = total_sleep / efficiency), which is how the underlying
    efficiency figure was defined in the first place. Nights we cannot place on that scale are
    passed through WITHOUT a TIB rather than guessed at -- the module already ignores records it
    cannot use, and inventing a number here would quietly corrupt the efficiency estimate that the
    whole titration keys off.
    """
    from sleepctl.cbti import recommend_sleep_window, stimulus_control_tips

    rows = []
    for n in repo.recent_nights(nights_back) or []:
        tib = None
        try:
            if n.bedtime is not None and n.wake_time is not None:
                tib = max(0.0, (n.wake_time - n.bedtime).total_seconds() / 60.0)
            elif n.total_sleep_min and n.sleep_efficiency:
                tib = float(n.total_sleep_min) / float(n.sleep_efficiency)
        except Exception:
            tib = None
        rows.append({
            "date": n.date,
            "time_in_bed_min": tib,
            "total_sleep_min": n.total_sleep_min,
            "sleep_efficiency": n.sleep_efficiency,
            "wake_events": n.wake_events,
            "bedtime": n.bedtime,
        })

    # An upcoming on-call / night shift makes sleep restriction unsafe (daytime sleepiness in
    # someone administering anaesthesia). Derive it from the configured shift plan: any upcoming
    # shift at all counts as high-stakes for this purpose. If the shift plan is unavailable or
    # unreadable we fall back to False, which permits compression -- so this is deliberately
    # conservative ONLY when a shift is actually known. The module applies its own independent
    # guards (severe-short-sleep refusal, the 5.5 h floor), so an unknown schedule can never on
    # its own produce a dangerous recommendation.
    high_stakes = False
    try:
        plan = shift_plan_view(repo) or {}
        nxt = plan.get("next_shift") or (plan.get("shift") or {}).get("start")
        high_stakes = bool(nxt) or bool(plan.get("upcoming_high_stakes"))
    except Exception:
        high_stakes = False

    advice = recommend_sleep_window(rows, upcoming_high_stakes=high_stakes)
    out = {
        "direction": advice.direction,
        "recommended_tib_min": advice.recommended_tib_min,
        "change_min": advice.change_min,
        "rationale": advice.rationale,
        "confidence": advice.confidence,
        "safety_notes": list(advice.safety_notes or []),
        "baseline_tib_min": advice.baseline_tib_min,
        "mean_efficiency": advice.mean_efficiency,
        "mean_total_sleep_min": advice.mean_total_sleep_min,
        "eligible_nights": advice.eligible_nights,
        "upcoming_high_stakes": high_stakes,
        "tips": stimulus_control_tips(rows),
        "advisory_only": True,
    }
    return out


# --------------------------------------------------------------- smart-wake push delivery
# A second wake channel beside the bed. The Pod's vibration alarm works (verified on the bed
# 2026-12-01) and the controller rings it at the smart-wake moment, with the lights and warmth;
# this push reaches the phone too, and is the fallback if Eight Sleep ever refuses the alarm write.
# The whole stack (VAPID signing, subscriptions, delivery, stale-subscription pruning) already
# existed for critical alerts. This is the wake-side hook.
_WAKE_PUSH_SENT_KEY = "wake_push_last_sent"


def deliver_wake_push(repo, *, stage: str | None = None, minutes_early: float | None = None,
                      night_date: str | None = None, now=None) -> dict:
    """Push the smart-wake moment to the phone. Idempotent per night.

    Returns ``{"sent": bool, "reason": str, ...}`` and never raises: a failed push must never
    propagate into the control loop, which owns the thermal ramp that is still the primary wake.
    """
    from datetime import datetime as _dt

    now = now or _dt.now()
    night_date = night_date or now.date().isoformat()

    # One wake push per night. The orchestrator can re-assert should_wake across several ticks
    # while it escalates, and a repeat buzz every 60 s would be its own kind of alarm clock.
    last = _kv_get_json(repo, _WAKE_PUSH_SENT_KEY)
    if last == night_date:
        return {"sent": False, "reason": "already_sent_tonight"}

    subs = list_push_subscriptions(repo)
    if not subs and not phone_push_targets(repo):
        return {"sent": False, "reason": "no_subscriptions"}

    if stage in ("light", "awake") and minutes_early:
        body = (f"Waking you {minutes_early:.0f} min early -- you're in {stage} sleep now, "
                "which is the easiest moment to get up.")
    elif minutes_early:
        body = f"Waking you {minutes_early:.0f} min early to catch a lighter moment."
    else:
        body = "Time to get up."

    result = _phone_push(repo, "SleepCtl: time to wake up", body, tag="sleepctl-wake",
                         level="time-sensitive", subscriptions=subs)
    if result.ok and result.sent:
        _kv_set_json(repo, _WAKE_PUSH_SENT_KEY, night_date)
    return {"sent": bool(result.ok and result.sent), "reason": result.reason or "ok",
            "delivered": result.sent, "failed": result.failed}


# ================================================================================
# The Pod's own raw sensor stream (a free-sleep Pod 3+, scripts/pod_raw_forwarder.py)
# ================================================================================
POD_RAW_STATE_KEY = "pod_raw_state"
POD_RAW_MAX_RECORDS = 400            # a forwarder batch is ~1 s: a few records per sensor
_POD_RAW = {"proc": None, "side": None, "last_hist": 0.0}
_POD_RAW_LOCK = __import__("threading").Lock()
_POD_RAW_HISTORY_EVERY_S = 10.0


def ingest_pod_raw(repo, payload: dict) -> dict:
    """One batch of the Pod's raw records -> movement every second (fused like the phone's),
    bed-surface / water / room temperatures, and an experimental beat-to-beat HR/HRV. The latest
    summary is kept in ``settings_kv[pod_raw_state]`` for the free-sleep client's frame; a
    sample every 10 s goes to ``sensor_samples`` (source ``pod_piezo``) for the learners."""
    import time as _time
    from sleepctl.adapters.pod_raw import PodRawProcessor

    records = payload.get("records") or []
    if not isinstance(records, list):
        return {"ok": False, "error": "records must be a list", "ingested": 0}
    if len(records) > POD_RAW_MAX_RECORDS:
        return {"ok": False, "error": f"too many records ({len(records)})", "ingested": 0}
    side = payload.get("side") if payload.get("side") in ("left", "right") else "right"
    now = _time.time()
    with _POD_RAW_LOCK:
        if _POD_RAW["proc"] is None or _POD_RAW["side"] != side:
            _POD_RAW["proc"] = PodRawProcessor(side)
            _POD_RAW["side"] = side
        state = _POD_RAW["proc"].ingest(records, now)
        hist_due = now - _POD_RAW["last_hist"] >= _POD_RAW_HISTORY_EVERY_S
        if hist_due:
            _POD_RAW["last_hist"] = now
    state = {k: (v if not isinstance(v, float) or math.isfinite(v) else None)
             for k, v in state.items()}
    state["ts"] = now
    _kv_set_json(repo, POD_RAW_STATE_KEY, state)
    mv = _finite_or_none(state.get("movement"))
    if mv is not None:
        # movement only: the cardiac source of record stays free-sleep's validated vitals
        bridge.write_sensor_sample(repo.conn, {"hr": None, "hrv": None, "movement": mv,
                                               "source": "pod_piezo"})
    if hist_due:
        bridge.append_sensor_sample(repo.conn, {
            "hr": _finite_or_none(state.get("hr_bcg")), "hrv": _finite_or_none(state.get("hrv_bcg")),
            "movement": mv, "source": "pod_piezo", "n_samples": len(records)})
    return {"ok": True, "ingested": len(records), "state": state}


def read_pod_raw_state(conn, max_age_s: float = 30.0) -> dict:
    """The latest processed raw state with its age, for the daemon (empty when stale/absent)."""
    import json as _json
    import time as _time
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?",
                           (POD_RAW_STATE_KEY,)).fetchone()
        st = _json.loads(row[0]) if row and row[0] else None
    except Exception:
        return {}
    if not isinstance(st, dict) or not isinstance(st.get("ts"), (int, float)):
        return {}
    age = _time.time() - float(st["ts"])
    if age > max_age_s:
        return {}
    return {**st, "age_s": round(age, 1)}


# ================================================================================
# Wellness nudges (docs/WELLNESS.md): three pushes, each at most once in its window, each with
# its own off switch (settings_kv "nudges_config"); checked every minute by the API's
# background loop (main._health_watchdog_loop).
#   air       evening, before bed: the bedroom's CO2 (HomeKit) is high -> open a window / fan.
#             Never during a night session (it would wake you); the morning card says it then.
#   daylight  late morning: no outdoor light yet today (Health's time in daylight) -> go out.
#   weekly    Sunday evening: the week in sleep and one suggestion (learning.weekly_review).
# ================================================================================
NUDGES_KV = "nudges_config"
NUDGES_SENT_KV = "nudges_sent"
NUDGE_KINDS = ("air", "daylight", "weekly", "caffeine_cutoff", "wind_down", "easy_day")
# Right-moment nudges (docs/HUB.md part 5)
HUB_REMINDERS_KV = "hub_reminders"
CAFFEINE_CUTOFF_DEFAULT = (14, 0)  # used when late caffeine is a confirmed/likely driver
CAFFEINE_LEAD_MIN = 15
WIND_DOWN_LEAD_MIN = 60            # before the usual sleep onset
WIND_DOWN_WINDOW_MIN = 30
EASY_DAY_FROM = (7, 30)
EASY_DAY_UNTIL_H = 11
WELLNESS_DAILY_CAP = 2
#: highest priority first; used when the daily cap holds some back
NUDGE_RANK = ("easy_day", "caffeine_cutoff", "wind_down", "daylight", "air", "weekly")
NUDGES_DAY_KEY = "_day"            # in the sent bookkeeping: {"date": iso, "count": n}
DAYLIGHT_NUDGE_AT = (10, 45)       # local time the daylight nudge can fire from
DAYLIGHT_NUDGE_UNTIL_H = 13
DAYLIGHT_NUDGE_BELOW_MIN = 10
AIR_NUDGE_HOURS = (19, 24)         # evening, before bed
AIR_NUDGE_EVERY_H = 3
WEEKLY_NUDGE_DAY = 6               # Sunday
WEEKLY_NUDGE_HOURS = (18, 21)


def _kv_json(repo, key: str, default):
    try:
        row = repo.conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else default
    except Exception:
        return default


def _kv_put(repo, key: str, value) -> None:
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))
    repo.conn.commit()


def nudges_config(repo) -> dict:
    cfg = _kv_json(repo, NUDGES_KV, {}) or {}
    return {k: bool(cfg.get(k, True)) for k in NUDGE_KINDS}


def nudges_config_update(repo, changes: dict) -> dict:
    cfg = nudges_config(repo)
    for k in NUDGE_KINDS:
        if k in changes and changes[k] is not None:
            cfg[k] = bool(changes[k])
    _kv_put(repo, NUDGES_KV, cfg)
    return cfg


def _in_session(repo) -> bool:
    try:
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
        return str(rt.get("state") or "").lower() in _LA_PHASES
    except Exception:
        return False


def _health_live(repo, now: datetime, hours: float = 4.0) -> bool:
    """Health data is reaching the box (anything synced recently): without that a missing
    daylight reading means "not synced", not "stayed inside"."""
    try:
        cut = (now - timedelta(hours=hours)).isoformat()
        r = repo.conn.execute("SELECT 1 FROM apple_health WHERE ts >= ? LIMIT 1", (cut,)).fetchone()
        return r is not None
    except Exception:
        return False


def _hhmm(v) -> tuple[int, int] | None:
    try:
        h, m = str(v).strip().split(":")[:2]
        h, m = int(h), int(m)
        return (h, m) if 0 <= h < 24 and 0 <= m < 60 else None
    except Exception:
        return None


def _hub_reminder(repo, key: str):
    r = _kv_json(repo, HUB_REMINDERS_KV, {})
    return r.get(key) if isinstance(r, dict) else None


_CAFFEINE_COST = {"deep_min": ("of deep sleep", -1), "rem_min": ("of REM sleep", -1),
                  "waso_min": ("more awake in the night", 1),
                  "onset_latency_min": ("longer to fall asleep", 1)}


def _caffeine_driver(repo, now: datetime) -> dict | None:
    """The drivers verdict for late caffeine when it is confirmed (a drivers finding), else
    None. Never raises."""
    try:
        from sleepctl.insight import evidence
        for f in ("caffeine", "caffeine_last_h", "caffeine_mg"):
            v = evidence.confirmed(repo.conn, f, today=now.date())
            if v.get("confirmed"):
                return v
    except Exception:
        pass
    return None


def _caffeine_cost_words(v: dict | None) -> str:
    try:
        phrase, sign = _CAFFEINE_COST[v["outcome"]]
        eff = float(v["effect"])
        if v.get("unit") == "min" and eff * sign > 0 and abs(eff) >= 1:
            return f"late caffeine costs you ~{abs(eff):.0f} min {phrase}"
    except Exception:
        pass
    return ""


def _caffeine_routine_on(repo, now: datetime) -> bool:
    """A switched-on caffeine routine applies today (sleepctl.learning.routines)."""
    try:
        from sleepctl.learning import routines
        return any(r.get("kind") == "caffeine" and r.get("on", True)
                   and now.weekday() in (r.get("days") or [])
                   for r in routines.load(repo.conn))
    except Exception:
        return False


def _usual_onset_min(repo) -> int | None:
    """Median minute-of-day of the last 14 nights' bedtime (after-midnight bedtimes counted past
    24:00 so 23:30 and 00:30 average sensibly); None with fewer than 5 nights."""
    try:
        mins = []
        for n in repo.recent_nights(14):
            b = getattr(n, "bedtime", None)
            if b is not None:
                m = b.hour * 60 + b.minute
                mins.append(m + 1440 if m < 12 * 60 else m)
        if len(mins) < 5:
            return None
        mins.sort()
        mid = len(mins) // 2
        med = mins[mid] if len(mins) % 2 else (mins[mid - 1] + mins[mid]) / 2
        return int(med) % 1440
    except Exception:
        return None


def _readiness_call(repo, now: datetime) -> str | None:
    try:
        from sleepctl.learning import morning
        nights = repo.recent_nights(1)
        night = nights[-1] if nights else None
        sleep_h = (night.total_sleep_min / 60.0) if night is not None and night.total_sleep_min else None
        return (morning.readiness(repo.conn, now.date(), sleep_h=sleep_h) or {}).get("call")
    except Exception:
        return None


def _hub_nudges(repo, now: datetime, cfg: dict, sent: dict, session: bool) -> list[dict]:
    """caffeine_cutoff, wind_down, easy_day (docs/HUB.md part 5)."""
    out: list[dict] = []
    today = now.date().isoformat()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if session:
        return out
    # easy_day: the morning after a short night
    try:
        if (cfg["easy_day"] and sent.get("easy_day") != today
                and EASY_DAY_FROM <= (now.hour, now.minute) and now.hour < EASY_DAY_UNTIL_H
                and _readiness_call(repo, now) == "Easy day"):
            out.append({"kind": "easy_day", "key": today, "title": "Easy day",
                        "body": "Short night: keep caffeine before 14:00 and skip a late hard "
                                "workout.", "why": "This morning's readiness call is Easy day."})
    except Exception:
        pass
    # caffeine_cutoff
    try:
        if cfg["caffeine_cutoff"] and sent.get("caffeine_cutoff") != today:
            drv = _caffeine_driver(repo, now)
            cut = _hhmm(_hub_reminder(repo, "caffeine_cutoff"))
            if cut is None and drv is not None:
                cut = CAFFEINE_CUTOFF_DEFAULT
            if cut is not None:
                cut_dt = midnight.replace(hour=cut[0], minute=cut[1])
                if cut_dt - timedelta(minutes=CAFFEINE_LEAD_MIN) <= now < cut_dt:
                    mg, _ = _health_today(repo, "dietary_caffeine", now)
                    if mg > 0 or _caffeine_routine_on(repo, now):
                        words = _caffeine_cost_words(drv)
                        out.append({"kind": "caffeine_cutoff", "key": today,
                                    "title": "Caffeine cutoff",
                                    "body": f"Last coffee by {cut[0]:02d}:{cut[1]:02d} today"
                                            + (f": {words}." if words else "."),
                                    "why": (drv or {}).get("reason") or
                                    "Your caffeine cutoff reminder."})
    except Exception:
        pass
    # wind_down
    try:
        if cfg["wind_down"]:
            fixed = _hhmm(_hub_reminder(repo, "wind_down"))
            onset = None
            if fixed is not None:
                start_min = fixed[0] * 60 + fixed[1]
            else:
                onset = _usual_onset_min(repo)
                start_min = None if onset is None else (onset - WIND_DOWN_LEAD_MIN) % 1440
            if start_min is not None:
                for back in (0, 1):                    # a window can run past midnight
                    day = midnight - timedelta(days=back)
                    start = day + timedelta(minutes=start_min)
                    if start <= now < start + timedelta(minutes=WIND_DOWN_WINDOW_MIN):
                        key = day.date().isoformat()
                        if sent.get("wind_down") != key:
                            tail = (f" Bedtime is around {onset // 60:02d}:{onset % 60:02d}."
                                    if onset is not None else "")
                            out.append({"kind": "wind_down", "key": key, "title": "Wind down",
                                        "body": "Wind down: dim the lights and put screens "
                                                "away." + tail,
                                        "why": "About an hour before your usual sleep onset."})
                        break
    except Exception:
        pass
    return out


def due_nudges(repo, now: datetime | None = None) -> list[dict]:
    """The nudges due now (not yet sent in their window): ``[{"kind", "key", "title", "body"}]``.
    ``now`` is local naive time."""
    now = now or datetime.now()
    cfg = nudges_config(repo)
    sent = _kv_json(repo, NUDGES_SENT_KV, {}) or {}
    out: list[dict] = []
    session = _in_session(repo)
    out.extend(_hub_nudges(repo, now, cfg, sent, session))
    # air: evening, before bed
    if cfg["air"] and not session and AIR_NUDGE_HOURS[0] <= now.hour < AIR_NUDGE_HOURS[1]:
        try:
            from sleepctl.learning import room_climate
            rc = room_climate.latest(repo.conn, max_age_min=45)
            ppm = (rc or {}).get("co2_ppm")
            last = sent.get("air")
            recent = False
            if last:
                try:
                    recent = now - datetime.fromisoformat(last) < timedelta(hours=AIR_NUDGE_EVERY_H)
                except Exception:
                    recent = False
            if ppm is not None and ppm >= room_climate.ALERT_PPM and not recent:
                out.append({"kind": "air", "key": now.isoformat(timespec="minutes"),
                            "title": "Stale bedroom air",
                            "body": f"CO2 is {ppm:.0f} ppm in the bedroom. Open a window a crack "
                                    f"or run a fan before bed; sleep is lighter above ~1000.",
                            "why": f"The bedroom sensor reads {ppm:.0f} ppm (exempt from the "
                                   f"evidence gate: air quality)."})
        except Exception:
            pass
    # daylight: late morning, none yet
    today = now.date().isoformat()
    if (cfg["daylight"] and not session and sent.get("daylight") != today
            and (now.hour, now.minute) >= DAYLIGHT_NUDGE_AT and now.hour < DAYLIGHT_NUDGE_UNTIL_H
            and _health_live(repo, datetime.now(timezone.utc))):
        dl, _ = _health_today(repo, "time_in_daylight", now)
        if dl < DAYLIGHT_NUDGE_BELOW_MIN:
            # A behavioural nudge about a factor: only with a confirmed personal effect, or as
            # a rate-limited gentle default while there is too little data to judge; never when
            # your data says daylight makes no difference (sleepctl.insight.evidence).
            g = nudge_gate(repo, "daylight", now)
            if g["allowed"]:
                out.append({"kind": "daylight", "key": today, "title": "Get some daylight",
                            "body": "No outdoor light yet today. 15 minutes outside before noon "
                                    "keeps your body clock early, so tonight's sleep comes on "
                                    "time.", "why": g["why"], "gentle": g["gentle"]})
    # weekly review: Sunday evening
    wk = f"{now.isocalendar()[0]}-W{now.isocalendar()[1]:02d}"
    if (cfg["weekly"] and now.weekday() == WEEKLY_NUDGE_DAY and sent.get("weekly") != wk
            and WEEKLY_NUDGE_HOURS[0] <= now.hour < WEEKLY_NUDGE_HOURS[1]):
        rv = weekly_review(repo, now)
        if rv.get("nights", 0) >= 3:
            sug = (rv.get("suggestion") or {}).get("text") or ""
            body = (rv.get("headline") or "") + (" " + sug if sug else "")
            from app import scorecard_api
            card = scorecard_api.weekly_line(repo, now)
            if card:          # the push is cut at 400: keep room for the scorecard's line
                body = f"{body[:399 - len(card)]} {card}"
            out.append({"kind": "weekly", "key": wk, "title": "Your week of sleep",
                        "body": body,
                        "why": (rv.get("suggestion") or {}).get("why")
                        or "The last 7 nights against the 4 weeks before."})
    # at most WELLNESS_DAILY_CAP wellness pushes a day across all kinds, best-ranked first
    day = sent.get(NUDGES_DAY_KEY) if isinstance(sent.get(NUDGES_DAY_KEY), dict) else {}
    used = int(day.get("count", 0)) if day.get("date") == today else 0
    out.sort(key=lambda n: NUDGE_RANK.index(n["kind"]) if n["kind"] in NUDGE_RANK else 99)
    return out[:max(0, WELLNESS_DAILY_CAP - used)]


def nudge_gate(repo, kind: str, now: datetime | None = None, record: bool = True) -> dict:
    """The evidence gate's decision for a nudge kind (sleepctl.insight.evidence.gate). A gate
    that cannot be computed lets the nudge through as before, saying so."""
    try:
        from sleepctl.insight import evidence
        return evidence.gate(repo.conn, kind, now, record=record)
    except Exception:
        return {"allowed": True, "decision": "error", "status": None, "gentle": False,
                "why": "Still learning.", "kind": kind, "factor": None, "evidence": None,
                "next_gentle": None}


def nudge_sent(repo, n: dict, now: datetime | None = None) -> None:
    """A nudge went out: a gentle default starts its rate limit."""
    if n.get("gentle"):
        try:
            from sleepctl.insight import evidence
            evidence.sent(repo.conn, n["kind"], now)
        except Exception:
            pass


def wellness_nudges(repo, now: datetime | None = None) -> list[dict]:
    """Send the nudges due now and remember them. Returns what was sent."""
    due = due_nudges(repo, now)
    if not due:
        return []
    sent = _kv_json(repo, NUDGES_SENT_KV, {}) or {}
    today = (now or datetime.now()).date().isoformat()
    day = sent.get(NUDGES_DAY_KEY) if isinstance(sent.get(NUDGES_DAY_KEY), dict) else {}
    count = int(day.get("count", 0)) if day.get("date") == today else 0
    for n in due:
        count += 1
        try:
            _phone_push(repo, n["title"], n["body"][:400], tag=f"sleepctl-nudge-{n['kind']}",
                        level="active")
        except Exception:
            pass
        nudge_sent(repo, n, now)
        sent[n["kind"]] = n["key"]
        sent[NUDGES_DAY_KEY] = {"date": today, "count": count}
        try:
            repo.log_event("wellness", "info", f"nudge_{n['kind']}", n["body"][:200], {})
        except Exception:
            pass
    _kv_put(repo, NUDGES_SENT_KV, sent)
    return due


def weekly_review(repo, now: datetime | None = None) -> dict:
    """learning.weekly_review with the running experiment taken into account."""
    from sleepctl.learning import weekly_review as wr
    now = now or datetime.now()
    active = None
    try:
        from sleepctl.experiments import list_experiments
        ex = list_experiments(repo, status="active")
        if ex:
            active = ex[0].get("name") or "your experiment"
    except Exception:
        pass
    return wr.build(repo.conn, now.date(), active_experiment=active)
