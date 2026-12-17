"""The weekly review (learning.weekly_review) and bedroom CO2 (learning.room_climate)."""
import sqlite3
from datetime import date, datetime, timedelta, timezone

from sleepctl.learning import disruptors, recovery
from sleepctl.learning import room_climate as rc
from sleepctl.learning import weekly_review as wr

TODAY = date(2026, 12, 13)   # a Sunday


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE context (date TEXT PRIMARY KEY, caffeine INT, alcohol INT, "
              "late_night_work INT, stress REAL, illness INT, travel INT, "
              "subjective_quality REAL, night_type TEXT)")
    c.execute("CREATE TABLE raw_samples (ts TEXT, sample_ts TEXT, night_date TEXT, stage TEXT, "
              "room_temp_f REAL)")
    recovery.ensure_schema(c)
    return c


def _night(c, d, waso, tst=420, alcohol=None, rested=None):
    c.execute("INSERT INTO night_reference (date, waso_min, wake_events, total_sleep_min) "
              "VALUES (?,?,?,?)", (d, waso, 2, tst))
    if alcohol is not None or rested is not None:
        c.execute("INSERT INTO context (date, alcohol, subjective_quality) VALUES (?,?,?)",
                  (d, alcohol, rested))


def test_a_known_disruptor_this_week_becomes_the_suggestion():
    c = _conn()
    for i in range(35, 0, -1):
        d = (TODAY - timedelta(days=i)).isoformat()
        drink = i % 3 == 0 or i <= 7 and i % 2 == 0
        _night(c, d, 55 if drink else 18, alcohol=int(drink), rested=4 if drink else 7)
    out = wr.build(c, TODAY)
    assert out["nights"] == 7
    assert out["disruptors"] and out["disruptors"][0]["factor"] == "alcohol"
    assert "Alcohol" in out["suggestion"]["text"]
    assert out["headline"]


def test_less_sleep_suggests_an_earlier_bedtime_experiment():
    c = _conn()
    for i in range(35, 0, -1):
        d = (TODAY - timedelta(days=i)).isoformat()
        _night(c, d, 20, tst=330 if i <= 7 else 440)
    out = wr.build(c, TODAY)
    assert out["week"]["tst"] < out["before"]["tst"]
    assert out["suggestion"]["template"] == "earlier_bedtime"
    assert any("less asleep" in s for s in out["changes"])


def test_a_running_experiment_is_kept_going():
    c = _conn()
    for i in range(10, 0, -1):
        _night(c, (TODAY - timedelta(days=i)).isoformat(), 20)
    out = wr.build(c, TODAY, active_experiment="Caffeine cutoff")
    assert "Caffeine cutoff" in out["suggestion"]["text"] and out["suggestion"]["template"] is None


def test_no_nights_no_review():
    out = wr.build(_conn(), TODAY)
    assert out["nights"] == 0 and out["suggestion"] is None


def test_co2_is_stored_and_stale_nights_are_a_factor():
    c = _conn()
    rc.record(c, None, None, co2_ppm=900, now=datetime.now(timezone.utc))
    assert rc.latest(c)["co2_ppm"] == 900
    try:
        rc.record(c, None, None, co2_ppm=50)
        assert False
    except ValueError:
        pass
    # nights: stale air goes with more time awake. Recent ones, counted back from today: the
    # disruptor table reads the room's last 60 days, so fixed dates (2026-11-01..12) would have
    # stopped being in it at the turn of the year.
    first = date.today() - timedelta(days=20)
    for i in range(12):
        night = first + timedelta(days=i)
        stale = i % 2 == 0
        t = datetime(night.year, night.month, night.day, 23, 30).astimezone()
        rc.record(c, 68.0, 45.0, co2_ppm=1400 if stale else 650, now=t.astimezone(timezone.utc))
        _night(c, night.isoformat(), 45 if stale else 15)
    d0, d1 = first.isoformat(), (first + timedelta(days=1)).isoformat()
    nm = rc.night_means(c)
    assert nm[d0]["co2_ppm"] == 1400 and nm[d1]["co2_max"] == 650
    rows = {r["date"]: r for r in disruptors._rows(c)}
    assert rows[d0]["stuffy_room"] == 1 and rows[d1]["stuffy_room"] == 0
    f = next(x for x in disruptors.analyse(c)["factors"] if x["factor"] == "stuffy_room")
    assert any(e["worse"] for e in f["effects"])


def test_old_room_tables_gain_the_co2_column():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE room_climate (ts TEXT NOT NULL, temp_f REAL, humidity REAL, "
              "source TEXT NOT NULL, PRIMARY KEY (ts, source))")
    # a reading from the small hours two nights ago (local), not a date that ages out
    at = (datetime.now() - timedelta(days=2)).replace(hour=3, minute=0, second=0, microsecond=0)
    c.execute("INSERT INTO room_climate VALUES (?, 67, 40, 'homekit')",
              (at.astimezone(timezone.utc).isoformat(timespec="seconds"),))
    rc.ensure_schema(c)
    assert rc.night_means(c)
