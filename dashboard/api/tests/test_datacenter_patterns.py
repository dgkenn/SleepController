"""GET /datacenter/deviations, /nights-stacked, /weeks and the additive `events` (trends) and
`nights` (driver findings) fields (docs/DATA_TAB_V2.md D1-D5), on synthetic data only. The shared
test DB is put back after each test (conftest)."""
from __future__ import annotations

import os
import sys
import time
from datetime import date, timedelta

import pytest

from app.db import get_repo


@pytest.fixture()
def history():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    sys.path.insert(0, os.path.join(root, "ios", "scripts"))
    import seed_history
    from sleepctl.biomarkers import engine, synthetic
    repo = get_repo()
    try:
        today = date.today()
        synthetic.populate(repo.conn, today - timedelta(days=1), nights=30, seed=7)
        for k in range(1, 11):
            seed_history._controller_night(repo.conn, (today - timedelta(days=k)).isoformat(),
                                           seed=k)
        repo.conn.commit()
        engine.run(repo.conn, budget_s=120)
    finally:
        repo.close()
    yield
    deadline = time.monotonic() + 30.0
    while engine._running.locked() and time.monotonic() < deadline:
        time.sleep(0.02)


ENDPOINTS = ["/datacenter/deviations", "/datacenter/nights-stacked", "/datacenter/weeks"]


@pytest.mark.parametrize("path", ENDPOINTS)
def test_login_gated(client, path):
    client.cookies.clear()
    assert client.get(path).status_code in (401, 403)


@pytest.mark.parametrize("path", ENDPOINTS)
def test_an_ordinary_box_never_fails(auth_client, path):
    r = auth_client.get(path)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("path,good,bad", [("/datacenter/deviations", [14, 30, 60], [0, 7, 90, -1]),
                                           ("/datacenter/nights-stacked", [7, 14, 30],
                                            [0, 10, 60, -1])])
def test_the_windows(auth_client, path, good, bad):
    for d in good:
        r = auth_client.get(f"{path}?days={d}")
        assert r.status_code == 200 and r.json()["days"] == d
    for d in bad:
        assert auth_client.get(f"{path}?days={d}").status_code == 400
    assert auth_client.get(f"{path}?days=abc").status_code in (400, 422)


def test_deviations(auth_client, history):
    d = auth_client.get("/datacenter/deviations?days=30").json()
    assert len(d["dates"]) == 30 and d["rows"]
    r = d["rows"][0]
    assert set(r) == {"key", "title", "kind", "good_direction", "cells", "unusual"}
    assert set(r["cells"][0]) == {"date", "value", "z", "tone"}
    assert d["worst_dates"] == [] or set(d["worst_dates"]) <= set(d["dates"])


def test_a_failing_group_of_rows_leaves_the_others(auth_client, history, monkeypatch):
    from sleepctl.learning import deviations

    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(deviations, "_night_rows", boom)
    d = auth_client.get("/datacenter/deviations?days=30")
    assert d.status_code == 200
    assert d.json()["rows"] and all(r["kind"] == "biomarker" for r in d.json()["rows"])


def test_nights_stacked(auth_client, history):
    d = auth_client.get("/datacenter/nights-stacked?days=14").json()
    assert d["clock_start"] == "18:00" and d["nights"]
    n = d["nights"][0]
    assert set(n) == {"date", "source", "in_bed", "asleep", "segments", "awakenings"}
    assert set(d["usual"]) == {"bedtime", "wake", "spread_bed_min", "spread_wake_min"}
    assert d["summary"]


def test_weeks(auth_client, history):
    d = auth_client.get("/datacenter/weeks").json()
    assert d["week"]["from"] < d["week"]["to"]
    for m in d["measures"]:
        assert set(m) == {"key", "title", "unit", "good_direction", "this_week", "n", "before",
                          "change", "tone", "text"}


def test_trends_carry_events_and_drivers_carry_nights(auth_client):
    t = auth_client.get("/datacenter/trends?days=30").json()
    assert isinstance(t["events"], list)
    for e in t["events"]:
        assert set(e) == {"date", "kind", "label"}
    d = auth_client.get("/datacenter/drivers").json()
    for f in d["findings"]:
        assert isinstance(f["nights"], list)
        for n in f["nights"]:
            assert set(n) == {"date", "with", "value"}


def test_ninety_days_answer_in_under_two_seconds(auth_client, history):
    from sleepctl.biomarkers import synthetic
    repo = get_repo()
    try:
        synthetic.populate(repo.conn, date.today() - timedelta(days=1), nights=90, seed=5)
        repo.conn.commit()
    finally:
        repo.close()
    for path in ("/datacenter/deviations?days=60", "/datacenter/nights-stacked?days=30",
                 "/datacenter/weeks", "/datacenter/trends?days=90"):
        t = time.monotonic()
        assert auth_client.get(path).status_code == 200
        assert time.monotonic() - t < 2.0, path
