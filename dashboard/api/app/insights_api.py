"""The insight spine over HTTP (sleepctl/insight, docs/INSIGHT_SPINE.md -- the iOS app relies on
the first four shapes exactly):

* ``GET  /insights/feed?limit=3``          the ranked feed: ``{generated, items: [...], more}``
* ``POST /insights/feed/{id}/dismiss``     body ``{snooze_days?}`` -> ``{ok}``
* ``GET  /insights/now``                   the ONE thing for Home right now
* ``GET  /tonight/context``                tonight's factors + a controller-neutral suggested
                                           adjustment (advisory JSON; nothing is applied)
* ``GET  /insights/outcomes?date=``        one night's outcome vector, score and coverage
* ``GET  /insights/evidence[?factor=]``    the evidence gate's verdict(s)
* ``GET  /insights/gates``                 each factor-bound nudge kind: allowed? why?
* ``GET/PUT /insights/config``             the spine's tunables
* ``GET  /insights/autopilot-reward``      Autopilot's old and new reward, side by side

Login-gated like the rest of the app; private. Read-only apart from dismissals, the tunables
and the feed's own "first seen" bookkeeping. Own router: main.py gains one include line.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field

from app import services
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


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _audit(repo) -> dict:
    try:
        from app.main import sleep_audit
        return sleep_audit(repo=repo, user="") or {}
    except Exception:
        return {}


# ------------------------------------------------------------------ gathering
def day_inputs(repo, now: datetime, audit: Optional[dict] = None) -> dict:
    """The day's calls the feed and ``/insights/now`` share: readiness, illness, day plan."""
    from app import day_features
    audit = _audit(repo) if audit is None else audit
    r = _safe(lambda: day_features.readiness_now(repo, audit, now))
    ill = _safe(lambda: day_features.illness_view(repo, audit, now, readiness=r))
    plan = _safe(lambda: day_features.day_plan_view(repo, audit, now))
    return {"audit": audit, "readiness": r, "illness": ill, "plan": plan}


def feed_view(repo, now: Optional[datetime] = None, limit: int = 3,
              inputs: Optional[dict] = None, use_cache: bool = True) -> dict:
    from sleepctl.insight import feed
    now = now or datetime.now()
    inp = inputs if inputs is not None else day_inputs(repo, now)
    today = now.date()
    extra = []
    # the morning's call is news in the morning; by night it is yesterday's
    if 4 <= now.hour < 22:
        extra += feed.from_readiness(inp.get("readiness"), today)
        extra += feed.from_day_plan(inp.get("plan"), today)
    extra += feed.from_illness(inp.get("illness"), today)
    return feed.build(repo, now, limit=limit, extra=extra, use_cache=use_cache)


def now_view(repo, now: Optional[datetime] = None) -> dict:
    from sleepctl.insight import feed
    now = now or datetime.now()
    session = bool(_safe(lambda: services._in_session(repo), False))
    if feed.phase_of(now, session) == "night":
        return feed.now_view(now, session_running=session)
    inp = day_inputs(repo, now)
    items = (_safe(lambda: feed_view(repo, now, limit=5, inputs=inp), {}) or {}).get("items")
    advice = _safe(lambda: tonight_advice(repo, inp["audit"], now))
    return feed.now_view(now, session_running=session, readiness=inp.get("readiness"),
                         plan=inp.get("plan"), audit=inp.get("audit"), feed_items=items,
                         advice=advice)


def tonight_advice(repo, audit: Optional[dict] = None, now: Optional[datetime] = None) -> dict:
    """``wiring.tonight_advice`` with the body clock (advice fields for /watch/today and the
    sleep audit). Advisory only."""
    from sleepctl.insight import wiring
    now = now or datetime.now()
    clock = None
    try:
        from sleepctl.learning.circadian_model import latest
        clock = latest(repo.conn, fresh_h=72.0)
    except Exception:
        clock = None
    return wiring.tonight_advice(repo.conn, audit, now.date(), body_clock=clock)


def tonight_context(repo, now: Optional[datetime] = None, audit: Optional[dict] = None,
                    use_cache: bool = True) -> dict:
    from app import day_features
    from sleepctl.insight import wiring
    now = now or datetime.now()
    audit = _audit(repo) if audit is None else audit
    ill = _safe(lambda: day_features.illness_view(repo, audit, now)) or {}
    return wiring.tonight_context(repo.conn, now, debt_h=audit.get("debt_h"),
                                  illness_level=ill.get("level"), use_cache=use_cache)


# ------------------------------------------------------------------ routes (the contract)
@router.get("/insights/feed")
def insights_feed(limit: int = Query(3, ge=0, le=50), repo=Depends(_repo), user: str = AuthDep):
    if limit != 3:                              # the app asks for 3; others: as asked, live
        return feed_view(repo, limit=limit)
    from app import stored_reads
    return stored_reads.serve(repo, "feed", "3")


class DismissBody(BaseModel):
    snooze_days: int | None = Field(default=None, ge=1, le=365)


@router.post("/insights/feed/{item_id}/dismiss")
def insights_feed_dismiss(item_id: str, body: DismissBody | None = None, repo=Depends(_repo),
                          user: str = AuthDep):
    from sleepctl.insight import feed
    if not feed.clean_id(item_id):
        raise HTTPException(status_code=422, detail="bad item id")
    return feed.dismiss(repo.conn, item_id, (body.snooze_days if body else None))


@router.get("/insights/now")
def insights_now(repo=Depends(_repo), user: str = AuthDep):
    from app import stored_reads
    return stored_reads.serve(repo, "insights_now")


@router.get("/tonight/context")
def tonight_context_get(repo=Depends(_repo), user: str = AuthDep):
    return tonight_context(repo)


# ------------------------------------------------------------------ routes (the pieces)
@router.get("/insights/outcomes")
def insights_outcomes(date: str = "", repo=Depends(_repo), user: str = AuthDep):
    """One night's outcome vector, night score and coverage (default: last night), with the
    vector's definition."""
    from sleepctl.insight import outcomes
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "date must be YYYY-MM-DD")
    nd = date or (datetime.now() - timedelta(hours=12) - timedelta(days=1)).date().isoformat()
    if not date:
        tab = _safe(lambda: outcomes.table(repo.conn, days=3), {}) or {}
        if tab:
            nd = max(tab)
    return {"night": outcomes.night_outcomes(repo.conn, nd), "definition": outcomes.describe()}


@router.get("/insights/evidence")
def insights_evidence(factor: str = Query("", max_length=40), repo=Depends(_repo),
                      user: str = AuthDep):
    from sleepctl.insight import evidence
    from sleepctl.learning import drivers
    if factor:
        if evidence.ALIASES.get(factor, factor) not in drivers.FACTORS:
            raise HTTPException(status_code=404, detail="unknown factor")
        return evidence.confirmed(repo.conn, factor)
    return {"factors": evidence.all_factors(repo.conn)}


@router.get("/insights/gates")
def insights_gates(repo=Depends(_repo), user: str = AuthDep):
    """For the phone's own local nudges (caffeine, meal, movement, daylight): may a nudge about
    this factor be shown, and why. Asking does not count as a decision."""
    from sleepctl.insight import evidence
    return {"gates": evidence.gates(repo.conn), "exempt": list(evidence.EXEMPT)}


class ConfigBody(BaseModel):
    outcomes_for_experiments: bool | None = None
    outcomes_for_records: bool | None = None
    outcomes_for_reports: bool | None = None
    outcomes_for_perfect_weights: bool | None = None
    outcomes_for_autopilot: bool | None = None
    coverage_min: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    autopilot_reference_nights: int | None = Field(default=None, ge=3, le=60)
    evidence_gate: bool | None = None
    gentle_default_every_days: int | None = Field(default=None, ge=1, le=30)
    evidence_min_nights: int | None = Field(default=None, ge=5, le=120)
    evidence_null_d: float | None = Field(default=None, ge=0.05, le=1.0, allow_inf_nan=False)
    feed_cap: int | None = Field(default=None, ge=1, le=50)
    loop_propose: bool | None = None
    loop_experiment_days: int | None = Field(default=None, ge=7, le=60)


@router.get("/insights/config")
def insights_config(repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.insight import tunables
    return {"tunables": tunables.describe(repo.conn)}


@router.put("/insights/config")
def insights_config_put(body: ConfigBody, repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.insight import tunables
    tunables.update(repo.conn, body.model_dump(exclude_none=True))
    try:
        repo.log_event("insight", "info", "insight_config",
                       "insight tunables changed: " + ", ".join(sorted(
                           body.model_dump(exclude_none=True))), {})
    except Exception:
        pass
    return {"tunables": tunables.describe(repo.conn)}


@router.get("/insights/autopilot-reward")
def insights_autopilot_reward(nights: int = Query(14, ge=1, le=90), repo=Depends(_repo),
                              user: str = AuthDep):
    from sleepctl.insight import reward
    return reward.comparison(repo.conn, nights=nights)


def snapshot(repo) -> dict:
    """PUBLIC health snapshot block: counts only (feed items by kind, gate decisions, which
    reward Autopilot's nights used, experiment verdicts). Never a value, factor or date."""
    from sleepctl.insight import evidence, feed, loop, reward
    out = {}
    for key, fn in (("feed", feed.snapshot), ("gate", evidence.snapshot),
                    ("autopilot_reward", reward.snapshot), ("loop", loop.snapshot)):
        try:
            out[key] = fn(repo.conn)
        except Exception as exc:
            out[key] = {"error": type(exc).__name__}
    return out


__all__ = ["router", "feed_view", "now_view", "tonight_context", "tonight_advice", "snapshot"]
