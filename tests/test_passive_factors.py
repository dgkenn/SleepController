"""Passive factors and the daytime outcomes (docs/HUB.md parts 1 and 4): derived with no
logging, unknown is None (never 0), and they flow through drivers.frame / drivers.analyse."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta

import pytest

from sleepctl.insight import synthetic
from sleepctl.learning import drivers, passive_factors as pf

TODAY = date(2026, 6, 1)


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    synthetic.tables(c)
    c.execute("CREATE TABLE IF NOT EXISTS wake_review (night_date TEXT PRIMARY KEY, ts TEXT, "
              "rested INTEGER, temperature TEXT, onset_feel TEXT, note TEXT, verdicts TEXT)")
    yield c
    c.close()


def _ah(conn, day: date, hour: int, metric: str, value: float):
    t = datetime(day.year, day.month, day.day, hour, 5).astimezone()
    conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
                 "VALUES (?,?,?,?,?)", (t.isoformat(), metric, value, "{}", ""))


def test_late_exertion_from_effort_and_exercise_minutes(conn):
    d1, d2, d3, d4 = (TODAY - timedelta(days=k) for k in (5, 4, 3, 2))
    _ah(conn, d1, 20, "physical_effort", 7.5)          # vigorous, evening
    _ah(conn, d2, 20, "physical_effort", 3.0)          # easy, evening
    _ah(conn, d2, 9, "apple_exercise_time", 40)        # a morning workout does not count
    _ah(conn, d3, 19, "apple_exercise_time", 12)       # 12 min after 19:00
    _ah(conn, d3, 20, "apple_exercise_time", 3)
    _ah(conn, d4, 21, "apple_exercise_time", 4)        # under 10 min
    le = pf.late_exertion(conn)
    assert le == {d1.isoformat(): 1, d2.isoformat(): 0, d3.isoformat(): 1, d4.isoformat(): 0}
    assert (TODAY - timedelta(days=9)).isoformat() not in le       # no data: unknown, not 0


def test_steps_busy_and_away_are_none_when_unknown(conn):
    d = TODAY - timedelta(days=3)
    _ah(conn, d, 10, "step_count", 4000)
    _ah(conn, d, 15, "step_count", 3500)
    assert pf.steps(conn) == {d.isoformat(): 7500.0}
    tab = pf.by_day(conn)
    assert tab[d.isoformat()] == {"late_exertion": None, "steps": 7500.0,
                                  "busy_day": None, "away": None}


def test_busy_minutes_merge_overlaps_and_skip_all_day():
    from sleepctl.adapters.calendar import IcsEvent
    day = date(2026, 6, 1)
    at = lambda h, m=0: datetime(2026, 6, 1, h, m)               # noqa: E731
    events = [IcsEvent(start=at(9), end=at(10)), IcsEvent(start=at(9, 30), end=at(10, 30)),
              IcsEvent(start=at(14), end=at(14, 30)),
              IcsEvent(start=at(0), end=at(23), all_day=True)]
    assert pf.busy_minutes(events, day) == 120.0
    assert pf.busy_minutes([], day) == 0.0
    assert pf.busy_minutes(None, day) is None


def test_ledgers_record_busy_and_away(conn):
    d = date(2026, 6, 1)
    assert pf.record_busy(conn, d, 90.0) is True
    assert pf.record_busy(conn, d, 60.0) is False        # the larger total stays
    assert pf.record_busy(conn, d, 120.0) is True
    assert pf.record_busy(conn, d, float("nan")) is False
    assert pf.busy_days(conn) == {"2026-06-01": 120.0}
    night = datetime(2026, 6, 1, 23, 0)
    assert pf.record_presence(conn, datetime(2026, 6, 1, 15, 0), False) is False   # daytime
    assert pf.record_presence(conn, night, True) is True
    assert pf.away_nights(conn) == {"2026-06-01": 0}
    assert pf.record_presence(conn, night + timedelta(hours=2), False) is True      # away sticks
    assert pf.record_presence(conn, night + timedelta(hours=3), True) is False
    assert pf.away_nights(conn) == {"2026-06-01": 1}
    # after midnight belongs to the night that began the evening before
    assert pf.record_presence(conn, datetime(2026, 6, 2, 1, 0), False) is False


def _night(conn, d: date, deep: float):
    conn.execute("INSERT OR REPLACE INTO night_reference (date, deep_min, rem_min, light_min, "
                 "total_sleep_min, sleep_efficiency, waso_min, wake_events, hr_min, hrv_mean, "
                 "resp_mean, recovery_score, source, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (d.isoformat(), deep, 100, 230, 440, 0.9, 20, 2, 52, 55, 14, 60, "apple", ""))


def test_frame_carries_passive_factors_and_daytime_outcomes(conn):
    d = TODAY - timedelta(days=4)
    _night(conn, d, 90)
    _night(conn, TODAY - timedelta(days=1), 80)          # its next day is today: not over yet
    _ah(conn, d, 20, "physical_effort", 8.0)
    _ah(conn, d, 11, "step_count", 6000)
    nxt = d + timedelta(days=1)
    _ah(conn, nxt, 7, "resting_heart_rate", 54)
    _ah(conn, nxt, 18, "resting_heart_rate", 56)
    _ah(conn, nxt, 12, "apple_exercise_time", 25)
    _ah(conn, TODAY, 7, "resting_heart_rate", 99)
    conn.execute("INSERT INTO wake_review (night_date, ts, rested) VALUES (?,?,?)",
                 (d.isoformat(), "", 4))
    conn.commit()
    rows = {r["date"]: r for r in drivers.frame(conn, today=TODAY)}
    r = rows[d.isoformat()]
    assert r["late_exertion"] == 1 and r["steps"] == 6000.0
    assert r["busy_day"] is None and r["away"] is None
    assert r["next_rested"] == 4 and r["next_rhr"] == 55.0 and r["next_active_min"] == 25.0
    last = rows[(TODAY - timedelta(days=1)).isoformat()]
    assert last["next_rhr"] is None and last["next_active_min"] is None    # day not over
    assert last["next_rested"] is None and last["late_exertion"] is None   # missing is None


def test_new_keys_are_registered_and_do_not_break_analyse(conn):
    for k in ("late_exertion", "steps", "busy_day", "away"):
        assert k in drivers.FACTORS
    assert drivers.FACTORS["late_exertion"][1] == "binary"
    assert drivers.FACTORS["steps"][1] == drivers.FACTORS["busy_day"][1] == "dose"
    assert drivers.OUTCOMES["next_rested"][2] == +1
    assert drivers.OUTCOMES["next_rhr"][2] == -1
    assert drivers.OUTCOMES["next_active_min"][2] == +1
    out = drivers.analyse(conn, today=TODAY, use_cache=False)
    assert out["nights"] == 0
    assert {"next_rested", "next_rhr", "next_active_min"} <= {o["key"] for o in out["outcomes"]}


def test_a_planted_late_exertion_effect_is_found(conn):
    import random
    rnd = random.Random(3)
    for k in range(60):
        d = TODAY - timedelta(days=60 - k)
        hard = k % 2 == 1
        _night(conn, d, rnd.gauss(95, 6) - (30 if hard else 0))
        _ah(conn, d, 20, "physical_effort", 8.0 if hard else 2.0)
    conn.commit()
    out = drivers.analyse(conn, today=TODAY, use_cache=False)
    hit = [f for f in out["findings"] if f["factor"] == "late_exertion" and f["outcome"] == "deep_min"]
    assert hit and hit[0]["worse"] is True
