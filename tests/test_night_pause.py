"""A mid-night bed exit pauses the night; it does not end it (2026-12-01)."""
from datetime import datetime, timedelta

from sleepctl.config import AppConfig
from sleepctl.controller.controller import SleepController
from sleepctl.models import ContextRecord, ControllerState, SensorFrame, SleepStage


def _frame(now, **kw):
    d = dict(timestamp=now, stage=SleepStage.LIGHT, stage_confidence=0.9, heart_rate=58.0, hrv=65.0,
             respiratory_rate=14.0, movement=0.05, presence=True, bed_temp_f=70.0,
             room_temp_f=68.0, data_age_seconds=5.0)
    d.update(kw)
    return SensorFrame(**d)


def _asleep(controller, now, ctx):
    recent = []
    for i in range(40):
        f = _frame(now, stage=SleepStage.LIGHT if i > 15 else SleepStage.AWAKE)
        controller.decide(f, ctx, recent, now)
        recent.append(f)
        now += timedelta(minutes=1)
    assert controller.sm.state is not ControllerState.IDLE
    return now, recent


def _empty(now):
    return _frame(now, presence=False, heart_rate=None, hrv=None, respiratory_rate=None,
                  stage=SleepStage.AWAKE, stage_confidence=None)


def test_a_bathroom_trip_pauses_and_the_same_night_resumes():
    cfg = AppConfig.default()
    c = SleepController(cfg)
    ctx = ContextRecord(date="2026-12-01", required_wake_time=datetime(2026, 12, 1, 7, 30))
    now, recent = _asleep(c, datetime(2026, 12, 1, 0, 0), ctx)
    state, entry = c.sm.state, c._bed_entry_time
    for _ in range(12):                                   # 12 minutes out of bed
        d = c.decide(_empty(now), ctx, recent, now)
        assert c.sm.state is state and "night paused" in d.reason
        now += timedelta(minutes=1)
    d = c.decide(_frame(now, stage=SleepStage.AWAKE), ctx, recent, now)   # back in bed
    assert c.sm.state is not ControllerState.IDLE and "night paused" not in d.reason
    assert c._bed_entry_time == entry                     # same night, same bed entry
    assert len(c.night_pauses) == 1 and c.night_pauses[0]["min"] == 12.0


def test_away_too_long_ends_the_night():
    cfg = AppConfig.default()
    cfg.tunables.bed_exit_pause_max_min = 30.0
    c = SleepController(cfg)
    ctx = ContextRecord(date="2026-12-01", required_wake_time=datetime(2026, 12, 1, 9, 0))
    now, recent = _asleep(c, datetime(2026, 12, 1, 1, 0), ctx)
    for _ in range(35):
        c.decide(_empty(now), ctx, recent, now)
        now += timedelta(minutes=1)
    assert c.sm.state is ControllerState.IDLE and c._away_since is None
    assert "night ended" in c.sm.reason


def test_after_the_wake_time_getting_up_still_ends_the_night():
    cfg = AppConfig.default()
    c = SleepController(cfg)
    ctx = ContextRecord(date="2026-12-01", required_wake_time=datetime(2026, 12, 1, 0, 35))
    now, recent = _asleep(c, datetime(2026, 12, 1, 0, 0), ctx)
    assert now > ctx.required_wake_time
    for _ in range(4):                        # the bed reads empty for 3+ minutes
        c.decide(_empty(now), ctx, recent, now)
        now += timedelta(minutes=1)
    assert c.sm.state is ControllerState.IDLE and not c.night_pauses


def test_pause_off_keeps_the_old_rule():
    cfg = AppConfig.default()
    cfg.tunables.bed_exit_pause_max_min = 0.0
    c = SleepController(cfg)
    ctx = ContextRecord(date="2026-12-01", required_wake_time=datetime(2026, 12, 1, 7, 30))
    now, recent = _asleep(c, datetime(2026, 12, 1, 0, 0), ctx)
    d = c.decide(_empty(now), ctx, recent, now)
    assert "night paused" not in d.reason and not c.night_pauses


def test_getting_up_again_before_falling_asleep_ends_the_session():
    """2026-12-03 19:17 lay down, 19:41 got up for the evening: the session sat paused in
    INDUCTION until the 90-minute limit, conditioning an empty bed."""
    cfg = AppConfig.default()
    c = SleepController(cfg)
    ctx = ContextRecord(date="2026-12-03", required_wake_time=datetime(2026, 12, 4, 6, 12))
    now = datetime(2026, 12, 3, 19, 17)
    recent = []
    for _ in range(20):                                   # lying awake, not asleep
        f = _frame(now, stage=SleepStage.AWAKE, heart_rate=80.0, movement=0.3)
        c.decide(f, ctx, recent, now)
        recent.append(f)
        now += timedelta(minutes=1)
    assert c.sm.state is ControllerState.INDUCTION
    for _ in range(8):                                    # a quick trip: still paused
        c.decide(_empty(now), ctx, recent, now)
        now += timedelta(minutes=1)
    assert c.sm.state is ControllerState.INDUCTION
    for _ in range(5):                                    # past 10 min: the session ends
        c.decide(_empty(now), ctx, recent, now)
        now += timedelta(minutes=1)
    assert c.sm.state is ControllerState.IDLE and "night ended" in c.sm.reason
