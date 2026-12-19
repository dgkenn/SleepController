"""The hub's breaking points found by attacking it end to end (2026-12-18), one test each.

Every test here failed before its fix: see the dated comments in sleepctl/hub/actions.py,
sleepctl/hub/brief.py and sleepctl/learning/routines.py.
"""

import json
import threading
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from sleepctl.hub import actions, brief
from sleepctl.insight import synthetic
from sleepctl.learning import drivers, routines
from sleepctl.storage import schema

TODAY = date(2026, 6, 1)
NOW = datetime(2026, 6, 1, 21, 0)


@pytest.fixture(autouse=True)
def _fresh_cache():
    drivers._cache.clear()
    yield
    drivers._cache.clear()


def _db(nights=60):
    c = schema.connect(":memory:")
    synthetic.fill(c, TODAY, nights=nights)
    return c


def _routine(rid, time="08:00", kind="caffeine", amount=95, label="Coffee"):
    return {"id": rid, "kind": kind, "label": label, "amount": amount, "time": time,
            "days": list(range(7)), "on": True}


def _rows(c, metric="dietary_caffeine"):
    return c.execute("SELECT ts, value, extra FROM apple_health WHERE metric = ? ORDER BY ts",
                     (metric,)).fetchall()


# ------------------------------------------------------------------ routines
def test_two_routines_at_the_same_minute_both_count():
    c = _db()
    routines.save(c, [_routine("coffee"), _routine("espresso", amount=63, label="Espresso")])
    assert routines.materialise(c, NOW) == 2
    assert sorted(v for _, v, _ in _rows(c)) == [63.0, 95.0]


def test_replacing_a_routine_at_the_same_time_keeps_todays_count():
    c = _db()
    routines.save(c, [_routine("old")])
    routines.materialise(c, NOW)
    routines.save(c, [_routine("new")])               # an edit that changed the id
    routines.materialise(c, NOW)
    rows = _rows(c)
    assert len(rows) == 1 and json.loads(rows[0][2])["routine_id"] == "new"


def test_a_label_keeps_no_control_or_direction_characters():
    clean = routines.validate([_routine("r", label="<b>Cof\nfee</b>\u202e\u0007")])[0]
    assert clean["label"] == "<b>Cof fee</b>"
    assert routines.validate([_routine("r", label="\n\u202e")])[0]["label"] == "caffeine"


# ------------------------------------------------------------------ actions
def _offered(c, factor="caffeine"):
    cause = {"text": "t", "factor": factor, "status": "confirmed", "n": 30,
             "_outcome": "deep_min", "_detail": "d"}
    cat = actions.catalog(c, [cause], TODAY)
    for a in cat:
        actions.choose(c, [a], TODAY)
    return cat


def test_declining_a_running_experiment_stops_the_experiment_itself():
    c = _db()
    exp = _offered(c)[0]
    assert exp["type"] == "experiment"
    actions.accept(c, exp["id"], now=NOW)
    from sleepctl import experiments as ex
    repo = SimpleNamespace(conn=c)
    assert len(ex.list_experiments(repo, status="active")) == 1
    actions.decline(c, exp["id"], now=NOW)
    assert ex.list_experiments(repo, status="active") == []


def test_two_accepts_at_once_start_one_experiment(tmp_path):
    path = str(tmp_path / "race.db")
    keep = schema.connect(path)
    synthetic.fill(keep, TODAY, nights=30)
    exp = _offered(keep)[0]
    keep.commit()
    results = []
    gate = threading.Barrier(6)

    def go():
        c = schema.connect(path)
        gate.wait()
        try:
            actions.accept(c, exp["id"], now=NOW)
            results.append("ok")
        except actions.Conflict:
            results.append("conflict")
        except Exception as e:                       # e.g. a lock timeout: report, don't hide
            results.append(type(e).__name__)
    threads = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    from sleepctl import experiments as ex
    active = ex.list_experiments(SimpleNamespace(conn=keep), status="active")
    assert len(active) == 1, results


def test_declining_something_already_done_keeps_the_record():
    c = _db()
    a = actions.action("open-drivers-alcohol", "open", "See what moves your sleep", "d",
                       {"target": "drivers"})
    actions.choose(c, [a], TODAY)
    actions.accept(c, a["id"], now=NOW)
    actions.decline(c, a["id"], 3, now=NOW)
    t = actions.tracked(c, NOW)
    assert [x["id"] for x in t] == ["open-drivers-alcohol"] and t[0]["status"] == "done"


def test_declining_an_id_never_offered_writes_nothing():
    c = _db()
    actions.ensure_schema(c)
    with pytest.raises(actions.UnknownAction):
        actions.decline(c, "never-offered", 3, now=NOW)
    assert c.execute("SELECT COUNT(*) FROM hub_actions").fetchone()[0] == 0


# ------------------------------------------------------------------ the brief's freshness
def test_freshness_times_carry_the_utc_offset():
    c = _db()
    c.execute("CREATE TABLE IF NOT EXISTS raw_samples (ts TEXT, night_date TEXT)")
    c.execute("INSERT INTO raw_samples (ts, night_date) VALUES ('2026-06-01T06:40:00', "
              "'2026-05-31')")
    b = brief.build(c, NOW)
    for v in (b["generated"], b["freshness"]["data_as_of"]):
        assert v is not None and datetime.fromisoformat(v).tzinfo is not None, v


def test_data_as_of_falls_back_to_the_beds_last_reading():
    c = _db()
    c.execute("UPDATE night_reference SET updated = ''")
    try:
        c.execute("UPDATE nightly_summaries SET wake_time = NULL")
    except Exception:
        pass
    c.execute("CREATE TABLE IF NOT EXISTS raw_samples (ts TEXT, night_date TEXT)")
    c.execute("INSERT INTO raw_samples (ts, night_date) VALUES (?, ?)",
              ("2026-06-01T06:40:00", "2026-05-31"))
    d = brief.build(c, NOW)["freshness"]["data_as_of"]
    assert d is not None and d.startswith("2026-06-01T06:40:00")


def test_a_routine_row_does_not_count_as_the_phone_syncing():
    c = _db()
    c.execute("DELETE FROM apple_health")
    c.execute("INSERT INTO apple_health (ts, metric, value, extra, received) VALUES "
              "(?, 'heart_rate', 60, NULL, ?)", ("2026-06-01T09:00:00", "2026-06-01T09:00:00"))
    routines.save(c, [_routine("coffee", time="20:00")])
    routines.materialise(c, NOW)                     # written now, received = now
    f = brief.build(c, NOW)["freshness"]
    assert f["stale"] is True and "09:00" in (f["note"] or ""), f
