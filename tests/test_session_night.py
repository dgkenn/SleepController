"""A session's samples keep the night they started in, and a night's summary is its own session
(2026-12-04 break test: a sleep past noon was split across two dates; a nap was rolled into the
evening's night)."""
from datetime import datetime, timedelta
from types import SimpleNamespace

from sleepctl.loop.cycle import ControlCycle
from sleepctl.loop.night_rollup import _main_session
from sleepctl.models import ControllerState


def test_the_night_date_is_fixed_at_session_start():
    c = ControlCycle.__new__(ControlCycle)
    t = datetime(2026, 12, 5, 3, 30)
    assert c.session_night_date(t, ControllerState.INDUCTION) == "2026-12-04"
    assert c.session_night_date(t + timedelta(hours=9, minutes=20),
                                ControllerState.MAINTENANCE) == "2026-12-04"     # 12:50
    assert c.session_night_date(t + timedelta(hours=9, minutes=30),
                                ControllerState.IDLE) == "2026-12-05"
    assert c.last_session_night == "2026-12-04"


def _row(state):
    return {"controller_state": state}


def test_the_summary_is_the_longest_session_of_the_date():
    t0 = datetime(2026, 12, 4, 14, 0)
    samples = [(t0 + timedelta(minutes=m), _row("maintenance")) for m in range(60)]        # nap
    samples += [(t0 + timedelta(hours=2, minutes=m), _row("idle")) for m in range(0, 360, 30)]
    night0 = datetime(2026, 12, 4, 22, 30)
    samples += [(night0 + timedelta(minutes=m), _row("maintenance")) for m in range(480)]
    out = _main_session(samples)
    assert out[0][0] == night0 and len(out) == 480
