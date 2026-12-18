"""The daily brief (sleepctl/hub/brief.py, docs/HUB.md part 2) on SYNTHETIC nights: the exact
top-level shape, never raising, the status mapping, phases, and what is counted."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from sleepctl.hub import actions, brief
from sleepctl.insight import synthetic
from sleepctl.learning import drivers
from sleepctl.storage import schema

TODAY = date(2026, 6, 1)
KEYS = {"generated", "phase", "headline", "night", "cause", "today", "tonight", "action",
        "counted", "verdicts", "freshness"}


@pytest.fixture(autouse=True)
def _fresh_cache():
    drivers._cache.clear()
    yield
    drivers._cache.clear()


def _db(**fill):
    c = schema.connect(":memory:")
    synthetic.fill(c, TODAY, **{"nights": 60, "alcohol": "random",
                                "effect": {"deep": 25, "rested": 2}, **fill})
    return c


def _at(day: date, hour: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, 0)


def _drank_morning(c):
    d = c.execute("SELECT date FROM context WHERE alcohol = 1 ORDER BY date DESC LIMIT 1"
                  ).fetchone()[0]
    return date.fromisoformat(d) + timedelta(days=1)


def test_exact_top_level_keys_and_types():
    c = _db()
    b = brief.build(c, _at(TODAY, 7))
    assert set(b) == KEYS
    datetime.fromisoformat(b["generated"])
    assert b["phase"] == "morning" and isinstance(b["headline"], str) and b["headline"]
    assert set(b["night"]) == {"date", "score", "usual", "sleep_min", "coverage"}
    assert b["night"]["date"] == (TODAY - timedelta(days=1)).isoformat()
    assert isinstance(b["night"]["score"], int) and isinstance(b["night"]["sleep_min"], int)
    assert isinstance(b["today"], list) and isinstance(b["counted"], list)
    assert isinstance(b["verdicts"], list)
    assert set(b["freshness"]) == {"data_as_of", "health_as_of", "stale", "note"}
    assert isinstance(b["freshness"]["stale"], bool)
    json.dumps(b)                                   # plain JSON, nothing private-prefixed
    assert "_" not in "".join(k[:1] for k in b["night"])


def test_a_cause_has_the_contract_shape_and_a_status():
    c = _db()
    b = brief.build(c, _at(_drank_morning(c), 8))
    cause = b["cause"]
    assert cause and set(cause) == {"text", "factor", "status", "n"}
    assert cause["factor"] == "alcohol" and cause["status"] == "confirmed"
    assert isinstance(cause["n"], int) and cause["n"] > 0
    assert "Confirmed in" in cause["text"]
    assert not any(k.startswith("_") for k in cause)


def test_never_raises_with_an_empty_database():
    c = schema.connect(":memory:")
    b = brief.build(c, _at(TODAY, 8))
    assert set(b) == KEYS and b["night"] is None and b["cause"] is None
    assert b["today"] == [] and b["counted"] == [] and b["action"] is None
    assert b["headline"]
    bare = __import__("sqlite3").connect(":memory:")        # not even the engine's tables
    assert set(brief.build(bare, _at(TODAY, 8))) == KEYS


def test_a_failing_part_becomes_empty_and_the_rest_comes_back(monkeypatch):
    c = _db()
    monkeypatch.setattr(drivers, "analyse", lambda *a, **k: (_ for _ in ()).throw(RuntimeError))
    monkeypatch.setattr(actions, "verdicts", lambda *a, **k: (_ for _ in ()).throw(RuntimeError))
    b = brief.build(c, _at(TODAY, 8))
    assert set(b) == KEYS and b["night"] is not None
    assert b["cause"] is None and b["verdicts"] == []


def test_phase_by_local_hour():
    c = schema.connect(":memory:")
    got = {h: brief.build(c, _at(TODAY, h))["phase"] for h in (0, 3, 4, 10, 11, 17, 18, 23)}
    assert got == {0: "evening", 3: "evening", 4: "morning", 10: "morning", 11: "day",
                   17: "day", 18: "evening", 23: "evening"}


def test_status_mapping_from_the_evidence_gate():
    assert brief.status_of({"status": "confirmed"}, True) == "confirmed"
    assert brief.status_of({"status": "unknown"}, True) == "likely"      # finding, no gate verdict
    assert brief.status_of(None, True) == "likely"
    assert brief.status_of({"status": "unknown"}, False) == "unknown"    # pattern, no significance
    assert brief.status_of({"status": "refuted"}, True) is None          # no effect for you


def test_a_refuted_factor_is_not_a_cause():
    from sleepctl.insight import evidence
    c = _db()
    evidence.record_experiment(c, "alcohol", status="refuted", effect=0.0, ci=[-1, 1], n=20,
                               sentence="no difference", outcome="night_score",
                               when=TODAY.isoformat())
    b = brief.build(c, _at(_drank_morning(c), 8))
    assert b["cause"] is None or b["cause"]["factor"] != "alcohol"


def test_one_action_and_it_is_the_catalogs_first_unsuppressed():
    c = _db()
    day = _drank_morning(c)
    b = brief.build(c, _at(day, 8))
    a = b["action"]
    assert a and set(a) == {"id", "type", "label", "detail", "params"}
    assert a["type"] in ("experiment", "reminder", "log", "open")
    # declined: not offered again (the brief moves on or has nothing)
    actions.decline(c, a["id"], 14, now=_at(day, 8))
    drivers._cache.clear()
    again = brief.build(c, _at(day, 9))["action"]
    assert again is None or again["id"] != a["id"]


def test_counted_lists_only_todays_routine_rows():
    c = _db()
    noon = datetime(TODAY.year, TODAY.month, TODAY.day, 8).astimezone(timezone.utc)
    for ts, metric, v, extra in (
            (noon.isoformat(), "dietary_caffeine", 95.0,
             json.dumps({"source": "routine", "routine_id": "r1", "label": "Coffee"})),
            ((noon + timedelta(minutes=5)).isoformat(), "dietary_caffeine", 80.0,
             json.dumps({"source": "shortcut"})),
            ((noon - timedelta(days=1)).isoformat(), "dietary_caffeine", 70.0,
             json.dumps({"source": "routine"}))):
        c.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                  "VALUES (?,?,?,?,?)", (ts, metric, v, extra, noon.isoformat()))
    c.commit()
    got = brief.build(c, _at(TODAY, 9))["counted"]
    assert got == [{"kind": "caffeine", "text": "Coffee at 08:00 (your routine)",
                    "source": "routine"}]


def test_freshness_names_the_last_apple_health_sync():
    c = _db()
    last = datetime(TODAY.year, TODAY.month, TODAY.day, 1, 10).astimezone(timezone.utc)
    c.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
              "VALUES (?,?,?,?,?)", (last.isoformat(), "heart_rate", 60.0, "{}",
                                     last.isoformat()))
    c.commit()
    f = brief.build(c, _at(TODAY, 12))["freshness"]
    assert f["stale"] is True and f["health_as_of"] and "hasn't synced since" in f["note"]
    f2 = brief.build(c, datetime(TODAY.year, TODAY.month, TODAY.day, 2, 0))["freshness"]
    assert f2["stale"] is False and f2["note"] is None


def test_the_brief_is_fast_on_60_nights():
    import time
    c = _db()
    brief.build(c, _at(TODAY, 8))                    # warm (drivers has its own cache)
    t = time.time()
    brief.build(c, _at(TODAY, 8))
    assert time.time() - t < 1.0
