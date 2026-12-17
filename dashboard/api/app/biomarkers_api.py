"""Personal biomarkers for the app (sleepctl/biomarkers, docs/BIOMARKERS.md):

* ``GET /biomarkers`` -- every marker: latest value, your 30/90-day usual range, status against
  it, 30-day trend, evidence, a plain-language explanation. Starts a background recompute when
  the last run is a few hours old (the daemon also runs it at the morning close-out);
  ``?recompute=true`` runs it now and waits (bounded).
* ``GET /biomarkers/{key}?days=90`` -- one marker's daily series with its baseline.

Read-only and login-gated; private values stay on the box (the public health snapshot carries
marker keys and status counts only). Own router so main.py gains one ``include_router`` line.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute
from app.security import AuthDep

log = logging.getLogger(__name__)

router = APIRouter(route_class=StrictJSONRoute, default_response_class=SafeJSONResponse)

#: A synchronous recompute (?recompute=true) gives up after this long; the rest continues on
#: the next run (the backfill resumes where it stopped).
SYNC_BUDGET_S = 60.0
#: Apple's stages and readings land hours after the morning close-out ran, so the app's view
#: recomputes in the background when the last run is older than this (the recent window only:
#: a second or two).
REFRESH_AFTER_H = 3.0


def _repo():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def _open_conn():
    return get_repo().conn


@router.get("/biomarkers")
def biomarkers(recompute: bool = False, repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.biomarkers import engine
    if recompute:
        engine.run(repo.conn, budget_s=SYNC_BUDGET_S)
        started = False
    else:
        started = engine.refresh_in_background(_open_conn, log=log.info, max_age_h=REFRESH_AFTER_H)
    out = engine.summary(repo.conn)
    out["refreshing"] = bool(started)
    return out


@router.get("/biomarkers/{key}")
def biomarker(key: str, days: int = Query(90, ge=7, le=400), repo=Depends(_repo),
              user: str = AuthDep):
    from sleepctl.biomarkers import engine
    from sleepctl.biomarkers.catalog import BY_KEY
    if key not in BY_KEY:
        raise HTTPException(status_code=404, detail=f"unknown biomarker {key[:40]!r}")
    return engine.detail(repo.conn, key, days=days)
