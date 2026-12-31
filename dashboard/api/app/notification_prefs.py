"""The notification centre (docs/FEATURES.md, "Notifications"): every push the box can send, in
four groups, each with its own switch and a "why you get this" line; quiet hours; a daily cap on
coaching nudges; and a digest that bundles coaching into a morning and an evening summary.

* ``GET /notifications/prefs`` -- the settings, the catalog (with each switch's state), and
  today's counts
* ``PUT /notifications/prefs`` -- change any part of it (only what is sent changes)

Enforced where every push leaves the box: ``services._phone_push`` asks ``gate`` first. The
phone enforces the same settings for the notifications it schedules itself
(ios/Shared/NotificationPrefs.swift).

The defaults change nothing: quiet hours off, no cap, no digest, every switch on. The seven
switches that already existed (``/nudges/config``: air, daylight, weekly; ``/day/nudges/config``:
nap, shower, monthly, alcohol) stay where they are stored; this module reads and writes them, so
the web dashboard and the app show the same state.

What is never held back: the wake-up, trouble during the night, "tonight needs a fix" and a
system that is down (time-sensitive pushes). Their switches still turn them off.

  coaching   in quiet hours: dropped (a nudge is about now); digest on: kept for the next
             summary instead of sent, and left out of it once its moment has passed
             (``fresh_h``); over the daily cap: dropped (a summary counts as one)
  health, reports   in quiet hours: held and sent when quiet hours end
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import Field, field_validator

from app.db import get_repo
from app.request_safety import StrictJSONRoute, StrictModel as BaseModel
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute)

PREFS_KV = "notification_prefs"
QUEUE_KV = "notification_queue"       # [{"tag","title","body","level","kind","group","at","why"}]
LEDGER_KV = "notification_ledger"     # {"date", "coaching", "digest": {"morning": date, ...}}

GROUPS = (("bed", "Bed & alarm"), ("coaching", "Coaching"), ("health", "Health warnings"),
          ("reports", "Check-ins & reports"))

#: Every push the box sends. ``tags``: the push tags it covers (a trailing ``*`` is a prefix).
#: ``urgent``: never held for quiet hours, the cap or the digest. ``store``: where its switch
#: already lives (``("nudges", key)`` / ``("day", key)``), else in this module's own settings.
#: ``fresh_h``: a coaching nudge older than this is left out of a summary (it is about a moment
#: that has passed: a nap "before 15:00" is no use at 18:30).
CATALOG: tuple = (
    {"key": "wake", "group": "bed", "title": "Wake-up on your phone", "urgent": True,
     "tags": ("sleepctl-wake",),
     "why": "Sent when the bed starts waking you, so your phone rings with it."},
    {"key": "night_failure", "group": "bed", "title": "Trouble during the night", "urgent": True,
     "tags": ("sleepctl-night-*",),
     "why": "The bed went offline, ran out of water or lost your heart rate while you were in "
            "it. Sent at once, also in quiet hours."},
    {"key": "prebed", "group": "bed", "title": "Tonight needs a fix", "urgent": True,
     "tags": ("sleepctl-prebed",),
     "why": "Checked before bed, while you can still fix it: no heart-rate source, or the bed "
            "can't be reached."},
    {"key": "watch_battery", "group": "bed", "title": "Charge your Watch before bed",
     "tags": ("sleepctl-watch-battery",),
     "why": "About two hours before your usual bedtime, when the Watch will not last the night "
            "(or has not reported lately). Once an evening; not in quiet hours."},
    {"key": "evening_check", "group": "bed", "title": "Tonight's check",
     "tags": ("sleepctl-evening-check",),
     "why": "In the evening, only when the Watch, last night's heart rate, the bed, the alarm "
            "or the phone needs a look. At most once a night; not in quiet hours."},
    {"key": "system_down", "group": "bed", "title": "The bed's computer needs attention",
     "urgent": True, "tags": (),
     "why": "The computer that steers your bed stopped working properly."},
    {"key": "air", "group": "coaching", "fresh_h": 3, "title": "Stale bedroom air",
     "store": ("nudges", "air"),
     "tags": ("sleepctl-nudge-air",),
     "why": "In the evening, when the bedroom's CO2 is high: you sleep lighter in stale air. "
            "Needs a HomeKit CO2 sensor."},
    {"key": "daylight", "group": "coaching", "fresh_h": 3, "title": "No daylight yet",
     "store": ("nudges", "daylight"), "tags": ("sleepctl-nudge-daylight",),
     "why": "Late morning, when Health has seen no outdoor light today: morning light keeps "
            "tonight's sleep on time."},
    {"key": "caffeine_cutoff", "group": "coaching", "fresh_h": 1, "title": "Caffeine cutoff",
     "store": ("nudges", "caffeine_cutoff"), "tags": ("sleepctl-nudge-caffeine_cutoff",),
     "why": "15 minutes before your last-coffee time, on days you have caffeine: late caffeine "
            "costs you deep sleep (docs/HUB.md)."},
    {"key": "wind_down", "group": "coaching", "fresh_h": 1, "title": "Wind down",
     "store": ("nudges", "wind_down"), "tags": ("sleepctl-nudge-wind_down",),
     "why": "An hour before your usual bedtime: dim the lights, screens away."},
    {"key": "easy_day", "group": "coaching", "fresh_h": 4, "title": "Easy day after a short night",
     "store": ("nudges", "easy_day"), "tags": ("sleepctl-nudge-easy_day",),
     "why": "The morning after a short or poor night: keep caffeine early and skip a late hard "
            "workout."},
    {"key": "nap", "group": "coaching", "fresh_h": 2, "title": "A nap would help",
     "store": ("day", "nap"),
     "tags": ("sleepctl-day-nap",),
     "why": "Around midday, when you are short on sleep: 20 minutes on the bed."},
    {"key": "shower", "group": "coaching", "fresh_h": 2, "title": "Warm shower time",
     "store": ("day", "shower"), "tags": ("sleepctl-day-shower",),
     "why": "One to two hours before bed: a warm shower helps you fall asleep faster."},
    {"key": "alcohol", "group": "coaching", "fresh_h": 6, "title": "What a drink costs tonight",
     "store": ("day", "alcohol"), "tags": ("sleepctl-day-alcohol",),
     "why": "On an evening you log a drink, once the bed has enough of your own nights to say "
            "what it usually does to them."},
    {"key": "recap", "group": "coaching", "fresh_h": 2, "title": "What today means for tonight",
     "store": ("day", "recap"), "tags": ("sleepctl-day-recap",),
     "why": "About three hours before bed, only when something you did today matters: one line "
            "and the bedtime to aim for."},
    {"key": "illness", "group": "health", "title": "You may be getting ill",
     "tags": ("sleepctl-illness",),
     "why": "Your overnight heart rate, breathing or wrist temperature moved away from your "
            "usual."},
    {"key": "wearable", "group": "health", "title": "Watch not sending",
     "tags": ("sleepctl-wearable-*",),
     "why": "A night is running without your Watch's heart rate: off the wrist or not connected."},
    {"key": "remote_access", "group": "health", "title": "Remote access is down",
     "tags": ("sleepctl-remote-access",),
     "why": "You can't reach the bed from outside your home network. The bed itself is fine."},
    {"key": "morning_report", "group": "reports", "title": "Last night's report",
     "tags": ("sleepctl-morning-report",),
     "why": "Once each morning, when last night's numbers are ready."},
    {"key": "weekly", "group": "reports", "title": "Your week of sleep",
     "store": ("nudges", "weekly"), "tags": ("sleepctl-nudge-weekly",),
     "why": "Sunday evening: the week against your usual, and one thing to try."},
    {"key": "monthly", "group": "reports", "title": "Your month in health",
     "store": ("day", "monthly"), "tags": ("sleepctl-day-monthly",),
     "why": "On the 1st: 30-day trends and one focus for the month."},
)
BY_KEY = {c["key"]: c for c in CATALOG}

DEFAULTS = {"quiet": {"enabled": False, "start": "22:00", "end": "07:00"},
            "coaching_cap": 0,
            "digest": {"enabled": False, "morning": "08:00", "evening": "18:30"},
            "kinds": {}}
CAP_MAX = 20
QUEUE_MAX = 20
QUEUE_KEEP_H = 24.0
#: A summary is sent from its time until this many hours later (the box may have been off).
DIGEST_WINDOW_H = 4.0
DIGEST_LINES = 6
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def repo_dep():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


# ------------------------------------------------------------------ pure rules
def minutes(hhmm: str) -> int:
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


def in_quiet(quiet: dict, now: datetime) -> bool:
    """Inside quiet hours (they may run over midnight; equal start and end means never)."""
    if not quiet or not quiet.get("enabled"):
        return False
    try:
        a, b = minutes(quiet["start"]), minutes(quiet["end"])
    except Exception:
        return False
    t = now.hour * 60 + now.minute
    if a == b:
        return False
    return a <= t < b if a < b else (t >= a or t < b)


def kind_for(tag: str, level: str = "active") -> Optional[dict]:
    """The catalog entry a push belongs to, from its tag (None: not in the catalog)."""
    tag = str(tag or "")
    if tag == "sleepctl-morning-report" and level == "time-sensitive":
        return BY_KEY["system_down"]        # the report's "system needs attention" form
    for c in CATALOG:
        for t in c["tags"]:
            if (tag.startswith(t[:-1]) if t.endswith("*") else tag == t):
                return c
    return None


def decide(prefs: dict, enabled: bool, entry: Optional[dict], level: str, now: datetime,
           coaching_sent: int) -> tuple:
    """``("send" | "drop" | "digest" | "hold", why)`` for one push. Pure."""
    if entry is None:
        return "send", ""
    if not enabled:
        return "drop", "switched off"
    if entry.get("urgent") or level == "time-sensitive":
        return "send", ""
    quiet = in_quiet(prefs.get("quiet") or {}, now)
    if entry["group"] == "coaching":
        if (prefs.get("digest") or {}).get("enabled"):
            return "digest", "kept for the next summary"
        if quiet:
            return "drop", "quiet hours"
        cap = int(prefs.get("coaching_cap") or 0)
        if cap > 0 and coaching_sent >= cap:
            return "drop", "daily cap reached"
        return "send", ""
    if quiet:
        return "hold", "held until quiet hours end"
    return "send", ""


def digest_due(prefs: dict, ledger: dict, now: datetime) -> Optional[str]:
    """"morning" / "evening" when that summary's time has come today and it has not been sent."""
    d = prefs.get("digest") or {}
    if not d.get("enabled") or in_quiet(prefs.get("quiet") or {}, now):
        return None
    today = now.date().isoformat()
    t = now.hour * 60 + now.minute
    sent = ledger.get("digest") or {}
    for slot in ("evening", "morning"):          # the later one first: one summary, not two
        try:
            at = minutes(d[slot])
        except Exception:
            continue
        if at <= t < at + DIGEST_WINDOW_H * 60 and sent.get(slot) != today:
            return slot
    return None


def digest_text(slot: str, items: list) -> tuple:
    """(title, body) of one summary: a line per nudge, the newest last."""
    title = "Your morning summary" if slot == "morning" else "Your evening summary"
    lines = []
    for it in items[-DIGEST_LINES:]:
        body = " ".join(str(it.get("body") or "").split())
        first = body.split(". ")[0].rstrip(".")
        lines.append(f"{it.get('title')}: {first}." if first else str(it.get("title")))
    more = len(items) - len(lines)
    if more > 0:
        lines.append(f"…and {more} more.")
    return title, "\n".join(lines)[:900]


# ------------------------------------------------------------------ stored settings
def _services():
    from app import services
    return services


def _stored(repo) -> dict:
    raw = _services()._kv_json(repo, PREFS_KV, {}) or {}
    out = {"quiet": dict(DEFAULTS["quiet"]), "coaching_cap": DEFAULTS["coaching_cap"],
           "digest": dict(DEFAULTS["digest"]), "kinds": {}}
    if isinstance(raw.get("quiet"), dict):
        out["quiet"].update({k: v for k, v in raw["quiet"].items() if k in out["quiet"]})
    if isinstance(raw.get("digest"), dict):
        out["digest"].update({k: v for k, v in raw["digest"].items() if k in out["digest"]})
    try:
        out["coaching_cap"] = max(0, min(CAP_MAX, int(raw.get("coaching_cap") or 0)))
    except Exception:
        out["coaching_cap"] = 0
    if isinstance(raw.get("kinds"), dict):
        out["kinds"] = {k: bool(v) for k, v in raw["kinds"].items() if k in BY_KEY}
    return out


def _linked(repo, store: tuple) -> dict:
    if store[0] == "nudges":
        return _services().nudges_config(repo)
    from app import day_coach
    return day_coach.config(repo)


def enabled(repo, key: str, stored: Optional[dict] = None) -> bool:
    """Is this kind's switch on (default on)? Linked kinds read their own config."""
    entry = BY_KEY.get(key)
    if entry is None:
        return True
    store = entry.get("store")
    if store:
        try:
            return bool(_linked(repo, store).get(store[1], True))
        except Exception:
            return True
    stored = stored if stored is not None else _stored(repo)
    return bool(stored["kinds"].get(key, True))


def _ledger(repo, now: datetime) -> dict:
    led = _services()._kv_json(repo, LEDGER_KV, {}) or {}
    if led.get("date") != now.date().isoformat():
        led = {"date": now.date().isoformat(), "coaching": 0, "digest": led.get("digest") or {}}
    led.setdefault("coaching", 0)
    led.setdefault("digest", {})
    return led


def _queue(repo, now: datetime) -> list:
    items = _services()._kv_json(repo, QUEUE_KV, []) or []
    keep = []
    for it in items if isinstance(items, list) else []:
        try:
            if now - datetime.fromisoformat(str(it.get("at"))) <= timedelta(hours=QUEUE_KEEP_H):
                keep.append(it)
        except Exception:
            continue
    return keep


def _fresh(item: dict, now: datetime) -> bool:
    """Still worth saying in a summary (see ``fresh_h``)."""
    try:
        age = now - datetime.fromisoformat(str(item.get("at")))
    except Exception:
        return False
    hours = float((BY_KEY.get(str(item.get("kind"))) or {}).get("fresh_h", 12))
    return age <= timedelta(hours=hours)


def prefs(repo, now: Optional[datetime] = None) -> dict:
    """The whole picture for the app: settings, groups, catalog with switch states, today."""
    now = now or datetime.now()
    st = _stored(repo)
    kinds = {c["key"]: enabled(repo, c["key"], st) for c in CATALOG}
    led = _ledger(repo, now)
    q = _queue(repo, now)
    return {
        "quiet": st["quiet"], "coaching_cap": st["coaching_cap"], "digest": st["digest"],
        "kinds": kinds,
        "groups": [{"key": k, "title": t} for k, t in GROUPS],
        "catalog": [{"key": c["key"], "group": c["group"], "title": c["title"], "why": c["why"],
                     "urgent": bool(c.get("urgent")), "on": kinds[c["key"]]} for c in CATALOG],
        "today": {"coaching_sent": int(led.get("coaching") or 0),
                  "waiting": len(q),
                  "quiet_now": in_quiet(st["quiet"], now)},
    }


def update(repo, changes: dict, now: Optional[datetime] = None) -> dict:
    sv = _services()
    st = _stored(repo)
    q = changes.get("quiet")
    if isinstance(q, dict):
        st["quiet"].update({k: v for k, v in q.items() if v is not None and k in st["quiet"]})
    d = changes.get("digest")
    if isinstance(d, dict):
        st["digest"].update({k: v for k, v in d.items() if v is not None and k in st["digest"]})
    if changes.get("coaching_cap") is not None:
        st["coaching_cap"] = max(0, min(CAP_MAX, int(changes["coaching_cap"])))
    nudges, day = {}, {}
    for key, on in (changes.get("kinds") or {}).items():
        entry = BY_KEY.get(key)
        if entry is None or on is None:
            continue
        store = entry.get("store")
        if store is None:
            st["kinds"][key] = bool(on)
        elif store[0] == "nudges":
            nudges[store[1]] = bool(on)
        else:
            day[store[1]] = bool(on)
    if nudges:
        sv.nudges_config_update(repo, nudges)
    if day:
        from app import day_coach
        day_coach.config_update(repo, day)
    sv._kv_put(repo, PREFS_KV, st)
    return prefs(repo, now)


# ------------------------------------------------------------------ the gate
def gate(repo, title: str, body: str, tag: str, level: str = "active",
         now: Optional[datetime] = None) -> Optional[str]:
    """Called by ``services._phone_push`` before anything is sent. None: send it now. Otherwise
    the reason it is not sent now (switched off, quiet hours, the cap, kept for the summary)."""
    now = now or datetime.now()
    entry = kind_for(tag, level)
    if entry is None:
        return None
    sv = _services()
    st = _stored(repo)
    led = _ledger(repo, now)
    verdict, why = decide(st, enabled(repo, entry["key"], st), entry, level, now,
                          int(led.get("coaching") or 0))
    if verdict == "send":
        if entry["group"] == "coaching":
            led["coaching"] = int(led.get("coaching") or 0) + 1
            sv._kv_put(repo, LEDGER_KV, led)
        return None
    if verdict in ("digest", "hold"):
        q = [it for it in _queue(repo, now) if it.get("tag") != tag]   # the newest of a tag
        q.append({"tag": str(tag)[:80], "title": str(title)[:120], "body": str(body)[:400],
                  "level": level, "kind": entry["key"], "group": entry["group"],
                  "why": verdict, "at": now.isoformat(timespec="seconds")})
        sv._kv_put(repo, QUEUE_KV, q[-QUEUE_MAX:])
    return why


def flush(repo, now: Optional[datetime] = None) -> list:
    """Once a minute (the API's background loop): send what quiet hours held once they are
    over, and the morning / evening summary when its time comes. Returns what was sent."""
    now = now or datetime.now()
    q = _queue(repo, now)
    if not q:
        return []
    sv = _services()
    st = _stored(repo)
    led = _ledger(repo, now)
    sent, rest = [], []
    quiet = in_quiet(st["quiet"], now)
    digest_on = bool(st["digest"].get("enabled"))
    slot = digest_due(st, led, now)
    bundle = []
    for it in q:
        if it.get("why") == "hold":
            if quiet:
                rest.append(it)
            elif enabled(repo, str(it.get("kind")), st):
                sv._phone_push_now(repo, it["title"], it["body"], tag=it["tag"],
                                   level=it.get("level") or "active")
                sent.append(it["tag"])
        elif not enabled(repo, str(it.get("kind")), st):
            continue                              # switched off while it waited
        elif slot is not None or (not digest_on and not quiet):
            if _fresh(it, now):                   # digest switched off: send what waited
                bundle.append(it)
        else:
            rest.append(it)
    if bundle:
        cap = int(st["coaching_cap"] or 0)
        if cap <= 0 or int(led.get("coaching") or 0) < cap:
            which = slot or ("morning" if now.hour < 12 else "evening")
            title, body = digest_text(which, bundle)
            sv._phone_push_now(repo, title, body, tag=f"sleepctl-digest-{which}", level="active")
            led["coaching"] = int(led.get("coaching") or 0) + 1
            sent.append(f"sleepctl-digest-{which}")
    if slot is not None:
        led.setdefault("digest", {})[slot] = now.date().isoformat()
    if sent or len(rest) != len(q) or slot is not None:
        sv._kv_put(repo, QUEUE_KV, rest)
        sv._kv_put(repo, LEDGER_KV, led)
    return sent


# ------------------------------------------------------------------ endpoints
class QuietBody(BaseModel):
    enabled: bool | None = None
    start: str | None = Field(default=None, max_length=5)
    end: str | None = Field(default=None, max_length=5)

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v):
        if v is not None and not _HHMM.match(v):
            raise ValueError("must be HH:MM (24-hour)")
        return v


class DigestBody(BaseModel):
    enabled: bool | None = None
    morning: str | None = Field(default=None, max_length=5)
    evening: str | None = Field(default=None, max_length=5)

    @field_validator("morning", "evening")
    @classmethod
    def _hhmm(cls, v):
        if v is not None and not _HHMM.match(v):
            raise ValueError("must be HH:MM (24-hour)")
        return v


class PrefsBody(BaseModel):
    quiet: QuietBody | None = None
    coaching_cap: int | None = Field(default=None, ge=0, le=CAP_MAX)
    digest: DigestBody | None = None
    kinds: dict[str, bool] | None = Field(default=None, max_length=60)


@router.get("/notifications/prefs")
def prefs_get(repo=Depends(repo_dep), user: str = AuthDep):
    return prefs(repo)


@router.put("/notifications/prefs")
def prefs_put(body: PrefsBody, repo=Depends(repo_dep), user: str = AuthDep):
    return update(repo, body.model_dump(exclude_none=True))


__all__ = ["router", "gate", "flush", "prefs", "update", "enabled", "decide", "in_quiet",
           "kind_for", "digest_due", "digest_text", "CATALOG"]
