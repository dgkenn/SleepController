"""Routines over HTTP (sleepctl/learning/routines.py, docs/HUB.md part 1):

* ``GET /routines``  -> ``{"routines": [Routine], "kinds": ["caffeine", "alcohol"]}``
* ``PUT /routines``  body ``{"routines": [Routine]}`` (the whole list) -> the same as GET

``Routine = {"id", "kind", "label", "amount", "time": "HH:MM", "days": [0..6] (0 = Monday),
"on"}``. Login-gated; private. Own router: main.py gains one include line.
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Union

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, StrictFloat, StrictInt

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


class RoutineBody(BaseModel):
    id: str = Field("", max_length=40)
    kind: str = Field(..., max_length=20)
    label: str = Field("", max_length=60)
    amount: Union[StrictInt, StrictFloat]     # not "95" or true (a 1 mg coffee), 2026-12-18
    time: str = Field(..., max_length=5)
    days: List[int] = Field(..., max_length=7)
    on: bool = True


class RoutinesBody(BaseModel):
    routines: List[RoutineBody] = Field(..., max_length=20)


def view(repo) -> dict:
    from sleepctl.learning import routines
    return {"routines": routines.load(repo.conn), "kinds": list(routines.KINDS)}


@router.get("/routines")
def routines_get(repo=Depends(_repo), user: str = AuthDep):
    return view(repo)


@router.put("/routines")
def routines_put(body: RoutinesBody, repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.learning import routines
    try:
        routines.save(repo.conn, [r.model_dump() for r in body.routines])
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:            # count what is already due today, and drop what was just removed
        routines.materialise(repo.conn, datetime.now())
    except Exception:
        pass
    return view(repo)
