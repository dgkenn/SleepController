"""Actions and verdicts (sleepctl/hub/actions.py, docs/HUB.md part 3) on SYNTHETIC nights."""

import json
from datetime import date, datetime, timedelta

import pytest

from sleepctl.hub import actions
from sleepctl.insight import feed, synthetic
from sleepctl.learning import drivers
from sleepctl.storage import schema

TODAY = date(2026, 6, 1)
NOW = datetime(2026, 6, 1, 8, 0)


@pytest.fixture(autouse=True)
def _fresh_cache():
    drivers._cache.clear()
    yield
    drivers._cache.clear()


def _db(nights=60, **kw):
    c = schema.connect(":memory:")
    synthetic.fill(c, TODAY, nights=nights, **kw)
    return c


def _cause(factor="caffeine", outcome="deep_min"):
    return {"text": "t", "factor": factor, "status": "confirmed", "n": 30,
            "_outcome": outcome, "_detail": "Late caffeine goes with less deep sleep."}


def test_catalog_for_late_caffeine_is_an_experiment_then_a_reminder():
    c = _db()
    cat = actions.catalog(c, [_cause()], TODAY)
    assert [a["id"] for a in cat] == ["caffeine-cutoff-14", "caffeine-reminder-14"]
    exp, rem = cat
    for a in cat:
        assert set(a) == {"id", "type", "label", "detail", "params"}
    assert exp["type"] == "experiment" and exp["params"]["template"] == "caffeine_cutoff"
    assert rem["type"] == "reminder" and rem["params"]["reminder"] == "caffeine_cutoff"
    assert rem["params"]["time"] == "14:00" and rem["params"]["outcome"] == "deep_min"
    # a running experiment leaves only the reminder
    only = actions.catalog(c, [_cause()], TODAY, experiment_running=True)
    assert [a["id"] for a in only] == ["caffeine-reminder-14"]


def test_catalog_for_irregular_bedtime_is_a_wind_down_reminder_else_open():
    c = _db()
    a = actions.catalog(c, [_cause("irregular_bedtime", "onset_latency_min")], TODAY)[0]
    assert a["type"] == "reminder" and a["params"]["reminder"] == "wind_down"
    assert len(a["params"]["time"]) == 5 and a["params"]["time"][2] == ":"
    o = actions.catalog(c, [_cause("alcohol", "deep_min")], TODAY)[0]
    assert o["type"] == "open" and o["params"]["target"] == "drivers"
    assert actions.catalog(c, [{"text": "x", "factor": None}], TODAY) == []


def test_choose_returns_one_and_skips_declined_and_running():
    c = _db()
    cat = actions.catalog(c, [_cause()], TODAY)
    first = actions.choose(c, cat, TODAY)
    assert first["id"] == "caffeine-cutoff-14"
    actions.decline(c, first["id"], 14, now=NOW)
    second = actions.choose(c, cat, TODAY)
    assert second["id"] == "caffeine-reminder-14"             # the declined one is skipped
    assert actions.choose(c, cat, TODAY + timedelta(days=15))["id"] == "caffeine-cutoff-14"
    actions.accept(c, second["id"], now=NOW)                  # running: not offered again
    assert actions.choose(c, [second], TODAY) is None


def test_decline_defaults_to_14_days():
    c = _db()
    a = actions.catalog(c, [_cause()], TODAY)[0]
    actions.choose(c, [a], TODAY)
    assert actions.decline(c, a["id"], None, now=NOW) == {"ok": True}
    row = actions._get(c, a["id"])
    assert row["state"] == "declined" and row["declined_until"] == "2026-06-15"


def test_accepting_a_reminder_merges_into_hub_reminders():
    c = _db()
    actions.set_reminder(c, "wind_down", "22:15")             # another reminder already on
    a = actions.catalog(c, [_cause()], TODAY)[1]
    actions.choose(c, [a], TODAY)
    t = actions.accept(c, a["id"], now=NOW)
    assert set(t) == {"id", "label", "type", "accepted", "check_on", "status", "verdict"}
    assert t["type"] == "reminder" and t["status"] == "running" and t["verdict"] is None
    assert t["check_on"] == "2026-06-15"
    kv = json.loads(c.execute("SELECT value FROM settings_kv WHERE key='hub_reminders'"
                              ).fetchone()[0])
    assert kv == {"caffeine_cutoff": "14:00", "wind_down": "22:15"}
    # declining what is running stops it and clears only its own reminder
    actions.decline(c, a["id"], now=NOW)
    assert actions.reminders(c) == {"caffeine_cutoff": None, "wind_down": "22:15"}
    assert actions.tracked(c, NOW) == []


def test_accepting_something_never_offered_is_unknown():
    c = _db()
    with pytest.raises(actions.UnknownAction):
        actions.accept(c, "nonsense", now=NOW)


def test_accepting_an_experiment_starts_it_and_a_second_conflicts():
    c = _db()
    cat = actions.catalog(c, [_cause()], TODAY)
    exp = cat[0]
    actions.choose(c, [exp], TODAY)
    t = actions.accept(c, exp["id"], now=NOW)
    assert t["type"] == "experiment" and t["status"] == "running" and t["check_on"] == "2026-06-17"
    from types import SimpleNamespace
    from sleepctl import experiments as ex
    running = ex.list_experiments(SimpleNamespace(conn=c), status="active")
    assert len(running) == 1 and running[0]["variable"] == "caffeine_cutoff"
    again = actions.for_template("anchor_bedtime", "x", None)
    actions._put(c, {**again, "state": "offered"})
    with pytest.raises(actions.Conflict):
        actions.accept(c, again["id"], now=NOW)
    assert actions.tracked(c, NOW)[0]["verdict"] is None      # still running: no verdict yet


def _reminder_accepted(c, accepted: date, outcome="deep_min"):
    a = actions.action("wind-down-reminder", "reminder", "Remind me to wind down at 22:00", "d",
                       {"reminder": "wind_down", "time": "22:00", "outcome": outcome})
    actions.choose(c, [a], accepted)
    return actions.accept(c, a["id"], now=datetime.combine(accepted, datetime.min.time()))


def test_reminder_verdict_too_early_with_fewer_than_7_nights_after():
    c = _db(nights=60)
    acc = TODAY - timedelta(days=4)                           # 4 nights of data since (acc..T-1)
    t = _reminder_accepted(c, acc)
    done = actions.tracked(c, datetime.combine(acc + timedelta(days=14), datetime.min.time()))[0]
    assert done["status"] == "done"
    v = done["verdict"]
    assert v["result"] == "too_early" and v["nights"] < 7 and v["text"].endswith("(not a controlled test).")
    assert t["id"] == v["id"]


def test_reminder_verdict_computed_from_14_nights_before_and_after():
    c = _db(nights=60)
    acc = TODAY - timedelta(days=20)
    # 14 nights after the start are clearly deeper
    c.execute("UPDATE night_reference SET deep_min = deep_min + 30 WHERE date >= ? AND date < ?",
              (acc.isoformat(), (acc + timedelta(days=14)).isoformat()))
    c.commit()
    _reminder_accepted(c, acc)
    now = datetime.combine(TODAY, datetime.min.time())
    # before check_on it is still running, no verdict
    early = actions.tracked(c, datetime.combine(acc + timedelta(days=3), datetime.min.time()))[0]
    assert early["status"] == "running" and early["verdict"] is None
    done = actions.tracked(c, now)[0]
    v = done["verdict"]
    assert done["status"] == "done" and v["result"] == "helped" and v["nights"] == 14
    assert v["text"].startswith("Deep sleep +") and v["text"].endswith("(not a controlled test).")
    # a finished verdict is stable (stored) and shown in the brief's list
    assert actions.verdicts(c, now) == [v]
    drop = _db(nights=60)
    acc2 = TODAY - timedelta(days=20)
    drop.execute("UPDATE night_reference SET deep_min = deep_min - 30 WHERE date >= ? AND date < ?",
                 (acc2.isoformat(), (acc2 + timedelta(days=14)).isoformat()))
    drop.commit()
    _reminder_accepted(drop, acc2)
    assert actions.tracked(drop, now)[0]["verdict"]["result"] == "worse"


def test_reminder_verdict_no_change_when_nothing_moved():
    c = _db(nights=60, alcohol="none", noise=False)
    acc = TODAY - timedelta(days=20)
    _reminder_accepted(c, acc, outcome="waso_min")
    v = actions.tracked(c, datetime.combine(TODAY, datetime.min.time()))[0]["verdict"]
    assert v["result"] == "no_change" and "about the same" in v["text"]


def test_a_finished_verdict_is_offered_to_the_feed():
    c = _db(nights=60)
    acc = TODAY - timedelta(days=20)
    c.execute("UPDATE night_reference SET deep_min = deep_min + 30 WHERE date >= ? AND date < ?",
              (acc.isoformat(), (acc + timedelta(days=14)).isoformat()))
    c.commit()
    _reminder_accepted(c, acc)
    assert actions.feed_items(c, TODAY) == []                 # nothing stored as done yet
    actions.tracked(c, datetime.combine(TODAY, datetime.min.time()))
    items = actions.feed_items(c, TODAY)
    assert len(items) == 1
    it = items[0]
    assert it["kind"] == "finding" and it["title"].startswith("You tried:")
    assert it["id"] == feed.clean_id(it["id"]) and "(not a controlled test)" in it["body"]
    # too_early results stay out of the feed
    d = _db(nights=60)
    _reminder_accepted(d, TODAY - timedelta(days=4))
    actions.tracked(d, datetime.combine(TODAY + timedelta(days=10), datetime.min.time()))
    assert actions.feed_items(d, TODAY + timedelta(days=10)) == []


def test_clean_id_matches_the_feeds():
    for raw in ("Caffeine Cutoff 14", "a/b c", "x" * 300, "../x"):
        assert actions.clean_id(raw) == feed.clean_id(raw)


def test_an_experiment_stopped_before_any_cycle_has_no_verdict_to_give():
    from types import SimpleNamespace
    from sleepctl import experiments as ex
    c = _db()
    exp = actions.catalog(c, [_cause()], TODAY)[0]
    actions.choose(c, [exp], TODAY)
    t = actions.accept(c, exp["id"], now=NOW)
    ex.stop_experiment(SimpleNamespace(conn=c), 1, complete=False)
    got = actions.tracked(c, NOW)[0]
    assert got["id"] == t["id"] and got["status"] == "stopped"
    assert got["verdict"]["result"] == "too_early"
