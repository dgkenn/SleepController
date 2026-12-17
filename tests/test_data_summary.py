"""The Data tab's summary (sleepctl/learning/data_summary.py, docs/DATA_TAB_V2.md A) and the
last-night verdict (night_detail), on SYNTHETIC data only."""

import os
import sys
import tempfile
from datetime import date, datetime, time as dtime, timedelta

import pytest

from sleepctl.biomarkers import engine, synthetic
from sleepctl.learning import data_summary, night_detail
from sleepctl.storage import schema

#: A fixed time of day, so the seeded history (which is relative to today's date) reads the same
#: whenever the suite runs.
NOW = datetime.combine(date.today(), dtime(9, 0))
TILE_KEYS = {"asleep", "deep", "rem", "light", "awake", "in_bed", "onset", "hr_nadir", "hr_dip",
             "hrv", "resp", "spo2_min", "bed_temp", "room_temp", "in_band"}
NO_EM_DASH = "\u2014"


@pytest.fixture(scope="module")
def seeded():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    sys.path.insert(0, os.path.join(root, "ios", "scripts"))
    import seed_history
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "box.db")
        seed_history.seed(db, 40)
        c = schema.connect(db)
        yield c
        c.close()


@pytest.fixture()
def empty():
    c = schema.connect(":memory:")
    c.executescript(synthetic.DASHBOARD_TABLES)
    yield c
    c.close()


def _texts(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _texts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _texts(v)


# ------------------------------------------------------------------ empty database
def test_empty_database_explains_every_empty_part(empty):
    s = data_summary.build(empty, now=NOW)
    assert s["generated"] == NOW.isoformat(timespec="minutes")
    assert s["night"] is None and s["verdict"] is None
    assert s["notable"] == [] and s["in_range"] is None
    secs = s["sections"]
    assert set(secs) == {"lastNight", "rhythms", "trends", "biomarkers", "drivers"}
    for k, sec in secs.items():
        assert sec["state"] == "pending", k
        assert sec["why"] and sec["why"].endswith("."), k
    assert secs["lastNight"]["when"] == "After tomorrow morning's close-out."
    assert "No Apple Health data" in secs["biomarkers"]["why"]
    src = s["sources"]
    assert src["health"] == {"last_received": None, "points_24h": 0, "ok": False}
    assert src["bed"]["last_sample"] is None and src["bed"]["ok"] is False
    assert src["biomarkers"]["state"] == "pending" and src["biomarkers"]["last_run"] is None
    assert src["drivers"]["state"] == "pending" and src["drivers"]["nights"] == 0
    # every waiting entry says why
    assert s["waiting"] and all(w["why"] for w in s["waiting"])
    for t in _texts(s):
        assert NO_EM_DASH not in t


def test_a_missing_database_still_answers():
    c = schema.connect(":memory:")
    try:
        s = data_summary.build(c, now=NOW)
    finally:
        c.close()
    assert s["verdict"] is None and isinstance(s["sections"], dict)


# ------------------------------------------------------------------ seeded history
def test_seeded_history_fills_the_summary(seeded):
    s = data_summary.build(seeded, now=NOW)
    assert s["night"] and s["night"] < NOW.date().isoformat()
    v = s["verdict"]
    assert v["text"].strip() and v["tone"] in ("good", "usual", "poor", "unknown")
    assert "asleep" in v["text"] and len(v["text"].split(". ")) <= 2
    assert len(s["notable"]) <= data_summary.MAX_NOTABLE
    for n in s["notable"]:
        assert set(n) == {"kind", "key", "title", "text", "tone", "open"}
        assert n["kind"] in ("biomarker", "trend", "night", "driver")
        assert n["tone"] in ("attention", "good", "info")
        assert n["open"] in ("biomarker", "trend", "night", "drivers")
        assert n["title"] and n["text"].endswith(".")
    for t in _texts(s):
        assert NO_EM_DASH not in t
    src = s["sources"]
    assert src["health"]["last_received"] and src["health"]["points_24h"] > 0
    assert src["bed"]["last_sample"] and src["watch"]["last_seen"]
    assert src["biomarkers"]["state"] == "ready" and src["biomarkers"]["with_data"] > 0
    assert src["biomarkers"]["of"] == 35 and src["biomarkers"]["last_run"]
    assert src["drivers"]["needed"] > 0 and src["drivers"]["nights"] > 0
    for sec in s["sections"].values():
        assert sec["state"] in ("ready", "pending", "failed")
        if sec["state"] == "pending":
            assert sec["why"]
        else:
            assert sec["updated"] and sec["from"]


def test_notable_is_sorted_most_unusual_first_and_capped(seeded):
    ctx = data_summary._Ctx(seeded, NOW, None)
    scored = data_summary._notable_scored(ctx)
    assert len(scored) <= 5
    assert [e["score"] for e in scored] == sorted((e["score"] for e in scored), reverse=True)
    assert data_summary._notable(ctx) == [{k: v for k, v in e.items() if k != "score"}
                                          for e in scored]


def test_in_range_counts_match_the_biomarkers(seeded):
    s = data_summary.build(seeded, now=NOW)
    ms = engine.summary(seeded, today=NOW.date())["markers"]
    with_range = [m for m in ms if m["status"] != "insufficient"]
    assert s["in_range"] == {"count": sum(1 for m in with_range if m["status"] == "normal"),
                             "of": len(with_range)}
    waiting_keys = {k for w in s["waiting"] for k in w["keys"]}
    insufficient = {m["key"] for m in ms if m["status"] == "insufficient"}
    assert insufficient <= waiting_keys


def test_waiting_groups_name_their_cause(seeded):
    s = data_summary.build(seeded, now=NOW)
    for w in s["waiting"]:
        assert w["what"] and isinstance(w["keys"], list) and w["why"]
        assert w["when"] is None or w["when"].endswith(".")
    usual = [w for w in s["waiting"] if "learn your usual" in w["why"]]
    for w in usual:
        assert w["when"].startswith("In about ")


# ------------------------------------------------------------------ biomarkers states
def test_biomarkers_never_run_but_health_data_is_arriving(empty):
    synthetic.populate(empty, NOW.date() - timedelta(days=1), nights=10)
    assert engine._load_state(empty)[0] is None
    s = data_summary.build(empty, now=NOW)
    b = s["sources"]["biomarkers"]
    assert b["state"] == "pending" and b["last_run"] is None
    last = s["sources"]["health"]["last_received"]
    assert last
    sec = s["sections"]["biomarkers"]
    assert sec["state"] == "pending"
    assert sec["why"] == (f"Apple Health data is arriving (last at {last[11:16]}). Biomarkers are "
                          "worked out each morning and when you open this tab.")
    assert sec["when"] == "Within a few minutes."
    assert not engine._running.locked()          # the module only reads; the endpoint starts it
    w = next(w for w in s["waiting"] if w["what"] == "35 biomarkers")
    assert w["why"] == sec["why"] and w["when"] == sec["when"] and len(w["keys"]) == 35


def test_a_stored_error_reads_as_failed(empty):
    synthetic.populate(empty, NOW.date() - timedelta(days=1), nights=10)
    engine.ensure_schema(empty)
    engine._save_state(empty, "2026-12-16T03:00:00+00:00", {"last_error": "store: OperationalError"})
    empty.commit()
    s = data_summary.build(empty, now=NOW)
    b = s["sources"]["biomarkers"]
    assert b["state"] == "failed" and b["error"] == "store: OperationalError"
    sec = s["sections"]["biomarkers"]
    assert sec["state"] == "failed"
    assert sec["why"] == "The biomarker job stopped: store: OperationalError. It retries by itself."
    assert "OperationalError" in sec["why"]


def test_a_running_job_is_pending_not_failed(empty):
    engine.ensure_schema(empty)
    assert engine._running.acquire(blocking=False)
    try:
        s = data_summary.build(empty, now=NOW)
    finally:
        engine._running.release()
    assert s["sources"]["biomarkers"]["state"] == "running"
    assert s["sections"]["biomarkers"]["state"] == "pending"
    assert s["sections"]["biomarkers"]["why"] == "The biomarker job is running now."


# ------------------------------------------------------------------ best effort
@pytest.mark.parametrize("part", ["_verdict", "_notable", "_in_range", "_waiting", "_sources",
                                  "_sections"])
def test_one_part_raising_leaves_the_rest(seeded, monkeypatch, part):
    def boom(ctx):
        raise RuntimeError("boom")
    monkeypatch.setattr(data_summary, part, boom)
    s = data_summary.build(seeded, now=NOW)
    name = {"_verdict": "verdict", "_notable": "notable", "_in_range": "in_range",
            "_waiting": "waiting", "_sources": "sources", "_sections": "sections"}[part]
    assert s[name] is None
    others = {"verdict", "notable", "in_range", "waiting", "sources", "sections"} - {name}
    if part == "_sources":
        others -= {"sections"}          # the sections read the sources
    for k in others:
        assert s[k] is not None, k
    assert s["generated"] and s["night"]


def test_a_failing_loader_fails_only_its_parts(seeded, monkeypatch):
    monkeypatch.setattr(engine, "summary", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    s = data_summary.build(seeded, now=NOW)
    assert s["in_range"] is None
    assert s["verdict"] is not None and s["sources"]["health"]["last_received"]


# ------------------------------------------------------------------ last night: verdict, unusual
def test_last_night_gains_a_verdict_and_unusual_tiles(seeded):
    nd = night_detail.latest_night(seeded, NOW.date())
    out = night_detail.build(seeded, nd)
    assert out["verdict"]["text"] and out["verdict"]["tone"] in ("good", "usual", "poor", "unknown")
    assert isinstance(out["unusual"], list) and set(out["unusual"]) <= TILE_KEYS
    assert len(set(out["unusual"])) == len(out["unusual"])
    assert set(out["unusual"]) <= set(night_detail.TILES)


def test_a_missing_night_has_a_null_verdict_and_no_unusual_tiles(empty):
    out = night_detail.build(empty, "2026-01-01")
    assert out["verdict"] is None and out["unusual"] == []
    e = night_detail.empty(None)
    assert e["verdict"] is None and e["unusual"] == []


def _fake_table(monkeypatch, value_fn, n=20, end="2026-12-16"):
    from sleepctl.learning import night_metrics as nm
    d0 = date.fromisoformat(end)
    rows = {}
    for k in range(n, -1, -1):
        d = (d0 - timedelta(days=k)).isoformat()
        rows[d] = {"date": d, **value_fn(k)}
    monkeypatch.setattr(nm, "table", lambda *a, **k: rows)


def _night(asleep, deep=90, wakes=()):
    return {"date": "2026-12-16", "source": "timeline", "asleep_min": asleep, "stages": {
        "deep": deep, "rem": 100, "light": 250, "awake": 20}, "onset_latency_min": 12,
        "awakenings": [{"min": 3.0, "cause": c} for c in wakes], "hr": {"nadir": 52},
        "hrv": {"rmssd_night": 48}, "resp": {"rate": 14.0},
        "temps": {"bed_mean_f": 80.0, "room_mean_f": 68.0}}


def test_judge_flags_a_tile_outside_the_owners_usual(seeded, monkeypatch):
    _fake_table(monkeypatch, lambda k: {"sleep_min": 420 + (k % 5) * 4, "deep_min": 90 + (k % 3),
                                        "hr_nadir": 52 + (k % 2)})
    j = {x["tile"]: x for x in night_detail.judge(seeded, _night(300, deep=92), "2026-12-16")}
    assert j["asleep"]["side"] == "low" and j["asleep"]["dev"] > 1
    assert j["deep"]["side"] is None and j["hr_nadir"]["side"] is None
    assert "hrv" in j and j["hrv"]["median"] is None          # no earlier values: no range


def test_a_tile_needs_seven_earlier_nights(seeded, monkeypatch):
    _fake_table(monkeypatch, lambda k: {"sleep_min": 420}, n=5)
    j = {x["tile"]: x for x in night_detail.judge(seeded, _night(200), "2026-12-16")}
    assert j["asleep"]["median"] is None and j["asleep"]["side"] is None


def test_the_verdict_reads_in_plain_words(seeded, monkeypatch):
    _fake_table(monkeypatch, lambda k: {"sleep_min": 400 + (k % 5) * 4})
    out = _night(432, wakes=("cold", "cold"))
    v = night_detail.verdict(out, night_detail.judge(seeded, out, "2026-12-16"))
    assert v["text"] == ("7 h 12 min asleep, a little more than your usual. "
                         "Awake twice, both times when the bed ran cold.")
    assert v["tone"] in ("good", "usual")
    out = _night(300, wakes=("cold", "bathroom", "bathroom"))
    v = night_detail.verdict(out, night_detail.judge(seeded, out, "2026-12-16"))
    assert v["text"].startswith("5 h 00 min asleep, much less than your usual.")
    assert v["text"].endswith("Awake 3 times, twice for the bathroom.") and v["tone"] == "poor"
    out = _night(410, wakes=())
    v = night_detail.verdict(out, night_detail.judge(seeded, out, "2026-12-16"))
    assert v["text"].startswith("6 h 50 min asleep, about your usual.")
    assert v["text"].endswith("No waking of a minute or more.") and v["tone"] == "usual"
    out = _night(432, wakes=("noise",))
    v = night_detail.verdict(out, [])
    assert v == {"text": "7 h 12 min asleep. Awake once, because of a noise.", "tone": "unknown"}
    for t in (v["text"],):
        assert NO_EM_DASH not in t


def test_durations_are_written_as_hours_and_minutes():
    assert night_detail.dur(432) == "7 h 12 min" and night_detail.dur(45) == "45 min"
    assert night_detail.dur(420) == "7 h 00 min"
