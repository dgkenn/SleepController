"""The hub over HTTP (sleepctl/hub, docs/HUB.md -- the iOS app relies on these shapes exactly):

* ``GET  /brief``                         the daily brief (one read, never a 500)
* ``GET  /brief/actions``                 ``{"tracked": [Tracked]}``: what was accepted, with verdicts
* ``POST /brief/actions/{id}/accept``     ``{"ok": true, "tracked": Tracked}``
* ``POST /brief/actions/{id}/decline``    body ``{days?}`` -> ``{"ok": true}``

Login-gated like the rest of the app; private. Accepting an experiment starts it through the
existing experiments code (409 while another runs); accepting a reminder only turns on a timed
nudge. Own router: main.py gains one include line.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute, StrictModel as BaseModel
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute, default_response_class=SafeJSONResponse)


def _repo():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def brief_view(repo, now: Optional[datetime] = None) -> dict:
    from sleepctl.hub import brief
    return brief.build(repo, now or datetime.now())


def _action_id(raw: str) -> str:
    from sleepctl.insight import feed
    clean = feed.clean_id(raw)
    if not clean:
        raise HTTPException(status_code=422, detail="bad action id")
    return clean


class DeclineBody(BaseModel):
    days: int | None = Field(default=None, ge=1, le=365)


@router.get("/brief")
def brief_get(repo=Depends(_repo), user: str = AuthDep):
    return brief_view(repo)


@router.get("/brief/actions")
def brief_actions(repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.hub import actions
    try:
        return {"tracked": actions.tracked(repo)}
    except Exception:
        return {"tracked": []}


@router.post("/brief/actions/{action_id}/accept")
def brief_accept(action_id: str, repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.hub import actions
    aid = _action_id(action_id)
    try:
        return {"ok": True, "tracked": actions.accept(repo, aid)}
    except actions.UnknownAction:
        raise HTTPException(status_code=404, detail="no such action")
    except actions.Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/brief/actions/{action_id}/decline")
def brief_decline(action_id: str, body: DeclineBody | None = None, repo=Depends(_repo),
                  user: str = AuthDep):
    from sleepctl.hub import actions
    aid = _action_id(action_id)
    try:
        return actions.decline(repo, aid, body.days if body else None)
    except actions.UnknownAction:
        raise HTTPException(status_code=404, detail="no such action")
