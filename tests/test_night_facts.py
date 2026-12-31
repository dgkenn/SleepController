"""The per-night record kept for good (sleepctl.insight.night_facts)."""

import json
from datetime import date, datetime, timedelta

import pytest

from sleepctl.insight import night_facts, synthetic
from sleepctl.storage import schema

NOW = datetime(2026, 6, 10, 15, 0)
TONIGHT = date(2026, 6, 10)


def _night(back: int) -> str:
    return (TONIGHT - timedelta(days=back)).isoformat()


def _db():
    c = schema.connect(":memory:")
    synthetic.tables(c)
    return c


def _ticks(c, night, n=200, hr_until=None, state="maintenance", hr=60.0):
    """``n`` one-minute ticks from 23:00; a heart rate up to tick ``hr_until`` (all if None)."""
    t0 = datetime.fromisoformat(night) + timedelta(hours=23)
    for i in range(n):
        c.execute("INSERT INTO raw_samples (ts, night_date, controller_state, heart_rate) "
                  "VALUES (?,?,?,?)",
                  ((t0 + timedelta(minutes=i)).isoformat(), night, state,
                   hr if hr_until is None or i < hr_until else None))
    c.commit()


def _ask(at, by="you", status="ok"):
    return {"at": at, "by": by, "status": status}


def test_changes_close_together_are_one_decision():
    t = datetime(2026, 6, 9, 23, 0)
    times = [t + timedelta(minutes=m) for m in (40, 0, 2, 9, 18)]
    assert night_facts.bursts([]) == 0
    assert night_facts.bursts(times) == 2                     # 0-18 chain, then 40
    assert night_facts.bursts([t, t + timedelta(minutes=10)]) == 1
    assert night_facts.bursts([t, t + timedelta(minutes=11)]) == 2


def test_no_session_is_no_row():
    c = _db()
    assert night_facts.compute(c, _night(1)) is None
    _ticks(c, _night(1), n=night_facts.MIN_TICKS - 1)
    assert night_facts.compute(c, _night(1)) is None
    _ticks(c, _night(2), state="idle")
    assert night_facts.compute(c, _night(2)) is None
    assert night_facts.update(c, NOW) == []
    assert night_facts.load(c) == {}


def test_load_before_anything_was_written():
    assert night_facts.load(_db()) == {}


def test_a_night_with_its_bed_report_and_hand_changes():
    c = _db()
    n = _night(1)
    _ticks(c, n, n=400, hr_until=200)
    at = f"{n}T23:30:00"
    c.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES "
              "(?,?,?,?,?,?)", (f"{n}T23:33:00", "device", "info", "user_override_adopted", "x",
                                json.dumps({"warmer": False})))
    asks = [_ask(at), _ask(f"{n}T23:34:00", status="slow"), _ask(f"{n}T23:59:00", status="missed"),
            _ask(f"{n}T23:58:00", status="replaced"), _ask(at, by="auto", status="missed")]
    f = night_facts.compute(c, n, lambda night: {"asks": asks}, "abc")
    assert (f["asked"], f["ok"], f["slow"], f["missed"]) == (3, 2, 1, 1)
    assert (f["auto_asked"], f["auto_missed"]) == (1, 1)
    assert f["hand_changes"] == 2                             # 23:30-23:34 one, 23:58-23:59 one
    assert f["hr_share"] == 0.5 and f["hr_last"] == "02:19"
    assert f["session_min"] == 399.0 and f["version"] == "abc"
    json.dumps(f)


def test_a_bed_report_that_fails_leaves_those_columns_empty():
    c = _db()
    _ticks(c, _night(1))

    def boom(night):
        raise RuntimeError("no")

    f = night_facts.compute(c, _night(1), boom)
    assert f["asked"] is None and f["ok"] is None and f["hand_changes"] == 0
    assert f["hr_last"] is None and f["hr_share"] == 1.0
    assert night_facts.compute(c, _night(1), lambda n: None)["asked"] is None


def test_nulls_and_no_heart_rate_at_all():
    c = _db()
    _ticks(c, _night(1), hr=None)
    f = night_facts.compute(c, _night(1))
    assert f["hr_share"] == 0.0 and f["hr_last"] is None
    assert night_facts.update(c, NOW) == [_night(1)]
    assert night_facts.load(c)[_night(1)]["asked"] is None


def test_a_rebuilt_row_keeps_the_version_that_ran_the_night():
    c = _db()
    _ticks(c, _night(1))
    night_facts.update(c, NOW, version="old")
    night_facts.update(c, NOW + timedelta(days=1), version="new")
    assert night_facts.load(c)[_night(1)]["version"] == "old"


def test_a_missing_older_night_is_built_without_a_version():
    c = _db()
    _ticks(c, _night(5))
    _ticks(c, _night(night_facts.BACKFILL_DAYS + 1))
    assert night_facts.update(c, NOW, version="now") == [_night(5)]
    assert night_facts.load(c)[_night(5)]["version"] is None


def test_old_rows_are_never_overwritten():
    c = _db()
    n = _night(1)
    _ticks(c, n)
    night_facts.update(c, NOW)
    c.execute("UPDATE raw_samples SET heart_rate = NULL")
    c.commit()
    later = NOW + timedelta(days=night_facts.FRESH_DAYS)     # now night is FRESH_DAYS + 1 back
    assert night_facts.update(c, later) == []
    assert night_facts.load(c)[n]["hr_share"] == 1.0
    # a fresh row is rebuilt
    assert night_facts.update(c, NOW) == [n]
    assert night_facts.load(c)[n]["hr_share"] == 0.0


def test_a_rebuild_without_the_bed_report_keeps_what_it_said():
    c = _db()
    n = _night(1)
    _ticks(c, n)
    good = lambda night: {"asks": [_ask(f"{n}T23:30:00"), _ask(f"{n}T23:55:00", status="missed")]}
    night_facts.update(c, NOW, bed=good)

    def boom(night):
        raise RuntimeError("locked")

    night_facts.update(c, NOW, bed=boom)
    row = night_facts.load(c)[n]
    assert (row["asked"], row["ok"], row["missed"], row["hand_changes"]) == (2, 1, 1, 2)


@pytest.mark.parametrize("lo,want", [(None, 2), (_night(1), 1)])
def test_load_from_a_date(lo, want):
    c = _db()
    _ticks(c, _night(1))
    _ticks(c, _night(2))
    night_facts.update(c, NOW)
    assert len(night_facts.load(c, lo)) == want
