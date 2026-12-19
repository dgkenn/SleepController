"""/routines (app/routines_api.py, docs/HUB.md part 1) and the hub's minute tick
(app/hub_jobs.py). The router is mounted on its own app so the test needs no change to main.py;
a second check proves the real login gate guards it."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import hub_jobs, routines_api
from app.db import get_repo
from app.security import current_user

COFFEE = {"id": "r1", "kind": "caffeine", "label": "Coffee", "amount": 95.0, "time": "08:00",
          "days": [0, 1, 2, 3, 4], "on": True}


@pytest.fixture()
def api():
    app = FastAPI()
    app.include_router(routines_api.router)
    app.dependency_overrides[current_user] = lambda: "owner"
    return TestClient(app)


@pytest.fixture()
def repo():
    r = get_repo()
    yield r
    r.close()


def test_contract_shapes(api):
    r = api.get("/routines")
    assert r.status_code == 200 and r.json() == {"routines": [], "kinds": ["caffeine", "alcohol"]}
    put = api.put("/routines", json={"routines": [COFFEE]})
    assert put.status_code == 200
    assert put.json() == {"routines": [COFFEE], "kinds": ["caffeine", "alcohol"]}
    assert api.get("/routines").json() == put.json()
    assert api.put("/routines", json={"routines": []}).json()["routines"] == []


def test_put_assigns_ids_and_defaults(api):
    body = {k: v for k, v in COFFEE.items() if k not in ("id", "on", "label")}
    out = api.put("/routines", json={"routines": [body]}).json()["routines"][0]
    assert out["id"] == "r1" and out["on"] is True and out["label"] == "caffeine"


@pytest.mark.parametrize("patch", [
    {"time": "8am"}, {"time": "25:00"}, {"days": [7]}, {"days": [-1]}, {"days": []},
    {"amount": 0}, {"amount": -5}, {"amount": 100000}, {"kind": "water"},
    {"id": "has space"}, {"amount": "NaN"}])
def test_invalid_routines_are_refused_and_nothing_is_stored(api, patch):
    assert api.put("/routines", json={"routines": [{**COFFEE, **patch}]}).status_code == 422
    assert api.get("/routines").json()["routines"] == []


def test_more_than_twenty_is_refused(api):
    many = [{**COFFEE, "id": f"r{i}"} for i in range(21)]
    assert api.put("/routines", json={"routines": many}).status_code == 422
    ok = [{**COFFEE, "id": f"r{i}"} for i in range(20)]
    assert api.put("/routines", json={"routines": ok}).status_code == 200
    api.put("/routines", json={"routines": []})


def test_duplicate_ids_and_nan_are_refused(api):
    assert api.put("/routines", json={"routines": [COFFEE, COFFEE]}).status_code == 422
    raw = '{"routines": [{"kind": "caffeine", "amount": NaN, "time": "08:00", "days": [0]}]}'
    assert api.put("/routines", content=raw,
                   headers={"content-type": "application/json"}).status_code == 422


def test_the_router_is_login_gated():
    app = FastAPI()
    app.include_router(routines_api.router)
    c = TestClient(app)
    assert c.get("/routines").status_code in (401, 403)
    assert c.put("/routines", json={"routines": []}).status_code in (401, 403)


# ------------------------------------------------------------------ the tick
def test_tick_writes_due_routines_once_and_is_quiet_otherwise(api, repo):
    api.put("/routines", json={"routines": [COFFEE]})
    mon = datetime(2026, 6, 1)
    assert hub_jobs.tick(repo, mon + timedelta(hours=7)).get("routines") is None
    assert hub_jobs.tick(repo, mon + timedelta(hours=8, minutes=1))["routines"] == 1
    assert "routines" not in hub_jobs.tick(repo, mon + timedelta(hours=8, minutes=2))
    n = repo.conn.execute("SELECT COUNT(*) FROM apple_health WHERE metric = 'dietary_caffeine' "
                          "AND ts LIKE '2026-06-01%' AND extra LIKE '%routine%'").fetchone()[0]
    assert n == 1


def test_tick_warms_once_per_morning_after_the_night_closes(repo, monkeypatch):
    calls = []
    from sleepctl.learning import drivers
    monkeypatch.setattr(drivers, "analyse", lambda *a, **k: calls.append(k.get("today")) or {})
    monkeypatch.setitem(__import__("sys").modules, "sleepctl.hub.brief", None)   # not under test
    day = datetime(2026, 6, 2, 6, 30)
    monkeypatch.setattr(hub_jobs, "_night_running", lambda r: True)
    assert "warmed" not in hub_jobs.tick(repo, day) and not calls            # night still on
    monkeypatch.setattr(hub_jobs, "_night_running", lambda r: False)
    assert "warmed" not in hub_jobs.tick(repo, day.replace(hour=4, minute=59))
    assert "warmed" not in hub_jobs.tick(repo, day.replace(hour=12, minute=0))
    assert hub_jobs.tick(repo, day)["warmed"] is True and len(calls) == 1
    assert "warmed" not in hub_jobs.tick(repo, day + timedelta(minutes=1)) and len(calls) == 1
    assert hub_jobs.tick(repo, day + timedelta(days=1))["warmed"] is True    # next day again


def test_tick_also_warms_the_brief_when_it_exists(repo, monkeypatch):
    import sys
    import types
    seen = []
    fake = types.ModuleType("sleepctl.hub.brief")
    fake.build = lambda *a, **k: seen.append(a) or {}
    monkeypatch.setitem(sys.modules, "sleepctl.hub.brief", fake)
    from sleepctl.learning import drivers
    monkeypatch.setattr(drivers, "analyse", lambda *a, **k: {})
    monkeypatch.setattr(hub_jobs, "_night_running", lambda r: False)
    out = hub_jobs.tick(repo, datetime(2026, 6, 5, 8, 0))
    assert out.get("brief") is True and len(seen) == 1


def test_tick_never_raises(repo, monkeypatch):
    from sleepctl.learning import drivers, routines
    monkeypatch.setattr(routines, "materialise", lambda *a: 1 / 0)
    monkeypatch.setattr(drivers, "analyse", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(hub_jobs, "_night_running", lambda r: False)
    assert isinstance(hub_jobs.tick(repo, datetime(2026, 6, 3, 7, 0)), dict)


def test_tick_notes_presence_overnight(repo, monkeypatch):
    from app import services
    from sleepctl.learning import passive_factors as pf
    monkeypatch.setattr(services, "presence_state", lambda r: {"at_home": False})
    hub_jobs.tick(repo, datetime(2026, 6, 4, 23, 30))
    assert pf.away_nights(repo.conn).get("2026-06-04") == 1


@pytest.mark.parametrize("amount", [True, "95"])
def test_an_amount_must_be_a_number_not_a_bool_or_text(api, amount):
    """2026-12-18: ``true`` was stored as a 1 mg coffee and ``"95"`` was coerced."""
    assert api.put("/routines", json={"routines": [{**COFFEE, "amount": amount}]}).status_code == 422
    assert api.get("/routines").json()["routines"] == []
