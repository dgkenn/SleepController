"""Simple mode: the bed is your temperature, a bedtime warm start, a rise for the alarm."""
from __future__ import annotations

from datetime import datetime, timedelta

from sleepctl.config import AppConfig
from sleepctl.controller.controller import SleepController
from sleepctl.controller.thermal import ThermalIntent
from sleepctl.models import ControllerState


def _c(on=True, neutral=81.0):
    cfg = AppConfig()
    cfg.tunables.simple_control = on
    c = SleepController(cfg)
    c.thermal.set_measured_neutral(neutral)
    return c, cfg


NOW = datetime(2026, 12, 5, 3, 0)


def test_off_by_default_in_the_library():
    c, cfg = _c(on=False)
    assert AppConfig().tunables.simple_control is False
    assert c._simple_target(ControllerState.MAINTENANCE, ThermalIntent.NEUTRAL, NOW, None,
                            cfg) is None


def test_asleep_it_is_your_temperature_whatever_the_intent():
    c, cfg = _c()
    for st, intent in ((ControllerState.MAINTENANCE, ThermalIntent.SETTLE_COOL),
                       (ControllerState.MAINTENANCE, ThermalIntent.DEEP_BIAS_COOL),
                       (ControllerState.WAKE_RECOVERY, ThermalIntent.SETTLE_COOL),
                       (ControllerState.INDUCTION, ThermalIntent.INDUCTION_COOL)):
        f, _ = c._simple_target(st, intent, NOW, None, cfg)
        assert f == 81.0


def test_bedtime_warm_start_and_the_rise_for_the_alarm():
    c, cfg = _c()
    f, why = c._simple_target(ControllerState.INDUCTION, ThermalIntent.ONSET_WARM, NOW, None, cfg)
    assert f == 81.0 + cfg.tunables.simple_bedtime_warm_f and "bedtime" in why
    alarm = datetime(2026, 12, 5, 7, 0)
    w = c.effective_wake_window_min()
    start, _ = c._simple_target(ControllerState.WAKE_WINDOW, ThermalIntent.WAKE_RAMP,
                                alarm - timedelta(minutes=w), alarm, cfg)
    half, _ = c._simple_target(ControllerState.WAKE_WINDOW, ThermalIntent.WAKE_RAMP,
                               alarm - timedelta(minutes=w / 2), alarm, cfg)
    end, _ = c._simple_target(ControllerState.WAKE_WINDOW, ThermalIntent.WAKE_RAMP,
                              alarm, alarm, cfg)
    assert start == 81.0 and abs(half - 82.0) < 1e-9 and end == 83.0


def test_nothing_else_moves_it_and_the_limits_hold():
    c, cfg = _c(neutral=97.0)
    f, _ = c._simple_target(ControllerState.MAINTENANCE, ThermalIntent.NEUTRAL, NOW, None, cfg)
    assert f == cfg.tunables.simple_max_f
    assert c._simple_target(ControllerState.IDLE, ThermalIntent.NEUTRAL, NOW, None, cfg) is None
    c.session_mode = "nap_cycle"                      # naps keep their own program
    assert c._simple_target(ControllerState.MAINTENANCE, ThermalIntent.NEUTRAL, NOW, None,
                            cfg) is None
