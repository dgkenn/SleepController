"""The insight spine (sleepctl/insight, docs/INSIGHT_SPINE.md) on SYNTHETIC nights:
A one baseline service, B the outcome vector / night score / coverage, C the evidence gate,
D the feed, E the closed loop, F the module wiring, and Autopilot's reward. Every test builds
its own in-memory database and passes its own clock: nothing depends on the time of day."""

import json
import random
import statistics
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from sleepctl import experiment_templates as et
from sleepctl import experiments as ex
from sleepctl.biomarkers import engine as bio_engine
from sleepctl.biomarkers import synthetic as bio_synth
from sleepctl.insight import (baselines, evidence, feed, loop, outcomes, reward, synthetic,
                              tunables, wiring)
from sleepctl.learning import drivers, morning, records, trends
from sleepctl.storage import schema

TODAY = date(2026, 6, 1)                 # a Monday
NOW = datetime(2026, 6, 1, 12, 0)
LAST = (TODAY - timedelta(days=1)).isoformat()


def _db(**fill):
    c = schema.connect(":memory:")
    synthetic.tables(c)
    if fill:
        synthetic.fill(c, TODAY, **fill)
    return c


def _repo(c):
    return SimpleNamespace(conn=c)


def _bio(c, key, values, last: date = TODAY - timedelta(days=1), src="apple"):
    """Daily biomarker values ending on ``last`` (oldest first)."""
    bio_engine.ensure_schema(c)
    for i, v in enumerate(values):
        d = (last - timedelta(days=len(values) - 1 - i)).isoformat()
        c.execute("INSERT OR REPLACE INTO biomarkers (date, key, value, quality, n, meta, "
                  "computed) VALUES (?,?,?,?,?,?,?)",
                  (d, key, float(v), "good", 10, json.dumps({"src": src}), ""))
    c.commit()


# ============================================================ A. one baseline service
def test_a_biomarker_baseline_is_the_marker_views_baseline():
    c = schema.connect(":memory:")
    last, now = date(2026, 6, 18), datetime(2026, 6, 20, 12, 0)
    bio_synth.populate(c, last, nights=14)
    bio_engine.run(c, now=now)
    views = {m["key"]: m for m in bio_engine.summary(c, today=now.date())["markers"]}
    judged = 0
    for key, v in views.items():
        if not v["latest"] or v["baseline"]["median"] is None:
            continue
        b = baselines.baseline(c, key)
        for f in ("median", "low", "high"):
            assert b[f] == pytest.approx(v["baseline"][f], abs=1e-3), (key, f)
        assert b["n"] == v["baseline"]["n"] and b["window_days"] == v["baseline"]["window_days"]
        if v["status"] != "insufficient":
            assert b.status_of(v["latest"]["value"]) == v["status"], key
            judged += 1
    assert judged >= 8
    # the synthetic last night breathes faster: high for you, through the service too
    assert baselines.judge(c, "resp_rate_night")["status"] == "high"
    assert baselines.baseline(c, "bio_resp_rate_night")["median"] == \
        baselines.baseline(c, "resp_rate_night")["median"]


def test_a_metric_baseline_is_the_trends_band():
    c = _db(nights=60, seed=1)
    t = trends.build(c, days=30, today=TODAY)["metrics"]
    for key in ("sleep_min", "deep_min", "hrv", "hr_nadir", "awakenings_per_h", "daylight_min"):
        band, b = t[key]["baseline"], baselines.baseline(c, key, on=TODAY)
        assert b["n"] == band["n"] and b["window_days"] == band["days"]
        assert b["median"] == pytest.approx(band["median"], abs=0.06)
        assert b["band_low"] == pytest.approx(band["low"], abs=0.06)      # Trends draws +/- 1 SD
        assert b["band_high"] == pytest.approx(band["high"], abs=0.06)
        assert b["low"] == pytest.approx(b["median"] - 2 * b["spread"])   # the usual range
        assert b.status_of(b["median"]) == "normal"
        assert b.status_of(b["high"] + 1e-6) == "high" and b.status_of(b["low"] - 1e-6) == "low"
    # the day being judged is never in its own baseline
    on = TODAY - timedelta(days=5)
    b = baselines.baseline(c, "deep_min", on=on)
    assert b["n"] == 55 and b["on"] == on.isoformat()


def test_a_values_baseline_is_the_old_morning_rule():
    def old_z(value, base):
        if value is None or len(base) < 7:
            return None
        med = statistics.median(base)
        mad = statistics.median([abs(b - med) for b in base]) * 1.4826
        sd = mad if mad > 1e-9 else (statistics.pstdev(base) or None)
        return None if not sd else (value - med) / sd

    def old_delta(value, base):
        return None if value is None or len(base) < 7 else value - statistics.median(base)

    rnd = random.Random(5)
    cases = [[rnd.gauss(50, 6) for _ in range(n)] for n in (0, 3, 6, 7, 12, 28)]
    cases += [[55.0] * 10, [55.0] * 9 + [60.0], [1.0, 2.0] * 5]
    for base in cases:
        for value in (None, 40.0, 55.0, 71.5):
            assert morning._z(value, base) == pytest.approx(old_z(value, base)) \
                if old_z(value, base) is not None else morning._z(value, base) is None
            assert morning._delta(value, base) == old_delta(value, base)


def test_a_unknown_or_empty_is_insufficient_and_never_raises():
    c = _db()
    for key in ("no_such_key", "deep_min", "resp_rate_night", ""):
        b = baselines.baseline(c, key)
        assert b["n"] == 0 and b.status_of(5.0) == "insufficient" and b.z_of(5.0) is None
    assert baselines.of_values([1, 2, 3]).status_of(2) == "insufficient"      # fewer than 7
    assert baselines.kind_of("waso_min") == "metric" and baselines.kind_of("vo2max") == "biomarker"
    assert baselines.meta("hr_nadir")["better"] == -1 and baselines.meta("nope") is None


# ============================================================ B. the outcome vector + score
def _one_night(c, nd=LAST, **over):
    """One fully specified night after 20 ordinary ones."""
    synthetic.fill(c, TODAY - timedelta(days=1), nights=20, seed=2)
    v = {"deep": 80.0, "rem": 90.0, "total": 420.0, "eff": 0.90, "waso": 30.0, "wakes": 7,
         "hr": 52.0, "hrv": 55.0, "latency": 20.0, "rating": 8.0, **over}
    c.execute("INSERT OR REPLACE INTO night_reference (date, deep_min, rem_min, light_min, "
              "total_sleep_min, sleep_efficiency, waso_min, wake_events, hr_min, hrv_mean, "
              "resp_mean, recovery_score, source, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (nd, v["deep"], v["rem"], 230.0, v["total"], v["eff"], v["waso"], v["wakes"],
               v["hr"], v["hrv"], 14.0, 60.0, "apple", ""))
    c.execute("INSERT OR REPLACE INTO nightly_summaries (date, bedtime, sleep_onset_latency_min) "
              "VALUES (?,?,?)", (nd, f"{nd}T23:10:00", v["latency"]))
    c.execute("INSERT OR REPLACE INTO context (date, alcohol, subjective_quality) VALUES (?,?,?)",
              (nd, 0, v["rating"]))
    c.commit()


def test_b_outcome_vector_and_score_are_the_documented_arithmetic():
    c = _db()
    _one_night(c)
    _bio(c, "cpc_hfc_fraction", [0.35])
    _bio(c, "nadir_timing", [0.7])
    o = outcomes.night_outcomes(c, LAST)
    v = o["vector"]
    assert v["awakenings_per_h"] == 1.0 and v["waso_min"] == 30.0 and v["efficiency"] == 90.0
    assert v["stable_sleep_frac"] == 0.35 and v["hr_nadir_timing"] == 0.7
    assert v["onset_latency_min"] == 20.0 and v["rating"] == 8.0 and v["sleep_min"] == 420.0
    comp = o["components"]
    assert comp["awakenings_per_h"]["score"] == 0.5            # 0/h -> 1, 2/h -> 0
    assert comp["waso_min"]["score"] == 0.75                   # 10 -> 1, 90 -> 0
    assert comp["efficiency"]["score"] == 0.8                  # 95 -> 1, 70 -> 0
    assert comp["stable_sleep_frac"]["score"] == 0.5           # 0.6 -> 1, 0.1 -> 0
    assert comp["hr_nadir_timing"]["score"] == 0.5             # 0.5 -> 1, 0.9 -> 0
    assert comp["onset_latency_min"]["score"] == 0.8           # 10 -> 1, 60 -> 0
    assert comp["rating"]["score"] == 0.8 and comp["sleep_min"]["score"] == 0.8
    assert comp["deep_min"]["score"] == 1.0 and comp["rem_min"]["score"] == pytest.approx(0.833, abs=1e-3)
    # the two "against your baseline" components come from the 20 nights before
    assert 0.0 <= comp["hr_nadir"]["score"] <= 1.0 and 0.0 <= comp["hrv"]["score"] <= 1.0
    w = sum(x["weight"] for x in comp.values())
    assert o["score"] == pytest.approx(100 * sum(x["weight"] * x["score"] for x in comp.values()) / w,
                                       abs=0.06)
    assert o["coverage"]["quality"] == "good" and o["usable"] and o["weights"] == "default"
    # stated weights: sum to 1; stage minutes carry LOW weight
    assert sum(outcomes.WEIGHTS.values()) == pytest.approx(1.0)
    assert sum(outcomes.THERMAL_WEIGHTS.values()) == pytest.approx(1.0)
    assert outcomes.WEIGHTS["deep_min"] + outcomes.WEIGHTS["rem_min"] <= 0.05
    assert not {"deep_min", "rem_min", "onset_latency_min", "sleep_min"} & set(outcomes.THERMAL_WEIGHTS)
    assert {d["key"] for d in outcomes.describe()} == set(outcomes.COMPONENTS)


def test_b_a_better_night_scores_higher_and_stages_barely_move_it():
    def score(**over):
        c = _db()
        _one_night(c, **over)
        return outcomes.night_outcomes(c, LAST)["score"]
    base = score()
    assert score(waso=10.0, wakes=1) > base + 10                # continuity dominates
    assert score(waso=85.0, wakes=13) < base - 10
    assert abs(score(deep=20.0, rem=40.0) - base) <= 4.5         # weak stage labels: low weight
    assert score(rating=2.0) < base


def test_b_score_needs_two_continuity_components_and_coverage_gates_use():
    c = _db()
    # a night known only by its HRV and duration (no awakenings / time awake / efficiency)
    c.execute("INSERT INTO night_reference (date, total_sleep_min, hrv_mean, source, updated) "
              "VALUES (?,?,?,?,?)", (LAST, 420.0, 50.0, "apple", ""))
    c.commit()
    o = outcomes.night_outcomes(c, LAST)
    assert o["score"] is None and o["usable"] is False
    assert o["coverage"]["quality"] == "low" and "waso_min" in o["coverage"]["missing"]
    # nothing known at all: an empty vector, never an error
    e = outcomes.night_outcomes(c, "2020-01-01")
    assert e["score"] is None and not e["usable"] and all(v is None for v in e["vector"].values())


def test_b_our_own_stager_is_trusted_by_how_much_of_the_night_was_covered():
    def night(signal):
        c = _db()
        c.execute("INSERT INTO nightly_summaries (date, total_sleep_min, sleep_efficiency, "
                  "wake_events, waso_min, avg_hrv) VALUES (?,?,?,?,?,?)",
                  (LAST, 420.0, 0.9, 3, 25.0, 50.0))
        c.commit()
        return outcomes.night_outcomes(c, LAST, coverage_fn=lambda conn, nd: signal)
    full, thin = night(0.95), night(0.3)
    assert full["coverage"]["core_source"] == "ours" and full["score"] == thin["score"]
    assert full["usable"] and full["coverage"]["signal"] == 0.95
    assert not thin["usable"] and thin["coverage"]["quality"] == "low"       # below 0.5
    assert thin["coverage"]["score"] < 0.5 <= full["coverage"]["score"]
    # unknown signal coverage: a middling trust, still judged
    assert night(None)["coverage"]["reliability"] == 0.7


def test_b_records_rank_by_the_night_score_and_skip_unjudged_nights():
    c = _db(nights=40, seed=4)
    worst, best = (TODAY - timedelta(days=9)).isoformat(), (TODAY - timedelta(days=4)).isoformat()
    c.execute("UPDATE night_reference SET waso_min = 120, wake_events = 14, sleep_efficiency = 0.7 "
              "WHERE date = ?", (worst,))
    c.execute("UPDATE night_reference SET waso_min = 2, wake_events = 0, sleep_efficiency = 0.97, "
              "hrv_mean = 80, hr_min = 44, total_sleep_min = 470 WHERE date = ?", (best,))
    c.execute("UPDATE context SET subjective_quality = 10 WHERE date = ?", (best,))
    c.execute("UPDATE nightly_summaries SET sleep_onset_latency_min = 8 WHERE date = ?", (best,))
    c.commit()
    out = records.build(c, today=TODAY)
    assert out["ranked_by"] == "night_score"
    assert out["best_nights"][0]["date"] == best and out["worst_nights"][0]["date"] == worst
    assert out["best_nights"][0]["night_score"] > out["worst_nights"][0]["night_score"]
    assert "score" in out["best_nights"][0]                    # the composite z stays
    # the switch: back to the composite z
    tunables.update(c, {"outcomes_for_records": False})
    assert records.build(c, today=TODAY)["ranked_by"] == "composite_z"


def test_b_reports_carry_the_night_score():
    from sleepctl.learning import monthly_report, weekly_review
    c = _db(nights=60, seed=6)
    wk = weekly_review.build(c, TODAY)
    ns = wk["night_score"]
    assert ns["nights"] == 7 and ns["nights_before"] == 28 and ns["before"] is not None
    assert ns["best_night"]["score"] >= ns["now"] >= ns["worst_night"]["score"]
    assert wk["suggestion"]["why"]
    mo = monthly_report.build(c, TODAY)
    assert mo["night_score"]["nights"] == 30 and mo["night_score"]["change"] is not None
    assert {t["key"] for t in mo["trends"]} >= {"sleep_min", "hrv"}
    tunables.update(c, {"outcomes_for_reports": False})
    assert weekly_review.build(c, TODAY)["night_score"] is None
    assert monthly_report.build(c, TODAY)["night_score"] is None


def test_b_experiments_are_scored_with_the_night_score():
    c = _db(nights=30, seed=7)
    repo = _repo(c)
    exp = ex.create_experiment(repo, dict(et.template("caffeine_cutoff"), min_nights_per_arm=3,
                                          washout_nights=1))
    start = TODAY - timedelta(days=16)
    for k in range(16):
        nd = (start + timedelta(days=k)).isoformat()
        arm = ex.assign_arm(repo, exp["id"], nd)
        if arm == "b":          # the noon cutoff: far less time awake
            c.execute("UPDATE night_reference SET waso_min = 3, wake_events = 0 WHERE date = ?", (nd,))
        elif arm == "a":
            c.execute("UPDATE night_reference SET waso_min = 60, wake_events = 6 WHERE date = ?", (nd,))
    c.commit()
    res = ex.analyze_experiment(repo, exp["id"])
    assert res["metric"] == "wake_events" and res["winner"] == "last caffeine by 12:00"
    ns = res["night_score"]
    assert ns["n_cycles"] == 2 and ns["diff"] > 10 and ns["decided"] and ns["better"] == "treatment"
    # the generic template is judged ON the night score
    gen = ex.create_experiment(repo, dict(et.template("change_alcohol"), min_nights_per_arm=3,
                                          washout_nights=1))
    assert gen["metric"] == "night_score" and gen["variable"] == "factor:alcohol"
    tunables.update(c, {"outcomes_for_experiments": False})
    assert "night_score" not in ex.analyze_experiment(repo, exp["id"])


def test_b_the_standing_programme_judges_new_experiments_on_the_night_score_when_it_can():
    from sleepctl.learning import auto_experiments as ae
    today = datetime.now().date()
    c = schema.connect(":memory:")
    synthetic.tables(c)
    repo = _repo(c)
    assert ae.metric(repo) == "recovery_score"                  # no scored nights: as before
    synthetic.fill(c, today, nights=20, seed=5)
    assert ae.metric(repo) == "night_score"
    assert ae._spec(ae.PROGRAM[0], ae.metric(repo))["metric"] == "night_score"
    assert ae._spec(ae.PROGRAM[0])["metric"] == "recovery_score"
    tunables.update(c, {"outcomes_for_experiments": False})
    assert ae.metric(repo) == "recovery_score"


# ============================================================ Autopilot's reward
def _ap_rows(nd, early=1.0, middle=2.0, late=1.0, mw_late=0):
    return [(nd, "early", -0.5, "mild", 3.0, early, 0, 0, "apple", 0, 1.0, ""),
            (nd, "middle", 0.0, "mild", 2.0, middle, 0, 0, "apple", 0, 1.0, ""),
            (nd, "late", 1.0, "mild", 3.0, late, mw_late, 0, "apple", 0, 1.0, "")]


def _ap_store(c, rows):
    from sleepctl.learning import autopilot as ap
    ap.ensure_schema(c)
    for r in rows:
        c.execute("INSERT OR REPLACE INTO autopilot_nights (night_date, phase, offset_f, context, "
                  "hours, awakenings, manual_warmer, manual_cooler, source, explored, weight, "
                  "scored_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", r)
    c.commit()


def test_reward_uses_the_night_score_in_the_learners_own_unit():
    c = _db(nights=30, seed=8)
    c.execute("UPDATE night_reference SET waso_min = 110, wake_events = 12, sleep_efficiency = 0.72 "
              "WHERE date = ?", (LAST,))
    c.commit()
    rows = _ap_rows(LAST)
    _ap_store(c, rows)
    lines = []
    dec = reward.apply(c, LAST, rows, log=lines.append)
    assert dec["used"] == "outcome" and dec["old_events"] == 4.0
    assert reward.RATIO_BOUNDS[0] <= dec["ratio"] <= reward.RATIO_BOUNDS[1] and dec["ratio"] > 1.2
    # the night's total = ratio x the usual rate x hours (no logged nights yet: 0.5 /h)
    assert dec["new_events"] == pytest.approx(dec["ratio"] * 0.5 * 8.0, abs=0.03)
    stored = dict(c.execute("SELECT phase, awakenings FROM autopilot_nights WHERE night_date = ?",
                            (LAST,)).fetchall())
    assert stored["middle"] == dec["phases"]["middle"]["new"]
    assert stored["middle"] > stored["early"] == stored["late"]      # shared by where they were
    # offsets, hours, context and the manual flags are untouched: only the reward moved
    assert c.execute("SELECT offset_f, hours FROM autopilot_nights WHERE night_date = ? AND "
                     "phase = 'late'", (LAST,)).fetchone()[:] == (1.0, 3.0)
    # one log line per night, naming the reward used and the old one beside it
    assert len(lines) == 1 and "night-outcome score used" in lines[0] and "0.50/h" in lines[0]
    reward.apply(c, LAST, rows, log=lines.append)
    assert len(lines) == 1                                         # the same decision: not again
    cmp_ = reward.comparison(c)
    assert cmp_["by_reward"] == {"outcome": 1} and cmp_["nights"][0]["old_per_h"] == 0.5
    assert cmp_["nights"][0]["new_per_h"] > 0.5 and cmp_["enabled"] is True


def test_reward_falls_back_to_awakenings_when_the_score_is_unavailable():
    # (a) no outcome data for the night  (b) too few reference nights  (c) the switch off
    c = _db()
    rows = _ap_rows(LAST)
    _ap_store(c, rows)
    lines = []
    assert reward.apply(c, LAST, rows, log=lines.append)["used"] == "awakenings"
    assert "awakenings used (no outcome score" in lines[0]
    c = _db(nights=3, seed=1)
    _ap_store(c, rows)
    d = reward.apply(c, LAST, rows, log=None)
    assert d["used"] == "awakenings" and "reference" in d["reason"] and d["score"] is not None
    c = _db(nights=30, seed=8)
    tunables.update(c, {"outcomes_for_autopilot": False})
    _ap_store(c, rows)
    d = reward.apply(c, LAST, rows, log=None)
    assert d["used"] == "awakenings" and d["new_events"] == d["old_events"] == 4.0
    assert dict(c.execute("SELECT phase, awakenings FROM autopilot_nights").fetchall()) == \
        {"early": 1.0, "middle": 2.0, "late": 1.0}


def test_reward_does_not_learn_from_a_poorly_covered_night_but_keeps_a_hand_on_the_dial(monkeypatch):
    # our own stager's night, with the Watch and phone covering a fifth of it
    monkeypatch.setattr(outcomes, "signal_coverage", lambda conn, nd: 0.2)
    c = _db(nights=30, seed=8)
    c.execute("DELETE FROM night_reference WHERE date = ?", (LAST,))
    c.execute("DELETE FROM nightly_summaries WHERE date = ?", (LAST,))
    c.execute("INSERT INTO nightly_summaries (date, total_sleep_min, sleep_efficiency, "
              "wake_events, waso_min) VALUES (?,?,?,?,?)", (LAST, 400.0, 0.85, 4, 40.0))
    c.commit()
    assert outcomes.night_outcomes(c, LAST, weights=outcomes.THERMAL_WEIGHTS)["usable"] is False
    rows = _ap_rows(LAST, mw_late=1)             # turned the bed warmer in the late phase
    _ap_store(c, rows)
    lines = []
    dec = reward.apply(c, LAST, rows, log=lines.append)
    assert dec["used"] == "none" and sorted(dec["drop"]) == ["early", "middle"]
    left = c.execute("SELECT phase, awakenings, manual_warmer, hours FROM autopilot_nights "
                     "WHERE night_date = ?", (LAST,)).fetchall()
    assert [tuple(r) for r in left] == [("late", 1.5, 1, 3.0)]     # neutral outcome, dial kept
    assert "not learned from" in lines[0] and "coverage" in lines[0]
    assert reward.comparison(c)["nights"][0]["new_per_h"] is None


def test_reward_runs_inside_autopilot_update_and_leaves_its_bounds_alone(monkeypatch):
    from sleepctl.learning import autopilot as ap
    today = datetime.now().date()
    nd = (today - timedelta(days=1)).isoformat()
    c = schema.connect(":memory:")
    synthetic.fill(c, today, nights=30, seed=8)
    c.execute("UPDATE night_reference SET waso_min = 110, wake_events = 12 WHERE date = ?", (nd,))
    c.execute("INSERT INTO settings_kv VALUES ('autopilot_plans', ?)",
              (json.dumps({nd: {"offsets": {"early": -0.5, "middle": 0.0, "late": 1.0},
                                "explore_phase": None, "context": "mild"}}),))
    c.commit()

    def fake_score(conn, night_date, plan_rec, lag_min=None):
        rows = _ap_rows(night_date)
        _ap_store(conn, rows)
        return rows
    monkeypatch.setattr(ap, "score_night", fake_score)
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a))))
    state = ap.update(c)
    assert state["scored"] == [nd] and state["reward"] == {nd: "outcome"}
    assert sum("autopilot reward " + nd in p for p in printed) == 1
    total = c.execute("SELECT SUM(awakenings) FROM autopilot_nights").fetchone()[0]
    assert total > 4.0                                   # a poor night weighs more than its 4
    # the learner's own bounds: tonight's offsets stay on the ladder, at most one phase
    # explores, and by no more than its step (half a degree colder, one warmer)
    for k in range(6):
        p = ap.plan(c, (today + timedelta(days=k)).isoformat(), room_temp_f=68.0)
        assert set(p["offsets"]) == set(ap.PHASES)
        assert all(o in ap.LADDER for o in p["offsets"].values())
        moved = [ph for ph in ap.PHASES if p["offsets"][ph] != p["best"][ph]]
        assert len(moved) <= 1
        for ph in moved:
            step = p["offsets"][ph] - p["best"][ph]
            assert -ap.EXPLORE_STEP_COLD_F <= step <= ap.EXPLORE_STEP_F
    # a failure in the reward leaves the awakening reward in place
    monkeypatch.setattr(reward, "apply", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert ap.update(c)["reward"] == {nd: "awakenings"}
    assert c.execute("SELECT SUM(awakenings) FROM autopilot_nights").fetchone()[0] == 4.0


# ============================================================ C. the evidence gate
def test_c_confirmed_refuted_unknown():
    conf = _db(nights=70, seed=3, effect={"deep": 35})
    v = evidence.confirmed(conf, "alcohol", today=TODAY, use_cache=False)
    assert v["confirmed"] and v["status"] == "confirmed" and v["outcome"] == "deep_min"
    assert v["ci"][1] < 0 and -45 < v["effect"] < -25 and v["n"] == 70
    assert "On nights you drank" in v["reason"]
    assert evidence.confirmed(conf, "alcohol", "hrv", today=TODAY, use_cache=False)["confirmed"] is False

    ref = _db(nights=64, alcohol="alternate", noise=False)
    v = evidence.confirmed(ref, "alcohol", today=TODAY, use_cache=False)
    assert not v["confirmed"] and v["status"] == "refuted" and "No effect for you" in v["reason"]
    assert v["ci"][0] <= 0 <= v["ci"][1] and v["n"] == 64

    few = _db(nights=8, seed=1)
    v = evidence.confirmed(few, "alcohol", today=TODAY, use_cache=False)
    assert v["status"] == "unknown" and not v["confirmed"] and "Still learning" in v["reason"]
    # noisy data with too few nights a side to rule an effect out stays unknown, not refuted
    small = _db(nights=24, alcohol="alternate", seed=9)
    assert evidence.confirmed(small, "alcohol", today=TODAY, use_cache=False)["status"] in (
        "unknown", "confirmed")
    assert evidence.confirmed(few, "no_such_factor", today=TODAY, use_cache=False)["status"] == "unknown"


def test_c_no_effect_also_needs_the_night_score_to_agree():
    # alcohol changes ONLY how rested you feel: none of the drivers outcomes moves, but the
    # night score (which carries the rating) does, so it is not "no effect for you"
    c = _db(nights=64, alcohol="alternate", noise=False, effect={"rested": 5.0})
    v = evidence.confirmed(c, "alcohol", today=TODAY, use_cache=False)
    assert v["status"] == "unknown" and v["night_score"]["diff"] < 0
    assert evidence.gate(c, "alcohol", NOW, use_cache=False)["allowed"] is True


def test_c_gate_decisions_and_why():
    conf = _db(nights=70, seed=3, effect={"deep": 35})
    g = evidence.gate(conf, "alcohol", NOW, use_cache=False)
    assert g["allowed"] and g["decision"] == "confirmed" and not g["gentle"]
    assert "deep sleep was 35 min lower" in g["why"] and g["evidence"]["n"] == 70

    ref = _db(nights=64, alcohol="alternate", noise=False)
    g = evidence.gate(ref, "alcohol", NOW, use_cache=False)
    assert not g["allowed"] and g["decision"] == "refuted" and "No effect for you" in g["why"]
    # ... until the gate is switched off
    tunables.update(ref, {"evidence_gate": False})
    assert evidence.gate(ref, "alcohol", NOW, use_cache=False)["decision"] == "off"

    unk = _db(nights=8, seed=1)
    g = evidence.gate(unk, "daylight", NOW, use_cache=False)
    assert g["allowed"] and g["gentle"] and g["decision"] == "gentle" and "Still learning" in g["why"]
    # a gentle default is rate-limited once it has actually been sent
    assert evidence.gate(unk, "daylight", NOW + timedelta(hours=1), use_cache=False)["allowed"]
    evidence.sent(unk, "daylight", NOW)
    g = evidence.gate(unk, "daylight", NOW + timedelta(days=1), use_cache=False)
    assert not g["allowed"] and g["decision"] == "rate_limited" and g["next_gentle"]
    assert evidence.gate(unk, "daylight", NOW + timedelta(days=3, minutes=1), use_cache=False)["allowed"]
    assert evidence.gate(unk, "alcohol", NOW + timedelta(days=1), use_cache=False)["allowed"]  # per kind
    # safety / logistics are never gated
    for kind in ("air", "illness", "alarm", "bed_alert", "nap", "something_else"):
        g = evidence.gate(ref, kind, NOW, use_cache=False)
        assert g["allowed"] and g["decision"] == "exempt"


def test_c_snapshot_is_counts_only():
    c = _db(nights=70, seed=3, effect={"deep": 35})
    evidence.gate(c, "alcohol", NOW, use_cache=False)
    evidence.gate(c, "alcohol", NOW + timedelta(minutes=1), use_cache=False)   # same day: once
    evidence.gate(c, "daylight", NOW, use_cache=False)
    evidence.gate(c, "air", NOW, use_cache=False)
    evidence.gate(c, "caffeine", NOW, record=False, use_cache=False)           # asking: not counted
    snap = evidence.snapshot(c)
    assert snap == {"decisions": 3, "by_decision": {"confirmed": 1, "gentle": 1, "exempt": 1},
                    "experiment_verdicts": 0}
    assert "alcohol" not in json.dumps(snap)


# ============================================================ D. the feed
def _it(i, importance=0.5, actionability=0.5, confidence="medium", **kw):
    return feed.item(i, kw.pop("kind", "finding"), kw.pop("title", f"title {i}"), "body", "why",
                     kw.pop("source", "test"), importance=importance,
                     actionability=actionability, confidence=confidence, **kw)


def test_d_priority_is_the_product_and_orders_the_feed():
    items = [_it("a", 0.8, 0.5, "high"), _it("b", 1.0, 1.0, "low"), _it("c", 0.4, 0.5, "medium")]
    ranked = feed.rank(items, {}, NOW, cap=10)
    assert [(i["id"], i["priority"]) for i in ranked] == [("b", 0.5), ("a", 0.4), ("c", 0.15)]
    # novelty: the same content three days later has faded, a changed one is new again
    seen = {"a": {"first_seen": (TODAY - timedelta(days=3)).isoformat(),
                  "signature": feed._sig("title a")}}
    old = feed.rank(items, seen, NOW, cap=10)
    assert next(i for i in old if i["id"] == "a")["priority"] == pytest.approx(0.4 * 0.64, abs=1e-3)
    seen["a"]["signature"] = "something-else"
    assert next(i for i in feed.rank(items, seen, NOW, cap=10) if i["id"] == "a")["priority"] == 0.4
    seen["a"] = {"first_seen": "2020-01-01", "signature": feed._sig("title a")}
    assert next(i for i in feed.rank(items, seen, NOW, cap=10) if i["id"] == "a")["priority"] == \
        pytest.approx(0.4 * feed.NOVELTY_FLOOR, abs=1e-3)


def test_d_dedupe_caps_and_alert_cover():
    items = [_it("bio.one", 0.9, subject="resp_rate_night", source="biomarkers"),
             _it("bio.two", 0.8, subject="hrv_stability", source="biomarkers"),
             _it("bio.three", 0.7, subject="nadir_hr", source="biomarkers"),
             _it("bio.four", 0.6, subject="spo2_min", source="biomarkers"),
             _it("dup.low", 0.2, subject="nadir_hr", source="other"),
             _it("ill", 0.5, kind="alert", subject="illness", source="illness",
                 covers=("resp_rate_night",))]
    ranked = feed.rank(items, {}, NOW, cap=10)
    ids = [i["id"] for i in ranked]
    assert "bio.one" not in ids                       # the alert already says it
    assert "dup.low" not in ids                       # one item per subject (the stronger one)
    assert sum(i["source"] == "biomarkers" for i in ranked) <= feed.PER_SOURCE["biomarkers"]
    assert len(feed.rank(items, {}, NOW, cap=2)) == 2 and feed.rank(items, {}, NOW, cap=0) == []


def test_d_feed_contract_dismissal_snooze_and_more():
    c = _db(nights=70, seed=3, effect={"deep": 35})
    repo = _repo(c)
    extra = feed.from_readiness({"call": "Easy day", "score": 48, "advice": "keep training light",
                                 "reasons": ["HRV below your usual"], "z": {"hrv": -1.6}}, TODAY)
    out = feed.build(repo, NOW, limit=2, extra=extra, use_cache=False)
    assert set(out) == {"generated", "items", "more"} and len(out["items"]) == 2 and out["more"] >= 1
    allowed = {"id", "kind", "title", "body", "why", "priority", "confidence", "source",
               "metric_key", "action", "evidence"}
    everything = feed.build(repo, NOW, limit=50, extra=extra, use_cache=False)["items"]
    for it in everything:
        assert set(it) <= allowed and {"id", "kind", "title", "body", "why", "priority",
                                       "confidence", "source"} <= set(it)
        assert it["kind"] in ("action", "finding", "alert", "info")
        assert it["confidence"] in ("high", "medium", "low") and 0.0 <= it["priority"] <= 1.0
        assert it["id"] == feed.clean_id(it["id"]) and it["why"]
        if "action" in it:
            assert set(it["action"]) == {"type", "label", "target"}
            assert it["action"]["type"] in ("open", "start_experiment", "log", "none")
        if "evidence" in it:
            assert set(it["evidence"]) == {"n", "sentence"}
    pr = [i["priority"] for i in everything]
    assert pr == sorted(pr, reverse=True) and len({i["id"] for i in everything}) == len(everything)
    assert len(everything) == 2 + out["more"]
    top = everything[0]["id"]
    assert top == f"readiness.{TODAY.isoformat()}"
    # snoozed: hidden for the days asked, then back
    assert feed.dismiss(c, top, snooze_days=2, now=NOW) == {"ok": True}
    ids = lambda when: [i["id"] for i in feed.build(repo, when, limit=50, extra=extra,   # noqa: E731
                                                    use_cache=False)["items"]]
    assert top not in ids(NOW) and top not in ids(NOW + timedelta(days=1))
    # (the readiness item is day-scoped; ask with the same item two days on)
    later = [dict(extra[0])]
    back = feed.build(repo, NOW + timedelta(days=2, minutes=1), limit=50, extra=later,
                      use_cache=False)["items"]
    assert top in [i["id"] for i in back]
    # dismissed: hidden until the content changes
    prop = "loop.propose.alcohol"
    assert prop in ids(NOW)
    feed.dismiss(c, prop, now=NOW)
    assert prop not in ids(NOW) and prop not in ids(NOW + timedelta(days=20))
    assert feed.snapshot(c)["dismissed"] >= 2 and set(feed.snapshot(c)["by_kind"]) <= set(feed.KINDS)


def test_d_publishers_biomarkers_setup_illness_and_cover():
    c = _db(nights=30, seed=2)
    _bio(c, "resp_rate_night", [14.0 + 0.05 * (i % 3) for i in range(14)] + [17.5])
    _bio(c, "hrv_night_rmssd", [50.0 + (i % 4) for i in range(14)] + [70.0])   # above: good side
    repo = _repo(c)
    items = feed.build(repo, NOW, limit=50, use_cache=False)["items"]
    by = {i["id"]: i for i in items}
    r = by["biomarker.resp_rate_night"]
    assert r["kind"] == "finding" and r["metric_key"] == "resp_rate_night"
    assert r["action"] == {"type": "open", "label": "Overnight respiratory rate",
                           "target": "biomarker:resp_rate_night"}
    assert by["biomarker.hrv_night_rmssd"]["kind"] == "info"            # the favourable side
    assert by["biomarker.hrv_night_rmssd"]["priority"] < r["priority"]
    # a setup gap: wrist temperature never arrived
    assert any(i["id"] == "setup.wrist_temp_deviation" and "Wear the Watch nightly" in i["title"]
               for i in items)
    # the illness alert covers the marker it already names
    ill = feed.from_illness({"level": "likely", "signals": ["breathing 17.5/min (usual 14.0)",
                                                            "wrist temperature +0.6°C"],
                             "tonight": {"text": "Tonight: an early night."}}, TODAY)
    items = feed.build(repo, NOW, limit=50, extra=ill, use_cache=False)["items"]
    ids = [i["id"] for i in items]
    assert items[0]["kind"] == "alert" and "biomarker.resp_rate_night" not in ids
    assert "biomarker.hrv_night_rmssd" not in ids                        # covered too
    assert feed.from_illness({"level": "clear"}, TODAY) == []


def test_d_now_is_one_thing_per_phase():
    r = {"call": "Ready", "score": 82, "advice": "a good day for a hard session"}
    plan = {"headline": "Push: you're recovered.", "actions": ["Hard session late morning.", "Bed 22:45."],
            "bedtime": {"target": "22:45", "wind_down": "21:45"}}
    morning_ = feed.now_view(datetime(2026, 6, 1, 8, 0), readiness=r, plan=plan)
    assert morning_["phase"] == "morning" and morning_["headline"].startswith("Ready")
    assert morning_["primary_action"] == {"type": "open", "label": "Today", "target": "today"}
    action = feed.public(_it("x", kind="action", title="Test it", action={"type": "start_experiment",
                                                                         "label": "Start", "target": "t"}))
    day = feed.now_view(datetime(2026, 6, 1, 14, 0), readiness=r, plan=plan, feed_items=[action])
    assert day["phase"] == "day" and day["headline"] == "Test it"
    assert day["primary_action"]["type"] == "start_experiment"
    assert feed.now_view(datetime(2026, 6, 1, 14, 0), plan=plan)["headline"] == "Hard session late morning."
    eve = feed.now_view(datetime(2026, 6, 1, 20, 0), plan=plan,
                        advice={"regularity_note": "Regularity 62/100."})
    assert eve["phase"] == "evening" and eve["headline"] == "In bed by 22:45"
    assert "Wind down from 21:45" in eve["detail"] and eve["primary_action"]["target"] == "bedtime"
    for when, session in ((datetime(2026, 6, 1, 23, 30), False), (datetime(2026, 6, 1, 3, 0), False),
                          (datetime(2026, 6, 1, 21, 0), True)):
        assert feed.now_view(when, session_running=session, readiness=r, plan=plan) == {
            "phase": "night", "headline": None, "detail": None, "primary_action": None}
    alert = feed.public(_it("ill", kind="alert", title="Your body may be fighting something"))
    assert feed.now_view(datetime(2026, 6, 1, 8, 0), readiness=r, feed_items=[alert])["headline"] == \
        "Your body may be fighting something"


# ============================================================ E. the closed loop
def _run_experiment(c, repo, exp, good_arm):
    """Assign 16 nights; nights on ``good_arm`` (or neither: None) get far less time awake."""
    start = TODAY - timedelta(days=18)
    for k in range(16):
        nd = (start + timedelta(days=k)).isoformat()
        arm = ex.assign_arm(repo, exp["id"], nd)
        if good_arm and arm in ("a", "b"):
            good = arm == good_arm
            c.execute("UPDATE night_reference SET waso_min = ?, wake_events = ?, "
                      "sleep_efficiency = ? WHERE date = ?",
                      (4 if good else 70, 0 if good else 7, 0.96 if good else 0.8, nd))
    c.commit()


def test_e_strongest_driver_becomes_an_experiment_and_its_result_feeds_back():
    c = _db(nights=70, seed=3, effect={"deep": 35})
    repo = _repo(c)
    p = loop.proposal(repo, NOW, use_cache=False)
    assert p["factor"] == "alcohol" and p["template"] == "change_alcohol" and p["days"] == 14
    assert "deep sleep" in p["sentence"]
    item = next(i for i in feed.build(repo, NOW, limit=50, use_cache=False)["items"]
                if i["id"] == "loop.propose.alcohol")
    assert item["kind"] == "action" and item["action"] == {
        "type": "start_experiment", "label": "Start the 2-week test", "target": "change_alcohol"}
    assert item["evidence"]["n"] == 70
    # one tap: POST /experiments/from-template with the action's target
    exp = et.create_from_template(repo, item["action"]["target"], period=3, washout=1)
    assert exp["metric"] == "night_score"
    assert loop.proposal(repo, NOW, use_cache=False) is None            # one experiment at a time
    running = [i for i in feed.build(repo, NOW, limit=50, use_cache=False)["items"]
               if i["source"] == "experiments"]
    assert [i["id"] for i in running] == [f"experiment.running.{exp['id']}"]
    _run_experiment(c, repo, exp, good_arm="b")
    events = loop.tick(repo, NOW)
    kinds = [e["event"] for e in events]
    assert kinds == ["completed", "published", "evidence"]
    assert ex.get_experiment(repo, exp["id"])["status"] == "complete"
    v = evidence.confirmed(c, "alcohol", today=TODAY, use_cache=False)
    assert v["confirmed"] and v["source"] == "experiment" and v["effect"] > 10
    assert "no alcohol within 3 hours of bed" in v["reason"] and v["ci"][0] > 0
    res = next(i for i in feed.build(repo, NOW, limit=50, use_cache=False)["items"]
               if i["id"] == f"experiment.result.{exp['id']}")
    assert res["kind"] == "finding" and "found a difference" in res["title"]
    assert loop.tick(repo, NOW) == []                                   # published once
    assert loop.proposal(repo, NOW, use_cache=False) is None            # tested: not re-proposed
    assert loop.snapshot(c) == {"results": 1, "by_verdict": {"confirmed": 1}, "bound": 0,
                                "proposal_open": False}


def test_e_an_experiment_that_finds_nothing_refutes_and_silences_the_nudge():
    c = _db(nights=70, seed=3, effect={"deep": 35})
    repo = _repo(c)
    assert evidence.gate(c, "alcohol", NOW, use_cache=False)["decision"] == "confirmed"
    loop.proposal(repo, NOW, use_cache=False)
    exp = et.create_from_template(repo, "change_alcohol", period=3, washout=1)
    start = TODAY - timedelta(days=18)
    for k in range(16):                    # identical nights on both arms: no difference
        nd = (start + timedelta(days=k)).isoformat()
        ex.assign_arm(repo, exp["id"], nd)
        c.execute("UPDATE night_reference SET waso_min = 20, wake_events = 2, sleep_efficiency = 0.9, "
                  "deep_min = 90, rem_min = 95, total_sleep_min = 430, hr_min = 52, hrv_mean = 55 "
                  "WHERE date = ?", (nd,))
        c.execute("UPDATE context SET subjective_quality = 7 WHERE date = ?", (nd,))
        c.execute("UPDATE nightly_summaries SET sleep_onset_latency_min = 15 WHERE date = ?", (nd,))
    c.commit()
    assert [e["event"] for e in loop.tick(repo, NOW)] == ["completed", "published", "evidence"]
    v = evidence.confirmed(c, "alcohol", today=TODAY, use_cache=False)
    assert v["status"] == "refuted" and v["source"] == "experiment" and "no difference" in v["reason"]
    g = evidence.gate(c, "alcohol", NOW, use_cache=False)
    assert not g["allowed"] and g["decision"] == "refuted"


def test_e_curated_templates_bind_and_temperature_is_never_proposed():
    assert loop.template_for("caffeine_mg") == "caffeine_cutoff"
    assert loop.template_for("irregular_bedtime") == "anchor_bedtime"
    assert loop.template_for("late_meal") == "change_late_meal"
    for f in ("room_temp_f", "bed_temp_f"):
        assert loop.template_for(f) is None
    with pytest.raises(KeyError):
        et.template("change_bed_temp_f")
    analysis = {"findings": [{"factor": "bed_temp_f", "d": -3.0, "factor_label": "Bed"},
                             {"factor": "caffeine_mg", "d": -0.9, "factor_label": "Caffeine dose",
                              "sentence": "s", "n_with": 20, "n_without": 20}]}
    c = _db(nights=10, seed=1)
    repo = _repo(c)
    p = loop.proposal(repo, NOW, analysis=analysis)
    assert p["factor"] == "caffeine_mg" and p["template"] == "caffeine_cutoff"
    exp = et.create_from_template(repo, "caffeine_cutoff", period=3, washout=1)
    assert loop.tick(repo, NOW) == [{"event": "bound", "exp_id": exp["id"], "factor": "caffeine_mg"}]
    assert loop.running(repo)["factor"] == "caffeine_mg"
    tunables.update(c, {"loop_propose": False})
    ex.stop_experiment(repo, exp["id"], complete=False)
    assert loop.proposal(repo, NOW, analysis=analysis) is None


# ============================================================ F. module wiring
def _vitals(c, today, days=20, hrv_last=None, rhr_last=None):
    """Apple Health nightly HRV + resting HR for the morning readiness."""
    from datetime import timezone
    for k in range(days, 0, -1):
        night = datetime.combine(today - timedelta(days=k), datetime.min.time()) + timedelta(hours=26)
        last = k == 1
        for metric, v in (("heart_rate_variability", hrv_last if last and hrv_last else 50.0 + k % 3),
                          ("resting_heart_rate", rhr_last if last and rhr_last else 55.0 + k % 2)):
            c.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
                      "VALUES (?,?,?,?,?)", (night.astimezone(timezone.utc).isoformat(), metric, v,
                                             "{}", ""))
    c.commit()


def test_f_readiness_is_unchanged_without_biomarkers_and_names_the_markers_that_moved_it():
    c = _db()
    _vitals(c, TODAY)
    plain = morning.readiness(c, TODAY)
    by = {d["key"]: d for d in plain["drivers"]}
    # HRV and resting HR: the Apple Health path the score has always used, said as such
    assert by["hrv_night_rmssd"]["via"] == by["resting_hr"]["via"] == "apple_health"
    assert by["hrv_night_rmssd"]["status"] == "normal" and not by["hrv_night_rmssd"]["moved"]
    for k in ("hrv_stability", "nadir_timing", "resp_rate_night", "wrist_temp_deviation"):
        assert by[k]["status"] == "insufficient" and not by[k]["moved"] and by[k]["points"] == 0
    assert plain["illness_supporting"] == [] and plain["score"] is not None
    # ... and with no Health vitals either, every marker is insufficient and nothing moves
    bare = morning.readiness(_db(), TODAY)
    assert [d["status"] for d in bare["drivers"]] == ["insufficient"] * 6
    assert all(not d["moved"] and d["points"] == 0 for d in bare["drivers"])
    # the same morning with markers off their baseline
    _bio(c, "hrv_stability", [6.0 + 0.2 * (i % 3) for i in range(14)] + [14.0])
    _bio(c, "nadir_timing", [0.45 + 0.01 * (i % 3) for i in range(14)] + [0.85])
    _bio(c, "resp_rate_night", [14.0 + 0.05 * (i % 3) for i in range(14)] + [14.05])   # normal
    r = morning.readiness(c, TODAY)
    by = {d["key"]: d for d in r["drivers"]}
    assert by["hrv_stability"]["moved"] and by["hrv_stability"]["status"] == "high"
    assert by["nadir_timing"]["moved"] and by["nadir_timing"]["points"] == -3.0
    assert by["resp_rate_night"]["status"] == "normal" and not by["resp_rate_night"]["moved"]
    assert r["score"] == plain["score"] - 7
    assert "heart rate reached its low late in the night" in r["reasons"]
    # same shape as before, plus the new keys
    assert set(plain) | {"drivers", "illness_supporting"} == set(r)
    from sleepctl.learning import day_plan
    p = day_plan.build(r, tonight={"in_bed_by": "22:45", "asleep_by": "23:00", "wake": "07:00"})
    assert [d["key"] for d in p["drivers"]] == ["hrv_stability", "nadir_timing"]
    assert len(p["markers"]) == 6 and p["call"] in ("PUSH", "MAINTAIN", "RECOVER")


def test_f_biomarker_fills_a_missing_apple_baseline():
    c = _db()
    _bio(c, "hrv_night_rmssd", [50.0 + (i % 3) for i in range(14)] + [30.0])
    r = morning.readiness(c, TODAY)
    d = next(x for x in r["drivers"] if x["key"] == "hrv_night_rmssd")
    assert r["z"]["hrv"] is None and d["filled"] and d["moved"] and d["points"] == -16.0
    assert r["score"] == 54 and "HRV below your usual" in r["reasons"] and r["call"] == "Easy day"


def test_f_illness_supporting_signals_never_trigger_alone():
    from sleepctl.learning import illness_watch as iw
    support = lambda c: (_bio(c, "breathing_disturbances", [3.0 + 0.1 * (i % 3) for i in range(14)] + [9.0]),   # noqa: E731
                         _bio(c, "deceleration_capacity", [8.0 + 0.2 * (i % 3) for i in range(14)] + [4.0]),
                         _bio(c, "hrv_stability", [6.0 + 0.2 * (i % 3) for i in range(14)] + [14.0]))
    c = _db()
    _vitals(c, TODAY)
    support(c)
    r = morning.readiness(c, TODAY)
    assert len(r["illness_supporting"]) == 3 and r["illness_signals"] == []
    assert r["illness_watch"] is False and iw.assess(r)["level"] == "clear"       # never alone
    # one primary signal (resting HR +8) with two supporting ones: now it counts
    c = _db()
    _vitals(c, TODAY, rhr_last=64.0)
    alone = morning.readiness(c, TODAY)
    assert alone["illness_signals"] == ["resting heart rate up"] and not alone["illness_watch"]
    support(c)
    r = morning.readiness(c, TODAY)
    assert r["illness_watch"] is True and "deceleration capacity below your usual" in r["illness_text"]
    a = iw.assess(r)
    assert a["level"] == "likely" and len(a["supporting"]) == 3 and a["count"] == 1


def test_f_tonight_advice_from_regularity_and_body_clock():
    c = _db()
    audit = {"tonight": {"in_bed_by": "21:30", "wake": "06:30"}, "onset_mean": "23:15",
             "latency_min": 15, "need_h": 8.0, "sri": 60.0}
    a = wiring.tonight_advice(c, audit, TODAY)
    # irregular: held within 30 min of the usual bed time (23:00), not 90 min early
    assert a["suggested_bed"] == "22:30" and a["advisory"] is True
    assert "Regularity 60/100" in a["regularity_note"] and "23:00" in a["regularity_note"]
    assert a["suggested_wake_window"] == {"from": "06:10", "to": "06:30"}
    # regular sleeper: the plan stands
    b = wiring.tonight_advice(c, dict(audit, sri=88.0), TODAY)
    assert b["suggested_bed"] == "21:30" and "steady schedule" in b["regularity_note"]
    # the body clock (melatonin onset 22:00 -> ready about 23:30) pulls an early plan later
    d = wiring.tonight_advice(c, dict(audit, sri=88.0), TODAY,
                              body_clock={"dlmo_clock": "22:00", "natural_wake_clock": "06:05"})
    assert d["suggested_bed"] == "22:45" and d["basis"]["phase_source"] == "circadian_model"
    assert "body clock" in d["regularity_note"]
    assert d["suggested_wake_window"] == {"from": "06:05", "to": "06:30"}
    # no model: the 24-h heart-rate rhythm's peak (15:30 -> mid-sleep 03:30) stands in
    _bio(c, "hr_acrophase", [15.5] * 5)
    _bio(c, "sleep_regularity", [91.0])
    e = wiring.tonight_advice(c, dict(audit, sri=None), TODAY)
    assert e["basis"]["phase_source"] == "hr_cosinor" and e["basis"]["body_clock_bed"] == "23:15"
    assert e["basis"]["sleep_regularity"] == 91.0 and e["suggested_bed"] == "22:30"
    # nothing known: nothing invented
    z = wiring.tonight_advice(_db(), None, TODAY)
    assert z["suggested_bed"] is None and z["regularity_note"] is None


def _health(c, when: datetime, metric, value):
    from datetime import timezone
    c.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
              "VALUES (?,?,?,?,?)", (when.astimezone(timezone.utc).isoformat(), metric, value, "{}", ""))
    c.commit()


def test_f_tonight_context_shape_activity_and_confirmed_only_suggestions():
    c = _db(nights=70, seed=3, effect={"deep": 35})
    night = datetime(2026, 6, 1, 22, 0)
    quiet = wiring.tonight_context(c, night, use_cache=False)
    assert set(quiet) == {"generated", "night", "advisory", "factors", "adjustments"}
    assert [f["factor"] for f in quiet["factors"]] == [
        "alcohol", "late_caffeine", "late_meal", "hard_evening_workout", "short_sleep",
        "illness_watch"]
    for f in quiet["factors"]:
        assert set(f) == {"factor", "label", "active_tonight", "detail", "confirmed_effect",
                          "evidence_status", "suggestion"}
        assert f["active_tonight"] is False
        # a suggestion ONLY for a confirmed effect
        assert (f["suggestion"] is not None) == (f["confirmed_effect"] is not None)
    alc = quiet["factors"][0]
    assert set(alc["confirmed_effect"]) == {"effect", "ci", "n", "outcome", "unit", "sentence", "source"}
    assert alc["confirmed_effect"]["n"] == 70 and alc["confirmed_effect"]["ci"][1] < 0
    assert alc["suggestion"] == {"protect_second_half": True, "no_explore": True}
    assert quiet["adjustments"] == {} and quiet["night"] == "2026-06-01"
    # tonight: a drink, a late coffee, a late meal, an evening workout, illness, debt
    _health(c, datetime(2026, 6, 1, 19, 30), "alcoholic_beverages", 2.0)
    _health(c, datetime(2026, 6, 1, 15, 0), "dietary_caffeine", 95.0)
    _health(c, datetime(2026, 6, 1, 19, 15), "workout_minutes", 45.0)
    c.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES (?,?,?,?,?,?)",
              (datetime(2026, 6, 1, 21, 20).isoformat(), "wellness", "info", "meal", "meal", "{}"))
    c.commit()
    busy = wiring.tonight_context(c, night, debt_h=3.5, illness_level="likely", use_cache=False)
    assert all(f["active_tonight"] for f in busy["factors"])
    assert busy["factors"][0]["detail"] == "2 drinks logged"
    assert "after 14:00" in busy["factors"][1]["detail"] and "21:20" in busy["factors"][2]["detail"]
    assert "3.5 h of sleep debt" in busy["factors"][4]["detail"]
    # only alcohol is confirmed here: only its adjustment is merged, whatever else is active
    assert busy["adjustments"] == {"protect_second_half": True, "no_explore": True}
    assert busy["factors"][5]["suggestion"] is None                    # illness: no estimate
    # the same clock after midnight still belongs to that night
    assert wiring.tonight_context(c, datetime(2026, 6, 2, 0, 30), use_cache=False)["night"] == "2026-06-01"


def test_f_adjustments_are_merged_bounded_and_never_cooler():
    m = wiring.merge_adjustments([{"warmer_start_f": 0.5, "longer_wind_down_min": 10},
                                  {"warmer_start_f": 5.0, "no_explore": True},
                                  {"longer_wind_down_min": 60, "protect_second_half": False},
                                  {"cooler_start_f": 2.0, "warmer_night_f": -3.0}])
    assert m == {"warmer_start_f": 1.0, "longer_wind_down_min": 20, "no_explore": True,
                 "protect_second_half": False, "warmer_night_f": 0.0}
    for sug in wiring.SUGGESTIONS.values():
        for k, v in sug.items():
            assert k in wiring.ADJUSTMENT_LIMITS or k in wiring.ADJUSTMENT_FLAGS
            assert "cool" not in k and (v is True or v >= 0)
    assert set(wiring.SUGGESTIONS) == set(wiring.CONTEXT_FACTORS)


def test_f_attention_is_the_one_marker_out_of_range():
    c = _db()
    assert wiring.attention(c, TODAY) is None
    _bio(c, "hrv_night_rmssd", [50.0 + (i % 4) for i in range(14)] + [75.0])   # above: good
    assert wiring.attention(c, TODAY) is None                                   # never the good side
    _bio(c, "nadir_hr", [48.0 + 0.3 * (i % 3) for i in range(14)] + [58.0])
    _bio(c, "resp_rate_night", [14.0 + 0.05 * (i % 3) for i in range(14)] + [17.4])
    a = wiring.attention(c, TODAY)
    assert {"key", "title", "value", "status"} <= set(a)
    assert a["key"] == "resp_rate_night" and a["status"] == "high" and a["value"] == 17.4
    assert a["title"] == "Overnight respiratory rate"
    # a stale reading is not this morning's news
    assert wiring.attention(c, TODAY + timedelta(days=5)) is None


def test_f_airway_report_gains_the_breathing_markers():
    c = _db()
    _bio(c, "breathing_disturbances", [3.0 + 0.1 * (i % 3) for i in range(14)] + [9.0])
    _bio(c, "spo2_min", [92.0 + (i % 2) for i in range(15)])
    _bio(c, "resp_rate_night", [13.0 + 0.1 * i for i in range(15)])            # rising
    m = wiring.airway_markers(c, TODAY)
    by = {x["key"]: x for x in m["markers"]}
    assert set(by) == {"breathing_disturbances", "spo2_min", "spo2_below90", "resp_rate_night"}
    assert by["breathing_disturbances"]["status"] == "high" and by["spo2_min"]["status"] == "normal"
    assert m["resp_rate_trend"]["direction"] == "rising" and m["resp_rate_trend"]["slope_per_week"] > 0
    from sleepctl.learning import airway
    rep = airway.report(c)
    assert {"markers", "resp_rate_trend", "summary", "nights"} <= set(rep)
    assert "snore_min_total" in rep["summary"]


# ============================================================ tunables + public snapshots
def test_tunables_defaults_storage_and_env_override(monkeypatch):
    c = _db()
    cur = tunables.all(c)
    assert cur["outcomes_for_autopilot"] is True and cur["outcomes_for_experiments"] is True
    assert cur["outcomes_for_records"] is True and cur["outcomes_for_reports"] is True
    assert cur["coverage_min"] == 0.5 and cur["evidence_gate"] is True and cur["feed_cap"] == 12
    assert tunables.update(c, {"coverage_min": "0.7", "feed_cap": 5, "nope": 1})["coverage_min"] == 0.7
    assert tunables.get(c, "feed_cap") == 5 and "nope" not in tunables.all(c)
    monkeypatch.setenv("SLEEPCTL_INSIGHT_OUTCOMES_FOR_AUTOPILOT", "0")
    assert tunables.get(c, "outcomes_for_autopilot") is False
    assert {d["name"] for d in tunables.describe(c)} == set(tunables.DEFAULTS)
    # no settings table at all: the defaults
    assert tunables.all(schema.connect(":memory:"))["feed_cap"] == 12


def test_public_snapshots_hold_counts_only():
    c = _db(nights=70, seed=3, effect={"deep": 35})
    repo = _repo(c)
    feed.build(repo, NOW, limit=3, use_cache=False)
    evidence.gate(c, "alcohol", NOW, use_cache=False)
    rows = _ap_rows(LAST)
    _ap_store(c, rows)
    reward.apply(c, LAST, rows, log=None)
    snaps = {"feed": feed.snapshot(c), "gate": evidence.snapshot(c),
             "reward": reward.snapshot(c), "loop": loop.snapshot(c)}
    assert snaps["feed"]["built"] and snaps["feed"]["items"] >= 1
    assert snaps["reward"] == {"nights_logged": 1, "by_reward": {"outcome": 1}}

    def leaves(x):
        if isinstance(x, dict):
            for k, v in x.items():
                yield from leaves(k)
                yield from leaves(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                yield from leaves(v)
        else:
            yield x
    for leaf in leaves(snaps):
        assert isinstance(leaf, (bool, int, str)) and not isinstance(leaf, float)
        if isinstance(leaf, str):
            assert leaf in {"feed", "gate", "reward", "loop", "built", "items", "by_kind",
                            "dismissed", "decisions", "by_decision", "experiment_verdicts",
                            "nights_logged", "by_reward", "results", "by_verdict", "bound",
                            "proposal_open", "action", "finding", "alert", "info", "confirmed",
                            "gentle", "exempt", "refuted", "rate_limited", "off", "outcome",
                            "awakenings", "none", "inconclusive"}, leaf
