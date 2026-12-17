"""GET /datacenter/summary and the two new /datacenter/last-night fields (app/datacenter.py,
sleepctl/learning/data_summary.py, docs/DATA_TAB_V2.md A) on synthetic data only. The shared test
DB is put back after each test (conftest)."""
from __future__ import annotations

import os
import sys
import time
from datetime import date, timedelta

import pytest

from app.db import get_repo

TILE_KEYS = {"asleep", "deep", "rem", "light", "awake", "in_bed", "onset", "hr_nadir", "hr_dip",
             "hrv", "resp", "spo2_min", "bed_temp", "room_temp", "in_band"}


@pytest.fixture()
def no_background_run(monkeypatch):
    """The endpoint starts the biomarker run on its own thread; here it only records the call
    (a real one would still be writing to the shared test DB while the next test runs)."""
    from sleepctl.biomarkers import engine
    calls = []

    def fake(open_conn, log=None, budget_s=900.0, force=False, max_age_h=26.0):
        calls.append({"max_age_h": max_age_h, "force": force})
        return True
    monkeypatch.setattr(engine, "refresh_in_background", fake)
    return calls


@pytest.fixture()
def seeded_history():
    """Apple readings for 30 nights, ten controller nights, and the biomarkers computed."""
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


def test_summary_needs_login(client):
    client.cookies.clear()
    assert client.get("/datacenter/summary").status_code in (401, 403)


def test_summary_on_the_bare_test_database_never_fails(auth_client, no_background_run):
    r = auth_client.get("/datacenter/summary")
    assert r.status_code == 200, r.text
    d = r.json()
    for k in ("generated", "night", "verdict", "notable", "in_range", "waiting", "sources",
              "sections"):
        assert k in d, k
    assert set(d["sections"]) == {"lastNight", "rhythms", "trends", "biomarkers", "drivers"}
    for name, sec in d["sections"].items():
        assert sec["state"] in ("ready", "pending", "failed"), name
        if sec["state"] != "ready":
            assert sec["why"], name


def test_summary_with_history(auth_client, seeded_history, no_background_run):
    d = auth_client.get("/datacenter/summary").json()
    assert d["night"] and d["verdict"]["text"] and d["verdict"]["tone"]
    assert len(d["notable"]) <= 5
    bio = auth_client.get("/biomarkers").json()["markers"]
    ranged = [m for m in bio if m["status"] != "insufficient"]
    assert d["in_range"] == {"count": sum(1 for m in ranged if m["status"] == "normal"),
                             "of": len(ranged)}
    src = d["sources"]
    assert src["health"]["last_received"] and src["health"]["ok"] is True
    assert src["bed"]["last_sample"]
    assert src["biomarkers"]["state"] == "ready"
    assert src["biomarkers"]["with_data"] == sum(1 for m in bio if m["latest"])
    assert d["sections"]["biomarkers"]["state"] == "ready"
    assert d["sections"]["lastNight"]["state"] == "ready"
    assert all(w["why"] for w in d["waiting"])


def test_never_run_biomarkers_with_health_data_start_the_run(auth_client, no_background_run):
    from sleepctl.biomarkers import synthetic
    repo = get_repo()
    try:
        synthetic.populate(repo.conn, date.today() - timedelta(days=1), nights=10, seed=1)
    finally:
        repo.close()
    d = auth_client.get("/datacenter/summary").json()
    assert d["sources"]["biomarkers"]["state"] == "pending"
    sec = d["sections"]["biomarkers"]
    last = d["sources"]["health"]["last_received"]
    assert sec["state"] == "pending" and sec["when"] == "Within a few minutes."
    assert sec["why"] == (f"Apple Health data is arriving (last at {last[11:16]}). Biomarkers are "
                          "worked out each morning and when you open this tab.")
    assert len(no_background_run) == 1 and no_background_run[0]["force"] is False


def test_a_failed_run_is_reported_with_its_error_type(auth_client, no_background_run):
    from sleepctl.biomarkers import engine
    repo = get_repo()
    try:
        engine.ensure_schema(repo.conn)
        engine._save_state(repo.conn, "2026-01-01T00:00:00+00:00",
                           {"last_error": "store: OperationalError"})
        repo.conn.commit()
    finally:
        repo.close()
    d = auth_client.get("/datacenter/summary").json()
    assert d["sources"]["biomarkers"] == {"last_run": d["sources"]["biomarkers"]["last_run"],
                                          "state": "failed", "error": "store: OperationalError",
                                          "with_data": 0, "of": 35}
    sec = d["sections"]["biomarkers"]
    assert sec["state"] == "failed"
    assert sec["why"] == "The biomarker job stopped: store: OperationalError. It retries by itself."


def test_one_part_failing_is_null_not_a_500(auth_client, seeded_history, no_background_run,
                                            monkeypatch):
    from sleepctl.learning import data_summary

    def boom(ctx):
        raise RuntimeError("boom")
    monkeypatch.setattr(data_summary, "_notable", boom)
    r = auth_client.get("/datacenter/summary")
    assert r.status_code == 200
    d = r.json()
    assert d["notable"] is None and d["verdict"] and d["sections"]


def test_the_last_night_report_gains_verdict_and_unusual(auth_client, seeded_history):
    d = auth_client.get("/datacenter/last-night").json()
    assert d["verdict"]["text"] and d["verdict"]["tone"] in ("good", "usual", "poor", "unknown")
    assert isinstance(d["unusual"], list) and set(d["unusual"]) <= TILE_KEYS
    # the summary says the same thing about the same night
    nd = auth_client.get("/datacenter/summary").json()
    assert nd["verdict"] == d["verdict"]


def test_a_night_with_nothing_has_no_verdict(auth_client):
    d = auth_client.get("/datacenter/last-night?date=2001-01-01").json()
    assert d["verdict"] is None and d["unusual"] == []


def test_existing_last_night_fields_are_unchanged(auth_client, seeded_history):
    d = auth_client.get("/datacenter/last-night").json()
    for k in ("date", "in_bed", "asleep_min", "stages", "awakenings", "hr", "hrv", "resp", "spo2",
              "temps", "bed_actions", "coverage", "comparisons", "notes"):
        assert k in d, k
