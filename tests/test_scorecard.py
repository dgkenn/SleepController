"""The weekly scorecard (sleepctl.insight.scorecard)."""

import json
from datetime import date, datetime, timedelta

import pytest

from sleepctl.insight import night_facts, scorecard, synthetic
from sleepctl.storage import schema

NOW = datetime(2026, 6, 10, 15, 0)
LAST = date(2026, 6, 9)                 # the last finished night at NOW
KEYS = [k for k, *_ in scorecard.ITEMS]


@pytest.fixture(autouse=True)
def ops(tmp_path, monkeypatch):
    """No freeze and no changes unless a test writes them (the repo's own files change)."""
    monkeypatch.setattr(scorecard, "OPS", str(tmp_path))
    return tmp_path


def _db():
    c = schema.connect(":memory:")
    synthetic.tables(c)
    night_facts.ensure(c)
    return c


def _facts(c, night: date, asked=2, ok=2, slow=0, hand=1, hr=0.9):
    c.execute("INSERT OR REPLACE INTO night_facts (night, hand_changes, asked, ok, slow, "
              "hr_share) VALUES (?,?,?,?,?,?)", (night.isoformat(), hand, asked, ok, slow, hr))
    c.commit()


def _rate(c, night: date, value: float):
    c.execute("INSERT OR REPLACE INTO context (date, subjective_quality) VALUES (?,?)",
              (night.isoformat(), value))
    c.commit()


def _weeks(c, n, **latest):
    """``n`` weeks ending on LAST; the last week gets ``latest`` instead of the usual."""
    for w in range(n):
        for i in range(7):
            _facts(c, LAST - timedelta(days=7 * w + i), **(latest if w == 0 else {}))


def _by_key(card):
    return {i["key"]: i for i in card["items"]}


def test_no_data_still_lists_every_item():
    card = scorecard.build(_db(), NOW)
    assert card["available"] is False
    assert [i["key"] for i in card["items"]] == KEYS
    assert all(i["value"] is None and i["change"] == "new" and i["text"] for i in card["items"])
    assert card["headline"].startswith("Collecting")
    assert card["weeks"] == [] and card["week"]["nights"] == 0
    assert card["week"] == {"from": "2026-06-03", "to": "2026-06-09", "nights": 0}
    assert card["freeze"] is None and card["changes"] == []
    json.dumps(card)


def test_a_database_without_the_record_table():
    c = schema.connect(":memory:")
    synthetic.tables(c)
    assert scorecard.build(c, NOW)["available"] is False


def test_one_week_has_values_and_nothing_to_compare():
    c = _db()
    _weeks(c, 1)
    card = scorecard.build(c, NOW)
    items = _by_key(card)
    assert card["available"] is True
    assert items["bed_obeyed"]["value"] == 100.0 and items["bed_obeyed"]["text"] == "14 of 14 changes"
    assert items["hand_changes"]["value"] == 1.0 and items["heart_rate_nights"]["value"] == 100.0
    assert all(i["change"] == "new" and i["before"] is None for i in card["items"])
    assert len(card["weeks"]) == 1 and card["week"]["nights"] == 7
    assert card["headline"].startswith("Collecting")


def test_six_weeks_better_worse_and_same():
    c = _db()
    _weeks(c, 6, hand=3, hr=0.2)                 # more changes, no heart rate; bed as before
    card = scorecard.build(c, NOW)
    items = _by_key(card)
    assert items["hand_changes"]["change"] == "worse" and items["hand_changes"]["before"] == 1.0
    assert items["heart_rate_nights"]["change"] == "worse"
    assert items["bed_obeyed"]["change"] == "same"
    assert items["rested"]["change"] == "new"
    assert card["headline"] == "Worse: changes by hand and heart-rate coverage."
    assert len(card["weeks"]) == 6
    assert card["weeks"][0]["from"] < card["weeks"][-1]["from"]
    json.dumps(card)


def test_better_is_said_as_better():
    c = _db()
    _weeks(c, 6, hand=0)
    for w in range(6):
        for i in range(7):
            _rate(c, LAST - timedelta(days=7 * w + i), 8 if w == 0 else 6)
    card = scorecard.build(c, NOW)
    assert card["headline"] == "Better: changes by hand and how rested you felt."


def test_all_the_same():
    c = _db()
    _weeks(c, 6)
    assert scorecard.build(c, NOW)["headline"] == "About the same as your last weeks."


def test_headline_both_ways():
    items = [{"key": "awakenings", "change": "better"}, {"key": "sleep_min", "change": "worse"}]
    assert scorecard.headline(items) == "Better: awakenings. Worse: time asleep."


def test_too_few_nights_give_no_number():
    c = _db()
    _facts(c, LAST)
    _facts(c, LAST - timedelta(days=1), asked=None, ok=None, slow=None, hand=None, hr=None)
    card = scorecard.build(c, NOW)
    assert all(i["value"] is None for i in card["items"])
    assert card["available"] is False
    json.dumps(card)


def test_slow_changes_are_reached_and_said():
    c = _db()
    for i in range(3):
        _facts(c, LAST - timedelta(days=i), asked=2, ok=1, slow=1)
    item = _by_key(scorecard.build(c, NOW))["bed_obeyed"]
    assert item["value"] == 50.0 and item["text"] == "3 of 6 changes, 3 slowly"
    assert item["nights"] == 3


@pytest.mark.parametrize("today,on", [(date(2026, 6, 1), False), (date(2026, 6, 5), True),
                                      (date(2026, 6, 9), True), (date(2026, 6, 10), None)])
def test_freeze_before_during_and_after(ops, today, on):
    (ops / "freeze.json").write_text(json.dumps({"from": "2026-06-02", "to": "2026-06-09"}))
    got = scorecard.freeze(today)
    if on is None:
        assert got is None
    else:
        assert got["on"] is on and "9 June" in got["text"]


@pytest.mark.parametrize("text", ["nonsense", "[]", "{\"from\": \"soon\"}"])
def test_a_broken_freeze_file_is_no_freeze(ops, text):
    (ops / "freeze.json").write_text(text)
    assert scorecard.freeze(date(2026, 6, 5)) is None


def test_changes_are_the_recent_window_newest_first(ops):
    (ops / "changes.json").write_text(json.dumps([
        {"date": "2026-05-01", "text": "too old"}, {"date": "2026-05-27", "text": "a"},
        {"date": "2026-06-10", "text": "b"}, {"date": "2026-06-11", "text": "tomorrow"},
        {"date": "2026-06-01"}, "junk"]))
    assert scorecard.changes(date(2026, 6, 10)) == [{"date": "2026-06-10", "text": "b"},
                                                    {"date": "2026-05-27", "text": "a"}]
