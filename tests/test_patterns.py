"""Deviation grid, stacked nights, weeks, trend event marks and the per-night values on driver
findings (docs/DATA_TAB_V2.md D1-D5) on SYNTHETIC data only."""

import os
import sys
import tempfile
import time
from datetime import date, datetime, time as dtime, timedelta

import pytest

from sleepctl.learning import deviations, drivers, stacked_nights, trends, weeks
from sleepctl.storage import schema

TODAY = date.today()
NOW = datetime.combine(TODAY, dtime(9, 0))
END = TODAY - timedelta(days=1)


@pytest.fixture(scope="module")
def seeded():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    sys.path.insert(0, os.path.join(root, "ios", "scripts"))
    import seed_history
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "box.db")
        seed_history.seed(db, 90)
        c = schema.connect(db)
        yield c
        c.close()


@pytest.fixture()
def empty():
    c = schema.connect(":memory:")
    yield c
    c.close()


def _summaries(conn, n=40, end=END, **fn):
    """``n`` nightly summaries ending at ``end``; ``fn[col](k)`` gives a column's value, k = how
    many nights before ``end``."""
    for k in range(n - 1, -1, -1):
        d = end - timedelta(days=k)
        row = {"total_sleep_min": 420.0 + (k % 5), "deep_min": 90.0 + (k % 3),
               "waso_min": 20.0 + (k % 4)}
        row.update({c: f(k) for c, f in fn.items()})
        conn.execute("INSERT OR REPLACE INTO nightly_summaries (date, bedtime, wake_time, "
                     "total_sleep_min, sleep_onset_latency_min, deep_min, rem_min, light_min, "
                     "waso_min, sleep_efficiency) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (d.isoformat(), row.get("bedtime"), row.get("wake_time"),
                      row["total_sleep_min"], row.get("sleep_onset_latency_min"),
                      row["deep_min"], row.get("rem_min"), None, row["waso_min"],
                      row.get("sleep_efficiency")))
    conn.commit()


# ------------------------------------------------------------------ D1 deviations
def test_tone_follows_the_favourable_side():
    t = deviations._tone
    assert t(None, "higher") == "none" and t(1.9, "higher") == "usual" and t(-1.9, "lower") == "usual"
    assert t(2.5, "higher") == "good" and t(-2.5, "higher") == "attention"
    assert t(-2.5, "lower") == "good" and t(2.5, "lower") == "attention"
    assert t(2.5, "none") == "attention" and t(-2.5, "none") == "attention"


def test_deviations_on_an_empty_box_are_empty_not_an_error(empty):
    d = deviations.build(empty, 30, now=NOW)
    assert d["rows"] == [] and d["worst_dates"] == [] and len(d["dates"]) == 30
    assert d["dates"][-1] == END.isoformat() and d["dates"] == sorted(d["dates"])


@pytest.mark.parametrize("days", deviations.DAYS)
def test_deviation_grid_shape_on_seeded_history(seeded, days):
    d = deviations.build(seeded, days, now=NOW)
    assert d["days"] == days and len(d["dates"]) == days and d["generated"]
    assert d["rows"], "seeded history should have rows"
    keys = [r["key"] for r in d["rows"]]
    assert len(keys) == len(set(keys))
    assert {"asleep", "deep"} <= set(keys)
    for r in d["rows"]:
        assert r["kind"] in ("biomarker", "night") and r["good_direction"] in ("lower", "higher", "none")
        assert [c["date"] for c in r["cells"]] == d["dates"]
        assert r["unusual"] == sum(1 for c in r["cells"] if c["z"] is not None and abs(c["z"]) >= 2)
        for c in r["cells"]:
            assert c["tone"] in ("usual", "attention", "good", "none")
            assert (c["value"] is None) == (c["z"] is None) == (c["tone"] == "none")
    assert [r["unusual"] for r in d["rows"]] == sorted((r["unusual"] for r in d["rows"]),
                                                        reverse=True)
    assert len(d["worst_dates"]) <= 3 and set(d["worst_dates"]) <= set(d["dates"])


def test_a_planted_short_night_is_the_worst_date(empty):
    _summaries(empty, 40, total_sleep_min=lambda k: 200.0 if k == 3 else 420.0 + (k % 5))
    d = deviations.build(empty, 30, now=NOW)
    row = next(r for r in d["rows"] if r["key"] == "asleep")
    bad = (END - timedelta(days=3)).isoformat()
    cell = next(c for c in row["cells"] if c["date"] == bad)
    assert cell["z"] <= -2 and cell["tone"] == "attention" and cell["value"] == 200.0
    assert row["unusual"] == 1 and d["worst_dates"] == [bad]
    other = next(c for c in row["cells"] if c["date"] == END.isoformat())
    assert other["tone"] == "usual"


def test_a_long_night_is_on_the_favourable_side(empty):
    _summaries(empty, 40, total_sleep_min=lambda k: 560.0 if k == 1 else 420.0 + (k % 5))
    row = next(r for r in deviations.build(empty, 30, now=NOW)["rows"] if r["key"] == "asleep")
    assert next(c for c in row["cells"] if c["date"] == (END - timedelta(days=1)).isoformat()
                )["tone"] == "good"


# ------------------------------------------------------------------ D2 stacked nights
def test_segments_merge_runs_and_stay_under_the_cap():
    origin = 1_000_000.0
    hyp = [[origin + 60 * m, "light" if m < 30 else "deep" if m < 60 else "rem"]
           for m in range(90)]
    assert stacked_nights._segments(hyp, origin) == [[0, 30, "light"], [30, 60, "deep"],
                                                     [60, 90, "rem"]]
    flicker = [[origin + 60 * m, "awake" if m % 2 else "light"] for m in range(600)]
    segs = stacked_nights._segments(flicker, origin)
    assert len(segs) <= stacked_nights.MAX_SEGMENTS
    assert segs[0][0] == 0 and segs[-1][1] == 600
    assert all(a[1] == b[0] for a, b in zip(segs, segs[1:]))
    assert all(a[2] != b[2] for a, b in zip(segs, segs[1:]))


def test_only_awake_runs_of_three_minutes_count(empty, monkeypatch):
    from sleepctl.learning import night_detail
    nd = END.isoformat()
    origin = datetime.combine(END, dtime(18, 0)).timestamp()

    def fake(conn, night, **kw):
        return {"source": "timeline", "in_bed": {"start": f"{nd}T23:00", "end":
                (END + timedelta(days=1)).isoformat() + "T07:00", "source": "controller"},
                "stages": {"hypnogram": [[origin + 60 * (300 + m), "light"] for m in range(60)]},
                "stage_source_mix": {"ours": 1.0},
                "awakenings": [{"t_unix": origin + 60 * 400, "min": 2.0},
                               {"t_unix": origin + 60 * 480, "min": 3.0},
                               {"t_unix": origin + 60 * 530, "min": 5.5}]}
    monkeypatch.setattr(night_detail, "build", fake)
    n = stacked_nights._night(empty, nd)
    assert n["awakenings"] == [480, 530] and n["in_bed"] == [300, 780]
    assert n["asleep"] == [300, 360] and n["source"] == "ours"


def test_stacked_nights_on_an_empty_box(empty):
    d = stacked_nights.build(empty, 14, now=NOW)
    assert d["nights"] == [] and d["clock_start"] == "18:00"
    assert d["usual"] == {"bedtime": None, "wake": None, "spread_bed_min": None,
                          "spread_wake_min": None}
    assert d["summary"] and d["summary"].endswith(".")


def test_stacked_nights_on_seeded_history(seeded):
    d = stacked_nights.build(seeded, 14, now=NOW)
    assert d["days"] == 14 and d["nights"]
    dates = [n["date"] for n in d["nights"]]
    assert dates == sorted(dates, reverse=True) and len(set(dates)) == len(dates)
    for n in d["nights"]:
        assert n["source"] in ("apple", "ours", "eightsleep", "consensus")
        a, b = n["in_bed"]
        assert 0 <= a < b <= 1080
        if n["asleep"]:
            assert a <= n["asleep"][0] < n["asleep"][1] <= b + 1
        assert 0 < len(n["segments"]) <= 150
        for f, t, st in n["segments"]:
            assert 0 <= f <= t <= 1080 and st in ("awake", "light", "deep", "rem")
        assert all(0 <= w <= 1080 for w in n["awakenings"])
    u = d["usual"]
    assert 0 <= u["bedtime"] <= 1080 and u["spread_bed_min"] >= 0
    assert "Bedtime varied by about" in d["summary"] and d["summary"].endswith(".")


def test_the_summary_names_the_hour_you_woke_on_most_nights():
    nights = [{"in_bed": [300, 780], "awakenings": [480]} for _ in range(4)] + \
             [{"in_bed": [330, 780], "awakenings": []}]
    usual = {"spread_bed_min": 23}
    assert stacked_nights._summary(nights, usual, 1080) == (
        "Bedtime varied by about 25 min; you woke around 02:00 on 4 of 5 nights.")
    assert "Not enough" in stacked_nights._summary(nights[:2], usual, 1080)


# ------------------------------------------------------------------ D5 weeks
def test_this_week_against_the_four_before(empty):
    _summaries(empty, 40, total_sleep_min=lambda k: 450.0 if k < 7 else 400.0,
               waso_min=lambda k: 30.0 if k < 7 else 20.0 + (k % 2),
               bedtime=lambda k: (datetime.combine(END - timedelta(days=k), dtime(23, 0))
                                  ).isoformat(),
               wake_time=lambda k: (datetime.combine(END - timedelta(days=k + 0), dtime(7, 0))
                                    + timedelta(days=1)).isoformat())
    w = weeks.build(empty, now=NOW)
    assert w["week"] == {"from": (END - timedelta(days=6)).isoformat(), "to": END.isoformat()}
    m = {x["key"]: x for x in w["measures"]}
    a = m["asleep"]
    assert a["this_week"] == 450.0 and a["n"] == 7 and a["before"]["weeks"] == 4
    assert a["before"]["mean"] == 400.0 and a["change"] == 50.0 and a["tone"] == "good"
    assert a["text"] == "50 min more than your last four weeks."
    assert m["awake"]["tone"] == "attention" and "more than your last four weeks" in m["awake"]["text"]
    assert m["bedtime"]["this_week"] == 300.0 and m["bedtime"]["tone"] == "usual"
    assert m["bedtime"]["text"] == "About the same as your last four weeks."
    assert m["wake"]["this_week"] == 780.0
    assert "hrv" not in m and "steps" not in m            # no data this week: left out
    for x in w["measures"]:
        assert x["tone"] in ("good", "attention", "usual") and x["text"].endswith(".")


def test_inside_the_range_of_the_earlier_weeks_is_usual(empty):
    _summaries(empty, 40, total_sleep_min=lambda k: 410.0 + 20.0 * ((k // 7) % 2) if k >= 7
               else 415.0)
    a = next(x for x in weeks.build(empty, now=NOW)["measures"] if x["key"] == "asleep")
    assert a["before"]["low"] <= a["this_week"] <= a["before"]["high"] and a["tone"] == "usual"


def test_too_few_earlier_weeks_gives_no_comparison(empty):
    _summaries(empty, 10)
    a = next(x for x in weeks.build(empty, now=NOW)["measures"] if x["key"] == "asleep")
    assert a["before"] is None and a["change"] is None and a["tone"] == "usual"
    assert "Not enough earlier weeks" in a["text"]


def test_weeks_on_an_empty_box(empty):
    assert weeks.build(empty, now=NOW)["measures"] == []


# ------------------------------------------------------------------ D3 trend events
def test_trend_events_from_the_check_in(empty):
    _summaries(empty, 40)
    for k, col in ((3, "alcohol"), (5, "caffeine"), (7, "illness"), (9, "travel")):
        empty.execute(f"INSERT OR REPLACE INTO context (date, {col}) VALUES (?, 1)",
                      ((END - timedelta(days=k)).isoformat(),))
    empty.commit()
    out = trends.build(empty, days=30, today=TODAY)
    ev = {(e["date"], e["kind"]): e["label"] for e in out["events"]}
    assert ev[((END - timedelta(days=3)).isoformat(), "alcohol")] == "Alcohol"
    assert ev[((END - timedelta(days=5)).isoformat(), "caffeine_late")] == "Late caffeine"
    assert ev[((END - timedelta(days=7)).isoformat(), "illness")] == "Ill"
    assert ev[((END - timedelta(days=9)).isoformat(), "travel")] == "Travel"
    dates = [e["date"] for e in out["events"]]
    assert dates == sorted(dates) and len(ev) == len(out["events"])


def test_trend_events_on_an_empty_box_are_an_empty_list(empty):
    assert trends.build(empty, days=30, today=TODAY)["events"] == []


def test_trend_events_on_seeded_history(seeded):
    out = trends.build(seeded, days=30, today=TODAY)
    lo = (TODAY - timedelta(days=90)).isoformat()
    for e in out["events"]:
        assert e["kind"] in trends.EVENT_KINDS and e["label"] and lo <= e["date"] < TODAY.isoformat()
    keys = [(e["date"], e["kind"]) for e in out["events"]]
    assert len(keys) == len(set(keys)) and keys == sorted(keys, key=lambda k: k[0])


# ------------------------------------------------------------------ D4 driver findings
def test_driver_findings_carry_the_nights_behind_them(seeded):
    out = drivers.analyse(seeded, today=TODAY, use_cache=False)
    assert out["findings"], "seeded history should have a finding"
    for f in out["findings"]:
        ns = f["nights"]
        assert 0 < len(ns) <= 120 and len(ns) == min(120, f["n_with"] + f["n_without"])
        assert [n["date"] for n in ns] == sorted((n["date"] for n in ns), reverse=True)
        assert all(set(n) == {"date", "with", "value"} and isinstance(n["with"], bool) for n in ns)
        assert {n["with"] for n in ns} == {True, False} or len(ns) == 120
    for entry in out["matrix"]:
        for c in entry["cells"]:
            assert not any(k.startswith("_") for k in c)


# ------------------------------------------------------------------ speed
def test_everything_answers_fast_on_ninety_days(seeded):
    for name, fn in (("deviations", lambda: deviations.build(seeded, 60, now=NOW)),
                     ("stacked", lambda: stacked_nights.build(seeded, 30, now=NOW)),
                     ("weeks", lambda: weeks.build(seeded, now=NOW)),
                     ("trends", lambda: trends.build(seeded, 90, today=TODAY))):
        t = time.monotonic()
        fn()
        assert time.monotonic() - t < 2.0, name
