"""The drivers analysis' cache (sleepctl/learning/drivers.py): findings are about FINISHED
nights, so the bed's samples and the phone's Health syncs must not make it stale; callers that
ask at once share one computation; a restarted process serves the stored result at once; a
reader on a request path never computes it (docs/HUB.md, 2026-12-23)."""

import threading
import time
from datetime import date, timedelta

import pytest

from sleepctl.insight import synthetic
from sleepctl.learning import drivers
from sleepctl.storage import schema

TODAY = date(2026, 6, 1)


@pytest.fixture(autouse=True)
def _fresh():
    drivers._cache.clear()
    drivers._flights.clear()
    drivers._last_kick.clear()
    yield
    drivers._cache.clear()
    drivers._flights.clear()
    drivers._last_kick.clear()


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "box.db")
    c = schema.connect(path, check_same_thread=False)
    synthetic.fill(c, TODAY, nights=30, alcohol="random", effect={"deep": 25})
    yield c
    c.close()


class Spy:
    """Stands in for the analysis itself and records who called it."""

    def __init__(self, monkeypatch, delay=0.0):
        self.calls, self.threads, self.delay = 0, [], delay
        monkeypatch.setattr(drivers, "_analyse", self)

    def __call__(self, conn, today, days):
        self.calls += 1
        self.threads.append(threading.current_thread().name)
        time.sleep(self.delay)
        return {"nights": 30, "findings": [{"factor": "alcohol"}], "summary": "s",
                "min_n": 5, "matrix": [], "not_enough": [], "comparisons": 1}


def _wait(cond, secs=5.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_raw_samples_apple_health_and_events_do_not_make_it_stale(db, monkeypatch):
    spy = Spy(monkeypatch)
    drivers.analyse(db, today=TODAY)
    assert spy.calls == 1
    db.execute("INSERT INTO raw_samples (ts, night_date, stage) VALUES "
               "('2026-06-01T23:00:00', '2026-06-01', 'light')")
    db.execute("INSERT INTO apple_health (ts, metric, value, received) VALUES "
               "('2026-06-01T09:00:00+00:00', 'heart_rate', 61, '2026-06-01T09:00:00+00:00')")
    db.execute("INSERT INTO events (ts, code, message) VALUES ('2026-06-01T22:00:00', 'meal', 'x')")
    db.commit()
    assert drivers.stored(db, TODAY)["fresh"] is True
    drivers.analyse(db, today=TODAY)
    drivers.analyse(db, today=TODAY, block=False)
    assert spy.calls == 1


def test_a_new_finished_night_or_a_new_day_makes_it_stale(db, monkeypatch):
    Spy(monkeypatch)
    drivers.analyse(db, today=TODAY)
    assert drivers.stored(db, TODAY + timedelta(days=1))["fresh"] is False
    db.execute("DELETE FROM nightly_summaries WHERE rowid = (SELECT MAX(rowid) FROM "
               "nightly_summaries)")
    db.commit()
    assert drivers.stored(db, TODAY)["fresh"] is False


def test_many_callers_at_once_compute_once(db, monkeypatch):
    spy = Spy(monkeypatch, delay=0.4)
    out, errs = [], []

    def go():
        try:
            out.append(drivers.analyse(db, today=TODAY))
        except Exception as exc:       # pragma: no cover
            errs.append(exc)
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert not errs and len(out) == 8
    assert spy.calls == 1
    assert all(o is out[0] for o in out)


def test_a_restarted_process_serves_the_stored_result_at_once(db, monkeypatch):
    spy = Spy(monkeypatch)
    first = drivers.analyse(db, today=TODAY)
    assert first["computed_at"]
    drivers._cache.clear()                      # "restart": nothing in memory
    t0 = time.monotonic()
    got = drivers.analyse(db, today=TODAY, block=False)
    assert time.monotonic() - t0 < 0.5
    assert spy.calls == 1
    assert got["findings"] == first["findings"] and got["computed_at"] == first["computed_at"]


def test_a_reader_with_only_a_stale_result_never_computes(db, monkeypatch):
    spy = Spy(monkeypatch, delay=0.3)
    drivers.analyse(db, today=TODAY)
    spy.threads.clear()
    me = threading.current_thread().name
    t0 = time.monotonic()
    got = drivers.analyse(db, today=TODAY + timedelta(days=1), block=False)   # a new day
    assert time.monotonic() - t0 < 0.2                  # did not wait for the 0.3 s analysis
    assert got["findings"]                              # the stored one, right away
    assert _wait(lambda: spy.calls == 2)                # the refresh runs behind it
    assert me not in spy.threads
    assert drivers.stored(db, TODAY + timedelta(days=1))["fresh"] is True or \
        _wait(lambda: drivers.stored(db, TODAY + timedelta(days=1))["fresh"])


def test_never_computed_answers_collecting_instead_of_waiting(db, monkeypatch):
    spy = Spy(monkeypatch, delay=1.5)
    monkeypatch.setattr(drivers, "FIRST_WAIT_S", 0.1)
    t0 = time.monotonic()
    got = drivers.analyse(db, today=TODAY, block=False)
    assert time.monotonic() - t0 < 1.0
    assert got["computing"] is True and got["findings"] == [] and got["nights"] == 0
    assert _wait(lambda: drivers.stored(db, TODAY) is not None)     # it finishes behind
    assert spy.calls == 1


def test_use_cache_false_computes_and_stores_nothing(db, monkeypatch):
    spy = Spy(monkeypatch)
    drivers.analyse(db, today=TODAY, use_cache=False)
    drivers.analyse(db, today=TODAY, use_cache=False)
    assert spy.calls == 2 and drivers.stored(db, TODAY) is None
