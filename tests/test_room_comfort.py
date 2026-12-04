"""The bed follows the bedroom: a colder room than usual warms it, by a slope learned from you."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from sleepctl.learning import room_comfort as rc


def _db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, code TEXT, data TEXT)")
    conn.execute("CREATE TABLE wake_review (night_date TEXT, temperature TEXT)")
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, date TEXT, text TEXT)")
    return conn


def _nights(conn, rooms_and_answers, start="2026-10-01", running=True):
    d0 = datetime.fromisoformat(start)
    for i, (room, answer) in enumerate(rooms_and_answers):
        nd = (d0 + timedelta(days=i)).date().isoformat()
        for _ in range(3):
            rc.record(conn, nd, room, max(-2.0, min(2.0, rc.PRIOR_SLOPE * (70.0 - room)))
                      if running else None)
        if answer:
            conn.execute("INSERT INTO wake_review VALUES (?, ?)", (nd, answer))
    conn.commit()


def test_no_history_uses_the_prior_around_seventy():
    m = rc.fit(_db())
    assert m["usual_room_f"] == 70.0 and m["slope"] == rc.PRIOR_SLOPE
    bias, why = rc.bias_for(63.0, m, 2.0)
    assert bias == 2.0 and "colder" in why                    # 7 F colder * 0.3 = 2.1, capped
    assert rc.bias_for(70.2, m, 2.0)[0] == 0.0                 # inside the deadband
    # no learned usual room yet: a warm room does NOT cool the bed (70 F is only a default)
    assert rc.bias_for(76.0, m, 2.0)[0] == 0.0
    learned = {**m, "nights_with_room": rc.MIN_NIGHTS_FOR_USUAL}
    assert rc.bias_for(76.0, learned, 2.0)[0] < 0               # learned: a hot room cools it
    assert rc.bias_for(None, m, 2.0)[0] == 0.0


def test_the_usual_room_is_your_own_median():
    conn = _db()
    _nights(conn, [(66.0, None)] * 6)
    m = rc.fit(conn)
    assert m["usual_room_f"] == 66.0
    assert rc.bias_for(66.0, m, 2.0)[0] == 0.0                 # your usual room: no change


def test_cold_mornings_in_cold_rooms_steepen_the_slope():
    conn = _db()
    nights = []
    for _ in range(6):
        nights += [(64.0, "too_cold"), (70.0, "right"), (72.0, "right")]
    _nights(conn, nights)
    m = rc.fit(conn, now=datetime(2027, 1, 1))
    assert m["slope"] > rc.PRIOR_SLOPE + 0.05 and m["nights_learned_from"] == 18


def test_cold_in_every_room_is_the_neutrals_job_not_the_slopes():
    conn = _db()
    _nights(conn, [(64.0, "too_cold"), (70.0, "too_cold"), (72.0, "too_cold")] * 6)
    m = rc.fit(conn, now=datetime(2027, 1, 1))
    assert abs(m["slope"] - rc.PRIOR_SLOPE) < 0.05


def test_the_bias_already_running_is_counted():
    """Just right in a cold room WITH the bed already compensating means the slope was right."""
    conn = _db()
    d0 = datetime(2026, 10, 1)
    for i in range(12):
        nd = (d0 + timedelta(days=i)).date().isoformat()
        room = 64.0 if i % 2 else 70.0
        bias = 0.3 * (70.0 - room)
        for _ in range(3):
            rc.record(conn, nd, room, bias)
        conn.execute("INSERT INTO wake_review VALUES (?, 'right')", (nd,))
    conn.commit()
    m = rc.fit(conn, now=datetime(2027, 1, 1))
    assert abs(m["slope"] - 0.3) < 0.03


def test_nights_before_the_room_bias_ran_teach_nothing():
    conn = _db()
    _nights(conn, [(64.0, "right"), (70.0, "too_cold")] * 6, running=False)
    m = rc.fit(conn, now=datetime(2027, 1, 1))
    assert m["slope"] == rc.PRIOR_SLOPE and m["nights_learned_from"] == 0


def test_a_hand_on_the_dial_at_night_counts_and_the_day_does_not():
    conn = _db()
    _nights(conn, [(65.0, None)] * 6, start="2026-11-01")
    conn.execute("INSERT INTO events (ts, code, data) VALUES (?, 'user_override_adopted', ?)",
                 ("2026-11-02T01:30:00", json.dumps({"observed_level": -40,
                                                     "commanded_level": -58})))
    conn.execute("INSERT INTO events (ts, code, data) VALUES (?, 'user_override_adopted', ?)",
                 ("2026-11-03T15:00:00", json.dumps({"observed_level": 0,
                                                     "commanded_level": -58})))
    conn.commit()
    errs = rc.comfort_errors(conn, now=datetime(2027, 1, 1))
    # -40 is 72 F and -58 is 68 F: a 4 F hand, clipped
    assert "2026-11-01" in errs and errs["2026-11-01"][0] == rc.OVERRIDE_CLIP_F
    assert "2026-11-03" not in errs


def test_bad_readings_are_ignored():
    conn = _db()
    rc.record(conn, "2026-11-01", float("nan"))
    rc.record(conn, "2026-11-01", 150.0)
    rc.remember_last(conn, float("inf"), datetime(2026, 11, 1))
    assert rc.night_rooms(conn) == {} and rc.last_reading(conn) is None


def test_a_thermometer_check_corrects_the_pods_room_reading_past_nights_included():
    """2026-12-04: the Pod read 73.6-74.3 F all night; the thermometer said 69 F."""
    conn = _db()
    _nights(conn, [(74.0, None)] * 3, running=False)
    assert rc.calibration(conn) == {"offset_f": 0.0, "n": 0, "tracks": None}
    cal = rc.add_calibration(conn, 69.0, 74.0)
    assert cal["offset_f"] == -5.0 and cal["n"] == 1 and cal["tracks"] is None
    assert set(rc.night_rooms(conn).values()) == {69.0}          # stored raw, read corrected
    assert rc.add_calibration(conn, float("nan"), 74.0) is None


def test_a_pod_that_does_not_follow_the_room_is_declared_so():
    conn = _db()
    for therm in (66.0, 69.0, 72.0):
        cal = rc.add_calibration(conn, therm, 74.0)          # Pod stuck at 74 F
    assert cal["tracks"] is False
    conn2 = _db()
    for therm, pod in ((66.0, 71.0), (69.0, 74.0), (72.0, 77.0)):
        cal2 = rc.add_calibration(conn2, therm, pod)
    assert cal2["tracks"] is True and cal2["offset_f"] == -5.0


def test_hue_temperature_sensors_are_read_from_the_bridge(monkeypatch):
    from sleepctl.adapters import hue
    payload = {
        "4": {"type": "ZLLTemperature", "name": "Hue temperature sensor 1",
              "state": {"temperature": 2056, "lastupdated": "2026-12-04T16:10:00"},
              "config": {"reachable": True}},
        "5": {"type": "ZLLPresence", "state": {"presence": False}},
        "7": {"type": "ZLLTemperature", "name": "unplugged",
              "state": {"temperature": 1800, "lastupdated": "2026-12-01T10:00:00"},
              "config": {"reachable": False}},
    }
    monkeypatch.setattr(hue, "_req", lambda *a, **k: payload)
    got = hue.room_temperatures("192.168.1.154", "tok")
    assert len(got) == 1 and got[0]["f"] == 69.0 and got[0]["updated"].tzinfo is not None
    monkeypatch.setattr(hue, "_req", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert hue.room_temperatures("192.168.1.154", "tok") == []


def test_a_true_room_sensor_reading_is_not_given_the_pods_correction():
    conn = _db()
    rc.add_calibration(conn, 69.0, 74.0)                        # Pod reads 5 F high
    rc.record(conn, "2026-11-01", 74.0)                          # a Pod reading
    rc.record(conn, "2026-11-02", 68.0, pod=False)               # a Hue reading
    rooms = rc.night_rooms(conn)
    assert rooms["2026-11-01"] == 69.0 and rooms["2026-11-02"] == 68.0
