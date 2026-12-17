"""Rhythms (sleepctl/learning/profiles.py, docs/DATA_TAB_V2.md B) on SYNTHETIC readings only."""

import random
import tempfile
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from sleepctl.biomarkers import synthetic
from sleepctl.learning import profiles
from sleepctl.storage import schema

NOW = datetime(2026, 12, 17, 14, 30)        # the afternoon: last night is 2026-12-16
NIGHT = date(2026, 12, 16)
NIGHT_HOURS = list(range(20, 24)) + list(range(0, 12))


@pytest.fixture()
def conn():
    c = schema.connect(":memory:")
    c.executescript(synthetic.DASHBOARD_TABLES)
    yield c
    c.close()


def _put(conn, dt: datetime, metric: str, value: float) -> None:
    conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
                 "VALUES (?,?,?,?,?)",
                 (datetime.fromtimestamp(dt.timestamp(), timezone.utc).isoformat(timespec="seconds"),
                  metric, float(value), "{}", "synthetic"))


def _night_hr(conn, nd: date, fn, per_hour: int = 2, metric: str = "heart_rate") -> None:
    """Apple readings across the night (hours 20..11), ``fn(hour)`` bpm."""
    for h in NIGHT_HOURS:
        day = nd if h >= 12 else nd + timedelta(days=1)
        for k in range(per_hour):
            _put(conn, datetime(day.year, day.month, day.day, h, 10 + 20 * k), metric, fn(h))


def _history(conn, n: int = 10, base: float = 60.0, wobble: float = 1.0, seed: int = 1):
    rnd = random.Random(seed)
    for k in range(1, n + 1):
        nd = NIGHT - timedelta(days=k)
        off = rnd.uniform(-wobble, wobble)
        _night_hr(conn, nd, lambda h, off=off: base + off + (h % 3) * 0.2)


def _prof(rep, key):
    return next((p for p in rep["profiles"] if p["key"] == key), None)


def test_empty_database_is_an_empty_list_not_an_error(conn):
    rep = profiles.build(conn, 30, now=NOW)
    assert rep["profiles"] == []
    assert rep["days"] == 30 and rep["generated"] == "2026-12-17T14:30"
    assert rep["night"] == "2026-12-16" and rep["day"] == "2026-12-17"


def test_bins_come_in_span_order(conn):
    _history(conn)
    _night_hr(conn, NIGHT, lambda h: 60.0)
    rep = profiles.build(conn, 30, now=NOW)
    night = _prof(rep, "heart_rate")
    day = _prof(rep, "heart_rate_day")
    assert [b["hour"] for b in night["bins"]] == NIGHT_HOURS and night["span"] == "night"
    assert [b["hour"] for b in day["bins"]] == list(range(24)) and day["span"] == "day"
    assert night["title"] == "Heart rate" and night["unit"] == "bpm"
    assert day["title"] == "Heart rate through the day"
    assert night["source"] == "apple" and night["good_direction"] == "lower"


def test_the_usual_leaves_the_latest_night_out(conn):
    _history(conn, 10, base=60.0, wobble=0.0)
    _night_hr(conn, NIGHT, lambda h: 90.0 if h == 23 else 60.0)
    p = _prof(profiles.build(conn, 30, now=NOW), "heart_rate")
    b = next(b for b in p["bins"] if b["hour"] == 23)
    assert p["nights"] == 10 and b["n"] == 10
    assert b["median"] == pytest.approx(60.0, abs=0.5)      # not dragged up by the 90
    assert b["latest"] == 90.0
    assert b["low"] <= b["median"] <= b["high"]


def test_a_hotter_night_is_flagged_high_with_a_sentence(conn):
    _history(conn, 12, base=60.0, wobble=1.0)
    _night_hr(conn, NIGHT, lambda h: 75.0 if h in (23, 0, 1, 2) else 60.0)
    p = _prof(profiles.build(conn, 30, now=NOW), "heart_rate")
    flagged = [b["hour"] for b in p["bins"] if b["flag"]]
    assert flagged == [23, 0, 1, 2]
    for b in p["bins"]:
        if b["flag"]:
            assert b["flag"] == "high" and b["z"] >= 2
        else:
            assert b["z"] is None or abs(b["z"]) < 2
    assert p["summary"] == "Higher than your usual from 23:00 to 03:00."
    assert p["tone"] == "attention"          # a higher heart rate is the less favourable side


def test_a_lower_heart_rate_is_the_favourable_side(conn):
    _history(conn, 12, base=60.0, wobble=1.0)
    _night_hr(conn, NIGHT, lambda h: 50.0 if h in (4, 5) else 60.0)
    p = _prof(profiles.build(conn, 30, now=NOW), "heart_rate")
    assert [b["hour"] for b in p["bins"] if b["flag"]] == [4, 5]
    assert all(b["flag"] == "low" and b["z"] <= -2 for b in p["bins"] if b["flag"])
    assert p["summary"] == "Lower than your usual from 04:00 to 06:00."
    assert p["tone"] == "good"


def test_a_nothing_special_night_has_no_sentence(conn):
    _history(conn, 12, base=60.0, wobble=1.0)
    _night_hr(conn, NIGHT, lambda h: 60.3)
    p = _prof(profiles.build(conn, 30, now=NOW), "heart_rate")
    assert p["summary"] is None and p["tone"] == "usual"
    assert all(b["flag"] is None for b in p["bins"])


def test_fewer_than_seven_earlier_nights_gives_no_z(conn):
    _history(conn, 6, base=60.0, wobble=0.5)
    _night_hr(conn, NIGHT, lambda h: 95.0)
    p = _prof(profiles.build(conn, 30, now=NOW), "heart_rate")
    assert p["nights"] == 6
    for b in p["bins"]:
        assert b["n"] == 6 and b["latest"] == 95.0 and b["z"] is None and b["flag"] is None
    assert p["summary"] is None


def test_exactly_seven_earlier_nights_is_enough(conn):
    _history(conn, 7, base=60.0, wobble=0.5)
    _night_hr(conn, NIGHT, lambda h: 95.0)
    p = _prof(profiles.build(conn, 30, now=NOW), "heart_rate")
    assert all(b["flag"] == "high" for b in p["bins"])


def test_hours_not_yet_happened_today_have_no_latest(conn):
    # a day signal: heart rate, readings for today up to 14:30 ("now"), 10 earlier days
    for k in range(0, 11):
        d = NOW.date() - timedelta(days=k)
        for h in range(24):
            if k == 0 and h > 14:
                continue
            _put(conn, datetime(d.year, d.month, d.day, h, 5), "heart_rate", 70.0 + (h % 5))
    p = _prof(profiles.build(conn, 30, now=NOW), "heart_rate_day")
    by = {b["hour"]: b for b in p["bins"]}
    assert by[9]["latest"] == 74.0 and by[14]["latest"] is not None
    assert all(by[h]["latest"] is None and by[h]["z"] is None for h in range(15, 24))
    assert by[20]["median"] is not None            # the usual still has those hours
    assert p["nights"] == 10


def test_steps_are_summed_and_the_hour_in_progress_is_left_out(conn):
    for k in range(0, 9):
        d = NOW.date() - timedelta(days=k)
        for h in range(7, 22):
            if k == 0 and h > 14:
                continue
            for m in (10, 40):
                _put(conn, datetime(d.year, d.month, d.day, h, m), "steps_hourly", 100.0)
    p = _prof(profiles.build(conn, 30, now=NOW), "steps")
    by = {b["hour"]: b for b in p["bins"]}
    assert by[10]["median"] == 200.0 and by[10]["latest"] == 200.0      # a sum, not a mean
    assert by[3]["median"] == 0.0 and by[3]["latest"] == 0.0            # no steps: zero
    assert by[14]["latest"] is None and by[15]["latest"] is None        # in progress / future
    assert p["unit"] == "steps" and p["good_direction"] == "higher"


def test_a_signal_with_no_data_is_left_out(conn):
    _history(conn, 8)
    _night_hr(conn, NIGHT, lambda h: 60.0)
    keys = [p["key"] for p in profiles.build(conn, 30, now=NOW)["profiles"]]
    assert keys == ["heart_rate", "heart_rate_day"]


def test_signals_come_in_the_documented_order(conn):
    for metric, v in (("heart_rate", 60.0), ("respiratory_rate", 14.0),
                      ("blood_oxygen_saturation", 96.0), ("heart_rate_variability", 45.0),
                      ("steps_hourly", 300.0), ("time_in_daylight", 12.0)):
        for k in range(0, 9):
            d = NOW.date() - timedelta(days=k)
            for h in (2, 9):
                _put(conn, datetime(d.year, d.month, d.day, h, 5), metric, v)
    keys = [p["key"] for p in profiles.build(conn, 30, now=NOW)["profiles"]]
    assert keys == ["heart_rate", "hrv", "respiratory_rate", "spo2", "heart_rate_day", "steps",
                    "daylight"]
    assert _prof(profiles.build(conn, 30, now=NOW), "hrv")["source"] == "apple"


def test_the_beds_own_readings_fill_in_when_apple_has_none(conn):
    nd = NIGHT
    rows = []
    for k in range(0, 10):
        d = nd - timedelta(days=k)
        for m in range(0, 8 * 60, 30):
            t = datetime(d.year, d.month, d.day, 23, 0) + timedelta(minutes=m)
            rows.append((t.isoformat(), d.isoformat(), 55.0 + (6 if k == 0 and t.hour == 2 else 0),
                         44.0, 13.5, 80.0, 68.0, t.isoformat()))
    conn.executemany("INSERT INTO raw_samples (ts, night_date, heart_rate, hrv, respiratory_rate, "
                     "bed_temp_f, room_temp_f, sample_ts) VALUES (?,?,?,?,?,?,?,?)", rows)
    rep = profiles.build(conn, 30, now=NOW)
    keys = [p["key"] for p in rep["profiles"]]
    assert keys == ["heart_rate", "hrv", "respiratory_rate", "bed_temp_f", "room_temp_f"]
    assert {p["source"] for p in rep["profiles"]} == {"ours"}
    hr = _prof(rep, "heart_rate")
    by = {b["hour"]: b for b in hr["bins"]}
    assert by[2]["flag"] == "high" and by[3]["flag"] is None
    assert by[20]["median"] is None and by[20]["n"] == 0      # the bed was not on at 20:00
    assert _prof(rep, "bed_temp_f")["unit"] == "°F"


def test_the_window_is_the_asked_number_of_days(conn):
    _history(conn, 40, base=60.0, wobble=0.5)
    _night_hr(conn, NIGHT, lambda h: 60.0)
    assert _prof(profiles.build(conn, 14, now=NOW), "heart_rate")["nights"] == 14
    assert _prof(profiles.build(conn, 30, now=NOW), "heart_rate")["nights"] == 30
    assert _prof(profiles.build(conn, 90, now=NOW), "heart_rate")["nights"] == 40


def test_implausible_readings_are_ignored(conn):
    _history(conn, 8)
    _night_hr(conn, NIGHT, lambda h: 60.0)
    _put(conn, datetime(2026, 12, 16, 22, 30), "heart_rate", 400.0)
    p = _prof(profiles.build(conn, 30, now=NOW), "heart_rate")
    assert next(b for b in p["bins"] if b["hour"] == 22)["latest"] == 60.0


def test_answers_fast_on_ninety_days_of_seeded_history():
    import os
    import sys
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    sys.path.insert(0, os.path.join(root, "ios", "scripts"))
    import seed_history
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "box.db")
        seed_history.seed(db, 95)
        c = schema.connect(db)
        try:
            t = time.monotonic()
            rep = profiles.build(c, 90)
            took = time.monotonic() - t
        finally:
            c.close()
    assert took < 5.0, took
    keys = [p["key"] for p in rep["profiles"]]
    assert "heart_rate" in keys and "steps" in keys
    for p in rep["profiles"]:
        assert len(p["bins"]) == (16 if p["span"] == "night" else 24)
        assert p["tone"] in ("attention", "good", "info", "usual")
