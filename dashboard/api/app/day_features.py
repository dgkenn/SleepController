"""The daytime layer: the morning's day plan, today's energy forecast and the getting-sick early
warning. Gathers the inputs from the box (readiness, tonight's bedtime, the body clock, the
calendar, Health) and hands them to the pure engine modules:

* ``sleepctl.learning.day_plan``        GET /day/plan       PUSH / MAINTAIN / RECOVER
* ``sleepctl.learning.energy_forecast`` GET /day/energy     alertness curve, focus window, dip
* ``sleepctl.learning.illness_watch``   GET /day/illness    the episode + one daytime push

A compact plan and the energy headline are folded into GET /watch/today (``add_to_watch_today``).
Everything is advisory: nothing here changes the bed's temperature plan or arms an alarm.
Private (login only; never in the health snapshot).
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Optional

from app import services

ILLNESS_STATE_KV = "illness_episode"
ILLNESS_DIRTY_KV = "illness_dirty"       # a vitals upload landed: re-check once it settles
ILLNESS_CHECKED_KV = "illness_checked"
ILLNESS_SETTLE_S = 90                    # the app sends HRV, RHR, breathing, temp in a burst
ILLNESS_RECHECK_H = 3.0                  # fallback re-check by day even without an upload
VITAL_METRICS = {"resting_heart_rate", "heart_rate_variability", "respiratory_rate",
                 "apple_sleeping_wrist_temperature", "sleeping_wrist_temperature"}
_READINESS_TTL_S = 300.0
RECAP_FROM_H = 17
NAP_HOURS = (12, 15)
_cache: dict = {}
_loads: dict = {}
_LOAD_TTL_S = 600.0
_cache_lock = threading.Lock()


# ------------------------------------------------------------------ inputs
def _last_night(repo):
    try:
        nights = repo.recent_nights(1)
        return nights[-1] if nights else None
    except Exception:
        return None


def _sleep_h(night) -> Optional[float]:
    if night is not None and getattr(night, "total_sleep_min", None):
        return round(float(night.total_sleep_min) / 60.0, 2)
    return None


def readiness_now(repo, audit: Optional[dict], now: datetime) -> Optional[dict]:
    """``morning.readiness`` with the same inputs the morning card uses, cached 5 minutes
    (it reads every Health sample of several metrics)."""
    from sleepctl.learning import morning
    debt = (audit or {}).get("debt_h")
    sleep_h = _sleep_h(_last_night(repo))
    key = (getattr(repo, "path", None), now.date().isoformat(), debt, sleep_h)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < _READINESS_TTL_S:
            return hit[1]
    try:
        from sleepctl.learning import biosignals
        check = biosignals.latest_check(repo.conn)
    except Exception:
        check = None
    try:
        r = morning.readiness(repo.conn, now.date(), debt_h=debt, sleep_h=sleep_h, check=check)
    except Exception:
        r = None
    with _cache_lock:
        _cache.clear()
        _cache[key] = (time.monotonic(), r)
    return r


def _forget_readiness() -> None:
    with _cache_lock:
        _cache.clear()


def _body_clock(repo) -> dict:
    try:
        from sleepctl.learning.circadian_model import latest
        return latest(repo.conn, fresh_h=72.0) or {}
    except Exception:
        return {}


def _experiment_cutoff(repo, now: datetime) -> Optional[str]:
    try:
        from sleepctl.experiments import tonight_params
        arm = tonight_params(repo, (now - timedelta(hours=6)).date().isoformat())
        if arm and arm.get("arm") in ("a", "b"):
            return (arm.get("params") or {}).get("caffeine_cutoff")
    except Exception:
        pass
    return None


def events_today(repo, now: datetime) -> list:
    """Today's timed calendar events (cached feed, no forced fetch), local naive times."""
    try:
        src = services._get_ics_source(repo)
        if src is None:
            return []
        events = src.refresh(force=False)
    except Exception:
        return []
    out = []
    for e in events or []:
        if getattr(e, "all_day", False):
            continue
        st = e.start.astimezone().replace(tzinfo=None) if e.start.tzinfo else e.start
        en = e.end
        if en is not None:
            en = en.astimezone().replace(tzinfo=None) if en.tzinfo else en
        if st.date() != now.date() and not (en and st < now <= en):
            continue
        out.append({"start": st, "end": en, "title": (e.summary or "")[:60]})
    return sorted(out, key=lambda x: x["start"])


def _wake_today(repo, audit: Optional[dict], now: datetime) -> datetime:
    night = _last_night(repo)
    w = getattr(night, "wake_time", None) if night is not None else None
    if isinstance(w, datetime):
        w = w.astimezone().replace(tzinfo=None) if w.tzinfo else w
        if w.date() == now.date() and w <= now + timedelta(hours=1):
            return w
    from sleepctl.learning import day_plan as dp
    for hhmm in (((audit or {}).get("tonight") or {}).get("wake") if now.hour < 12 else None,
                 (audit or {}).get("wake_mean"), "07:00"):
        m = dp.to_min(hhmm)
        if m is not None and m < 13 * 60:
            return now.replace(hour=m // 60, minute=m % 60, second=0, microsecond=0)
    return now.replace(hour=7, minute=0, second=0, microsecond=0)


def _bed_tonight(wake: datetime, bed_hhmm: Optional[str]) -> datetime:
    from sleepctl.learning import day_plan as dp
    m = dp.evening_min(bed_hhmm)
    if m is None:
        return wake + timedelta(hours=16)
    day0 = wake.replace(hour=0, minute=0, second=0, microsecond=0)
    bed = day0 + timedelta(minutes=m)
    return bed if bed > wake + timedelta(hours=6) else wake + timedelta(hours=16)


# ------------------------------------------------------------------ illness
def illness_state(repo) -> Optional[dict]:
    return services._kv_json(repo, ILLNESS_STATE_KV, None)


def illness_view(repo, audit: Optional[dict] = None, now: Optional[datetime] = None,
                 readiness: Optional[dict] = None) -> dict:
    from sleepctl.learning import illness_watch as iw
    now = now or datetime.now()
    r = readiness if readiness is not None else readiness_now(repo, audit, now)
    bed = ((audit or {}).get("tonight") or {}).get("in_bed_by")
    return iw.status(r, illness_state(repo), now.date(), bed)


def illness_check(repo, now: Optional[datetime] = None, send: bool = True,
                  audit: Optional[dict] = None) -> dict:
    """Re-assess the vitals, extend / start the episode, and push once per episode by day."""
    from sleepctl.learning import illness_watch as iw
    now = now or datetime.now()
    _forget_readiness()
    r = readiness_now(repo, audit, now)
    a = iw.assess(r)
    state, new = iw.update_episode(illness_state(repo), a["level"], now.date())
    out = {"level": a["level"], "signals": a["signals"], "new_episode": new, "pushed": False}
    if state is not None:
        services._kv_put(repo, ILLNESS_STATE_KV, state)
    if new:
        try:
            repo.log_event("wellness", "info", "illness_episode",
                           "illness watch: " + ", ".join(a["signals"])[:180], {"signals": a["signals"]})
        except Exception:
            pass
    if send and iw.should_push(state, a["level"], now, services._in_session(repo)):
        if audit is None:
            try:
                from app import main as _main
                audit = _main.sleep_audit(repo=repo, user="system")
            except Exception:
                audit = None
        bed = ((audit or {}).get("tonight") or {}).get("in_bed_by")
        tn = iw.tonight(a["level"], bed) or {}
        msg = iw.message(a["signals"], tn.get("target_bed"))
        try:
            res = services._phone_push(repo, msg["title"], msg["body"], tag="sleepctl-illness",
                                       level="active")
            out["pushed"] = bool(getattr(res, "ok", False))
        except Exception:
            out["pushed"] = False
        state["notified"] = now.replace(microsecond=0).isoformat()
        services._kv_put(repo, ILLNESS_STATE_KV, state)
        out["message"] = msg
    services._kv_put(repo, ILLNESS_CHECKED_KV, now.replace(microsecond=0).isoformat())
    out["episode"] = state
    return out


def mark_vitals_synced(repo, kind: Optional[str], stored: int = 1) -> bool:
    """After a Health upload: if it carried a vital, ask for a re-check once the burst settles
    (the background loop runs it; the upload itself stays fast)."""
    if not stored:
        return False
    try:
        from app.apple_health import _NUMERIC_KINDS
        metric = _NUMERIC_KINDS.get(str(kind or "").strip().lower().replace(" ", "_"))
    except Exception:
        metric = None
    if metric not in VITAL_METRICS:
        return False
    services._kv_put(repo, ILLNESS_DIRTY_KV, datetime.now().replace(microsecond=0).isoformat())
    return True


def illness_tick(repo, now: Optional[datetime] = None) -> Optional[dict]:
    """From the API's background loop (every minute): run the check once a vitals upload has
    settled, or every few hours by day as a fallback. Cheap when nothing is due."""
    from sleepctl.learning import illness_watch as iw
    now = now or datetime.now()
    dirty = services._kv_json(repo, ILLNESS_DIRTY_KV, None)
    due = False
    if dirty:
        try:
            due = (now - datetime.fromisoformat(dirty)).total_seconds() >= ILLNESS_SETTLE_S
        except ValueError:
            due = True
    elif iw.PUSH_HOURS[0] <= now.hour < iw.PUSH_HOURS[1]:
        last = services._kv_json(repo, ILLNESS_CHECKED_KV, None)
        try:
            due = not last or now - datetime.fromisoformat(last) >= timedelta(hours=ILLNESS_RECHECK_H)
        except ValueError:
            due = True
    if not due:
        return None
    if dirty:
        repo.conn.execute("DELETE FROM settings_kv WHERE key = ?", (ILLNESS_DIRTY_KV,))
        repo.conn.commit()
    return illness_check(repo, now)


# ------------------------------------------------------------------ plan + energy
def _plan(repo, audit, now, r, illness, focus=None) -> dict:
    from sleepctl.learning import day_plan as dp
    clock = _body_clock(repo)
    return dp.build(r, tonight=(audit or {}).get("tonight"), debt_h=(audit or {}).get("debt_h"),
                    sleep_h=_sleep_h(_last_night(repo)),
                    need_h=float((audit or {}).get("need_h") or 8.0), now=now, illness=illness,
                    experiment_cutoff=_experiment_cutoff(repo, now),
                    natural_wake=clock.get("natural_wake_clock"), focus_window=focus)


def energy_view(repo, audit: Optional[dict] = None, now: Optional[datetime] = None,
                plan: Optional[dict] = None) -> dict:
    from sleepctl.learning import energy_forecast as ef
    now = now or datetime.now()
    wake = _wake_today(repo, audit, now)
    bed_hhmm = ((plan or {}).get("bedtime") or {}).get("target") \
        or ((audit or {}).get("tonight") or {}).get("in_bed_by")
    bed = _bed_tonight(wake, bed_hhmm)
    cut = (plan or {}).get("caffeine_cutoff")
    out = ef.forecast(wake, bed, sleep_h=_sleep_h(_last_night(repo)),
                      debt_h=(audit or {}).get("debt_h"),
                      cbtmin=_body_clock(repo).get("cbtmin_clock"),
                      events=events_today(repo, now), caffeine_cutoff=cut, now=now)
    out["date"] = now.date().isoformat()
    return out


def _load(repo, at: datetime) -> Optional[dict]:
    """This week's effort, kept 10 minutes (heart rate minute by minute is a big read)."""
    from sleepctl.learning import training_load
    key = ("load", getattr(repo, "path", None), at)
    with _cache_lock:
        hit = _loads.get(key)
        if hit and time.monotonic() - hit[0] < _LOAD_TTL_S:
            return hit[1]
    v = training_load.view(repo.conn, now=at)
    with _cache_lock:
        _loads.clear()
        _loads[key] = (time.monotonic(), v)
    return v


def day_plan_view(repo, audit: Optional[dict] = None, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now()
    r = readiness_now(repo, audit, now)
    ill = illness_view(repo, audit, now, readiness=r)
    plan = _plan(repo, audit, now, r, ill)
    energy = None
    try:
        energy = energy_view(repo, audit, now, plan)
        bw = energy.get("best_window") or {}
        if bw.get("start") and bw.get("end"):
            plan = _plan(repo, audit, now, r, ill, focus=f"{bw['start']}–{bw['end']}")
    except Exception:
        energy = None
    try:
        # to the hour: the same week all through it, so it is worked out once
        plan["load"] = _load(repo, now.replace(minute=0, second=0, microsecond=0)
                             + timedelta(hours=1))
    except Exception:
        plan["load"] = None
    plan["date"] = now.date().isoformat()
    plan["generated"] = now.replace(microsecond=0).isoformat()
    plan["illness_watch"] = {k: ill.get(k) for k in ("level", "signals", "headline", "tonight")}
    if energy:
        plan["energy"] = {k: energy.get(k) for k in ("summary", "best_window", "dip", "warnings",
                                                     "now")}
    return plan


def recap(repo, audit: Optional[dict], now: datetime, bed: Optional[str] = None,
          illness_level: Optional[str] = None) -> dict:
    """The evening's one line (``learning.evening_recap``)."""
    from sleepctl.insight import wiring
    from sleepctl.learning import evening_recap
    ctx = wiring.tonight_context(repo.conn, now, debt_h=(audit or {}).get("debt_h"),
                                 illness_level=illness_level)
    return evening_recap.build(ctx.get("factors"),
                               bed or ((audit or {}).get("tonight") or {}).get("in_bed_by"))


def add_to_watch_today(repo, out: dict, audit: Optional[dict], now: datetime) -> None:
    """Fold a compact day plan + the energy headline into GET /watch/today (additive keys
    ``day_plan`` and ``energy``). The plain ``caffeine_cutoff`` is left as it was; the plan's own
    (earlier on a RECOVER day) is ``day_plan.caffeine_cutoff``."""
    p = day_plan_view(repo, audit, now)
    bed = p.get("bedtime") or {}
    out["day_plan"] = {
        "call": p.get("call"), "label": p.get("label"), "headline": p.get("headline"),
        "training_line": p.get("training_line"),
        "suggestion": (p.get("training") or {}).get("suggestion"),
        "intensity": (p.get("training") or {}).get("intensity"),
        "caffeine_cutoff": p.get("caffeine_cutoff"),
        "bed": bed.get("target"), "wind_down": bed.get("wind_down"),
        "earlier_by_min": bed.get("earlier_by_min"),
        "actions": p.get("actions"), "illness": p.get("illness"),
        "load": ({k: p["load"].get(k) for k in ("level", "label", "ratio", "text", "week_min",
                                                "workouts", "easy_min", "moderate_min",
                                                "hard_min")} if p.get("load") else None),
        "tonight_comfort": p.get("tonight_comfort"), "focus_window": p.get("focus_window"),
        # which markers moved the call (insight.wiring.readiness_drivers)
        "drivers": [{k: d.get(k) for k in ("key", "name", "status", "text")}
                    for d in p.get("drivers") or []],
    }
    e = p.get("energy") or {}
    if e:
        out["energy"] = {"summary": e.get("summary"),
                         "best_start": (e.get("best_window") or {}).get("start"),
                         "best_end": (e.get("best_window") or {}).get("end"),
                         "dip": (e.get("dip") or {}).get("clock"),
                         "warnings": (e.get("warnings") or [])[:2]}
    # what the phone's and the Watch's "Right now" card is chosen from (ios/Shared/RightNow.swift)
    if RECAP_FROM_H <= now.hour or now.hour < 3:
        try:
            out["recap"] = recap(repo, audit, now, bed.get("target"),
                                 (p.get("illness_watch") or {}).get("level"))
        except Exception:
            pass
    if NAP_HOURS[0] <= now.hour < NAP_HOURS[1]:
        try:
            from app import day_coach
            n = day_coach.nap_coach(repo, now, audit or {})
            out["nap"] = {"suggest": bool(n.get("suggest")), "reason": n.get("reason")}
        except Exception:
            pass
