"""One-tap logging and the ten-second check-ins (docs/FEATURES.md, "One-tap logging" and
"Check-ins from a notification"). Additive: the existing ``POST /meal``, ``POST /checkin`` and
``POST /tonight/wake-review`` are untouched.

* ``DELETE /meal/last``       -- undo: removes the meal or snack logged in the last few minutes
* ``POST   /log/undo``        -- undo a caffeine / drink / mood entry the app wrote to Health and
                                 the box already received (the app deletes its Health sample)
* ``POST   /checkin/comfort`` -- "too cold / right / too warm" for last night, merged into the
                                 night's wake review (the same answer the review sheet asks;
                                 ``learning.comfort_feedback`` reads it). A review already
                                 filed keeps its other answers.
* ``GET/POST /checkin/evening`` -- drinks today (0 / 1 / 2+), last meal done, stress
                                 (low / med / high); each answer on its own, merged. Drinks and
                                 stress go to tonight's context (the factors the morning
                                 check-in's chips also set).

Undo only reaches entries a few minutes old: it is a slip of the thumb, not an editor.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import Field

from app.db import get_repo
from app.request_safety import StrictJSONRoute, StrictModel as BaseModel
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute)

#: How old an entry may be and still be undone.
UNDO_WINDOW_MIN = 15.0
EVENING_KV = "evening_checkin"
EVENING_KEEP_DAYS = 14
STRESS_SCORE = {"low": 2.0, "med": 5.0, "high": 8.0}       # context.stress is 0-10
#: The kinds the app writes to Health itself -> the stored metric.
UNDO_METRICS = {"caffeine": "dietary_caffeine", "alcohol": "alcoholic_beverages",
                "mood": "state_of_mind"}


def repo_dep():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def _services():
    from app import services
    return services


# ------------------------------------------------------------------ undo
def undo_last_meal(repo, now: Optional[datetime] = None) -> dict:
    """Remove the newest meal / snack event if it was logged within the undo window."""
    now = now or datetime.now()
    try:
        row = repo.conn.execute("SELECT id, ts, data FROM events WHERE code = 'meal' "
                                "ORDER BY id DESC LIMIT 1").fetchone()
    except Exception:
        row = None
    if not row:
        return {"ok": True, "removed": 0}
    try:
        at = datetime.fromisoformat(str(row[1]))
        if at.tzinfo is not None:
            at = at.astimezone().replace(tzinfo=None)
    except Exception:
        return {"ok": True, "removed": 0}
    if now - at > timedelta(minutes=UNDO_WINDOW_MIN) or at - now > timedelta(minutes=1):
        return {"ok": True, "removed": 0, "why": "nothing logged in the last few minutes"}
    repo.conn.execute("DELETE FROM events WHERE id = ?", (row[0],))
    repo.conn.commit()
    return {"ok": True, "removed": 1, "at": at.isoformat(timespec="seconds")}


def undo_health_log(repo, kind: str, start: str, now: Optional[datetime] = None) -> dict:
    """Remove one Health row the app logged (matched by kind and exact start time), only while
    it is fresh: received within the undo window."""
    from app import apple_health
    metric = UNDO_METRICS.get(str(kind))
    ts = apple_health.parse_any_ts(start)
    if metric is None or ts is None:
        return {"ok": True, "removed": 0}
    now = now or datetime.now(timezone.utc)
    cut = (now - timedelta(minutes=UNDO_WINDOW_MIN)).isoformat()
    cur = repo.conn.execute("DELETE FROM apple_health WHERE metric = ? AND ts = ? "
                            "AND received >= ?", (metric, ts, cut))
    repo.conn.commit()
    return {"ok": True, "removed": int(cur.rowcount or 0)}


# ------------------------------------------------------------------ check-ins
def save_comfort(repo, temperature: str, night_date: Optional[str] = None,
                 now: Optional[datetime] = None) -> dict:
    """Last night's temperature verdict into ``wake_review``, keeping the rest of a review
    that is already there (``POST /tonight/wake-review`` replaces the whole review)."""
    from app import wake_review
    now = now or datetime.now()
    night = str(night_date or wake_review.night_date_for(now, repo))
    repo.conn.execute(
        "INSERT INTO wake_review (night_date, ts, temperature, verdicts) VALUES (?,?,?,?) "
        "ON CONFLICT(night_date) DO UPDATE SET temperature = excluded.temperature",
        (night, now.isoformat(), temperature, "[]"))
    repo.conn.commit()
    try:
        repo.log_event("wellness", "info", "comfort_answer", f"last night felt {temperature}",
                       {"night_date": night, "temperature": temperature})
    except Exception:
        pass
    return {"ok": True, "night_date": night, "temperature": temperature}


def evening_date(now: datetime) -> str:
    """The evening a check-in belongs to: the night it leads into (00:30 is still last evening)."""
    return (now - timedelta(hours=12)).date().isoformat()


def _evening_all(repo) -> dict:
    data = _services()._kv_json(repo, EVENING_KV, {}) or {}
    return data if isinstance(data, dict) else {}


def evening_status(repo, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now()
    day = evening_date(now)
    answers = dict(_evening_all(repo).get(day) or {})
    answers.pop("at", None)
    asked = ("drinks", "last_meal_done", "stress")
    return {"date": day, "answers": answers,
            "missing": [k for k in asked if k not in answers],
            "done": all(k in answers for k in asked)}


def save_evening(repo, payload: dict, now: Optional[datetime] = None) -> dict:
    """Merge the answers given (each of the three may arrive on its own, from a notification
    button) and hand drinks and stress to tonight's context."""
    now = now or datetime.now()
    day = str(payload.get("date") or evening_date(now))
    every = _evening_all(repo)
    cur = dict(every.get(day) or {})
    for k in ("drinks", "last_meal_done", "stress"):
        if payload.get(k) is not None:
            cur[k] = payload[k]
    cur["at"] = now.isoformat(timespec="seconds")
    every[day] = cur
    for old in sorted(every)[:-EVENING_KEEP_DAYS]:
        every.pop(old, None)
    _services()._kv_put(repo, EVENING_KV, every)
    try:
        from sleepctl.models import ContextRecord
        ctx = repo.get_context(day) or ContextRecord(date=day)
        changed = False
        if payload.get("drinks") is not None:
            ctx.alcohol = int(payload["drinks"]) > 0        # an explicit "none" is a False
            changed = True
        if payload.get("stress") is not None:
            ctx.stress = STRESS_SCORE[str(payload["stress"])]
            changed = True
        if changed:
            repo.save_context(ctx)
    except Exception:
        pass
    try:
        given = {k: payload[k] for k in ("drinks", "last_meal_done", "stress")
                 if payload.get(k) is not None}
        repo.log_event("wellness", "info", "evening_checkin",
                       "evening check-in: " + ", ".join(f"{k} {v}" for k, v in given.items()),
                       {"date": day, **given})
    except Exception:
        pass
    out = evening_status(repo, now) if payload.get("date") is None else {
        "date": day, "answers": {k: v for k, v in cur.items() if k != "at"}}
    return {"ok": True, **out}


# ------------------------------------------------------------------ endpoints
class UndoBody(BaseModel):
    kind: Literal["caffeine", "alcohol", "mood"]
    start: str = Field(..., min_length=8, max_length=40)


class ComfortBody(BaseModel):
    temperature: Literal["too_cold", "bit_cold", "right", "bit_warm", "too_warm"]
    night_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class EveningBody(BaseModel):
    drinks: int | None = Field(default=None, ge=0, le=20)
    last_meal_done: bool | None = None
    stress: Literal["low", "med", "high"] | None = None
    date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


@router.delete("/meal/last")
def meal_undo(repo=Depends(repo_dep), user: str = AuthDep):
    return undo_last_meal(repo)


@router.post("/log/undo")
def log_undo(body: UndoBody, repo=Depends(repo_dep), user: str = AuthDep):
    return undo_health_log(repo, body.kind, body.start)


@router.post("/checkin/comfort")
def checkin_comfort(body: ComfortBody, repo=Depends(repo_dep), user: str = AuthDep):
    return save_comfort(repo, body.temperature, body.night_date)


@router.get("/checkin/evening")
def checkin_evening_get(repo=Depends(repo_dep), user: str = AuthDep):
    return evening_status(repo)


@router.post("/checkin/evening")
def checkin_evening_post(body: EveningBody, repo=Depends(repo_dep), user: str = AuthDep):
    return save_evening(repo, body.model_dump(exclude_none=True))


__all__ = ["router", "undo_last_meal", "undo_health_log", "save_comfort", "save_evening",
           "evening_status", "evening_date"]
