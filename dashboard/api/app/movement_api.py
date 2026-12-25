"""Daytime movement endpoints for the app (docs/FEATURES.md "Movement and fitness"):

* ``GET /fitness/trend`` -- improving / steady / slipping from heart-rate recovery, resting heart
  rate and VO2max, with the evidence (sleepctl.learning.fitness_trend).
* ``GET /day/movement`` -- today's step (and active-energy) target from readiness and your own
  recent days, progress through the day, and today's meal walks (learning.movement_target).
* ``GET /day/busy`` -- when the phone should NOT prompt a movement break: today's calendar
  meetings, quiet hours, a night/nap running, away (learning.movement_breaks).

Read-only, login-gated like the rest; nothing here touches the night control path. Kept in its
own router so main.py only gains one ``include_router`` line.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends

from app import bridge, services
from app.config import settings
from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute, default_response_class=SafeJSONResponse)


def _repo():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def readiness_call(repo, now: datetime) -> str | None:
    """This morning's "Ready" / "Normal day" / "Easy day" (learning.morning.readiness), or None."""
    try:
        from sleepctl.learning import morning
        nights = repo.recent_nights(1)
        night = nights[-1] if nights else None
        sleep_h = (night.total_sleep_min / 60.0) if night is not None and night.total_sleep_min else None
        return (morning.readiness(repo.conn, now.date(), sleep_h=sleep_h) or {}).get("call")
    except Exception:
        return None


def _session_flags(repo) -> tuple[bool, bool]:
    """(sleeping, away) from the daemon's runtime state; a stale state is neither."""
    try:
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
        extra = rt.get("extra") or {}
        sleeping = (not rt.get("stale", False)
                    and str(rt.get("state") or "").lower() in services._LA_PHASES)
        return sleeping, bool(extra.get("away"))
    except Exception:
        return False, False


def _calendar_events(repo):
    """Today's cached calendar events (no network hit); ([], False) when unset or broken."""
    try:
        src = services._get_ics_source(repo)
        if src is None:
            return [], False
        return src.refresh(force=False) or [], True
    except Exception:
        return [], False


@router.get("/fitness/trend")
def fitness_trend(repo=Depends(_repo), user: str = AuthDep):
    """Fitness improving / steady / slipping, with each marker's then-vs-now."""
    from sleepctl.learning import fitness_trend as ft
    return ft.trend(repo.conn)


@router.get("/day/movement")
def day_movement(repo=Depends(_repo), user: str = AuthDep):
    """Today's movement target (push / maintain / recover) and progress, plus meal walks."""
    from app import stored_reads
    return stored_reads.serve(repo, "day_movement")


def day_movement_live(repo):
    from datetime import timedelta

    from sleepctl.learning import movement_breaks as mb
    from sleepctl.learning import movement_target as mt
    now = datetime.now()
    out = mt.day_movement(repo.conn, now, readiness_call(repo, now))
    meals = mb.todays_meals(repo.conn, now)
    if meals:
        lo = min(t for t, _ in meals)
        steps = mb.recent_steps(repo.conn, lo, lo + timedelta(hours=24))
        out["meal_walks"] = mb.meal_walks(meals, steps, now)
    else:
        out["meal_walks"] = []
    # may the phone show its own movement reminder (the evidence gate), and why
    g = services.nudge_gate(repo, "movement", record=False)
    out["nudge"] = {k: g.get(k) for k in ("allowed", "status", "why", "gentle", "next_gentle")}
    return out


@router.get("/day/busy")
def day_busy(repo=Depends(_repo), user: str = AuthDep):
    """When not to prompt a movement break: meetings, quiet hours, asleep, away."""
    from sleepctl.learning import movement_breaks as mb
    events, ok = _calendar_events(repo)
    sleeping, away = _session_flags(repo)
    return mb.day_busy(events, datetime.now(), sleeping=sleeping, away=away, calendar_ok=ok)
