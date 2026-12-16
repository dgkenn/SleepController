"""Each temperature signal doing its own job (sleepctl.learning.thermal_strategy) and the bed
surface loop in shadow (sleepctl.controller.surface_loop). Synthetic values only (public repo)."""
from __future__ import annotations

import json
import random
import sqlite3
from datetime import date, datetime, timedelta, timezone

from sleepctl.config import AppConfig
from sleepctl.controller.calibration import level_to_fahrenheit
from sleepctl.controller.controller import SleepController
from sleepctl.controller.surface_loop import (MAX_CORR_F, SurfaceLoop, aggregate,
                                              load_calibration)
from sleepctl.learning import comfort_correlates as cc
from sleepctl.learning import comfort_revealed as cr
from sleepctl.learning import room_comfort as rc
from sleepctl.learning import thermal_strategy as ts
from sleepctl.models import ControllerState
from sleepctl.storage.schema import init_db

TONIGHT = "2026-12-16"


def _db():
    c = sqlite3.connect(":memory:")
    init_db(c)
    c.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS apple_health (ts TEXT NOT NULL, metric TEXT NOT NULL, "
              "value REAL, extra TEXT, received TEXT, PRIMARY KEY (ts, metric))")
    return c


def _health(c, metric, night: date, value, hour=4):
    ts_ = datetime(night.year, night.month, night.day, 0, 0) + timedelta(days=1, hours=hour)
    c.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, received) VALUES (?,?,?,?)",
              (ts_.isoformat(), metric, float(value), ts_.isoformat()))


def _baseline(c, last_wrist=None, last_rhr=None, last_resp=None, nights=20, tonight=TONIGHT):
    """``nights`` ordinary nights before last night, then last night's values."""
    t = date.fromisoformat(tonight)
    rng = random.Random(3)
    for i in range(2, nights + 2):
        n = t - timedelta(days=i)
        _health(c, "apple_sleeping_wrist_temperature", n, 34.6 + rng.uniform(-0.08, 0.08))
        _health(c, "resting_heart_rate", n, 55 + rng.uniform(-1, 1), hour=8)
        _health(c, "respiratory_rate", n, 14 + rng.uniform(-0.3, 0.3))
    last = t - timedelta(days=1)
    if last_wrist is not None:
        _health(c, "apple_sleeping_wrist_temperature", last, last_wrist)
    if last_rhr is not None:
        _health(c, "resting_heart_rate", last, last_rhr, hour=8)
    if last_resp is not None:
        _health(c, "respiratory_rate", last, last_resp)
    c.commit()


# --------------------------------------------------------------------------- 1. wrist
def test_wrist_below_baseline_starts_warmer_and_is_bounded():
    c = _db()
    _baseline(c, last_wrist=34.1)                        # 0.5 C below a 34.6 C baseline
    dev = ts.wrist_deviation(c, TONIGHT)
    assert dev and dev["dev_c"] < -0.4 and dev["baseline_nights"] >= 7
    half = ts.wrist_offset(dev, validated=False)
    full = ts.wrist_offset(dev, validated=True)
    assert half["direction"] == "warmer" and 0 < half["offset_f"] < full["offset_f"]
    assert abs(half["offset_f"] - full["offset_f"] / 2) < 0.02     # half strength until validated
    # a very cold wrist is still bounded
    huge = {"dev_c": -4.0}
    assert ts.wrist_offset(huge, True)["offset_f"] == ts.WRIST_MAX_WARM_F
    assert ts.wrist_offset(huge, False)["offset_f"] == ts.WRIST_MAX_WARM_F / 2
    # inside the deadband: nothing
    assert ts.wrist_offset({"dev_c": -0.1}, True)["offset_f"] == 0.0


def test_wrist_above_baseline_never_cools_unless_validated_and_never_on_fever():
    above = {"dev_c": 0.8}
    assert ts.wrist_offset(above, validated=False)["offset_f"] == 0.0
    assert ts.wrist_offset(above, validated=True, fever=True)["offset_f"] == 0.0
    v = ts.wrist_offset(above, validated=True)["offset_f"]
    assert -ts.WRIST_MAX_COOL_F <= v < 0                         # half strength, bounded
    # the cool never takes the bed below the band's cool edge (edge 80) or the session floor
    assert ts.offset_target(80.3, -0.75, cool_edge_f=80.0) == 80.0
    assert ts.offset_target(82.0, -0.75, cool_edge_f=80.0) == 81.25
    assert ts.offset_target(82.0, -0.75, cool_edge_f=80.0, floor_f=81.5) == 81.5
    # a command already below the edge is not pushed further
    assert ts.offset_target(79.5, -0.75, cool_edge_f=80.0) == 79.5
    # no band known: no cooling at all
    assert ts.offset_target(82.0, -0.5, cool_edge_f=None) == 82.0


def test_no_wrist_data_or_thin_baseline_is_zero():
    c = _db()
    assert ts.wrist_deviation(c, TONIGHT) is None
    _baseline(c, last_wrist=None)
    assert ts.wrist_deviation(c, TONIGHT) is None                # no value from last night
    c2 = _db()
    _baseline(c2, last_wrist=33.0, nights=4)                     # 4 baseline nights < 7
    assert ts.wrist_deviation(c2, TONIGHT) is None
    assert ts.wrist_offset(None, True)["offset_f"] == 0.0


def test_the_offset_rides_on_todays_command_never_below_it_and_bounded():
    assert ts.sum_terms({"wrist": 0.0, "room_trend": 0.0}) == 0.0
    assert ts.offset_target(81.37, 0.0, 80.0, 85.0) == 81.37            # exactly today's
    assert ts.sum_terms({"wrist": 1.5, "room_trend": 1.0, "wake_room": 1.0}) == \
        ts.STRATEGY_MAX_EXTRA_F
    assert ts.sum_terms({"wrist": -3.0}) == -ts.WRIST_MAX_COOL_F
    # warm: up to the band's warm side; a command already above it keeps its value
    assert ts.offset_target(82.0, 1.0, 80.0, 85.0) == 83.0
    assert ts.offset_target(84.5, 1.0, 80.0, 85.0) == 85.0
    assert ts.offset_target(86.0, 1.0, 80.0, 85.0) == 86.0
    assert ts.offset_target(82.0, 1.0) == 83.0


# --------------------------------------------------------------------------- 5. fever
def test_fever_needs_wrist_with_heart_or_breathing_up():
    assert ts.fever_from_readiness({"illness_signals": ["wrist temperature +0.8°C",
                                                        "resting heart rate up"]})["fever"]
    assert not ts.fever_from_readiness({"illness_signals": ["resting heart rate up",
                                                            "HRV down"]})["fever"]
    assert not ts.fever_from_readiness({"illness_signals": ["wrist temperature +0.6°C"]})["fever"]
    assert not ts.fever_from_readiness(None)["fever"]


def test_fever_from_vitals_is_detected_and_marked_out_of_learning():
    c = _db()
    _baseline(c, last_wrist=35.4, last_rhr=63, last_resp=16.5)
    f = ts.fever_tonight(c, TONIGHT)
    assert f["fever"] and "wrist" in f["signals"]
    ts.mark_fever(c, TONIGHT, f["signals"])
    assert ts.excluded_nights(c) == {"2026-12-15", TONIGHT}
    # a wrist-only rise is not a fever
    c2 = _db()
    _baseline(c2, last_wrist=35.4)
    assert not ts.fever_tonight(c2, TONIGHT)["fever"]


def _put(c, key, value):
    c.execute("INSERT OR REPLACE INTO settings_kv (key, value) VALUES (?, ?)",
              (key, json.dumps(value)))
    c.commit()


def test_fever_nights_are_excluded_from_comfort_learning():
    c = _db()
    nights = [(date(2026, 11, 20) + timedelta(days=i)).isoformat() for i in range(12)]
    fever_night = nights[-1]
    chosen = {n: {"all": 82.0, "early": 82.0, "middle": 82.0, "late": 83.0, "minutes": 400.0}
              for n in nights}
    chosen[fever_night] = {"all": 92.0, "early": 92.0, "middle": 92.0, "late": 92.0,
                           "minutes": 400.0}
    _put(c, "comfort_revealed", chosen)
    # comfort_revealed.update reads state_history; give it the table (empty)
    c.execute("CREATE TABLE IF NOT EXISTS state_history (id INTEGER PRIMARY KEY, ts TEXT, "
              "state TEXT, mode TEXT, extra TEXT)")
    now = datetime(2026, 12, 2, 11, 0)
    before = cr.revealed(c, now)
    assert before["latest_night"] == fever_night
    _put(c, ts.KV_FEVER, {fever_night: {"signals": ["wrist", "rhr"]}})
    after = cr.revealed(c, now)
    assert after["latest_night"] != fever_night and after["latest_f"] == 82.0
    data = cc.gather(c, now)
    assert fever_night not in data["nights"] and data["excluded_nights"] == 1
    # room_comfort: a fever night's "too cold" does not tilt the slope
    _put(c, rc.KV_ROOMS, {n: {"n": 1, "pod_n": 0, "sum": 62.0, "min": 62.0, "max": 62.0,
                              "bias_sum": 2.0, "bias_n": 1} for n in nights})
    for n in nights:                     # a hand on the dial each night (+10 levels)
        t = datetime.fromisoformat(n).replace(hour=23)
        c.execute("INSERT INTO events (ts, category, severity, code, message, data) "
                  "VALUES (?,?,?,?,?,?)", (t.isoformat(), "user", "info", "user_override_adopted",
                                           "", json.dumps({"observed_level": 10,
                                                           "commanded_level": 0})))
    c.commit()
    m = rc.fit(c, now)
    assert m["nights_excluded"] == 1 and m["nights_learned_from"] == len(nights) - 1


# --------------------------------------------------------------------------- 2. room
def _pts(start, rate_f_h, n=8, step_min=20, f0=68.0):
    return [(start + timedelta(minutes=i * step_min), f0 + rate_f_h * i * step_min / 60.0)
            for i in range(n)]


def test_falling_room_raises_the_setpoint_ahead_bounded():
    t0 = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)
    pts = _pts(t0, -1.5)
    now = pts[-1][0]
    slope = ts.room_trend(pts, now)
    assert slope is not None and -1.6 < slope < -1.4
    b, why = ts.trend_bias(slope, age_min=50, k_slope=0.3)
    assert 0 < b <= ts.TREND_MAX_F and "falling" in why
    # the reading's lag widens the look-ahead
    assert ts.trend_bias(slope, 0, 0.3)[0] < b
    # steep falls stay bounded
    assert ts.trend_bias(-4.0, 120, 0.8)[0] == ts.TREND_MAX_F
    # rising / steady rooms add nothing; too few points: unknown -> nothing
    assert ts.trend_bias(ts.room_trend(_pts(t0, +1.0), _pts(t0, 1.0)[-1][0]), 0, 0.3)[0] == 0.0
    assert ts.room_trend(pts[:2], now) is None and ts.trend_bias(None, 0, 0.3)[0] == 0.0


def test_cold_room_starts_the_wake_warmup_earlier_and_stronger_bounded():
    wake = datetime(2026, 12, 17, 7, 0)
    assert ts.room_cold_scale(70.0, 70.0) == 0.0 and ts.room_cold_scale(None, 70.0) == 0.0
    cold = ts.room_cold_scale(62.0, 70.0)
    mild = ts.room_cold_scale(68.0, 70.0)
    assert cold == 1.0 and 0 < mild < cold
    before_window = wake - timedelta(minutes=30 + 10)       # 10 min before a 30-min window opens
    b_cold, lead_cold, _ = ts.wake_pre_ramp(before_window, wake, 30, cold)
    b_mild, lead_mild, _ = ts.wake_pre_ramp(before_window, wake, 30, mild)
    assert b_cold > 0 and lead_cold == ts.WAKE_LEAD_MAX_MIN      # started earlier
    assert lead_mild < lead_cold and b_mild <= b_cold
    in_window = wake - timedelta(minutes=5)
    assert ts.wake_pre_ramp(in_window, wake, 30, cold)[0] == ts.WAKE_EXTRA_MAX_F   # stronger
    assert ts.wake_pre_ramp(in_window, wake, 30, 0.0)[0] == 0.0
    assert ts.wake_pre_ramp(in_window, None, 30, cold)[0] == 0.0
    # long before the window: not yet
    assert ts.wake_pre_ramp(wake - timedelta(hours=3), wake, 30, cold)[0] == 0.0


# --------------------------------------------------------------------------- 3. pre-warm
def _curve_ctl():
    cfg = AppConfig()
    cfg.tunables.bedtime_curve_enabled = True
    c = SleepController(cfg)
    c._induction_entered_at = datetime(2026, 12, 16, 23, 0)
    return c


def test_cold_room_pre_warm_runs_earlier_and_is_warmer_at_every_minute():
    plan = ts.prewarm_plan(1.0, 0.0)
    assert plan["lead_min"] == ts.PREBED_LEAD_MAX_MIN
    assert plan["ramp_speedup"] == ts.RAMP_SPEEDUP_MAX
    assert ts.prewarm_plan(0.0) == {"lead_min": 0.0, "ramp_speedup": 0.0, "curve_warm_f": 0.0}
    base = _curve_ctl()
    sp = plan["ramp_speedup"]
    cfg = base.cfg
    lo = float(level_to_fahrenheit(-20))
    for m in range(0, 25):
        t = base._induction_entered_at + timedelta(minutes=m)
        a = base._bedtime_curve_target(ControllerState.INDUCTION, t, cfg)[0]
        b = base._bedtime_curve_target(ControllerState.INDUCTION, t, cfg, ramp_speedup=sp)[0]
        assert b >= a - 1e-9
    t = base._induction_entered_at + timedelta(minutes=8)
    assert base._bedtime_curve_target(ControllerState.INDUCTION, t, cfg, ramp_speedup=sp)[0] > \
        base._bedtime_curve_target(ControllerState.INDUCTION, t, cfg)[0] > lo
    # the cold wrist's offset lifts the whole curve, never lowers it
    t0 = base._induction_entered_at + timedelta(minutes=1)
    assert abs(base._bedtime_curve_target(ControllerState.INDUCTION, t0, cfg, warm_offset_f=1.0)[0]
               - (lo + 1.0)) < 1e-6
    assert base._bedtime_curve_target(ControllerState.INDUCTION, t0, cfg, warm_offset_f=-3.0)[0] \
        == base._bedtime_curve_target(ControllerState.INDUCTION, t0, cfg)[0]


def test_the_controllers_own_curve_is_exactly_as_before():
    a = _curve_ctl()
    for m in range(0, 20):
        t = a._induction_entered_at + timedelta(minutes=m)
        assert a._bedtime_curve_target(ControllerState.INDUCTION, t, a.cfg) == \
            a._bedtime_curve_target(ControllerState.INDUCTION, t, a.cfg, 0.0, 0.0)


# --------------------------------------------------------------------------- 4. surface shadow
T0 = datetime(2026, 12, 16, 23, 0, tzinfo=timezone.utc)


def _run_loop(loop, surface_fn, minutes=180, water=82.0, sample_every=5, lag_min=0,
              occupied=True, band=(80.0, 85.0), floor=None):
    outs = []
    for m in range(minutes):
        now = T0 + timedelta(minutes=m)
        sat = now - timedelta(minutes=lag_min)
        s = None
        k = m - lag_min
        if k >= 0 and k % sample_every == 0:
            s = (surface_fn(k), sat, "test")
        elif outs:
            s = None
        outs.append(loop.tick(now, TONIGHT, water, occupied, s, cool_edge_f=band[0],
                              warm_edge_f=band[1], floor_f=floor))
    return outs


def test_shadow_warms_when_the_surface_runs_colder_than_this_command_usually_gives():
    loop = SurfaceLoop({"occupied": {"offset_f": 6.0, "nights": 3}})
    outs = _run_loop(loop, lambda k: 82.0 + 6.0 - 2.0, lag_min=50)   # 2 F colder than usual
    act = [o for o in outs if o.get("status") == "active"]
    assert act and act[-1]["divergence_f"] > 0 and act[-1]["shadow_f"] <= 85.0
    assert all(o.get("actuates") is False for o in outs if "actuates" in o)
    assert all(abs(o.get("correction_f") or 0.0) <= MAX_CORR_F + 1e-9 for o in outs)
    s = loop.summary()
    assert s["pct_warmer"] > 50 and s["max_abs_div_f"] <= MAX_CORR_F + 1e-9


def test_shadow_eases_cooler_for_an_uncommanded_rise_but_never_below_edge_or_floor():
    loop = SurfaceLoop({"occupied": {"offset_f": 6.0, "nights": 3}})
    outs = _run_loop(loop, lambda k: 88.0 + 0.06 * k, minutes=120)   # +0.3 F per 5-min sample
    rises = [o for o in outs if o.get("uncommanded_rise_f") is not None]
    assert rises and loop.summary()["rise_episodes"] >= 1
    assert min(o["shadow_f"] for o in rises) >= 80.0 - 1e-9
    assert any(o["shadow_f"] < 82.0 for o in rises)
    # with a session floor above the cool edge, the floor holds
    loop2 = SurfaceLoop({"occupied": {"offset_f": 6.0, "nights": 3}})
    outs2 = _run_loop(loop2, lambda k: 88.0 + 0.06 * k, minutes=120, floor=81.5)
    assert min(o["shadow_f"] for o in outs2 if "shadow_f" in o) >= 81.5 - 1e-9
    # a command already below the edge is never pushed lower
    loop3 = SurfaceLoop({"occupied": {"offset_f": 6.0, "nights": 3}})
    outs3 = _run_loop(loop3, lambda k: 88.0 + 0.06 * k, minutes=120, water=79.0)
    assert min(o["shadow_f"] for o in outs3 if "shadow_f" in o) >= 79.0 - 1e-9


def test_shadow_without_surface_or_calibration_or_occupancy_changes_nothing():
    loop = SurfaceLoop()
    out = loop.tick(T0, TONIGHT, 82.0, True, None, 80.0, 85.0)
    assert out["status"] == "no surface reading" and out["divergence_f"] == 0.0
    # uncalibrated: the first samples only calibrate
    outs = _run_loop(SurfaceLoop(), lambda k: 87.0, minutes=20)
    assert all(o["divergence_f"] == 0.0 for o in outs)
    # an empty bed never drives a correction
    loop2 = SurfaceLoop({"occupied": {"offset_f": 6.0, "nights": 3}})
    outs2 = _run_loop(loop2, lambda k: 70.0, occupied=False)
    assert all(o["correction_f"] == 0.0 for o in outs2) and loop2.summary()["samples_empty"] > 0
    # a reading gone stale holds no correction
    loop3 = SurfaceLoop({"occupied": {"offset_f": 6.0, "nights": 3}})
    _run_loop(loop3, lambda k: 85.0, minutes=30)
    late = loop3.tick(T0 + timedelta(hours=4), TONIGHT, 82.0, True, None, 80.0, 85.0)
    assert late["status"] == "stale" and late["correction_f"] == 0.0
    assert loop3.live_correction() == 0.0


def test_shadow_summary_and_calibration_persist_aggregate_only():
    c = _db()
    loop = SurfaceLoop()
    _run_loop(loop, lambda k: 88.0, minutes=60)
    loop.save(c)
    cal = load_calibration(c)
    assert cal["occupied"]["nights"] == 1 and abs(cal["occupied"]["offset_f"] - 6.0) < 1e-6
    agg = aggregate(c)
    assert agg["nights"] == 1 and agg["actuates"] is False
    blob = json.dumps(agg)
    assert "2026-12" not in blob and "surface_mean" not in blob


# --------------------------------------------------------------------------- 6. learning
def _seed_wrist_nights(c, n=24, effect=True):
    rng = random.Random(11)
    nights = [(date(2026, 10, 20) + timedelta(days=i)) for i in range(n)]
    chosen = {}
    for d in nights:
        w = 34.6 + rng.uniform(-0.6, 0.6)
        c.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, received) "
                  "VALUES (?,?,?,?)", ((datetime(d.year, d.month, d.day) + timedelta(hours=28))
                                       .isoformat(), "apple_sleeping_wrist_temperature", w, "x"))
        dev_f = (w - 34.6) * 1.8
        f = 82.0 - (1.5 * dev_f if effect else 0.0) + rng.gauss(0, 0.15 if effect else 1.2)
        chosen[d.isoformat()] = {"all": f, "early": f, "middle": f, "late": f, "minutes": 400.0}
    _put(c, "comfort_revealed", chosen)
    c.commit()
    return nights


def test_personal_model_validates_a_real_wrist_term_and_the_bed_reads_that_gate():
    c = _db()
    nights = _seed_wrist_nights(c)
    now = datetime.combine(nights[-1] + timedelta(days=2), datetime.min.time())
    res = cc.refresh(c, now)
    pm = res["personal_model"]
    w = pm["terms"]["wrist"]
    assert pm["status"] == "fitted" and w["validated"] and w["coef"] < 0
    assert pm["terms"]["room"]["validated"] is False and pm["terms"]["room"]["in_use_coef"] == 0.0
    assert ts.wrist_validation(cc.cached(c))["validated"] is True
    # wrist_dev is offered as an explanation of the chosen temperature
    assert any(r["metric"] == "wrist_dev" for r in res["chosen_temperature"]["ranking"])
    snap = cc.snapshot(c)
    assert snap["personal_model"]["terms"]["wrist"]["validated"] is True
    assert "2026-1" not in json.dumps(snap)


def test_personal_model_shrinks_noise_to_zero_and_keeps_the_gate_closed():
    c = _db()
    nights = _seed_wrist_nights(c, effect=False)
    now = datetime.combine(nights[-1] + timedelta(days=2), datetime.min.time())
    res = cc.refresh(c, now)
    assert res["personal_model"]["terms"]["wrist"]["validated"] is False
    assert res["personal_model"]["terms"]["wrist"]["in_use_coef"] == 0.0
    assert ts.wrist_validation(cc.cached(c))["validated"] is False
    assert ts.wrist_validation(None)["validated"] is False


def test_strategy_night_record_feeds_correlates_surface_and_room_trend():
    c = _db()
    n = "2026-12-01"
    _put(c, "comfort_revealed", {n: {"all": 82.0, "minutes": 300.0}})
    for v in (-1.0, -0.5):
        ts.record_night(c, n, room_trend_f_h=v)
    ts.record_night(c, n, surface_f=88.0)
    ts.record_night(c, n, surface_f=90.0, wrist_offset_f=0.5)
    nv = ts.night_values(c)[n]
    assert nv["room_trend_f_h"] == -0.75 and nv["surface_f"] == 89.0 and nv["wrist_offset_f"] == 0.5
    m = cc.gather(c, datetime(2026, 12, 3, 11, 0))["nights"][n]["metrics"]
    assert m["bed_surface"] == 89.0 and m["room_trend"] == -0.75


def test_public_snapshot_has_no_dates_temperatures_or_fever_flags():
    c = _db()
    ts.record_night(c, "2026-12-01", room_trend_f_h=-1.0, wrist_offset_f=0.6, fever=True,
                    wrist_dev_f=-0.9)
    ts.mark_fever(c, "2026-12-01", ["wrist", "rhr"])
    snap = ts.snapshot(c)
    blob = json.dumps(snap)
    assert snap["nights_wrist_term"] == 1 and snap["nights_excluded_from_learning"] == 2
    assert "2026-" not in blob and "wrist_dev" not in blob and "dev_c" not in blob
    assert "rhr" not in blob
    assert '"fever": true' not in blob and "fever_nights" not in blob and "signals" not in blob


# --------------------------------------------------------------------------- the surface source
def test_the_pods_late_surface_reading_is_read_with_its_own_time_and_never_reaches_the_frame():
    from sleepctl.adapters.eightsleep_direct import EightSleepDirectClient
    c = EightSleepDirectClient("user@example.com", "pw", "America/New_York", "left",
                               min_request_interval_s=0.0)
    assert c.bed_surface_reading() is None
    at = datetime.now(timezone.utc) - timedelta(minutes=55)            # Eight Sleep's usual lag
    c._physiology = {"bed_temp_c": 30.0, "bed_time": at.isoformat(),
                     "sample_time": at.isoformat()}
    f, when = c.bed_surface_reading()
    assert f == 86.0 and abs((when - at).total_seconds()) < 1
    c._device = {"leftHeatingLevel": 0, "leftTargetHeatingLevel": 0}
    c._last_update = datetime.now()
    assert c.read_frame().bed_temp_f is None          # too late for the control law's feedback
    c._physiology = {"bed_temp_c": 2.0, "bed_time": at.isoformat()}        # not a bed surface
    assert c.bed_surface_reading() is None
