"""Tonight's check: is everything ready for the night? ``GET /evening-check``.

The Watch stream was once silent for eight days and nothing said so (preflight calls a silent
Apple Watch outside a night only a "note"), and the owner was once woken by an alarm they had not
set. So each evening five things are looked at while there is still time to fix them: the Watch,
last night's heart rate, the bed, tonight's alarm and the phone's link.

It runs at 21:00, or an hour before the usual bedtime when that is earlier (never before 19:00),
again about every ten minutes until midnight, and keeps the latest answer. At most one push a
night, only when something is wrong and no session is running; "not known" on its own is not
wrong. Called once a minute from the API's background loop (``main._health_watchdog_loop``);
never raises.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends

from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute, default_response_class=SafeJSONResponse)

RUN_AT_MIN = 21 * 60
EARLIEST_MIN = 19 * 60
BEFORE_BED_MIN = 60
AGAIN_MIN = 10
#: the same warning is not pushed again for this many days (a failure is, every evening)
SAME_AGAIN_DAYS = 3
#: the Watch or the phone unheard for longer than this is worth a look
SILENT_H = 36.0
HR_LOW = 0.5

KV = "evening_check"
SENT_KV = "evening_check_sent"
ALARMS_KV = "evening_check_alarms"      # {"HH:MM": the evening its Eight Sleep alarm was first seen}
TAG = "sleepctl-evening-check"
TITLES = {"watch": "Watch", "heart_rate": "Heart rate", "bed": "Bed", "alarm": "Alarm",
          "phone_link": "Phone link"}


def _repo():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def _kv(repo, key):
    from app import battery_reminder
    return battery_reminder._kv(repo, key)


def _put(repo, key, value) -> None:
    from app import battery_reminder
    battery_reminder._put(repo, key, value)


def _item(key: str, state: str, detail: str, fix: Optional[str] = None,
          cause: Optional[str] = None) -> dict:
    return {"key": key, "title": TITLES[key], "state": state, "detail": detail, "fix": fix,
            "cause": cause}


# ------------------------------------------------------------------ small readings
def _newest(conn, sql: str) -> Optional[float]:
    """The newest stamp a query finds, as unix seconds."""
    from app import night_coverage
    try:
        row = conn.execute(sql).fetchone()
    except Exception:
        return None
    return night_coverage._unix(row[0]) if row and row[0] else None


def _when(t: float, now: datetime) -> str:
    d = datetime.fromtimestamp(t)
    days = (now.date() - d.date()).days
    if days <= 0:
        return f"today {d:%H:%M}"
    if days == 1:
        return f"yesterday {d:%H:%M}"
    return f"{d:%A} {d.day} {d:%B}"


def _last_night(repo, now: datetime) -> tuple:
    """(night, its facts) for the night that ended this morning; facts None without a session."""
    from sleepctl.insight import night_facts
    night = ((now - timedelta(hours=12)).date() - timedelta(days=1)).isoformat()
    facts = night_facts.load(repo.conn, night).get(night)
    if facts is None:
        try:
            facts = night_facts.compute(repo.conn, night)
        except Exception:
            facts = None
    return night, facts


def _runtime(repo) -> dict:
    from app import bridge
    from app.config import settings
    try:
        return bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    except Exception:
        return {}


# ------------------------------------------------------------------ the five checks
def _battery_short(repo, now: datetime, b: dict) -> bool:
    """Will the Watch run out before morning? (app/battery_reminder.py's projection.)"""
    from app import battery_reminder as br, services
    if not b or b.get("age_h") is None:
        return False
    onset = services._usual_onset_min(repo)
    to_bed = 1.0
    if onset is not None:
        ahead = (onset - (now.hour * 60 + now.minute)) % 1440
        to_bed = ahead / 60.0 if ahead < 720 else 0.0        # past the usual bedtime: now
    p = br.project(b["pct"], b["age_h"], to_bed, br.DEFAULT_SLEEP_H, br.measured_rate(repo))
    reserve = br.RESERVE_PCT + (br.OLD_UNCERTAINTY_PCT if b["age_h"] > br.OLD_READING_H else 0.0)
    return p["at_wake_pct"] < reserve


def _watch(repo, now: datetime) -> dict:
    from app import battery_reminder, night_coverage
    b = battery_reminder.watch_battery(repo, now)
    seen = [t for t in (
        _newest(repo.conn, "SELECT MAX(ts) FROM sensor_samples WHERE source = 'apple_watch'"),
        _newest(repo.conn, "SELECT MAX(ts) FROM actigraphy WHERE source = 'apple_watch'"),
        night_coverage._unix(b.get("ts")) if b else None) if t is not None]
    if not seen:
        return _item("watch", "unknown", "Nothing has ever arrived from a Watch.")
    last = max(seen)
    if now.timestamp() - last > SILENT_H * 3600:
        return _item("watch", "warn", f"Nothing from your Watch since {_when(last, now)}.",
                     "If it is on the charger tonight, that is fine. If you meant to wear it, "
                     "open the app on the Watch and check it is sending.")
    night, facts = _last_night(repo, now)
    cov = night_coverage.for_night(repo.conn, night) if facts else None
    if (cov and cov["total_min"] >= 60 and not cov["watch_min"]
            and not cov["watch_off_wrist_min"]):
        return _item("watch", "warn", "Nothing from your Watch reached the app last night.",
                     "If you wore it, open the app on the Watch before you sleep and keep the "
                     "iPhone nearby. If it was on the charger, there is nothing to do.")
    if _battery_short(repo, now, b):
        return _item("watch", "warn", f"Your Watch was at {int(round(b['pct']))}% "
                     f"{battery_reminder._ago(b['age_h'])}: it may not last the night.",
                     "Put it on its charger now.", cause="battery")
    pct = f" Battery {int(round(b['pct']))}%." if b else ""
    return _item("watch", "ok", f"Last heard from {_when(last, now)}.{pct}")


def _heart_rate(repo, now: datetime) -> dict:
    _, facts = _last_night(repo, now)
    share = (facts or {}).get("hr_share")
    if share is None:
        return _item("heart_rate", "unknown", "No night on record for last night.")
    pct = int(round(100 * share))
    if share >= HR_LOW:
        return _item("heart_rate", "ok", f"Heart rate covered {pct}% of last night.")
    stopped = facts.get("hr_last")
    detail = (f"Heart rate covered {pct}% of last night"
              + (f"; it stopped at {stopped}." if stopped else "."))
    return _item("heart_rate", "warn", detail,
                 "Check that what you wear for heart rate is charged, on snugly and sending "
                 "before you sleep.")


def _bed(repo, now: datetime) -> dict:
    rt = _runtime(repo)
    if not rt.get("updated"):
        return _item("bed", "unknown", "The bed's computer has not reported yet.")
    if rt.get("stale"):
        t = None
        try:
            t = datetime.fromisoformat(rt["updated"]).timestamp()
        except (TypeError, ValueError):
            pass
        return _item("bed", "fail", "The bed is not being steered: no report"
                     + (f" since {_when(t, now)}." if t else " for a while."),
                     "Check that the computer which runs the bed is on and connected.")
    extra = rt.get("extra") or {}
    device = extra.get("device") if isinstance(extra.get("device"), dict) else {}
    if device.get("online") is False or extra.get("device_error"):
        return _item("bed", "fail", "The bed is offline.",
                     "Check the hub has power and Wi-Fi, then look in the Eight Sleep app.")
    if device.get("has_water") is False:
        return _item("bed", "fail", "The bed is out of water: it cannot heat or cool.",
                     "Refill the hub and prime it.")
    delivery = extra.get("bed_delivery")
    if isinstance(delivery, dict) and delivery.get("state") == "failed":
        return _item("bed", "fail", "The bed did not take the last temperature sent to it.",
                     "In the Eight Sleep app, check that your side is on and that you are set "
                     "to the side you sleep on.")
    return _item("bed", "ok", "The bed is online and reporting.")


def _new_eight_alarm(repo, at: str, now: datetime) -> bool:
    """Is this the first evening an Eight Sleep app alarm at this time is seen?"""
    today = now.date().isoformat()
    seen = _kv(repo, ALARMS_KV)
    seen = seen if isinstance(seen, dict) else {}
    if at not in seen:
        seen[at] = today
        _put(repo, ALARMS_KV, dict(sorted(seen.items(), key=lambda kv: kv[1])[-20:]))
    return seen[at] == today


def _alarm(repo, now: datetime) -> dict:
    rt = _runtime(repo)
    bed = None if rt.get("stale", True) else (
        ((rt.get("extra") or {}).get("wake_alert") or {}).get("bed"))
    state = (bed or {}).get("state")
    at = (bed or {}).get("time")
    if state == "armed" and at:
        if (bed or {}).get("source") != "eight_sleep_app":
            return _item("alarm", "ok", f"The bed will wake you at {at}.")
        detail = f"The bed will wake you at {at}: an alarm set in the Eight Sleep app, not here."
        if _new_eight_alarm(repo, at, now):
            return _item("alarm", "warn", detail,
                         "If you do not want it, turn it off in the Eight Sleep app.")
        return _item("alarm", "ok", detail)
    if state == "none":
        return _item("alarm", "ok", "No alarm is set: the bed will not wake you.")
    if state == "off_tonight":
        return _item("alarm", "ok", "The alarm is off tonight: the bed will not wake you.")
    if state == "still_on":
        return _item("alarm", "fail", "You turned the alarm off, but the bed still has it on"
                     + (f" for {at}." if at else "."),
                     "Turn it off in the Eight Sleep app, or unplug the hub to be sure.")
    return _item("alarm", "unknown", "Cannot tell whether the bed will wake you.")


def _phone_link(repo, now: datetime) -> dict:
    seen = [t for t in (
        _newest(repo.conn, "SELECT MAX(received) FROM apple_health"),
        _newest(repo.conn, "SELECT MAX(received) FROM health_sleep")) if t is not None]
    if not seen:
        return _item("phone_link", "unknown", "Apple Health has never synced.")
    last = max(seen)
    detail = f"Apple Health last synced {_when(last, now)}."
    if now.timestamp() - last > SILENT_H * 3600:
        return _item("phone_link", "warn", detail,
                     "Open the app on your iPhone and leave it open for a minute.")
    return _item("phone_link", "ok", detail)


_CHECKS = (("watch", _watch), ("heart_rate", _heart_rate), ("bed", _bed), ("alarm", _alarm),
           ("phone_link", _phone_link))


def _items(repo, now: datetime) -> List[dict]:
    out = []
    for key, check in _CHECKS:
        try:
            out.append(check(repo, now))
        except Exception:
            out.append(_item(key, "unknown", "This could not be checked."))
    return out


# ------------------------------------------------------------------ when, and telling
def start_min(repo) -> int:
    """Minute of the day the check starts."""
    try:
        from app import services
        onset = services._usual_onset_min(repo)
    except Exception:
        onset = None
    if onset is None:
        return RUN_AT_MIN
    bed = onset + 1440 if onset < 12 * 60 else onset          # after midnight is still tonight
    return max(EARLIEST_MIN, min(RUN_AT_MIN, bed - BEFORE_BED_MIN))


def _next(repo) -> str:
    m = start_min(repo)
    return f"{m // 60:02d}:{m % 60:02d}"


def view(repo) -> dict:
    """The stored answer (nothing is checked on request)."""
    got = _kv(repo, KV)
    if isinstance(got, dict):
        return {**got, "next": _next(repo)}
    return {"checked_at": None, "ok": None, "next": _next(repo), "items": []}


def _no_go_paged(repo, now: datetime) -> bool:
    """Did the pre-bed check already page "tonight will not work" this evening?"""
    since = now.replace(hour=16, minute=0, second=0, microsecond=0).isoformat()
    try:
        return repo.conn.execute("SELECT 1 FROM events WHERE code = 'prebed_not_ready' AND "
                                 "ts >= ? LIMIT 1", (since,)).fetchone() is not None
    except Exception:
        return False


def _push(repo, items: List[dict], now: datetime) -> bool:
    from app import battery_reminder, notification_prefs, services
    bad = [i for i in items if i["state"] in ("warn", "fail")]
    today = now.date().isoformat()
    if not bad or (_kv(repo, SENT_KV) or {}).get("night") == today:
        return False
    if services._in_session(repo) or not notification_prefs.enabled(repo, "evening_check"):
        return False
    if _no_go_paged(repo, now):
        return False
    if (_kv(repo, battery_reminder.SENT_KV) or {}).get("key") == today:
        bad = [i for i in bad if i["cause"] != "battery"]     # already said tonight
    if not bad:
        return False
    try:
        if notification_prefs.in_quiet(notification_prefs._stored(repo)["quiet"], now):
            return False                  # not held for the morning: it is about tonight
    except Exception:
        pass
    first = next((i for i in bad if i["state"] == "fail"), bad[0])
    sent = _kv(repo, SENT_KV) or {}
    if first["state"] == "warn" and sent.get("key") == first["key"] and str(
            sent.get("night")) > (now.date() - timedelta(days=SAME_AGAIN_DAYS)).isoformat():
        return False                      # said already; a Watch left charging is not nagged about
    _put(repo, SENT_KV, {"night": today, "key": first["key"]})
    services._phone_push(repo, f"Tonight's check: {first['title'].lower()}",
                         f"{first['detail']} {first['fix'] or ''}".strip(), tag=TAG,
                         level="active")
    # the key only: events are published
    repo.log_event("alert", "info", "evening_check", f"evening check push: {first['key']}")
    return True


def tick(repo, now: Optional[datetime] = None) -> Optional[dict]:
    """Check if it is time, keep the answer, push if needed. Returns the answer or None."""
    now = now or datetime.now()
    try:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = midnight + timedelta(minutes=start_min(repo))
        if now < start:
            return None
        try:
            last = datetime.fromisoformat((_kv(repo, KV) or {})["checked_at"])
            last = last.astimezone().replace(tzinfo=None)
        except (KeyError, TypeError, ValueError):
            last = None
        if last is not None and last >= start and now - last < timedelta(minutes=AGAIN_MIN):
            return None
        items = _items(repo, now)
        result = {"checked_at": now.astimezone().isoformat(timespec="seconds"),
                  "ok": not any(i["state"] in ("warn", "fail") for i in items),
                  "next": _next(repo),
                  "items": [{k: v for k, v in i.items() if k != "cause"} for i in items]}
        _put(repo, KV, result)
        try:
            _push(repo, items, now)
        except Exception:
            pass
        return result
    except Exception:
        return None


def public_summary(repo) -> dict:
    """For the public health snapshot: states and keys only."""
    got = _kv(repo, KV)
    if not isinstance(got, dict):
        return {"checked_at": None}
    return {"checked_at": got.get("checked_at"), "ok": got.get("ok"),
            "states": {i.get("key"): i.get("state") for i in got.get("items") or []}}


@router.get("/evening-check")
def evening_check_get(repo=Depends(_repo), user: str = AuthDep):
    return view(repo)


__all__ = ["router", "tick", "view", "start_min", "public_summary", "TAG"]
