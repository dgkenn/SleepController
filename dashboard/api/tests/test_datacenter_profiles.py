"""GET /datacenter/profiles (app/datacenter.py, sleepctl/learning/profiles.py,
docs/DATA_TAB_V2.md B) on synthetic readings only. The shared test DB is put back after each
test (conftest)."""
from __future__ import annotations

import time
from datetime import date, timedelta

import pytest

from app.db import get_repo

NIGHT_HOURS = list(range(20, 24)) + list(range(0, 12))


@pytest.fixture()
def history():
    """30 synthetic nights of Apple readings, the last one yesterday's."""
    from sleepctl.biomarkers import synthetic
    repo = get_repo()
    try:
        synthetic.populate(repo.conn, date.today() - timedelta(days=1), nights=30, seed=3)
    finally:
        repo.close()


def test_profiles_need_login(client):
    client.cookies.clear()
    assert client.get("/datacenter/profiles").status_code in (401, 403)


@pytest.mark.parametrize("days", [14, 30, 90])
def test_the_three_windows_are_accepted(auth_client, history, days):
    r = auth_client.get(f"/datacenter/profiles?days={days}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["days"] == days and d["generated"] and d["night"] and d["day"] == date.today().isoformat()
    assert d["profiles"] and d["profiles"][0]["key"] == "heart_rate"
    for p in d["profiles"]:
        assert set(p) == {"key", "title", "unit", "span", "good_direction", "source", "nights",
                          "bins", "summary", "tone"}
        hours = NIGHT_HOURS if p["span"] == "night" else list(range(24))
        assert [b["hour"] for b in p["bins"]] == hours
        for b in p["bins"]:
            assert set(b) == {"hour", "median", "low", "high", "n", "latest", "z", "flag"}
            assert b["flag"] in (None, "high", "low")


def test_the_default_window_is_thirty_days(auth_client, history):
    assert auth_client.get("/datacenter/profiles").json()["days"] == 30


@pytest.mark.parametrize("days", [0, 7, 13, 31, 365, -1])
def test_a_bad_window_is_a_400(auth_client, days):
    assert auth_client.get(f"/datacenter/profiles?days={days}").status_code == 400


def test_a_non_number_is_refused(auth_client):
    assert auth_client.get("/datacenter/profiles?days=abc").status_code in (400, 422)


def test_the_synthetic_last_night_runs_hotter_and_breathes_faster(auth_client, history):
    d = auth_client.get("/datacenter/profiles?days=30").json()
    resp = next(p for p in d["profiles"] if p["key"] == "respiratory_rate")
    assert resp["source"] == "apple" and resp["nights"] >= 7
    flagged = [b for b in resp["bins"] if b["flag"]]
    assert flagged and all(b["flag"] == "high" and b["z"] >= 2 for b in flagged)
    assert resp["summary"].startswith("Higher than your usual from ")
    assert resp["tone"] == "info"


def test_an_empty_database_gives_an_empty_list(auth_client):
    # the shared DB holds nightly summaries but no hourly readings
    d = auth_client.get("/datacenter/profiles?days=30")
    assert d.status_code == 200
    assert d.json()["profiles"] == []


def test_ninety_days_answer_fast(auth_client):
    import os
    import sys
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    sys.path.insert(0, os.path.join(root, "ios", "scripts"))
    import seed_history
    from sleepctl.biomarkers import synthetic
    repo = get_repo()
    try:
        synthetic.populate(repo.conn, date.today() - timedelta(days=1), nights=90, seed=5)
        for k in range(1, 11):
            seed_history._controller_night(repo.conn, (date.today() - timedelta(days=k)).isoformat(),
                                           seed=k)
        repo.conn.commit()
    finally:
        repo.close()
    t = time.monotonic()
    r = auth_client.get("/datacenter/profiles?days=90")
    took = time.monotonic() - t
    assert r.status_code == 200 and len(r.json()["profiles"]) >= 5
    assert took < 5.0, took
