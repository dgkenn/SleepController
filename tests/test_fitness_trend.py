"""Fitness trend from heart-rate recovery, resting HR and VO2max (synthetic data only)."""

import sqlite3
from datetime import date, datetime, timedelta, timezone

from sleepctl.learning import fitness_trend as ft

TODAY = date(2026, 6, 30)


def test_recovery_from_hr_samples():
    end = 1_000_000.0
    samples = [(end - 50, 150), (end - 20, 158), (end, 160), (end + 60, 132), (end + 120, 118)]
    r = ft.recovery_from_hr(end, samples)
    assert r == {"peak": 160, "hrr1": 28, "hrr2": 42}


def test_recovery_skips_easy_workouts_and_missing_minute():
    end = 1_000_000.0
    assert ft.recovery_from_hr(end, [(end, 92), (end + 60, 80)]) is None      # a stroll
    assert ft.recovery_from_hr(end, [(end, 160), (end + 200, 110)]) is None   # no 1-min sample
    assert ft.recovery_from_hr(end, []) is None


def _hrr(recent, prior):
    out = [(TODAY - timedelta(days=2 + 3 * i), v) for i, v in enumerate(recent)]
    out += [(TODAY - timedelta(days=25 + 5 * i), v) for i, v in enumerate(prior)]
    return out


def _rhr(recent, prior):
    d = {TODAY - timedelta(days=i): recent for i in range(0, 20)}
    d.update({TODAY - timedelta(days=i): prior for i in range(22, 60)})
    return d


def test_improving_with_evidence():
    v = ft.judge(_hrr([30, 31, 29], [24, 25, 26, 25]), _rhr(54, 57),
                 [(TODAY - timedelta(days=5), 46.0), (TODAY - timedelta(days=40), 44.8)], TODAY)
    assert v["verdict"] == "improving" and v["score"] == 3
    sig = {e["signal"]: e for e in v["evidence"]}
    assert sig["hr_recovery"]["delta"] == 5.0
    assert sig["resting_hr"]["delta"] == -3.0
    assert "Fitness improving" in v["headline"]


def test_slipping_and_steady():
    slip = ft.judge(_hrr([20, 21], [26, 27, 25]), _rhr(60, 57), [], TODAY)
    assert slip["verdict"] == "slipping"
    mixed = ft.judge(_hrr([30, 31], [25, 25, 26]), _rhr(60, 57), [], TODAY)   # one up, one down
    assert mixed["verdict"] == "steady"
    flat = ft.judge(_hrr([25, 26], [25, 26, 25]), _rhr(57, 57), [], TODAY)
    assert flat["verdict"] == "steady"


def test_not_enough_data():
    v = ft.judge([(TODAY, 30.0)], {}, [], TODAY)
    assert v["verdict"] == "unknown" and v["evidence"] == []


def test_weekly_table_has_eight_weeks_oldest_first():
    rows = ft.weekly(_hrr([30], [25]), _rhr(55, 58), [], TODAY)
    assert len(rows) == 8
    assert rows[0]["week"] < rows[-1]["week"]
    assert rows[-2]["hrr1"] == 30 and rows[-1]["resting_hr"] == 55   # 2026-06-28 is a Sunday


def _db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
                 "received TEXT, UNIQUE(ts, metric))")
    return conn


def _put(conn, t: datetime, metric: str, v: float):
    conn.execute("INSERT OR REPLACE INTO apple_health VALUES (?,?,?,'{}','')",
                 (t.astimezone(timezone.utc).isoformat(timespec="seconds"), metric, v))


def test_trend_from_database_computes_and_prefers_apple_hrr():
    conn = _db()
    base = datetime(2026, 6, 1, 18, 0).astimezone()
    for i in range(6):                          # computed from heart-rate samples
        start = base + timedelta(days=4 * i)
        _put(conn, start, "workout_minutes", 30)
        end = start + timedelta(minutes=30)
        for s, hr in ((-30, 150), (0, 158), (60, 158 - (22 + i)), (120, 120)):
            _put(conn, end + timedelta(seconds=s), "heart_rate", hr)
    start = base + timedelta(days=27)           # Apple's own value wins
    _put(conn, start, "workout_minutes", 40)
    _put(conn, start + timedelta(minutes=41), "heart_rate_recovery", 33)
    _put(conn, start + timedelta(minutes=40), "heart_rate", 170)
    _put(conn, base + timedelta(days=3), "workout_minutes", 5)   # too short: ignored
    out = ft.trend(conn, today=date(2026, 6, 29))
    w = out["workouts"]
    assert len(w) == 7
    assert [x["source"] for x in w].count("apple") == 1
    assert w[0]["hrr1"] == 22 and w[-1]["hrr1"] == 33
    assert len(out["weeks"]) == 8 and "verdict" in out
