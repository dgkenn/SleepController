"""After a COOLER change by hand, the bed does not go back to what was fled (2026-12-23).

The night: a warm start by hand, a bed at 80 F after the hour, then four cooler changes down to
64.6 F. The ceiling stopped at the comfort band's cool edge (80 F, learned from nights on a
switched-off side), the warm floor (85 F) stayed above it, and offsets applied after the
ceiling took the bed to 82.7 F. The sleeper woke from heat again.
"""

from datetime import datetime, timedelta

from sleepctl.config import AppConfig
from sleepctl.controller.calibration import level_to_fahrenheit
from sleepctl.controller.controller import SleepController
from sleepctl.models import (ContextRecord, ControllerState, SensorFrame, SleepStage,
                             ThermalIntent)

BAND = {"cool_edge_f": 80.0, "neutral_f": 82.0, "warm_edge_f": 85.0}
#: 2026-12-23 03:35 (UTC): the first cooler change of the chain.
T = datetime(2026, 12, 23, 3, 35)


def _c(state=ControllerState.MAINTENANCE):
    c = SleepController(AppConfig())
    c.thermal.set_measured_neutral(82.0)
    c.comfort_profile = dict(BAND)
    c.sm.state = state
    c._bed_entry_time = T - timedelta(hours=1, minutes=30)
    c._sleep_onset_time = T - timedelta(hours=1)
    c._last_target_f = 80.0
    return c


def _hand(c, at, prior_level, level):
    c.note_user_override(level_to_fahrenheit(prior_level), warmer=level > prior_level,
                         level=level, now=at)


def _tonight(c):
    """02:14 warmer by hand, 02:17 cooler (the controller then took the bed to -3), 03:35-04:22
    the four cooler changes."""
    _hand(c, T - timedelta(minutes=81), 0, 30)
    _hand(c, T - timedelta(minutes=78), 30, -40)
    _hand(c, T, -3, -23)
    _hand(c, T + timedelta(minutes=2), -23, -34)
    _hand(c, T + timedelta(minutes=15), -34, -64)
    _hand(c, T + timedelta(minutes=47), -64, -74)


def _live(ts):
    return SensorFrame(timestamp=ts, stage=SleepStage.LIGHT, stage_confidence=0.7,
                       heart_rate=58.0, hrv=40.0, respiratory_rate=13.0, movement=0.02,
                       presence=True, data_age_seconds=5.0)


def _run(c, start, minutes, frame=_live):
    ctx = ContextRecord(date="2026-12-22", required_wake_time=start + timedelta(hours=8))
    out, recent = [], []
    for k in range(minutes):
        t = start + timedelta(minutes=k)
        f = frame(t)
        out.append(c.decide(f, ctx, recent[-30:], t))
        recent.append(f)
    return out


def test_tonight_the_ceiling_is_halfway_from_the_first_fled_and_ignores_the_cool_edge():
    c = _c()
    _tonight(c)
    want = (level_to_fahrenheit(-3) + level_to_fahrenheit(-74)) / 2.0      # 80 and 64.6
    assert abs(c.session_ceiling_f - want) < 1e-9 and 72.0 < want < 72.5
    assert c.session_floor_f is None                        # the warm start's 85 F is gone


def test_tonights_bed_stays_at_or_below_the_ceiling_after_the_hour():
    c = _c()
    _tonight(c)
    c._last_target_f = level_to_fahrenheit(-74)
    ds = _run(c, T + timedelta(minutes=95), 180)
    assert max(d.target_temp_f for d in ds) <= 72.5
    assert all(d.target_level <= c.thermal.to_level(c.session_ceiling_f) for d in ds)


def test_an_awakening_after_cooling_is_not_warmed_and_raises_no_floor():
    c = _c()
    _tonight(c)
    c._last_target_f = 72.3
    at = T + timedelta(hours=3, minutes=45)                                # 07:20
    _run(c, at - timedelta(minutes=10), 10)
    assert c.note_declared_awakening(at, "unexplained")
    ds = _run(c, at, 25)
    assert ControllerState.WAKE_RECOVERY in {d.state for d in ds}
    assert max(d.target_temp_f for d in ds) <= 72.5
    assert c._recovery_warm == 0.0 and c.session_floor_f is None


def test_the_blind_night_and_the_data_hold_obey_the_ceiling_too():
    c = _c()
    _tonight(c)
    c._last_target_f = 80.0
    blind = lambda ts: SensorFrame(timestamp=ts, presence=True, data_age_seconds=5.0)
    ds = _run(c, T + timedelta(minutes=95), 60, frame=blind)
    assert max(d.target_temp_f for d in ds) <= 72.5
    c._last_target_f = 82.0
    stale = lambda ts: SensorFrame(timestamp=ts, presence=True, data_age_seconds=99999.0)
    ds = _run(c, T + timedelta(minutes=160), 3, frame=stale)
    assert max(d.target_temp_f for d in ds) <= 72.5


def test_2026_12_06_six_cooler_steps_off_a_97F_bed_stay_near_77():
    c = _c()
    prior = 96.7
    for k, chosen in enumerate((65.0, 64.0, 62.0, 61.0, 59.0, 57.0)):
        c.note_user_override(prior, warmer=False, now=T + timedelta(seconds=30 * k))
        prior = chosen
    assert 76.0 < c.session_ceiling_f < 80.0


def test_turning_it_down_again_later_lowers_the_ceiling_further():
    c = _c()
    _tonight(c)
    first = c.session_ceiling_f
    # the hour passed and the bed went back up to the ceiling: a new chain from there
    c.note_user_override(first, warmer=False, level=-74, now=T + timedelta(hours=4))
    assert c.session_ceiling_f < first
    assert c.session_ceiling_f >= c.cfg.tunables.maintenance_floor_f


def test_a_long_gap_starts_a_new_chain():
    c = _c()
    c.note_user_override(90.0, warmer=False, level=-20, now=T)
    ceiling = c.session_ceiling_f
    c.note_user_override(76.0, warmer=False, level=-40, now=T + timedelta(hours=3))
    assert c.session_ceiling_f == min(ceiling, (76.0 + level_to_fahrenheit(-40)) / 2.0)


def test_the_ceiling_never_goes_below_the_maintenance_floor():
    c = _c()
    c.note_user_override(70.0, warmer=False, level=-100, now=T)
    assert c.session_ceiling_f == c.cfg.tunables.maintenance_floor_f


def test_warm_then_cool_drops_the_floor():
    c = _c()
    c.note_user_override(82.0, warmer=True, level=30, now=T)
    assert c.session_floor_f > 83.0
    c.note_user_override(level_to_fahrenheit(30), warmer=False, level=-40,
                         now=T + timedelta(minutes=3))
    assert c.session_ceiling_f < 84.0
    assert c.session_floor_f is None or c.session_floor_f <= c.session_ceiling_f


def test_a_correction_leaves_no_floor_above_what_was_chosen():
    """Too warm by mistake, put right three minutes later: the mistake's floor (79.7 F) warmed
    the bed again once the hour was up. Found by the replay gate's built-in night."""
    c = _c()
    c.note_user_override(69.0, warmer=True, level=30, now=T)
    assert c.session_floor_f > 79.0
    c.note_user_override(level_to_fahrenheit(30), warmer=False, level=-40,
                         now=T + timedelta(minutes=3))
    assert c.session_floor_f <= level_to_fahrenheit(-40)
    # a floor under the new choice still stands: they woke cold there earlier
    c2 = _c()
    c2.note_user_override(68.0, warmer=True, level=-20, now=T)
    floor = c2.session_floor_f
    c2.note_user_override(level_to_fahrenheit(-20), warmer=False, level=-30,
                          now=T + timedelta(hours=1))
    assert floor < level_to_fahrenheit(-30) and c2.session_floor_f == floor


def test_cool_then_warm_lifts_the_ceiling():
    c = _c()
    _tonight(c)
    c.note_user_override(72.3, warmer=True, level=-20, now=T + timedelta(hours=2))
    assert c.session_floor_f > 72.3
    assert c.session_ceiling_f >= c.session_floor_f
    assert c.session_ceiling_f == level_to_fahrenheit(-20)     # up to what was chosen
    assert not c._hand_cooled()


def test_the_wake_window_holds_the_ceiling_until_the_ramp():
    c = _c()
    _tonight(c)
    cap = c.session_ceiling_f
    assert c.ceiling_in_force(ControllerState.WAKE_WINDOW, ThermalIntent.NEUTRAL) == cap
    assert c.ceiling_in_force(ControllerState.WAKE_WINDOW, ThermalIntent.WAKE_RAMP) is None
    assert c.ceiling_in_force(ControllerState.INDUCTION, ThermalIntent.ONSET_WARM) is None


def test_bounds_survive_a_restart_and_end_with_the_session():
    import json
    c = _c()
    _tonight(c)
    saved = json.loads(json.dumps(c.bounds_state()))
    d = _c()
    d.restore_bounds(saved)
    assert d.session_ceiling_f == c.session_ceiling_f and d._hand_cooled()
    d._reset_bed_session("test: session ended")
    assert d.session_ceiling_f is None and d.bounds_state() is None
