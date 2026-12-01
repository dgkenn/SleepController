"""Eight Sleep's live feed: movement within seconds, presence fast-in / slow-out."""

import json
from datetime import datetime

from sleepctl.adapters.eight_live import EMPTY_AFTER_S, LiveState


def _line(vals):
    return json.dumps({"type": "piezo", "timestamp": "2026-11-30T23:52:17Z", "samples": vals})


def test_activity_marks_presence_at_once_and_moves_movement():
    s = LiveState()
    assert s.presence(now=0.0) is None                  # no stream: no information
    s.add_line(_line([0.1, 0.2, 0.1, 0.1, 0.2, 0.1, 0.1, 0.2, 0.1, 0.1]), now=1.0)
    assert s.presence(now=1.0) is True                  # a still sleeper is not zero
    s.add_line(_line([40, 60, 80, 100, 50, 40, 60, 80, 100, 50]), now=2.0)
    assert s.movement(now=2.0) > 0.5


def test_empty_only_after_minutes_of_exact_zero():
    s = LiveState()
    s.add_line(_line([0.2] * 10), now=0.0)
    t = 1.0
    while t < EMPTY_AFTER_S + 10:
        s.add_line(_line([0.0] * 10), now=t)
        if t < EMPTY_AFTER_S - 1:
            assert s.presence(now=t) is True            # a minute of stillness is not "gone"
        t += 1.0
    assert s.presence(now=t - 1) is False


def test_stale_stream_says_nothing_and_junk_is_ignored():
    s = LiveState()
    assert not s.add_line("not json", now=0.0)
    assert not s.add_line(json.dumps({"type": "other"}), now=0.0)
    s.add_line(_line([5] * 10), now=0.0)
    assert s.presence(now=100.0) is None and s.movement(now=100.0) is None


def test_presence_starts_a_night_only_in_the_evening():
    from sleepctl.config import AppConfig
    from sleepctl.controller.state_machine import ControllerState, SleepStateMachine
    from sleepctl.models import SensorFrame

    sm = SleepStateMachine(AppConfig.default())
    day = datetime(2026, 12, 1, 15, 0)
    f = SensorFrame(timestamp=day, presence=True)
    assert sm.transition(f, day, False, None) is ControllerState.IDLE
    night = datetime(2026, 12, 1, 22, 30)
    assert sm.transition(SensorFrame(timestamp=night, presence=True), night, False,
                         None) is ControllerState.INDUCTION
