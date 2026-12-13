import json
import sqlite3
from datetime import date, datetime, timedelta

from sleepctl.learning import morning


def _db():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, severity TEXT,"
              " code TEXT, message TEXT, data TEXT)")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")
    return c


def _ev(c, t, code, data):
    c.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES (?,?,?,?,?,?)",
              (t.isoformat(), "x", "info", code, "", json.dumps(data)))


def test_why_names_the_causes_what_the_bed_did_and_tonight():
    c = _db()
    n = datetime(2026, 12, 13, 0, 0)
    _ev(c, n + timedelta(hours=1), "awakening", {"cause": "noise", "bed_f": 84})
    _ev(c, n + timedelta(hours=2), "awakening", {"cause": "unexplained", "bed_f": 76})
    _ev(c, n + timedelta(hours=3), "awakening", {"cause": "unexplained", "bed_f": 85})
    _ev(c, n + timedelta(hours=2, minutes=1), "external_cold_refused", {})
    _ev(c, n + timedelta(hours=7), "snoozed", {})
    w = morning.why(c, "2026-12-12", {"tonight": {"middle": 0.5}}, None, cool_edge_f=83.0)
    assert w["woke"] == 3 and w["causes"] == {"noise": 1, "unexplained": 2} and w["cold_wakes"] == 1
    s = w["sentence"]
    assert s.startswith("You woke 3 times: 1 by a noise, 2 with nothing obvious (1 while the bed")
    assert "blocked 1 outside cold change" in s and "snoozed 1 time" in s
    assert "Tonight: the middle of the night runs warmer; curve middle +0.5°F." in s


def test_quiet_night():
    w = morning.why(_db(), "2026-12-12")
    assert w["sentence"] == "No awakenings the bed noticed."


def _health(c, metric, d, v, hour=3):
    t = datetime.combine(d, datetime.min.time()) + timedelta(days=1, hours=hour)
    c.execute("INSERT INTO apple_health VALUES (?,?,?,?,?)", (t.isoformat(), metric, v, "{}", ""))


def test_readiness_and_illness_watch():
    c = _db()
    today = date(2026, 12, 14)
    import random
    rnd = random.Random(1)
    for k in range(2, 30):
        d = today - timedelta(days=k + 1)
        _health(c, "heart_rate_variability", d, 50 + rnd.uniform(-4, 4))
        _health(c, "resting_heart_rate", d, 55 + rnd.uniform(-1.5, 1.5), hour=8)
        _health(c, "respiratory_rate", d, 14 + rnd.uniform(-0.4, 0.4))
        _health(c, "apple_sleeping_wrist_temperature", d, 35.0 + rnd.uniform(-0.15, 0.15))
    good = morning.readiness(c, today - timedelta(days=0), debt_h=0.0, sleep_h=8.0)
    # last night: normal-ish
    last = today - timedelta(days=1)
    _health(c, "heart_rate_variability", last, 60)
    _health(c, "resting_heart_rate", last, 54, hour=8)
    r = morning.readiness(c, today, debt_h=0.0, sleep_h=8.0)
    assert r["call"] == "Ready" and not r["illness_watch"]
    # a sick night: warmer wrist, faster breathing, higher RHR, lower HRV
    c2 = _db()
    for k in range(2, 30):
        d = today - timedelta(days=k + 1)
        _health(c2, "heart_rate_variability", d, 50 + rnd.uniform(-4, 4))
        _health(c2, "resting_heart_rate", d, 55 + rnd.uniform(-1.5, 1.5), hour=8)
        _health(c2, "respiratory_rate", d, 14 + rnd.uniform(-0.4, 0.4))
        _health(c2, "apple_sleeping_wrist_temperature", d, 35.0 + rnd.uniform(-0.15, 0.15))
    _health(c2, "heart_rate_variability", last, 36)
    _health(c2, "resting_heart_rate", last, 63, hour=8)
    _health(c2, "respiratory_rate", last, 16.5)
    _health(c2, "apple_sleeping_wrist_temperature", last, 35.9)
    sick = morning.readiness(c2, today, debt_h=1.0, sleep_h=7.0)
    assert sick["illness_watch"] and sick["call"] == "Easy day"
    assert any("wrist temperature" in f for f in sick["illness_signals"])
    assert "not a diagnosis" in sick["note"]
    assert good["score"] is not None


def test_first_morning_event():
    from sleepctl.adapters.calendar import IcsEvent, first_morning_event
    m = date(2026, 12, 15)
    evs = [IcsEvent(start=datetime(2026, 12, 15, 9, 30), summary="standup"),
           IcsEvent(start=datetime(2026, 12, 15, 8, 0), summary="early"),
           IcsEvent(start=datetime(2026, 12, 15, 0, 0), summary="holiday", all_day=True),
           IcsEvent(start=datetime(2026, 12, 15, 13, 0), summary="lunch"),
           IcsEvent(start=datetime(2026, 12, 16, 7, 0), summary="next day")]
    assert first_morning_event(evs, m).summary == "early"
    assert first_morning_event(evs, date(2026, 12, 17)) is None
