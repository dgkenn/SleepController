"""The biomarker engine end to end on SYNTHETIC nights (sleepctl/biomarkers/synthetic.py):
computation, storage, personal baselines/status, insufficient-data paths, resume, public view."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from sleepctl.biomarkers import engine, synthetic
from sleepctl.biomarkers.catalog import BY_KEY, MARKERS
from sleepctl.storage import schema

LAST_NIGHT = date(2026, 6, 18)
NOW = datetime(2026, 6, 20, 12, 0)
TODAY = NOW.date()


@pytest.fixture()
def conn():
    c = schema.connect(":memory:")
    synthetic.populate(c, LAST_NIGHT, nights=14)
    yield c
    c.close()


@pytest.fixture()
def empty():
    c = schema.connect(":memory:")
    c.executescript(synthetic.DASHBOARD_TABLES)
    yield c
    c.close()


def _views(c):
    return {m["key"]: m for m in engine.summary(c, today=TODAY)["markers"]}


def test_catalog_is_complete_and_well_formed():
    groups = {"heart", "cardioresp", "rhythm", "daytime"}
    for m in MARKERS:
        assert m.group in groups and m.good_direction in ("higher", "lower", "in_range")
        assert m.definition and m.min_data and m.evidence_summary
        for r in m.evidence()["refs"]:
            assert set(r) >= {"citation", "pmid", "doi", "finding", "verified"}
            if r["verified"]:
                assert r["pmid"] and r["doi"]
    keys = {m.key for m in MARKERS}
    assert {"deceleration_capacity", "hr_fragmentation", "dfa_alpha1", "hrv_stability",
            "cpc_hfc_fraction", "sleep_regularity", "rest_activity_ra", "hr_cosinor_amplitude",
            "social_jet_lag", "walking_speed", "night_noise"} <= keys
    assert not any("lf_hf" in k or "stress" in k for k in keys)


def test_run_computes_and_stores_markers(conn):
    rep = engine.run(conn, now=NOW)
    assert rep["values_written"] > 100 and rep["backfill_complete"]
    v = _views(conn)
    last = LAST_NIGHT.isoformat()
    # beat-pattern markers from the last night's 2-hour clean run
    for k in ("deceleration_capacity", "hr_fragmentation", "dfa_alpha1", "hrv_night_rmssd",
              "hrv_deep_rmssd", "hrv_nrem_rem_ratio", "cpc_hfc_fraction"):
        assert v[k]["latest"]["date"] == last, k
    assert v["deceleration_capacity"]["latest"]["value"] > 0
    assert v["hrv_nrem_rem_ratio"]["latest"]["value"] > 1.5          # deep modulated 40 vs REM 15
    assert v["cpc_hfc_fraction"]["latest"]["value"] >= 0.8           # RR follows breathing
    # one night of beats is not a usual range yet
    assert v["deceleration_capacity"]["status"] == "insufficient"
    assert "usual range" in v["deceleration_capacity"]["insufficient_reason"]
    # heart rate across the night: day ~75 bpm, asleep ~55 with a 48 bpm nadir at 03:00-03:30
    assert v["nadir_hr"]["latest"]["value"] == pytest.approx(48.0, abs=1.0)
    assert 0.45 <= v["nadir_timing"]["latest"]["value"] <= 0.6
    assert 20.0 <= v["nocturnal_hr_dip"]["latest"]["value"] <= 35.0
    # rhythm: identical synthetic days
    assert v["sleep_regularity"]["latest"]["value"] == pytest.approx(100.0)
    assert v["rest_activity_is"]["latest"]["value"] == pytest.approx(1.0)
    assert v["rest_activity_ra"]["latest"]["value"] == pytest.approx(1.0)
    assert v["social_jet_lag"]["latest"]["value"] == pytest.approx(0.0)
    assert 12.0 <= v["hr_acrophase"]["latest"]["value"] <= 18.0
    # unit conversion: 4.68 km/h -> 1.3 m/s
    assert v["walking_speed"]["latest"]["value"] == pytest.approx(1.3, abs=0.001)
    assert v["spo2_min"]["latest"]["quality"] == "approximate"
    assert v["spo2_below90"]["latest"]["value"] == pytest.approx(20.0)


def test_status_against_personal_baseline(conn):
    engine.run(conn, now=NOW)
    v = _views(conn)
    # last night breathes 17/min vs 14 on 13 earlier nights; wrist +0.8 degC
    assert v["resp_rate_night"]["status"] == "high"
    assert v["resp_rate_night"]["deviation"] == pytest.approx(3.0, abs=0.2)
    assert v["resp_rate_night"]["baseline"]["n"] >= 7
    assert v["wrist_temp_deviation"]["status"] == "high"
    assert v["resting_hr"]["status"] == "normal"
    assert v["night_noise"]["status"] == "normal"
    assert "above your usual" in v["resp_rate_night"]["explain"]


def test_trend_detects_a_steady_rise(conn):
    engine.ensure_schema(conn)
    for k in range(30):
        d = (TODAY - timedelta(days=29 - k)).isoformat()
        conn.execute("INSERT OR REPLACE INTO biomarkers (date, key, value, quality, n, meta) "
                     "VALUES (?, 'vo2max', ?, 'good', 1, '{\"src\": \"apple\"}')", (d, 40.0 + 0.1 * k))
    v = _views(conn)["vo2max"]
    assert v["trend_30d"]["slope_per_week"] == pytest.approx(0.7, abs=0.01)
    assert v["trend_30d"]["p"] < 0.001


def test_empty_database_reports_insufficient_with_reasons(empty):
    engine.run(empty, now=NOW)
    v = _views(empty)
    assert all(m["status"] == "insufficient" for m in v.values())
    assert "no main sleep episode" in v["deceleration_capacity"]["insufficient_reason"]
    assert "hourly step" in v["rest_activity_ra"]["insufficient_reason"]
    assert all(m["latest"] is None for m in v.values())


def test_sparse_beats_are_insufficient_not_guessed(conn):
    conn.execute("DELETE FROM rr_intervals")
    # 3 minutes of beats in the night: below the 5-minute clean-run minimum
    t0 = datetime.combine(LAST_NIGHT + timedelta(days=1), datetime.min.time()).replace(hour=2)
    t = t0.timestamp()
    for _ in range(3):
        rr = [1000.0] * 60
        t += 60.0
        conn.execute("INSERT INTO rr_intervals (ts, rr_ms, n, source) VALUES (?,?,?,?)",
                     (datetime.fromtimestamp(t, timezone.utc).isoformat(), json.dumps(rr), 60,
                      "watch_bcg"))
    out = engine.night_markers(conn, LAST_NIGHT.isoformat())
    assert isinstance(out["deceleration_capacity"], engine.X)
    assert "too sparse" in out["deceleration_capacity"].reason
    assert isinstance(out["cpc_hfc_fraction"], engine.X)


def test_hrv_stability_from_seven_nights():
    rows = [((date(2026, 6, 10) + timedelta(days=k)).isoformat(), v, {"src": "beats:x"})
            for k, v in enumerate([40.0, 42.0, 38.0, 41.0, 39.0, 40.0, 43.0])]
    r = engine.hrv_stability(rows, "2026-06-16")
    assert isinstance(r, engine.R) and 0.5 < r.value < 3.0 and r.n == 7
    # a night from another source is not mixed in
    rows[3] = (rows[3][0], 41.0, {"src": "apple_sdnn"})
    rows[4] = (rows[4][0], 39.0, {"src": "apple_sdnn"})
    rows[5] = (rows[5][0], 40.0, {"src": "apple_sdnn"})
    assert isinstance(engine.hrv_stability(rows, "2026-06-16"), engine.X)


def test_run_resumes_a_backfill_cut_short_by_its_budget(conn):
    rep = engine.run(conn, now=NOW, budget_s=0.0, recent_days=2)
    assert rep["stopped_on_budget"] and not rep["backfill_complete"]
    rep = engine.run(conn, now=NOW, recent_days=2)
    assert rep["backfill_complete"]
    n = conn.execute("SELECT COUNT(DISTINCT date) FROM biomarkers").fetchone()[0]
    assert n >= 14
    # a later run only recomputes the recent window
    rep = engine.run(conn, now=NOW, recent_days=2)
    assert rep["dates"] == 3


def test_row_removed_when_its_input_disappears(conn):
    engine.run(conn, now=NOW)
    assert engine.series(conn, "breathing_disturbances")
    conn.execute("DELETE FROM apple_health WHERE metric = 'breathing_disturbances'")
    engine.run(conn, now=NOW, full=True)
    assert engine.series(conn, "breathing_disturbances") == []


def test_detail_series_shape(conn):
    engine.run(conn, now=NOW)
    d = engine.detail(conn, "resp_rate_night", days=90, today=TODAY)
    assert d["key"] == "resp_rate_night" and len(d["series"]) == 14
    assert set(d["series"][0]) == {"date", "value", "quality", "src"}
    assert d["baseline"]["n"] >= 7


def test_public_snapshot_carries_no_values(conn):
    engine.run(conn, now=NOW)
    snap = engine.snapshot(conn, today=TODAY)
    assert set(snap) == {"keys", "status_counts", "coverage", "insufficient", "last_run_utc",
                         "last_error", "last_started_utc"}
    assert snap["last_error"] is None
    assert len(snap["keys"]) == len(MARKERS)
    assert sum(snap["status_counts"].values()) == len(MARKERS)
    text = json.dumps(snap)
    for forbidden in ("\"value\"", "median", "baseline", "17.0", "48.", "2026-06-1"):
        assert forbidden not in text


def test_background_refresh_runs_once_and_logs_counts_only(tmp_path):
    db = str(tmp_path / "b.db")
    c = schema.connect(db)
    synthetic.populate(c, date.today() - timedelta(days=2), nights=5)
    c.close()
    lines = []
    started = engine.refresh_in_background(lambda: schema.connect(db), log=lines.append)
    assert started
    import time
    deadline = time.monotonic() + 30
    while not lines and time.monotonic() < deadline:
        time.sleep(0.05)
    assert lines and lines[0].startswith("biomarkers: ")
    assert not any(ch in lines[0] for ch in ("bpm", "ms "))
    c = schema.connect(db)
    assert not engine.is_stale(c)
    # fresh -> not started again
    assert engine.refresh_in_background(lambda: schema.connect(db)) is False
    c.close()
    assert BY_KEY["resting_hr"].unit == "bpm"


def test_refresh_in_child_runs_in_its_own_process_once(tmp_path, capfd):
    """The API's run: a separate process (on a thread it slowed every request, 2026-12-17)."""
    db = str(tmp_path / "child.db")
    c = schema.connect(db)
    synthetic.populate(c, date.today() - timedelta(days=2), nights=5)
    c.close()
    assert engine.refresh_in_child(db) is True
    child = engine._child
    assert child is not None and child.pid != __import__("os").getpid()
    assert engine.refresh_in_child(db) is False          # still running: not a second one
    assert child.wait(timeout=120) == 0
    c = schema.connect(db)
    try:
        assert not engine.is_stale(c)
        assert c.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0] > 0
    finally:
        c.close()
    assert engine.refresh_in_child(db) is False          # fresh: not started again
    assert "biomarkers: " in capfd.readouterr().out


def test_refresh_in_child_leaves_an_unreadable_db_alone(tmp_path):
    assert engine.refresh_in_child(str(tmp_path / "missing" / "x.db")) is False


def test_a_locked_database_mid_run_keeps_the_days_done_and_says_why(conn, monkeypatch):
    import sqlite3
    real = engine._store
    calls = {"n": 0}

    def flaky(c, day, results, now_iso):
        calls["n"] += 1
        if calls["n"] == 4:
            raise sqlite3.OperationalError("database is locked")
        return real(c, day, results, now_iso)

    monkeypatch.setattr(engine, "_store", flaky)
    rep = engine.run(conn, now=NOW, recent_days=2)
    assert rep["error"] == "store: OperationalError" and rep["stopped_on_budget"]
    assert rep["dates"] == 3
    # the three days done are stored and visible, and the snapshot says why it stopped
    assert conn.execute("SELECT COUNT(DISTINCT date) FROM biomarkers").fetchone()[0] >= 2
    snap = engine.snapshot(conn, today=TODAY)
    assert snap["last_error"] == "store: OperationalError"
    assert snap["last_run_utc"] and snap["last_started_utc"]
    assert snap["coverage"]["with_data"] > 0
    # the next run carries on and clears the error
    monkeypatch.setattr(engine, "_store", real)
    rep = engine.run(conn, now=NOW, recent_days=2)
    assert rep["error"] is None and rep["backfill_complete"]
    assert engine.snapshot(conn, today=TODAY)["last_error"] is None


def test_progress_is_saved_with_every_day(conn, monkeypatch):
    seen = []
    real = engine._save_state
    monkeypatch.setattr(engine, "_save_state",
                        lambda c, ts, st: (seen.append(st.get("oldest_done")), real(c, ts, st)))
    rep = engine.run(conn, now=NOW, recent_days=2)
    assert len(seen) == rep["dates"] + 1
    # the backfill's progress moves back a day at a time as it goes
    done = [d for d in seen if d]
    assert done == sorted(done, reverse=True) and len(set(done)) >= 10


def test_background_failure_is_kept_for_the_snapshot(tmp_path, monkeypatch):
    db = str(tmp_path / "f.db")
    c = schema.connect(db)
    c.close()

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(engine, "run", boom)
    lines = []
    assert engine.refresh_in_background(lambda: schema.connect(db), log=lines.append, force=True)
    import time
    deadline = time.monotonic() + 10
    while not lines and time.monotonic() < deadline:
        time.sleep(0.05)
    assert lines == ["biomarkers skipped: RuntimeError"]
    deadline = time.monotonic() + 5
    snap = {}
    while time.monotonic() < deadline:
        c = schema.connect(db)
        snap = engine.snapshot(c)
        c.close()
        if snap.get("last_error"):
            break
        time.sleep(0.05)
    assert snap["last_error"] == "run: RuntimeError"
    assert snap["last_run_utc"] is None
