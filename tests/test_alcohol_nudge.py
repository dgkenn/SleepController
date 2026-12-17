"""The evening drink nudge's logic (sleepctl/learning/alcohol_impact.py: drinks_tonight,
evening_nudge). Synthetic nights only."""
import sqlite3
from datetime import datetime, timedelta, timezone

from sleepctl.learning import alcohol_impact as ai, recovery, smalln

DAY = datetime(2026, 12, 15)


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")
    recovery.ensure_schema(c)
    return c


def _drink(c, when, value=1.0, ts=None):
    c.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value) VALUES (?,?,?)",
              (ts or when.isoformat(), "alcoholic_beverages", value))


def _history(c, nights=24, cost=25.0, until=DAY):
    """``nights`` earlier nights cycling 0 / 1 / 2 drinks, each drink costing ``cost`` min deep."""
    base = until - timedelta(days=nights + 5)
    for i in range(nights):
        day = base + timedelta(days=i)
        drinks = i % 3
        if drinks:
            _drink(c, day.replace(hour=20), float(drinks))
        c.execute("INSERT INTO night_reference (date, deep_min, rem_min, hrv_mean, resting_hr, "
                  "wake_events, recovery_score) VALUES (?,?,?,?,?,?,?)",
                  (day.date().isoformat(), 110 - cost * drinks + (i % 5), 100, 72 - 8 * drinks,
                   52 + 3 * drinks, 1 + drinks, 55 - 8 * drinks))


def test_drinks_tonight_counts_since_noon_and_the_evening_apart():
    c = _conn()
    _drink(c, DAY.replace(hour=13, minute=5))                       # a lunch beer
    _drink(c, DAY.replace(hour=18, minute=30))
    _drink(c, DAY.replace(hour=11))                                 # before noon: last night's
    _drink(c, (DAY - timedelta(days=1)).replace(hour=21), 3.0)      # yesterday evening
    _drink(c, DAY.replace(hour=23, minute=30))                      # not yet (the future)
    d = ai.drinks_tonight(c, DAY.replace(hour=19))
    assert d["drinks"] == 2.0 and d["evening"] == 1.0
    assert d["last"] == DAY.replace(hour=18, minute=30)
    assert ai.drinks_tonight(c, DAY.replace(hour=16))["evening"] == 0.0


def test_drinks_tonight_reads_utc_stamps_and_ignores_garbage():
    c = _conn()
    local = DAY.replace(hour=19, minute=10)
    utc = local.astimezone(timezone.utc)
    _drink(c, None, ts=utc.isoformat().replace("+00:00", "Z"))      # the phone's UTC stamp
    _drink(c, None, value=None, ts=DAY.replace(hour=19, minute=20).isoformat())
    _drink(c, None, value=-2.0, ts=DAY.replace(hour=19, minute=30).isoformat())
    c.execute("INSERT INTO apple_health (ts, metric, value) VALUES ('not a time', "
              "'alcoholic_beverages', 1.0)")
    c.execute("INSERT INTO apple_health (ts, metric, value) VALUES (?, 'dietary_caffeine', 90)",
              (DAY.replace(hour=19).isoformat(),))
    d = ai.drinks_tonight(c, DAY.replace(hour=20))
    assert d["drinks"] == 1.0 and d["evening"] == 1.0
    # no table at all: nothing, no error
    assert ai.drinks_tonight(sqlite3.connect(":memory:"), DAY.replace(hour=20))["drinks"] == 0.0
    assert ai.evening_nudge(sqlite3.connect(":memory:"), DAY.replace(hour=20)) is None


def test_evening_nudge_gives_the_personal_estimate_with_its_n():
    c = _conn()
    _history(c)
    _drink(c, DAY.replace(hour=18, minute=40))
    n = ai.evening_nudge(c, DAY.replace(hour=18, minute=45))
    assert n["bucket"] == "one" and n["drinks"] == 1.0
    assert n["title"] == "Tonight's drink and your sleep"
    assert n["body"].startswith("Heads up: a drink usually costs you about ")
    assert "min of deep sleep" in n["body"] and "of your nights" in n["body"]
    assert n["body"] == ai.drink_estimate(c, 1.0)["text"]
    # a second drink: the 2-drink line
    _drink(c, DAY.replace(hour=20))
    n2 = ai.evening_nudge(c, DAY.replace(hour=20, minute=5))
    assert n2["bucket"] == "two_plus" and "2 drinks" in n2["body"]
    assert n2["title"] == "Tonight's drinks and your sleep"


def test_only_for_a_drink_this_evening_and_only_between_17_and_23():
    c = _conn()
    _history(c)
    assert ai.evening_nudge(c, DAY.replace(hour=19)) is None        # no drink logged
    _drink(c, DAY.replace(hour=13))                                 # a lunch drink alone
    assert ai.evening_nudge(c, DAY.replace(hour=19)) is None
    _drink(c, DAY.replace(hour=17, minute=1))
    assert ai.evening_nudge(c, DAY.replace(hour=17, minute=2))["bucket"] == "two_plus"
    for hour in (0, 3, 9, 16, 23):
        assert ai.evening_nudge(c, DAY.replace(hour=hour, minute=30)) is None
    assert ai.evening_nudge(c, DAY.replace(hour=22, minute=59)) is not None


def test_too_few_nights_says_nothing():
    c = _conn()
    _history(c, nights=3 * (smalln.MIN_N - 1))                      # one short of the minimum
    _drink(c, DAY.replace(hour=19))
    assert ai.drink_estimate(c, 1.0) is None
    n = ai.evening_nudge(c, DAY.replace(hour=19, minute=5))
    assert n["bucket"] == "one" and n["body"] is None
    # asked once for this dose: not fitted again
    assert ai.evening_nudge(c, DAY.replace(hour=19, minute=6), asked="one") is None
    # no clear cost (drinks change nothing): also nothing
    c2 = _conn()
    _history(c2, cost=0.0)
    c2.execute("UPDATE night_reference SET recovery_score = 55")
    _drink(c2, DAY.replace(hour=19))
    assert ai.evening_nudge(c2, DAY.replace(hour=19, minute=5))["body"] is None
