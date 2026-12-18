"""The hub over HTTP (app/hub_api.py, docs/HUB.md): the shapes the iOS app relies on
(/brief, /brief/actions, accept, decline), login gating, and the accept / decline behaviour.
The shared test database is put back after every test."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest

from app import hub_api
from app.db import get_repo

NOW = datetime(2026, 6, 1, 8, 0)
TOP = {"generated", "phase", "headline", "night", "cause", "today", "tonight", "action",
       "counted", "verdicts", "freshness"}
ACTION = {"id", "type", "label", "detail", "params"}
TRACKED = {"id", "label", "type", "accepted", "check_on", "status", "verdict"}


@pytest.fixture(autouse=True)
def _mounted():
    """Include the router if main.py has not (so the test passes before and after the wiring)."""
    from app.main import app
    if not any(getattr(r, "path", "") == "/brief" for r in app.routes):
        app.include_router(hub_api.router)
    from sleepctl.learning import drivers
    drivers._cache.clear()
    yield
    drivers._cache.clear()


@pytest.fixture()
def repo():
    r = get_repo()
    yield r
    r.close()


def _offer(repo, a):
    from sleepctl.hub import actions
    actions.choose(repo.conn, [a], date.today())
    return a


def _reminder():
    from sleepctl.hub import actions
    return actions.action("caffeine-reminder-14", "reminder", "Remind me to stop caffeine by 2 pm",
                          "detail", {"reminder": "caffeine_cutoff", "time": "14:00",
                                     "outcome": "deep_min"})


def test_brief_contract_over_http(auth_client):
    r = auth_client.get("/brief")
    assert r.status_code == 200, r.text
    b = r.json()
    assert set(b) == TOP
    datetime.fromisoformat(b["generated"])
    assert b["phase"] in ("morning", "day", "evening") and isinstance(b["headline"], str)
    assert isinstance(b["today"], list) and isinstance(b["counted"], list)
    assert isinstance(b["verdicts"], list)
    assert set(b["freshness"]) == {"data_as_of", "health_as_of", "stale", "note"}
    if b["night"] is not None:
        assert set(b["night"]) == {"date", "score", "usual", "sleep_min", "coverage"}
    if b["cause"] is not None:
        assert set(b["cause"]) == {"text", "factor", "status", "n"}
        assert b["cause"]["status"] in ("confirmed", "likely", "unknown")
    if b["action"] is not None:
        assert set(b["action"]) == ACTION


def test_brief_view_is_the_engines_brief(repo):
    assert set(hub_api.brief_view(repo, NOW)) == TOP


def test_actions_list_starts_empty_and_tracks_what_was_accepted(auth_client, repo):
    assert auth_client.get("/brief/actions").json() == {"tracked": []}
    a = _offer(repo, _reminder())
    r = auth_client.post(f"/brief/actions/{a['id']}/accept")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"ok", "tracked"} and body["ok"] is True
    assert set(body["tracked"]) == TRACKED
    assert body["tracked"]["status"] == "running" and body["tracked"]["verdict"] is None
    listed = auth_client.get("/brief/actions").json()["tracked"]
    assert [t["id"] for t in listed] == [a["id"]] and set(listed[0]) == TRACKED
    kv = repo.conn.execute("SELECT value FROM settings_kv WHERE key = 'hub_reminders'").fetchone()
    assert json.loads(kv[0])["caffeine_cutoff"] == "14:00"


def test_accepting_twice_is_not_an_error(auth_client, repo):
    a = _offer(repo, _reminder())
    assert auth_client.post(f"/brief/actions/{a['id']}/accept").status_code == 200
    assert auth_client.post(f"/brief/actions/{a['id']}/accept").status_code == 200
    assert len(auth_client.get("/brief/actions").json()["tracked"]) == 1


def test_accept_unknown_is_404_and_a_bad_id_is_422(auth_client):
    assert auth_client.post("/brief/actions/never-offered/accept").status_code == 404
    assert auth_client.post("/brief/actions/---/accept").status_code == 422
    assert auth_client.post("/brief/actions/---/decline").status_code == 422


def test_second_experiment_is_a_409(auth_client, repo):
    from sleepctl.hub import actions
    one = _offer(repo, actions.for_template("caffeine_cutoff", "d", "caffeine",
                                            id="caffeine-cutoff-14"))
    two = actions.for_template("anchor_bedtime", "d", None)
    actions._put(repo.conn, {**two, "state": "offered"})
    assert auth_client.post(f"/brief/actions/{one['id']}/accept").status_code == 200
    assert auth_client.post(f"/brief/actions/{two['id']}/accept").status_code == 409


def test_decline_and_its_validation(auth_client, repo):
    a = _offer(repo, _reminder())
    assert auth_client.post(f"/brief/actions/{a['id']}/decline").json() == {"ok": True}
    row = repo.conn.execute("SELECT state, declined_until FROM hub_actions WHERE id = ?",
                            (a["id"],)).fetchone()
    assert row[0] == "declined"
    assert row[1] == (date.today() + timedelta(days=14)).isoformat()
    assert auth_client.post(f"/brief/actions/{a['id']}/decline", json={"days": 3}).json() == {"ok": True}
    assert auth_client.post(f"/brief/actions/{a['id']}/decline", json={"days": 0}).status_code == 422
    assert auth_client.post(f"/brief/actions/{a['id']}/decline",
                            json={"days": "NaN"}).status_code == 422


def test_the_hub_is_login_gated():
    from app.main import app
    from fastapi.testclient import TestClient
    anon = TestClient(app)
    assert anon.get("/brief").status_code in (401, 403)
    assert anon.get("/brief/actions").status_code in (401, 403)
    assert anon.post("/brief/actions/x/accept").status_code in (401, 403)
    assert anon.post("/brief/actions/x/decline").status_code in (401, 403)


def test_declining_an_id_never_offered_is_404_and_stores_nothing(auth_client, repo):
    """2026-12-18: any id could be declined, leaving a junk row per request."""
    assert auth_client.post("/brief/actions/never-offered/decline",
                            json={"days": 3}).status_code == 404
    n = repo.conn.execute("SELECT COUNT(*) FROM hub_actions WHERE id = 'never-offered'").fetchone()
    assert n[0] == 0
