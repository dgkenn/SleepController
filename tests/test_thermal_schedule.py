"""The night's temperature schedule, end to end through the controller (docs/THERMAL_SCHEDULE.md):
no induction wind-down to the device minimum, warm maneuvers actually reach the water, a cold
awakening warms and lifts tonight's floor to neutral, and warmth never stacks past neutral + 2 F."""
from datetime import datetime, timedelta

from sleepctl.config import AppConfig
from sleepctl.controller.controller import SleepController
from sleepctl.models import (ContextRecord, ControllerState, NightObjective, SensorFrame,
                             SleepStage, ThermalIntent)


def _frame(ts, stage=SleepStage.UNKNOWN, hr=60.0, move=0.05, bed=84.0):
    f = SensorFrame(timestamp=ts, stage=stage, heart_rate=hr, movement=move, presence=True,
                    bed_temp_f=bed, data_age_seconds=5.0)
    f.hr_source = "apple_watch"
    return f


def _ctrl():
    c = SleepController(AppConfig.default())
    c.thermal.neutral_is_measured = True
    return c


def test_a_stuck_induction_never_winds_the_water_to_the_device_minimum():
    """Onset never confirmed + a body-warm cover (84 F): the water must stay above the floor."""
    c = _ctrl()
    t0 = datetime(2026, 12, 1, 21, 30)
    ctx = ContextRecord(date="2026-12-01", required_wake_time=t0 + timedelta(hours=9))
    recent, low = [], 200.0
    for k in range(0, 240):
        ts = t0 + timedelta(minutes=k)
        f = _frame(ts, stage=SleepStage.AWAKE, hr=72.0, move=0.6)   # awake all along
        d = c.decide(f, ctx, recent, ts)
        recent = (recent + [f])[-60:]
        if c.sm.state is ControllerState.INDUCTION:
            low = min(low, d.target_temp_f)
    floor = c.cfg.tunables.maintenance_floor_f - c.cfg.tunables.induction_floor_drop_f
    assert low >= floor - 1e-6


def test_the_body_warm_cover_no_longer_pins_warm_maneuvers_to_the_floor():
    c = _ctrl()
    th = c.thermal
    neutral = th.profile.neutral_f
    th.phase_offset_f = 1.0                                    # late-phase warmth
    f, _ = th.resolve(ThermalIntent.NEUTRAL, NightObjective.OPTIMIZE, False, neutral,
                      bed_temp_f=85.0, ambient_temp_f=None, now=datetime(2026, 12, 2, 5, 0))
    assert f > neutral + 0.5


def test_rescue_and_late_warmth_do_not_stack_past_neutral_plus_two():
    c = _ctrl()
    th = c.thermal
    th.phase_offset_f = 1.0
    neutral = th.profile.neutral_f
    tgt = th.target_for(ThermalIntent.SETTLE_COOL, NightObjective.OPTIMIZE, False, neutral,
                        settle_nudge_f=c.cfg.tunables.wake_recovery_warm_f)
    assert neutral + 1.0 < tgt <= neutral + 2.0 + 1e-6


def test_a_cold_awakening_lifts_tonights_floor_to_neutral():
    c = _ctrl()
    neutral = c.thermal.profile.neutral_f
    c._recovery_warm = c.cfg.tunables.wake_recovery_warm_f
    c._last_target_f = neutral                     # awoke on a bed at neutral -> a cold one
    c._note_cold_awakening()
    assert c.session_floor_f == neutral
    c2 = _ctrl()
    c2._recovery_warm = c2.cfg.tunables.wake_recovery_warm_f
    c2._last_target_f = neutral + 2.0              # already warm: not read as cold
    c2._note_cold_awakening()
    assert c2.session_floor_f is None


def test_an_empty_bed_after_the_wake_time_ends_the_night_even_with_stale_data():
    """2026-12-02: up at ~07:10, Watch stopped, the session sat in WAKE_RECOVERY at 08:40."""
    c = _ctrl()
    t0 = datetime(2026, 12, 2, 7, 20)
    wake = datetime(2026, 12, 2, 7, 0)
    ctx = ContextRecord(date="2026-12-01", required_wake_time=wake)
    c.sm.state = ControllerState.WAKE_RECOVERY
    c._sleep_onset_time = datetime(2026, 12, 1, 22, 30)
    for k in range(0, 20):
        ts = t0 + timedelta(minutes=k)
        f = SensorFrame(timestamp=ts, stage=SleepStage.UNKNOWN, presence=False,
                        data_age_seconds=3000.0)                 # wearable long gone
        c.decide(f, ctx, [], ts)
    assert c.sm.state is ControllerState.IDLE
