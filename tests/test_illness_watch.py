"""learning.illness_watch: level, episodes (one push each), tonight's advice (synthetic)."""
import random
import sqlite3
from datetime import date, datetime, timedelta

from sleepctl.learning import illness_watch as iw
from sleepctl.learning import morning

TODAY = date(2026, 12, 15)


def test_levels():
    assert iw.assess(None)["level"] == "clear"
    assert iw.assess({"illness_signals": ["HRV down"]})["level"] == "watch"
    two = iw.assess({"illness_watch": True, "illness_signals": ["a", "b"]})
    assert two["level"] == "likely" and two["count"] == 2


def test_one_push_per_episode():
    st, new = iw.update_episode(None, "likely", TODAY)
    assert new and st == {"start": "2026-12-15", "last": "2026-12-15", "notified": None}
    noon = datetime(2026, 12, 15, 12, 0)
    assert iw.should_push(st, "likely", noon, in_session=False)
    assert not iw.should_push(st, "likely", noon, in_session=True)
    assert not iw.should_push(st, "likely", noon.replace(hour=22), in_session=False)
    assert not iw.should_push(st, "likely", noon.replace(hour=6), in_session=False)
    st["notified"] = noon.isoformat()
    # the next day continues the same episode: no second push
    st2, new2 = iw.update_episode(st, "likely", TODAY + timedelta(days=1))
    assert not new2 and st2["start"] == "2026-12-15" and st2["last"] == "2026-12-16"
    assert not iw.should_push(st2, "likely", noon + timedelta(days=1), in_session=False)
    # a clear day keeps the state; two clear days in between still the same episode
    st3, _ = iw.update_episode(st2, "clear", TODAY + timedelta(days=2))
    assert st3 == st2
    st4, new4 = iw.update_episode(st3, "likely", TODAY + timedelta(days=4))
    assert not new4
    # a week later: a new episode, pushed again
    st5, new5 = iw.update_episode(st4, "likely", TODAY + timedelta(days=12))
    assert new5 and st5["notified"] is None


def test_watch_level_never_starts_an_episode():
    st, new = iw.update_episode(None, "watch", TODAY)
    assert st is None and not new
    assert not iw.should_push({"last": TODAY.isoformat()}, "watch", datetime(2026, 12, 15, 12), False)


def test_tonight_and_message():
    t = iw.tonight("likely", "22:45")
    assert t["target_bed"] == "22:00" and t["comfort"] == "warmer" and not t["steers_bed"]
    assert iw.tonight("watch", "22:45") is None
    m = iw.message(["wrist temperature +0.7°C", "resting heart rate up"], "22:00")
    assert m["title"] == "Ease off today, early night"
    assert m["body"].startswith("Wrist temperature +0.7°C, resting heart rate up")
    assert "22:00" in m["body"] and "not a diagnosis" in m["body"].lower()


def test_status_keeps_yesterdays_episode_for_today():
    st = {"start": "2026-12-14", "last": "2026-12-14", "notified": "2026-12-14T10:00:00"}
    s = iw.status({"illness_signals": []}, st, TODAY, "23:00")
    assert s["level"] == "likely" and s["tonight"]["target_bed"] == "22:15"
    assert iw.status({}, st, TODAY + timedelta(days=3))["level"] == "clear"


def _db():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")
    return c


def _put(c, metric, night, v, hour=3):
    t = datetime.combine(night, datetime.min.time()) + timedelta(days=1, hours=hour)
    c.execute("INSERT INTO apple_health VALUES (?,?,?,?,?)", (t.isoformat(), metric, v, "{}", ""))


def test_end_to_end_with_morning_readiness_signals():
    """Temperature, resting HR and breathing up together vs a synthetic 28-night baseline."""
    c = _db()
    rnd = random.Random(7)
    for k in range(2, 30):
        d = TODAY - timedelta(days=k + 1)
        _put(c, "heart_rate_variability", d, 50 + rnd.uniform(-4, 4))
        _put(c, "resting_heart_rate", d, 55 + rnd.uniform(-1.5, 1.5), hour=8)
        _put(c, "respiratory_rate", d, 14 + rnd.uniform(-0.4, 0.4))
        _put(c, "apple_sleeping_wrist_temperature", d, 35.0 + rnd.uniform(-0.15, 0.15))
    last = TODAY - timedelta(days=1)
    _put(c, "heart_rate_variability", last, 49)
    _put(c, "respiratory_rate", last, 16.2)
    _put(c, "apple_sleeping_wrist_temperature", last, 35.8)
    _put(c, "resting_heart_rate", last, 62, hour=8)
    r = morning.readiness(c, TODAY)
    a = iw.assess(r)
    assert a["level"] == "likely" and a["count"] >= 3
    st, new = iw.update_episode(None, a["level"], TODAY)
    assert new and iw.should_push(st, a["level"], datetime(2026, 12, 15, 9, 30), False)
