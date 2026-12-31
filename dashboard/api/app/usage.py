"""Which screens of the app get used: ``POST /usage`` and ``GET /usage``.

So that what nobody opens can be found and removed. The phone counts how often each screen is
opened and sends the day's totals; only screen names and numbers are kept, on the box.
Login-gated; private.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException

from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute, StrictModel as BaseModel
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute, default_response_class=SafeJSONResponse)

DDL = ("CREATE TABLE IF NOT EXISTS app_usage (day TEXT, screen TEXT, n INTEGER, "
       "PRIMARY KEY (day, screen))")
NAME = re.compile(r"[a-z][a-z0-9_.]{0,39}")
MAX_NAMES = 80
MAX_COUNT = 10000
BACK_DAYS = 30

#: every ``.countsOpen("...")`` in ios/App (a test keeps the two in step)
KNOWN_SCREENS = (
    "bed.alarm", "bed.checkin", "bed.control", "bed.plan", "bed.report", "bed.session",
    "bed.setup", "bed.winddown", "bodyclock", "breathe", "caffeine", "cantsleep", "dashboard",
    "data.biomarkers", "data.drivers", "data.lastnight", "data.rhythms", "data.summary",
    "data.trends", "drivers.detail", "experiments", "health", "metric.detail", "movement",
    "night.detail", "night.home", "pulsecheck", "report.sleep", "routines",
    "settings.eightsleep", "settings.notifications", "settings.rooms", "settings.yourdata",
    "system", "system.checks", "system.nights", "tab.bed", "tab.data", "tab.settings",
    "tab.today", "today.day", "today.intake", "today.rest", "travel",
)


class UsageBody(BaseModel):
    day: str
    counts: Dict[str, Any]


def _repo():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def add(conn, day: str, counts: dict, today: Optional[date] = None) -> None:
    """Add one day's counts. ValueError, and nothing stored, if any part is wrong."""
    today = today or datetime.now().date()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""):
        raise ValueError("day must be YYYY-MM-DD")
    d = date.fromisoformat(day)
    if not today - timedelta(days=BACK_DAYS) <= d <= today + timedelta(days=1):
        raise ValueError("day is out of range")
    if len(counts) > MAX_NAMES:
        raise ValueError("too many screens")
    for name, n in counts.items():
        if not NAME.fullmatch(name):
            raise ValueError("bad screen name")
        if type(n) is not int or not 1 <= n <= MAX_COUNT:
            raise ValueError("bad count")
    conn.execute(DDL)
    conn.executemany("INSERT INTO app_usage (day, screen, n) VALUES (?,?,?) "
                     "ON CONFLICT(day, screen) DO UPDATE SET n = n + excluded.n",
                     [(day, name, n) for name, n in counts.items()])
    conn.commit()


def totals(conn, days: int = 30, today: Optional[date] = None) -> dict:
    today = today or datetime.now().date()
    conn.execute(DDL)
    lo = (today - timedelta(days=days - 1)).isoformat()
    rows = conn.execute("SELECT screen, SUM(n), MAX(day) FROM app_usage WHERE day >= ? "
                        "GROUP BY screen ORDER BY 2 DESC, 1", (lo,)).fetchall()
    ever = {r[0] for r in conn.execute("SELECT DISTINCT screen FROM app_usage")}
    return {"days": days,
            "screens": [{"screen": r[0], "n": r[1], "last": r[2]} for r in rows],
            "never": sorted(set(KNOWN_SCREENS) - ever)}


@router.post("/usage")
def usage_post(body: UsageBody, repo=Depends(_repo), user: str = AuthDep):
    try:
        add(repo.conn, body.day, body.counts)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"ok": True}


@router.get("/usage")
def usage_get(days: int = 30, repo=Depends(_repo), user: str = AuthDep):
    return totals(repo.conn, max(1, min(365, days)))


__all__ = ["router", "add", "totals", "KNOWN_SCREENS"]
