"""Autopilot: per-phase offsets learned from awakenings and manual changes, explored one phase
at a time, never on a short night."""

import json
import random
import sqlite3
from datetime import datetime, timedelta

from sleepctl.learning import autopilot as ap


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    ap.ensure_schema(c)
    return c


def _row(c, nd, phase, off, hours, awak, mw=0, mc=0, ctx="mild"):
    c.execute("INSERT INTO autopilot_nights (night_date, phase, offset_f, context, hours, "
              "awakenings, manual_warmer, manual_cooler, source, weight) "
              "VALUES (?,?,?,?,?,?,?,?, 'apple', 1.0)", (nd, phase, off, ctx, hours, awak, mw, mc))
    c.commit()


def test_phases_and_ramped_offsets():
    offs = {"early": 0.0, "middle": 0.5, "late": 1.5}
    assert ap.phase_at(30, 400) == "early"
    assert ap.phase_at(200, 300) == "middle"
    assert ap.phase_at(300, 100) == "late"
    # no leads: each change ramps over RAMP_MIN and ends at the boundary
    assert ap.offset_at(offs, 30, 400) == 0.0
    assert ap.offset_at(offs, 180 - ap.RAMP_MIN / 2, 400) == 0.25
    assert ap.offset_at(offs, 181, 400) == 0.5
    # an 8 h night: middle -> late boundary at 300 min after onset
    assert ap.offset_at(offs, 300, 180) == 1.5
    assert ap.offset_at(offs, 300 - ap.RAMP_MIN / 2, 180 + ap.RAMP_MIN / 2) == 1.0


def test_changes_finish_early_by_the_beds_reach_time_and_the_skin_lag():
    from sleepctl.controller.thermal_latency import POD3_MEASURED_CALIBRATION as C
    from sleepctl.controller.thermal_latency import ThermalLatencyModel
    lat = ThermalLatencyModel.from_rates(C["heat_levels_per_min"], C["cool_levels_per_min"],
                                         C["heat_lag_min"], C["cool_lag_min"])
    offs = {"early": -0.5, "middle": 0.0, "late": 1.0}
    leads = ap.transition_leads(offs, 70.0, lat, skin_lag_min=12.0)
    # warming 1 F: ~4 levels at 3.5/min after a 1 min lag, plus the 12 min skin lag
    assert 13.0 < leads["middle_late"] < 16.0
    # cooling is slower than heating for the same step
    cool = ap.transition_leads({"early": 0.0, "middle": -1.0, "late": -1.0}, 70.0, lat, 12.0)
    assert cool["early_middle"] > leads["middle_late"]
    # the late warmth is fully commanded `lead` minutes before the late phase starts...
    b2 = 300
    assert ap.offset_at(offs, b2 - leads["middle_late"], 180 + leads["middle_late"], leads) == 1.0
    # ...and not before its ramp
    assert ap.offset_at(offs, b2 - leads["middle_late"] - ap.RAMP_MIN - 1,
                        180 + leads["middle_late"] + ap.RAMP_MIN + 1, leads) == 0.0
    assert 20.0 <= ap.attribution_lag_min(lat, 70.0, 12.0) <= 30.0


def test_with_no_data_the_research_preset_is_best():
    c = _conn()
    f = ap.fit(c, late_warm_f=1.0)
    assert f["best"] == ap.RESEARCH_PRESET


def test_awakenings_move_the_best_offset():
    c = _conn()
    for i in range(4):   # late phase at +1.0: two awakenings a night; at +2.0: none
        _row(c, f"2026-11-{i + 1:02d}", "late", 1.0, 3.0, 2)
        _row(c, f"2026-11-{i + 10:02d}", "late", 2.0, 3.0, 0)
    assert ap.fit(c)["best"]["late"] == 2.0


def test_turning_the_bed_warmer_rules_out_the_colder_offsets():
    c = _conn()
    for i in range(3):
        _row(c, f"2026-11-{i + 1:02d}", "middle", 0.0, 3.0, 0, mw=1)
    best = ap.fit(c)["best"]["middle"]
    assert best > 0.0                       # never colder than what he had to warm up from


def test_the_first_nights_run_the_research_preset():
    c = _conn()
    p = ap.plan(c, "2026-12-03", room_temp_f=68, night_type="normal", rng=random.Random(1))
    assert p["offsets"] == ap.RESEARCH_PRESET and p["explore_phase"] is None


def test_explores_one_phase_within_a_degree_and_not_on_a_work_night():
    c = _conn()
    for i in range(3):
        for ph in ap.PHASES:
            _row(c, f"2026-11-{i + 1:02d}", ph, ap.RESEARCH_PRESET[ph], 2.5, 1)
    p = ap.plan(c, "2026-12-03", room_temp_f=68, night_type="normal", late_warm_f=1.0,
                rng=random.Random(1))
    best = p["best"]
    moved = [ph for ph in ap.PHASES if p["offsets"][ph] != best[ph]]
    assert len(moved) <= 1
    for ph in moved:
        assert abs(p["offsets"][ph] - best[ph]) <= 1.0
    w = ap.plan(c, "2026-12-03", room_temp_f=68, night_type="work", late_warm_f=1.0)
    assert w["offsets"] == w["best"] and w["explore_phase"] is None
    assert json.loads(c.execute("SELECT value FROM settings_kv WHERE key='autopilot_plan'"
                                ).fetchone()[0])["night_date"] == "2026-12-03"


def test_scores_a_night_from_apple_awake_segments_and_manual_changes():
    c = _conn()
    c.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT)")
    c.execute("CREATE TABLE events (ts TEXT, code TEXT, data TEXT)")
    onset = datetime(2026, 12, 2, 23, 0)
    t = onset
    for i in range(40):                     # 7.5 h of core, with awakenings at 2:45 and 5:00
        c.execute("INSERT INTO health_sleep VALUES (?,?,?, 'Apple Watch')",
                  (t.isoformat(), (t + timedelta(minutes=11)).isoformat(), "core"))
        t += timedelta(minutes=11.25)
    for h, m in ((2, 45), (5, 0)):
        a = datetime(2026, 12, 3, h, m)
        c.execute("INSERT INTO health_sleep VALUES (?,?, 'awake', 'Apple Watch')",
                  (a.isoformat(), (a + timedelta(minutes=4)).isoformat()))
    c.execute("INSERT INTO events VALUES (?, 'user_override_adopted', ?)",
              (datetime(2026, 12, 3, 5, 5).isoformat(), json.dumps({"warmer": True})))
    rows = ap.score_night(c, "2026-12-02", {"offsets": {"early": 0, "middle": 0, "late": 1},
                                             "context": "mild"})
    by = {r[1]: r for r in rows}
    assert by["early"][5] == 0 and by["middle"][5] == 1 and by["late"][5] == 1
    assert by["late"][6] == 1                       # the hand on the dial, in the late phase
    assert all(r[8] == "apple" for r in rows)


def test_a_void_night_is_never_scored():
    c = _conn()
    nd = sorted(ap.VOID_NIGHTS)[0]
    _row(c, nd, "early", -0.5, 3.0, 2)
    c.execute("INSERT INTO settings_kv VALUES ('autopilot_plans', ?)",
              (json.dumps({nd: {"offsets": ap.RESEARCH_PRESET}}),))
    ap.update(c)
    assert c.execute("SELECT COUNT(*) FROM autopilot_nights WHERE night_date=?",
                     (nd,)).fetchone()[0] == 0



def test_overlapping_ramps_on_a_short_night_never_jump():
    offs = {"early": -1.0, "middle": 0.0, "late": 2.0}
    leads = {"early_middle": 15.0, "middle_late": 25.0}
    night = 380.0
    vals = [ap.offset_at(offs, t, night - t, leads) for t in range(0, int(night))]
    assert max(abs(b - a) for a, b in zip(vals, vals[1:])) <= 3.0 / ap.RAMP_MIN + 1e-6


def test_a_night_the_plan_did_not_run_is_not_scored():
    c = _conn()
    nd = "2026-12-05"
    _row(c, nd, "early", -0.5, 3.0, 2)
    c.execute("INSERT INTO settings_kv VALUES ('autopilot_plans', ?)", (json.dumps(
        {nd: {"offsets": ap.RESEARCH_PRESET, "maint_ticks": 400, "applied_ticks": 100}}),))
    ap.update(c)
    assert c.execute("SELECT COUNT(*) FROM autopilot_nights WHERE night_date=?",
                     (nd,)).fetchone()[0] == 0


def test_ticks_are_counted_against_tonights_plan():
    c = _conn()
    nd = "2026-12-06"
    ap.record_plan_history(c, {"night_date": nd, "offsets": ap.RESEARCH_PRESET})
    for i in range(20):
        ap.note_tick(c, nd, applied=i < 15)
    rec = json.loads(c.execute("SELECT value FROM settings_kv WHERE key='autopilot_plans'"
                               ).fetchone()[0])[nd]
    assert rec["maint_ticks"] == 20 and rec["applied_ticks"] == 15
    ap.record_plan_history(c, {"night_date": nd, "offsets": ap.RESEARCH_PRESET})   # restart
    rec = json.loads(c.execute("SELECT value FROM settings_kv WHERE key='autopilot_plans'"
                               ).fetchone()[0])[nd]
    assert rec["maint_ticks"] == 20                     # kept across a re-record


def test_a_long_awakening_weighs_more_than_a_brief_one():
    assert ap.awakening_weight(3) == 1.0
    assert ap.awakening_weight(20) == 2.0
    assert ap.awakening_weight(120) == ap.LONG_AWAKE_MAX
    c = _conn()
    c.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT)")
    c.execute("CREATE TABLE events (ts TEXT, code TEXT, data TEXT)")
    t = datetime(2026, 12, 2, 23, 0)
    for i in range(40):
        c.execute("INSERT INTO health_sleep VALUES (?,?,?, 'Apple Watch')",
                  (t.isoformat(), (t + timedelta(minutes=11)).isoformat(), "core"))
        t += timedelta(minutes=11.25)
    a = datetime(2026, 12, 3, 5, 0)                 # 35 min awake in the late phase
    c.execute("INSERT INTO health_sleep VALUES (?,?, 'awake', 'Apple Watch')",
              (a.isoformat(), (a + timedelta(minutes=35)).isoformat()))
    rows = ap.score_night(c, "2026-12-02", {"offsets": ap.RESEARCH_PRESET, "context": "mild"})
    by = {r[1]: r for r in rows}
    assert by["late"][5] == 3.0


def test_history_is_rescored_once_on_the_new_scale_and_seeds_are_scaled():
    c = _conn()
    c.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT)")
    c.execute("CREATE TABLE events (ts TEXT, code TEXT, data TEXT)")
    # an old night (beyond the rescore window) scored on the old scale
    nd = (datetime.now() - timedelta(days=40)).date().isoformat()
    _row(c, nd, "late", 1.0, 3.0, 1)
    c.execute("INSERT INTO settings_kv VALUES ('autopilot_plans', ?)",
              (json.dumps({nd: {"offsets": ap.RESEARCH_PRESET, "context": "mild"}}),))
    calls = []
    real = ap.score_night
    ap.score_night = lambda conn, n, rec, lag_min=None: calls.append(n) or None
    try:
        ap.update(c)
        ap.update(c)
    finally:
        ap.score_night = real
    assert calls == [nd]                                  # once, then the marker holds
    # seeds: a count times your average awakening weight -- awakenings INSIDE nights only
    base = datetime.combine(datetime.now().date(), datetime.min.time())
    for k in range(2, 14):                       # 12 nights, one 20-min awakening each
        start = base - timedelta(days=k) + timedelta(hours=23)
        for j in range(8):
            a = start + timedelta(hours=j)
            c.execute("INSERT INTO health_sleep VALUES (?,?, 'core', 'Apple Watch')",
                      (a.isoformat(), (a + timedelta(minutes=55)).isoformat()))
        w = start + timedelta(hours=4, minutes=10)
        c.execute("INSERT INTO health_sleep VALUES (?,?, 'awake', 'Apple Watch')",
                  (w.isoformat(), (w + timedelta(minutes=20)).isoformat()))
        p = start - timedelta(minutes=40)        # lying awake before sleep: not an awakening
        c.execute("INSERT INTO health_sleep VALUES (?,?, 'awake', 'Apple Watch')",
                  (p.isoformat(), (p + timedelta(minutes=40)).isoformat()))
    assert ap.typical_awakening_weight(c) == 2.0
