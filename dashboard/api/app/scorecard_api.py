"""``GET /scorecard``: "Your week", and keeping the record it is built from.

The numbers come from ``sleepctl.insight.scorecard``; the per-night rows behind them from
``sleepctl.insight.night_facts``, which has to be written while the detailed records still exist
(they are pruned within a week or two). The API's background loop calls :func:`tick` for that,
because it runs whether or not anyone opens the app. Login-gated; private.
"""

from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends

from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute, default_response_class=SafeJSONResponse)

#: the background loop runs once a minute
EVERY_N_TICKS = 30


def _repo():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def view(repo, now=None) -> dict:
    from sleepctl.insight import scorecard
    return {"available": True, **scorecard.build(repo.conn, now)}


def _running_sha() -> Optional[str]:
    try:
        from app import diagnostics
        return diagnostics._git_head_info(diagnostics._repo_root()).get("sha")
    except Exception:
        return None


def tick(repo, now=None) -> List[str]:
    """Write the finished nights' facts. Not while a session runs (the bed report reads a whole
    night of records, and the night comes first). Never raises."""
    try:
        from app import bed_report, services
        from sleepctl.insight import night_facts
        if services._in_session(repo):
            return []
        return night_facts.update(repo.conn, now, bed=lambda n: bed_report.report(repo, n),
                                  version=_running_sha())
    except Exception:
        return []


def weekly_line(repo, now=None) -> str:
    """The headline for the Sunday push, only when there is a real comparison."""
    try:
        card = view(repo, now)
        if any(i["change"] in ("better", "worse", "same") for i in card["items"]):
            return card["headline"]
    except Exception:
        pass
    return ""


@router.get("/scorecard")
def scorecard_get(repo=Depends(_repo), user: str = AuthDep):
    return view(repo)


__all__ = ["router", "view", "tick", "weekly_line", "EVERY_N_TICKS"]
