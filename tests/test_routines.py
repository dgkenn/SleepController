"""Routines (docs/HUB.md part 1): a declared habit counts by itself unless a real log lands
within 3 h of its time; the rows are ordinary Health rows every reader already counts."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from sleepctl.insight import synthetic
from sleepctl.learning import disruptors, routines

MON = datetime(2026, 6, 1, 0, 0)        # a Monday
COFFEE = {"id": "r1", "kind": "caffeine", "label": "Coffee", "amount": 95.0, "time": "08:00",
          "days": [0, 1, 2, 3, 4], "on": True}


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    synthetic.tables(c)
    yield c
    c.close()


def _rows(conn, metric="dietary_caffeine"):
    return conn.execute("SELECT ts, value, extra FROM apple_health WHERE metric = ? ORDER BY ts",
                        (metric,)).fetchall()


def _real(conn, t: datetime, mg=80.0, metric="dietary_caffeine"):
    conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) VALUES (?,?,?,?,?)",
                 (t.astimezone().isoformat(), metric, mg, "{}", ""))
    conn.commit()


def test_validation_rules():
    ok = routines.validate([COFFEE])
    assert ok == [COFFEE]
    bad = [
        {**COFFEE, "time": "8:00"}, {**COFFEE, "time": "24:00"}, {**COFFEE, "days": [7]},
        {**COFFEE, "days": []}, {**COFFEE, "amount": 0}, {**COFFEE, "amount": -3},
        {**COFFEE, "amount": 5000}, {**COFFEE, "amount": float("nan")},
        {**COFFEE, "amount": True}, {**COFFEE, "kind": "melatonin"},
        {**COFFEE, "days": [True]},
    ]
    for b in bad:
        with pytest.raises(ValueError):
            routines.validate([b])
    with pytest.raises(ValueError):
        routines.validate([{**COFFEE, "id": f"r{i}"} for i in range(21)])
    with pytest.raises(ValueError):
        routines.validate([COFFEE, COFFEE])                    # duplicate ids


def test_save_and_load_round_trip(conn):
    assert routines.load(conn) == []
    routines.save(conn, [COFFEE, {**COFFEE, "id": "r2", "kind": "alcohol", "amount": 2,
                                  "time": "20:30", "days": [4, 5]}])
    got = routines.load(conn)
    assert [r["id"] for r in got] == ["r1", "r2"] and got[1]["amount"] == 2.0


def test_materialise_writes_once_when_due_on_the_right_days(conn):
    routines.save(conn, [COFFEE])
    assert routines.materialise(conn, MON + timedelta(hours=7, minutes=59)) == 0
    assert routines.materialise(conn, MON + timedelta(hours=8, minutes=1)) == 1
    assert routines.materialise(conn, MON + timedelta(hours=9)) == 0          # once only
    (ts, v, extra), = _rows(conn)
    assert v == 95.0 and json.loads(extra) == {"source": "routine", "routine_id": "r1",
                                               "label": "Coffee"}
    assert datetime.fromisoformat(ts).astimezone().replace(tzinfo=None) == MON + timedelta(hours=8)
    sat = MON + timedelta(days=5, hours=10)
    assert routines.materialise(conn, sat) == 0                               # not on Saturdays
    assert routines.materialise(conn, MON + timedelta(days=1, hours=8, minutes=5)) == 1


def test_switched_off_routine_writes_nothing(conn):
    routines.save(conn, [{**COFFEE, "on": False}])
    assert routines.materialise(conn, MON + timedelta(hours=12)) == 0 and not _rows(conn)


def test_a_real_log_before_the_time_wins(conn):
    routines.save(conn, [COFFEE])
    _real(conn, MON + timedelta(hours=6, minutes=30))
    assert routines.materialise(conn, MON + timedelta(hours=9)) == 0
    assert len(_rows(conn)) == 1 and json.loads(_rows(conn)[0][2]) == {}
    assert routines.materialise(conn, MON + timedelta(hours=10)) == 0         # and stays skipped


def test_a_real_log_later_within_three_hours_removes_the_routine_row(conn):
    routines.save(conn, [COFFEE])
    routines.materialise(conn, MON + timedelta(hours=8, minutes=1))
    assert len(_rows(conn)) == 1
    _real(conn, MON + timedelta(hours=10, minutes=45))                        # 2 h 45 m later
    routines.materialise(conn, MON + timedelta(hours=11))
    rows = _rows(conn)
    assert len(rows) == 1 and json.loads(rows[0][2]) == {} and rows[0][1] == 80.0
    # a real log 4 h later is a different cup: both stay
    routines.save(conn, [COFFEE])
    conn.execute("DELETE FROM apple_health")
    conn.execute("DELETE FROM settings_kv WHERE key = ?", (routines.KV_DONE,))
    conn.commit()
    routines.materialise(conn, MON + timedelta(hours=8, minutes=1))
    _real(conn, MON + timedelta(hours=12, minutes=30))
    routines.materialise(conn, MON + timedelta(hours=13))
    assert len(_rows(conn)) == 2


def test_another_metric_does_not_cancel_it(conn):
    routines.save(conn, [COFFEE])
    _real(conn, MON + timedelta(hours=8), 2.0, "alcoholic_beverages")
    assert routines.materialise(conn, MON + timedelta(hours=9)) == 1


def test_deleting_a_routine_removes_todays_row_but_not_history(conn):
    routines.save(conn, [COFFEE])
    routines.materialise(conn, MON + timedelta(hours=8, minutes=1))
    routines.materialise(conn, MON + timedelta(days=1, hours=8, minutes=1))
    routines.save(conn, [])
    routines.reconcile(conn, MON + timedelta(days=1, hours=9))
    assert len(_rows(conn)) == 1                                              # Monday's stays


def test_readers_count_a_routine_with_no_change(conn):
    routines.save(conn, [COFFEE, {**COFFEE, "id": "r2", "kind": "alcohol", "amount": 2,
                                  "time": "19:00", "days": [0]}])
    routines.materialise(conn, MON + timedelta(hours=20))
    assert disruptors._health_by_day(conn, "dietary_caffeine") == {"2026-06-01": 95.0}
    assert disruptors._health_by_day(conn, "alcoholic_beverages", from_hour=12) == \
        {"2026-06-01": 2.0}
    texts = [c["text"] for c in routines.counted_today(conn, MON + timedelta(hours=20))]
    assert "Coffee at 08:00 (your routine)" in texts
