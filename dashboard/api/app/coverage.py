"""``GET /coverage``: which of the things the system learns from actually arrived in the last 7
days, for the app's Settings > "Your data" screen and its coverage meter.

A *feed* is one kind of data (sleep stages, wrist temperature, bedroom climate, the meals you
log, ...). Each belongs to a *source* the phone can switch on (the Watch, Apple Health, the
nightstand microphone, a HomeKit sensor, home detection, the bed itself, what you log, the
check-in) and says what it unlocks. The meter is the share of feeds and biomarkers that
currently have data; the biomarkers still waiting carry the engine's own reason
(``sleepctl/biomarkers/engine.py``: ``insufficient_reason``).

Read-only, login-gated, counts and dates only. Never raises: a table that does not exist yet is
a feed with no data.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends

from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute, default_response_class=SafeJSONResponse)

WINDOW_DAYS = 7


def repo_dep():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def _last(conn, sql: str, args: tuple) -> Optional[str]:
    """The newest matching timestamp (its first 10 characters: a date), or None."""
    try:
        row = conn.execute(sql, args).fetchone()
    except Exception:
        return None
    return str(row[0])[:10] if row and row[0] else None


def _health(*metrics: str):
    marks = ",".join("?" for _ in metrics)

    def check(conn, cut: str) -> Optional[str]:
        return _last(conn, f"SELECT MAX(ts) FROM apple_health WHERE metric IN ({marks}) "
                           "AND ts >= ?", (*metrics, cut))
    return check


def _sleep_stages(conn, cut: str) -> Optional[str]:
    return _last(conn, "SELECT MAX(end) FROM health_sleep WHERE end >= ?", (cut,))


def _watch_stream(conn, cut: str) -> Optional[str]:
    return (_last(conn, "SELECT MAX(ts) FROM sensor_samples WHERE source = 'apple_watch' "
                        "AND ts >= ?", (cut,))
            or _last(conn, "SELECT MAX(ts) FROM actigraphy WHERE source = 'apple_watch' "
                           "AND ts >= ?", (cut,)))


def _meals(conn, cut: str) -> Optional[str]:
    return _last(conn, "SELECT MAX(ts) FROM events WHERE code = 'meal' AND ts >= ?", (cut,))


def _checkin(conn, cut: str) -> Optional[str]:
    return _last(conn, "SELECT MAX(date) FROM context WHERE subjective_quality IS NOT NULL "
                       "AND date >= ?", (cut,))


def _nightstand(conn, cut: str) -> Optional[str]:
    return _last(conn, "SELECT MAX(ts) FROM night_events WHERE ts >= ?", (cut,))


def _room(conn, cut: str) -> Optional[str]:
    return _last(conn, "SELECT MAX(ts) FROM room_climate WHERE ts >= ?", (cut,))


def _presence(conn, cut: str) -> Optional[str]:
    import json
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = 'presence'").fetchone()
        seen = str((json.loads(row[0]) or {}).get("seen") or "")[:10] if row and row[0] else ""
    except Exception:
        return None
    return seen if seen and seen >= cut else None


def _bed(conn, cut: str) -> Optional[str]:
    return _last(conn, "SELECT MAX(night_date) FROM raw_samples WHERE night_date >= ?", (cut,))


#: (key, source, label, what it unlocks, check)
FEEDS = (
    ("sleep_stages", "watch", "Sleep stages",
     "your nights' stages, and what the bed learns from them", _sleep_stages),
    ("wrist_temperature", "watch", "Wrist temperature",
     "a nightly temperature trend and warmer starts on cold nights",
     _health("apple_sleeping_wrist_temperature", "sleeping_wrist_temperature")),
    ("watch_stream", "watch", "Heart rate through the night",
     "the bed steering by your heart rate while you sleep", _watch_stream),
    ("heart_rate", "health", "Heart rate", "nights without the Watch's live stream",
     _health("heart_rate")),
    ("hrv", "health", "Heart-rate variability", "recovery and the morning's readiness",
     _health("heart_rate_variability")),
    ("resting_hr", "health", "Resting heart rate", "readiness and the early illness warning",
     _health("resting_heart_rate")),
    ("breathing", "health", "Breathing rate", "the early illness warning",
     _health("respiratory_rate")),
    ("blood_oxygen", "health", "Blood oxygen", "breathing through the night",
     _health("blood_oxygen_saturation")),
    ("daylight", "health", "Time in daylight", "the daylight score and your body clock",
     _health("time_in_daylight")),
    ("steps", "health", "Steps", "today's movement target",
     _health("step_count", "steps_hourly")),
    ("exercise", "health", "Exercise", "the fitness trend",
     _health("workout_minutes", "apple_exercise_time")),
    ("caffeine", "logs", "Caffeine you log", "your own \"last coffee by\" time",
     _health("dietary_caffeine")),
    ("alcohol", "logs", "Drinks you log", "what a drink costs your night",
     _health("alcoholic_beverages")),
    ("mood", "logs", "Mood you log", "what lifts your mood", _health("state_of_mind")),
    ("meals", "logs", "Meals you log", "the effect of late dinners", _meals),
    ("checkin", "checkin", "Morning check-in",
     "the bed learning from how you feel, not only from sensors", _checkin),
    ("nightstand", "microphone", "Night sounds",
     "a noise that woke you is not blamed on the bed", _nightstand),
    ("room", "homekit", "Bedroom temperature and humidity",
     "the bed knowing the room it is working against", _room),
    ("presence", "home", "Home or away", "lights dimmed for bed, and the bed resting on nights away",
     _presence),
    ("bed", "bed", "The bed's own night data", "everything: no nights, nothing to learn from",
     _bed),
)


def _biomarkers(conn) -> dict:
    try:
        from sleepctl.biomarkers import engine
        markers = engine.summary(conn).get("markers") or []
    except Exception:
        return {"total": 0, "with_data": 0, "waiting": []}
    waiting = [{"key": m.get("key"), "name": m.get("name"),
                "reason": m.get("insufficient_reason") or "no value yet"}
               for m in markers if not m.get("latest")]
    return {"total": len(markers), "with_data": len(markers) - len(waiting), "waiting": waiting}


def coverage(conn, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now()
    cut = (now - timedelta(days=WINDOW_DAYS)).date().isoformat()
    feeds = []
    for key, source, label, unlocks, check in FEEDS:
        try:
            last = check(conn, cut)
        except Exception:
            last = None
        feeds.append({"key": key, "source": source, "label": label, "unlocks": unlocks,
                      "has_data": last is not None, "last": last})
    by_source: dict = {}
    for f in feeds:
        s = by_source.setdefault(f["source"], {"key": f["source"], "fed": 0, "total": 0})
        s["total"] += 1
        s["fed"] += 1 if f["has_data"] else 0
    bio = _biomarkers(conn)
    fed = sum(1 for f in feeds if f["has_data"])
    total = len(feeds) + bio["total"]
    have = fed + bio["with_data"]
    return {"window_days": WINDOW_DAYS,
            "generated": now.isoformat(timespec="seconds"),
            "pct": round(100.0 * have / total) if total else 0,
            "feeds": {"fed": fed, "total": len(feeds), "items": feeds},
            "sources": list(by_source.values()),
            "biomarkers": bio}


@router.get("/coverage")
def coverage_get(repo=Depends(repo_dep), user: str = AuthDep):
    return coverage(repo.conn)


__all__ = ["router", "coverage", "FEEDS", "WINDOW_DAYS"]
