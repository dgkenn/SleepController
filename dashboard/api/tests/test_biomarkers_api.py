"""GET /biomarkers, /biomarkers/{key} and the public snapshot block (synthetic data only)."""

from __future__ import annotations

import json
import time
from datetime import date, timedelta

import pytest


@pytest.fixture()
def synthetic_nights():
    from app.db import get_repo
    from sleepctl.biomarkers import synthetic
    repo = get_repo()
    try:
        # the night before last: last night may still be in progress at test time
        synthetic.populate(repo.conn, date.today() - timedelta(days=2), nights=14)
    finally:
        repo.close()
    yield
    from sleepctl.biomarkers import engine
    deadline = time.monotonic() + 30.0          # never leave a background run writing
    while engine._running.locked() and time.monotonic() < deadline:
        time.sleep(0.02)


def test_biomarkers_need_login(client):
    client.cookies.clear()
    assert client.get("/biomarkers").status_code == 401
    assert client.get("/biomarkers/resting_hr").status_code == 401


def test_biomarkers_shape(auth_client, synthetic_nights):
    r = auth_client.get("/biomarkers?recompute=true")
    assert r.status_code == 200, r.text
    d = r.json()
    assert {"generated", "markers"} <= set(d)
    from sleepctl.biomarkers.catalog import MARKERS
    assert [m["key"] for m in d["markers"]] == [m.key for m in MARKERS]
    for m in d["markers"]:
        assert {"key", "name", "group", "unit", "latest", "baseline", "status", "good_direction",
                "trend_30d", "evidence", "explain"} <= set(m)
        assert m["group"] in ("heart", "cardioresp", "rhythm", "daytime")
        assert m["status"] in ("normal", "high", "low", "insufficient")
        assert m["good_direction"] in ("higher", "lower", "in_range")
        assert {"median", "low", "high", "n"} <= set(m["baseline"])
        assert {"summary", "refs"} <= set(m["evidence"])
        if m["latest"] is not None:
            assert {"date", "value", "quality"} <= set(m["latest"])
        if m["status"] == "insufficient":
            assert m.get("insufficient_reason")
    by = {m["key"]: m for m in d["markers"]}
    assert by["resp_rate_night"]["status"] == "high"           # 17/min vs a usual 14
    assert by["nadir_hr"]["latest"]["value"] == pytest.approx(48.0, abs=1.0)
    assert by["cpc_hfc_fraction"]["latest"]["value"] >= 0.8
    assert by["walking_speed"]["latest"]["value"] == pytest.approx(1.3, abs=0.01)
    # a second plain read is fresh: no background run is started
    r2 = auth_client.get("/biomarkers")
    assert r2.status_code == 200 and r2.json()["refreshing"] is False


def test_biomarker_series(auth_client, synthetic_nights):
    auth_client.get("/biomarkers?recompute=true")
    r = auth_client.get("/biomarkers/resp_rate_night?days=30")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["key"] == "resp_rate_night" and len(d["series"]) >= 10
    assert {"date", "value", "quality"} <= set(d["series"][-1])
    assert {"median", "low", "high", "n"} <= set(d["baseline"])
    assert auth_client.get("/biomarkers/not_a_marker").status_code == 404
    assert auth_client.get("/biomarkers/resting_hr?days=9999").status_code == 422


def test_health_snapshot_block_has_no_values(auth_client, synthetic_nights):
    auth_client.get("/biomarkers?recompute=true")
    from app import health_snapshot
    from app.db import get_repo
    repo = get_repo()
    try:
        block = health_snapshot._biomarkers_block(repo)
    finally:
        repo.close()
    assert set(block) == {"keys", "status_counts", "coverage", "insufficient", "last_run_utc",
                          "last_error", "last_started_utc"}
    assert block["last_error"] is None
    assert block["coverage"]["with_data"] > 10
    text = json.dumps(block)
    assert '"value"' not in text and "median" not in text and "17.0" not in text
