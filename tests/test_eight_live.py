"""Eight Sleep's live feed: movement within seconds, presence fast-in / slow-out."""

import json
from datetime import datetime

from sleepctl.adapters.eight_live import EMPTY_AFTER_S, ENTER_ACTIVE_S, LiveState


def _line(vals):
    return json.dumps({"type": "piezo", "timestamp": "2026-11-30T23:52:17Z", "samples": vals})


STILL = [0.1, 0.2, 0.1, 0.1, 0.2, 0.1, 0.1, 0.2, 0.1, 0.1]


def test_a_person_is_seen_within_half_a_minute_and_moves_movement():
    s = LiveState()
    assert s.presence(now=0.0) is None                  # no stream: no information
    s.add_line(_line(STILL), now=1.0)
    assert s.presence(now=1.0) is None                  # one reading is not yet a person
    for t in range(2, ENTER_ACTIVE_S + 1):
        s.add_line(_line(STILL), now=float(t))
    assert s.presence(now=float(ENTER_ACTIVE_S)) is True    # a still sleeper is never zero
    assert s.movement(now=float(ENTER_ACTIVE_S)) < 0.01
    for t in range(31, 61):                              # half a minute of tossing
        s.add_line(_line([40, 60, 80, 100, 50, 40, 60, 80, 100, 50]), now=float(t))
    assert s.movement(now=60.0) > 0.5


def test_pump_bursts_on_an_empty_bed_are_not_a_person():
    """Measured 2026-11-30 on the empty Pod 3 while cooling: bursts of 3-7 s, up to 100, every
    few minutes (16 s when the bed was shaken by hand). None of it is someone in bed."""
    s = LiveState()
    seen = set()
    for t in range(0, 1800):
        burst = (t % 240) < 7 or 600 <= t < 616
        s.add_line(_line([100.0] * 10 if burst else [0.0] * 10), now=float(t))
        seen.add(s.presence(now=float(t)))
    assert True not in seen and s.presence(now=1799.0) is False


def test_empty_only_after_minutes_without_a_person():
    s = LiveState()
    for t in range(0, 60):
        s.add_line(_line([0.2] * 10), now=float(t))
    t = 60.0
    while t < 60 + EMPTY_AFTER_S + 120:
        s.add_line(_line([0.0] * 10), now=t)
        if t < 59 + EMPTY_AFTER_S:
            assert s.presence(now=t) is True            # minutes of stillness are not "gone"
        t += 1.0
    assert s.presence(now=t - 1) is False


def test_a_sleeper_with_sparse_activity_stays_in_bed():
    s = LiveState()
    for t in range(0, 60):
        s.add_line(_line(STILL), now=float(t))
    for t in range(60, 3600):                            # an hour at 12 active seconds a minute
        s.add_line(_line(STILL if t % 60 < 12 else [0.0] * 10), now=float(t))
        assert s.presence(now=float(t)) is True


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


def _client():
    from sleepctl.adapters.eightsleep_direct import EightSleepDirectClient
    return EightSleepDirectClient("u@example.com", "pw", timezone="America/New_York", side="right")


def test_a_closed_eight_session_under_an_occupied_bed_is_flagged():
    from datetime import timezone
    c = _client()
    now = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
    c._physiology = {"session_open": False, "presence_end": "2026-12-01T05:08:30.000Z"}
    assert c.eight_session_gap_min(now, True) == 51.5          # occupied, session closed
    assert c.eight_session_gap_min(now, False) is None         # the bed is empty: no gap
    assert c.eight_session_gap_min(now, None) is None          # no live feed: cannot tell
    c._physiology["session_open"] = True
    assert c.eight_session_gap_min(now, True) is None          # Eight Sleep still recording
    c._physiology = {}
    assert c.eight_session_gap_min(now, True) is None          # before the first session
    c._physiology = {"session_open": False, "presence_end": "2026-12-01T05:55:00.000Z"}
    assert c.eight_session_gap_min(now, True) is None          # under 15 min: processing lag


def test_watch_records_are_paged_and_parsed():
    import asyncio
    c = _client()
    c._user_id = "u"
    pages = [{"records": [{"data": {"startTime": "2026-12-01T05:00:00Z", "value": 61},
                           "source": {"app": "Someone's Apple Watch"}}], "nextToken": "t2"},
             {"records": [{"data": {"startTime": "2026-12-01T05:05:00Z", "value": "bad"}},
                          {"data": {"startTime": "2026-12-01T05:10:00Z", "value": 59.5},
                           "source": {"app": "Polar Flow"}}]}]
    seen = []

    async def fake(method, url, params=None, **kw):
        seen.append(params.get("nextToken"))
        return pages[len(seen) - 1]

    c._request = fake
    s, e = datetime(2026, 12, 1, 0, 0), datetime(2026, 12, 1, 12, 0)
    out = asyncio.run(c.fetch_watch_records("heart_rate", s, e))
    assert seen == [None, "t2"]
    assert out == [("2026-12-01T05:00:00Z", 61.0, "Someone's Apple Watch"),
                   ("2026-12-01T05:10:00Z", 59.5, "Polar Flow")]
