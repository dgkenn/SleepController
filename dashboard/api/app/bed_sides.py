"""The two sides of the bed: which one you sleep on, and the other side's own temperature.

``GET /bed/sides`` / ``PUT /bed/sides``. The settings live in ``settings_kv`` (see
``sleepctl.controller.split_sides``); the daemon applies them within a few seconds and publishes
what the bed did as ``extra.sides``.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from sleepctl.controller import split_sides

from app import bridge
from app.config import settings
from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute, default_response_class=SafeJSONResponse)
TEMP_MIN_F, TEMP_MAX_F = 55.0, 110.0


def repo_dep():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


class SidesBody(BaseModel):
    split: Optional[bool] = None
    temp_f: Optional[float] = None
    on: Optional[bool] = None
    on_at: Optional[str] = None          # "HH:MM", or "" for no nightly start
    off_at: Optional[str] = None         # "HH:MM", or "" for no off time
    my_side: Optional[str] = None        # "left" | "right"


def view(repo) -> dict:
    cfg = split_sides.load(repo.conn)
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    live = (rt.get("extra") or {}).get("sides")
    live = live if isinstance(live, dict) else {}
    mine = live.get("reading_side") or split_sides.sleep_side(repo.conn)
    return {
        "split": cfg["mode"] == "split",
        "my_side": mine, "other_side": live.get("other_side"),
        "chosen_side": split_sides.sleep_side(repo.conn),
        "assigned_side": live.get("assigned_side"),
        # None: not known yet (the controller has not reported).
        "separate": live.get("separate"),
        "temp_f": cfg["temp_f"], "on": live.get("on", cfg["on"]),
        "on_at": cfg["on_at"], "off_at": cfg["off_at"],
        "state": live.get("state") or "waiting",
        "bed_temp_f": live.get("bed_target_f"),
        "detail": live.get("detail"),
    }


@router.get("/bed/sides")
def get_sides(repo=Depends(repo_dep), user: str = AuthDep):
    return view(repo)


@router.put("/bed/sides")
def put_sides(body: SidesBody, repo=Depends(repo_dep), user: str = AuthDep):
    if body.my_side is not None and body.my_side not in ("left", "right"):
        raise HTTPException(422, "my_side must be left or right")
    if body.temp_f is not None and not (TEMP_MIN_F <= body.temp_f <= TEMP_MAX_F):
        raise HTTPException(422, f"temp_f must be {TEMP_MIN_F:.0f}-{TEMP_MAX_F:.0f}")
    for name in ("on_at", "off_at"):
        v = getattr(body, name)
        if v and split_sides.parse_clock(v) is None:
            raise HTTPException(422, f"{name} must be HH:MM")
    if body.my_side is not None:
        split_sides.set_sleep_side(repo.conn, body.my_side)
    cfg = split_sides.load(repo.conn)
    # What it is doing now, so changing the temperature does not switch a side back on.
    was_on = split_sides.wanted_on(cfg, datetime.now())
    touched = False
    if body.split is not None:
        cfg["mode"], touched = ("split" if body.split else "match"), True
    if body.temp_f is not None:
        cfg["temp_f"], touched = round(float(body.temp_f), 1), True
    for name in ("on_at", "off_at"):
        v = getattr(body, name)
        if v is not None:
            cfg[name], touched = (v or None), True
    if touched or body.on is not None:
        cfg["on"] = body.on if body.on is not None else (True if body.split else was_on)
        split_sides.save(repo.conn, cfg)
    bridge.enqueue_command(repo.conn, "set_sides", {})
    return view(repo)
