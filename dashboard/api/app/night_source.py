"""Which sensors are steering the bed tonight, said calmly -- and in ONE place.

Four sources, best first:

* "Your Watch"             the Apple Watch is sending heart rate and movement;
* "Armband"                the Polar Verity is standing in (docs: armband_backup);
* "The bed's own sensors"  no heart rate, but the Pod's live feed (movement, breathing, presence)
                           is fresh and trusted to act (docs/NO_WATCH.md);
* "Your learned curve"     nothing live: your learned bedtime curve, as before.

``build_status`` carries ``night_source = {source, since, works, missing, line}``. ``line`` is the
one sentence the phone shows; ``health`` is what the diagnostics, the preflight and the alerts
read, so a night without the Watch is an ordinary line, not "steering blind" -- unless nothing
works, or a Watch that was worn and charged stopped sending, which stay loud.

Every user-visible word for this lives below (``SOURCE_*``, ``WORKS``, ``MISSING``, ``line``,
``health``). Pure ``decide``/``health`` over ``gather``'s plain dict, so they test without a bed.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

WATCH, ARMBAND, BED, CURVE = "Your Watch", "Armband", "The bed's own sensors", "Your learned curve"
SOURCES = (WATCH, ARMBAND, BED, CURVE)

#: a live-feed epoch (one a minute) older than this means the feed is quiet or stale
FEED_FRESH_S = 240.0
#: armband heard from within this long counts as sending
ARMBAND_FRESH_S = 150.0
#: a Watch that has reported this low (percent) is simply flat, not "worn and charged"
FLAT_PCT = 10.0
STATE_KV = "night_source_state"

_HR, _STAGES, _MOVE, _PLAN = "Heart rate", "Sleep stages", "Movement", "Temperature plan"
WORKS = {
    WATCH: [_HR, _STAGES, _MOVE, _PLAN],
    ARMBAND: [_HR, _MOVE, _PLAN],
    BED: ["Falling asleep", "Waking up", _PLAN],
    CURVE: [_PLAN],
}
MISSING = {
    WATCH: [],
    ARMBAND: [_STAGES],
    BED: [_HR, _STAGES],
    CURVE: [_HR, _STAGES],
}

_LINES = {
    WATCH: "Reading your sleep from your Watch.",
    ARMBAND: "Your Watch isn't sending, so the armband is reading your heart rate.",
    BED: "No Watch tonight. The bed's own sensors are watching for sleep and wake-ups.",
    CURVE: "No Watch tonight. The bed is following your learned curve.",
}
_PREBED = {
    WATCH: "Your Watch is ready for tonight.",
    ARMBAND: "No Watch signal. The armband will stand in tonight.",
    BED: "No Watch signal yet. Tonight the bed will use its own sensors.",
    CURVE: "No Watch signal yet. Tonight the bed will follow your learned curve.",
}
_NOTHING = "Nothing is reading you right now, and the bed has no plan to follow."
_DROPPED = ("Your Watch stopped sending although it is on your wrist and charged. "
            "Check that \"Going to sleep\" is running on it")


def line(source: Optional[str], in_session: bool = True) -> str:
    """The one-line status the Bed tab shows."""
    if source is None:
        return _NOTHING
    return (_LINES if in_session else _PREBED)[source]


# ------------------------------------------------------------------ the inputs
def _age_s(iso: Optional[str], now: datetime) -> Optional[float]:
    try:
        d = datetime.fromisoformat(str(iso))
        if d.tzinfo is not None:
            d = d.astimezone().replace(tzinfo=None)
        return max(0.0, (now - d).total_seconds())
    except Exception:
        return None


def gather(repo, rt: Optional[dict] = None) -> dict:
    """The plain inputs ``decide`` and ``health`` read. Never raises."""
    from app import armband_backup, bridge, services
    from app.config import settings
    try:
        rt = rt if rt is not None else bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    except Exception:
        rt = {}
    try:
        watch = services._watch_stream(repo)
    except Exception:
        watch = {"live": False, "age_s": None, "worn": None}
    try:
        armband = armband_backup.state(repo)
    except Exception:
        armband = {"state": "off", "seen_age_s": None}
    pct = None
    try:
        from app import battery_reminder
        pct = (battery_reminder.watch_battery(repo) or {}).get("pct")
    except Exception:
        pass
    state = str((rt or {}).get("state") or "").lower()
    return {"watch": watch, "armband": armband, "extra": (rt or {}).get("extra") or {},
            "runtime_fresh": bool(rt) and rt.get("stale") is False,
            "in_session": state in ("induction", "maintenance", "wake_recovery", "wake_window"),
            "battery_pct": pct}


def extra_fallback_ok(extra: dict, runtime_fresh: bool, now: Optional[datetime] = None) -> bool:
    """Does the bed have something to steer by without a Watch: a fresh live feed or the learned
    curve running, on a runtime snapshot that is itself fresh?"""
    if not runtime_fresh or not isinstance(extra, dict):
        return False
    return _feed_fresh(extra, now or datetime.now()) or bool((extra.get("curve") or {}).get("active"))


def _feed_fresh(extra: dict, now: datetime) -> bool:
    age = _age_s((extra.get("no_watch") or {}).get("last_epoch"), now)
    return age is not None and age <= FEED_FRESH_S


def _bed_may_act(extra: dict) -> bool:
    a = (extra.get("no_watch") or {}).get("acting") or {}
    return bool(a.get("onset") or a.get("awake"))


# ------------------------------------------------------------------ the answer
def watch_dropped(inp: dict) -> bool:
    """A real failure: mid-night, the Watch was sending within the last hour, is not now, is not
    reporting itself off the wrist, and was not flat when it last reported."""
    w = inp.get("watch") or {}
    if not inp.get("in_session") or w.get("live") or w.get("age_s") is None:
        return False
    if w.get("worn") is False:
        return False
    pct = inp.get("battery_pct")
    return pct is None or float(pct) >= FLAT_PCT


def decide(inp: dict, now: Optional[datetime] = None) -> dict:
    """``{source, works, missing, line}`` (no ``since``: that needs the stored state)."""
    now = now or datetime.now()
    w, a, extra = inp.get("watch") or {}, inp.get("armband") or {}, inp.get("extra") or {}
    in_session = bool(inp.get("in_session"))
    src: Optional[str]
    if w.get("live"):
        src = WATCH
    elif (a.get("state") == "backup" and a.get("seen_age_s") is not None
          and a["seen_age_s"] <= ARMBAND_FRESH_S):
        src = ARMBAND
    elif inp.get("runtime_fresh") and _feed_fresh(extra, now) and _bed_may_act(extra):
        src = BED
    elif extra_fallback_ok(extra, bool(inp.get("runtime_fresh")), now):
        src = CURVE
    else:
        src = None
    if src == CURVE and not in_session and w.get("age_s") is not None:
        src = WATCH          # by day the Watch is simply not streaming yet: it starts with the night
    return {"source": src, "works": list(WORKS.get(src, [])), "missing": list(MISSING.get(src, [])),
            "line": line(src, in_session)}


def health(inp: dict, now: Optional[datetime] = None) -> dict:
    """What the cardiac-sensor check reads: ``{level: info|fail, detail, source}`` for a night in
    session without a live Watch. ``fail`` when the Watch dropped, or nothing works at all."""
    now = now or datetime.now()
    d = decide(inp, now)
    if d["source"] != ARMBAND and watch_dropped(inp):
        return {"level": "fail", "detail": _DROPPED, "source": d["source"]}
    if d["source"] is None:
        return {"level": "fail", "detail": _NOTHING + " Heart rate, movement and the bed's own "
                "sensors are all silent", "source": None}
    return {"level": "info", "detail": d["line"], "source": d["source"]}


# ------------------------------------------------------------------ since
def stamp(repo, source: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    """When the source last changed (``settings_kv`` ``night_source_state``); written only on a change."""
    now = now or datetime.now()
    try:
        row = repo.conn.execute("SELECT value FROM settings_kv WHERE key=?", (STATE_KV,)).fetchone()
        cur = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        cur = {}
    if cur.get("source") == source and cur.get("since"):
        return cur["since"]
    since = now.isoformat(timespec="minutes")
    try:
        repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (STATE_KV, json.dumps({"source": source, "since": since})))
        repo.conn.commit()
    except Exception:
        pass
    return since


def status(repo, rt: Optional[dict] = None) -> dict:
    """The ``night_source`` object for ``/status``. Never raises."""
    try:
        now = datetime.now()
        d = decide(gather(repo, rt), now)
        d["since"] = stamp(repo, d["source"], now)
        return {"source": d["source"], "since": d["since"], "works": d["works"],
                "missing": d["missing"], "line": d["line"]}
    except Exception:
        return {"source": None, "since": None, "works": [], "missing": [], "line": ""}
