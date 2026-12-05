"""The wake warm-up is relative to the temperature you sleep at (2026-12-05).

The ramp temperature (config 74 F, or the grogginess learner's 70-86 F) is absolute. With a
learned neutral of 81 F a 74 F "warm-up" cooled the bed 7 F in the half hour before the alarm.
"""
from sleepctl.config import AppConfig
from sleepctl.controller.thermal import ThermalController
from sleepctl.models import NightObjective, ThermalIntent


def _tc(neutral, ramp, phase=0.0, bias=0.0):
    from dataclasses import replace
    tc = ThermalController(AppConfig.default())
    tc.profile = replace(tc.profile, neutral_f=neutral, wake_ramp_f=ramp)
    tc.phase_offset_f = phase
    tc.ambient_bias_f = bias
    return tc


def _wake(tc):
    return tc.target_for(ThermalIntent.WAKE_RAMP, NightObjective.OPTIMIZE, False)


def test_absolute_ramp_below_neutral_is_floored_above_it():
    tc = _tc(neutral=81.0, ramp=74.0)
    assert _wake(tc) == 82.0                       # neutral + 1 F margin, never 74


def test_late_warmth_counts_and_cooling_bias_does_not():
    assert _wake(_tc(81.0, 74.0, phase=1.0)) == 83.0
    assert _wake(_tc(81.0, 74.0, phase=1.0, bias=-1.5)) == 83.0   # a room cooling bias ignored
    assert _wake(_tc(81.0, 74.0, phase=0.0, bias=1.0)) == 83.0    # a warming one counts


def test_a_warmer_learned_ramp_still_wins():
    assert _wake(_tc(70.0, 78.0)) == 78.0
    assert _wake(_tc(70.0, 70.5)) == 71.0


def test_resolve_wake_ramp_never_commands_below_sleeping_temperature():
    tc = _tc(81.0, 74.0, phase=1.0)
    f, _ = tc.resolve(ThermalIntent.WAKE_RAMP, NightObjective.OPTIMIZE, False, 83.0,
                      ambient_temp_f=74.0)
    assert f >= 83.0


def test_margin_is_a_tunable():
    tc = _tc(81.0, 74.0)
    tc.cfg.tunables.wake_ramp_min_above_neutral_f = 0.0
    assert _wake(tc) == 81.0
