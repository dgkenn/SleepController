"""Your bedtime curve (2026-12-07): "-2 cold when I get into it, then approaches 3+ when trying
to get me to sleep"."""
from datetime import datetime, timedelta

from sleepctl.config import AppConfig
from sleepctl.controller.calibration import level_to_fahrenheit
from sleepctl.controller.controller import SleepController
from sleepctl.models import ContextRecord, ControllerState, SensorFrame, SleepStage

ENTRY = datetime(2026, 12, 7, 23, 0)
WAKE = datetime(2026, 12, 8, 7, 0)
GET_IN = float(level_to_fahrenheit(-20))      # dial -2, ~76.3 F
SLEEP = float(level_to_fahrenheit(30))        # dial +3, ~90.3 F


def _ctl(on=True):
    cfg = AppConfig()
    cfg.tunables.bedtime_curve_enabled = on
    c = SleepController(cfg)
    c.thermal.set_measured_neutral(85.0)
    # These tests are about the curve's shape; the bedtime limit over the learned temperature
    # (induction_max_over_neutral_f) has its own tests in test_learning_both_ways.py.
    c.cfg.tunables.induction_max_over_neutral_f = 20.0
    c.comfort_profile = {"cool_edge_f": 83.0, "warm_edge_f": 88.0, "neutral_f": 85.0}
    c.assumed_onset_latency_min = 25.0
    c._last_target_f = GET_IN                  # the evening hold
    return c


def _blind(ts):
    return SensorFrame(timestamp=ts, presence=True, data_age_seconds=5.0)


def _awake_live(ts):
    return SensorFrame(timestamp=ts, stage=SleepStage.AWAKE, stage_confidence=0.7,
                       heart_rate=70.0, hrv=35.0, respiratory_rate=15.0, movement=0.3,
                       presence=True, data_age_seconds=5.0)


def _run(c, minutes, frame):
    ctx = ContextRecord(date="2026-12-07", required_wake_time=WAKE)
    out, recent = [], []
    for m in range(minutes + 1):
        t = ENTRY + timedelta(minutes=m)
        f = frame(t)
        out.append(c.decide(f, ctx, recent[-30:], t))
        recent.append(f)
    return out


def _check_shape(ds):
    by = {i: d for i, d in enumerate(ds)}
    assert abs(by[1].target_temp_f - GET_IN) < 0.01          # cool to get in
    assert by[1].state is ControllerState.INDUCTION
    mid = by[9].target_temp_f                                 # halfway up the ramp
    assert GET_IN < mid < SLEEP
    assert abs(by[16].target_temp_f - SLEEP) < 0.01           # +3 while falling asleep
    temps = [by[i].target_temp_f for i in range(1, 17)]
    assert temps == sorted(temps)                             # only ever warming
    step = AppConfig().tunables.max_step_f
    assert all(b - a <= step + 1e-6 for a, b in zip(temps, temps[1:]))   # 2 F/min at most


def test_without_the_watch():
    ds = _run(_ctl(), 24, _blind)
    _check_shape(ds)
    assert all("bedtime curve" in d.reason for d in ds[1:24])


def test_with_a_live_heart_rate_awake():
    ds = _run(_ctl(), 20, _awake_live)
    _check_shape(ds)


def test_asleep_hands_over_to_the_night_curve():
    c = _ctl()
    ds = _run(c, 40, _blind)
    assert ds[-1].state is ControllerState.MAINTENANCE        # onset assumed at 25 min
    assert "bedtime curve" not in ds[-1].reason
    assert ds[-1].target_temp_f < SLEEP


def test_off_in_the_library_by_default():
    assert AppConfig().tunables.bedtime_curve_enabled is False


def test_off_it_is_the_old_warm_opener():
    ds = _run(_ctl(on=False), 5, _awake_live)
    assert not any("bedtime curve" in d.reason for d in ds)


def test_the_dials_are_settings():
    c = _ctl()
    c.cfg.tunables.bedtime_get_in_dial = -4.0
    c.cfg.tunables.bedtime_sleep_dial = 5.0
    c._last_target_f = float(level_to_fahrenheit(-40))     # the evening hold at -4
    ds = _run(c, 20, _blind)
    assert abs(ds[1].target_temp_f - float(level_to_fahrenheit(-40))) < 0.01
    assert abs(ds[20].target_temp_f - float(level_to_fahrenheit(50))) < 0.01
