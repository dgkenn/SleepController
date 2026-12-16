"""Engine side of the data center: per-night table merging (Apple > ours > Eight Sleep), robust
baseline bands, Theil-Sen trend direction, records (best/worst nights, streaks). Synthetic."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from sleepctl.learning import night_metrics as nm
from sleepctl.learning import records, trends

TODAY = date(2026, 6, 1)


@pytest.fixture()
def conn(tmp_path):
    from sleepctl.storage.repository import Repository
    from sleepctl.learning import recovery
    repo = Repository(str(tmp_path / "dc.db"))
    recovery.ensure_schema(repo.conn)
    repo.conn.execute("CREATE TABLE IF NOT EXISTS apple_health (ts TEXT NOT NULL, metric TEXT "
                      "NOT NULL, value REAL, extra TEXT, received TEXT NOT NULL, "
                      "PRIMARY KEY (ts, metric))")
    yield repo.conn
    repo.close()


def _summary(conn, nd, sleep, deep=90, bedtime="23:10", eff=0.9):
    conn.execute("INSERT INTO nightly_summaries (date, total_sleep_min, deep_min, rem_min, "
                 "wake_events, sleep_efficiency, avg_hrv, bedtime) VALUES (?,?,?,?,?,?,?,?)",
                 (nd, sleep, deep, 100, 2, eff, 50, f"{nd}T{bedtime}:00"))


def test_table_prefers_apple_then_ours_then_eight(conn):
    nd = (TODAY - timedelta(days=3)).isoformat()
    _summary(conn, nd, 400, deep=70)
    conn.execute("INSERT INTO night_reference (date, deep_min, total_sleep_min, sleep_efficiency) "
                 "VALUES (?,?,?,?)", (nd, 95, 430, 0.92))
    start = datetime(2026, 5, 29, 23, 0).astimezone(timezone.utc)     # the evening of nd, local
    from sleepctl.learning.wearable_consensus import store_eight_nights
    store_eight_nights(conn, [{"day": "2026-05-30", "sessions": [{
        "ts": start.isoformat(), "stages": [{"stage": "light", "duration": 3600},
                                            {"stage": "deep", "duration": 1800}],
        "timeseries": {"heartRate": [[(start + timedelta(minutes=5 * k)).isoformat(), 50 + k]
                                     for k in range(10)],
                       "tempRoomC": [[start.isoformat(), 20.0]]}}]}])
    row = nm.table(conn, days=10, today=TODAY)[nd]
    assert row["deep_min"] == 95 and row["src"]["deep_min"] == "apple"
    assert row["efficiency"] == pytest.approx(92.0) and row["sleep_min"] == 430
    assert row["hrv"] == 50 and row["src"]["hrv"] == "ours"
    assert row["hr_nadir"] == 50 and row["src"]["hr_nadir"] == "eightsleep"
    assert row["room_temp_f"] == pytest.approx(68.0)
    assert row["bedtime_min"] == 5 * 60 + 10


def test_robust_band_and_theil_sen():
    band = nm.robust_band([10, 11, 12, 13, 100])
    assert band["median"] == 12 and band["low"] < 12 < band["high"] and band["high"] < 20
    assert nm.theil_sen([(0, 0), (1, 2), (2, 4), (3, 6), (4, 100)]) == pytest.approx(2.0)
    assert nm.theil_sen([(0, 1), (1, 1)]) is None
    assert trends.direction(1.0, 5.0, 30, +1, 30) == "improving"
    assert trends.direction(-1.0, 5.0, 30, +1, 30) == "worsening"
    assert trends.direction(0.01, 5.0, 30, +1, 30) == "steady"
    assert trends.direction(1.0, 5.0, 30, 0, 30) == "rising"
    assert trends.direction(1.0, 5.0, 30, +1, 2) is None


def test_trends_direction_on_a_steady_climb(conn):
    for k in range(30):
        _summary(conn, (TODAY - timedelta(days=30 - k)).isoformat(), 380 + 3 * k)
    out = trends.build(conn, days=30, today=TODAY)
    m = out["metrics"]["sleep_min"]
    assert m["n"] == 30 and m["direction"] == "improving"
    assert m["slope_per_week"] == pytest.approx(21.0)
    assert out["metrics"]["steps"]["n"] == 0 and out["metrics"]["steps"]["direction"] is None


def test_records_best_worst_and_streaks(conn):
    for k in range(20):
        nd = (TODAY - timedelta(days=20 - k)).isoformat()
        sleep = 450 if k != 7 else 300
        deep = 95 if k != 7 else 40
        if k == 12:
            sleep, deep = 500, 140
        _summary(conn, nd, sleep + (k % 3), deep=deep + (k % 4),
                 bedtime="23:10" if k < 17 else "01:30")
    out = records.build(conn, today=TODAY)
    worst = out["worst_nights"][0]
    best = out["best_nights"][0]
    assert worst["date"] == (TODAY - timedelta(days=13)).isoformat() and worst["reasons"]
    assert best["date"] == (TODAY - timedelta(days=8)).isoformat()
    s = out["streaks"]
    assert s["sleep_7h"]["current"] == 12 and s["sleep_7h"]["best"] == 12
    assert s["regular_bedtime"]["current"] == 0 and s["regular_bedtime"]["best"] == 17
    assert s["alcohol_free"] == {"current": 0, "best": 0, "label": "Alcohol-free nights"}
    assert out["baselines"]["sleep_min"]["median"] >= 450
    json.dumps(out)
