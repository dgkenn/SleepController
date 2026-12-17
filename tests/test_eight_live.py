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


def _breathing_line(t, rate_per_min, amp=0.3, base=0.2):
    import math as _m
    vals = [round(base + amp * (1 + _m.sin(2 * _m.pi * rate_per_min / 60.0 * (t + k / 10.0))), 2)
            for k in range(10)]
    return _line(vals)


def test_breathing_rate_comes_from_the_still_bed_signal():
    s = LiveState()
    for t in range(0, 130):
        s.add_line(_breathing_line(t, 14.0), now=float(t))
    b = s.breathing(now=129.0)
    assert b is not None and abs(b["rate"] - 14.0) <= 0.6 and b["regularity"] > 0.3


def test_no_breathing_estimate_while_moving_empty_or_too_soon():
    s = LiveState()
    for t in range(0, 60):
        s.add_line(_breathing_line(t, 14.0), now=float(t))
    assert s.breathing(now=59.0) is None                       # not two minutes yet
    for t in range(60, 130):
        s.add_line(_line([80.0] * 10) if t == 100 else _breathing_line(t, 14.0), now=float(t))
    assert s.breathing(now=129.0) is None                      # a movement in the window
    e = LiveState()
    for t in range(0, 130):
        e.add_line(_line([0.0] * 10), now=float(t))
    assert e.breathing(now=129.0) is None                      # empty bed


def test_the_recorder_keeps_each_night_in_its_own_file(tmp_path):
    import gzip as _gz
    import time as _time
    from sleepctl.adapters.eight_live import LiveRecorder
    r = LiveRecorder(str(tmp_path), keep_days=2)
    base = _time.mktime((2026, 12, 1, 23, 0, 0, 0, 0, -1))      # 23:00 local
    r.write("a", now=base)
    r.write("b", now=base + 3 * 3600)                          # 02:00: same night
    r.write("c", now=base + 14 * 3600)                         # 13:00 next day: next night
    r.write("d", now=base + 38 * 3600)                         # and the one after
    r.close()
    files = sorted(p.name for p in tmp_path.iterdir())
    assert len(files) == 2                                     # oldest pruned (keep_days=2)
    first = [json.loads(x)["line"] for x in _gz.open(tmp_path / files[0], "rt")]
    assert first == ["c"]


def test_bed_breathing_is_the_median_of_recent_estimates_and_feeds_the_frame():
    c = _client()

    class _Live:
        seq = [14.0, 13.8, 27.2, 14.1, 13.9]

        def breathing(self):
            return {"rate": self.seq.pop(0), "regularity": 0.3} if self.seq else None

        def fresh(self):
            return True

        def movement(self):
            return 0.0

        def presence(self):
            return True

        def summary(self):
            return {}

    c.live = _Live()
    got = [c.bed_breathing()["rate"] for _ in range(5)]
    assert got[2] == 14.0 and got[-1] == 14.0              # the 27.2 echo never comes through
    c.live.seq = [14.2]
    f = c.read_frame()
    assert f.respiratory_rate == 14.1 and f.respiratory_rate_source == "pod_live"


def test_eight_sleep_heart_rate_and_hrv_are_cleaned_and_rmssd_is_the_hrv():
    """Shape of the Pod 3's first night (synthetic values): an ``hrv`` series that opens with
    implausible hundreds of ms while the sleeper is still moving, an ``rmssd`` series (what Eight Sleep's own HRV score uses), a
    literal "None", and 5-minute heart rate."""
    c = _client()
    day = {"incomplete": True, "presenceStart": "2026-12-01T04:01:00.000Z", "sessions": [{
        "presenceEnd": None, "stages": [{"stage": "light", "duration": 600}],
        "timeseries": {
            "heartRate": [["2026-12-01T04:30:00.000Z", 70.0], ["2026-12-01T04:35:00.000Z", "None"],
                          ["2026-12-01T04:40:00.000Z", 69.0], ["2026-12-01T04:45:00.000Z", 400.0]],
            "hrv": [["2026-12-01T04:30:00.000Z", 480.0], ["2026-12-01T04:40:00.000Z", 25.0]],
            "rmssd": [["2026-12-01T04:35:00.000Z", 20.0], ["2026-12-01T04:40:00.000Z", 15.0]]}}]}
    p = c._extract_latest_physiology([day])
    assert p["heart_rate"] == 69.0 and p["hrv"] == 15.0 and p["hrv_metric"] == "rmssd"
    assert [v for _, v in p["hr_history"]] == [70.0, 69.0]
    assert p["sample_time"] == "2026-12-01T04:40:00.000Z" and p["session_open"] is True
    del day["sessions"][0]["timeseries"]["rmssd"]
    p = c._extract_latest_physiology([day])
    assert p["hrv"] == 25.0 and p["hrv_metric"] == "hrv"      # the 480 never gets through


def test_a_fifteen_minute_old_point_is_still_current():
    from datetime import timedelta, timezone
    from sleepctl.adapters.eightsleep_direct import PHYSIOLOGY_STALE_S
    c = _client()
    t = (datetime.now(timezone.utc) - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    c._physiology = {"heart_rate": 70.0, "hrv": 15.0, "sample_time": t,
                     "hr_history": [(1.0, 70.0), (2.0, 71.0)]}
    f = c.read_frame()
    assert PHYSIOLOGY_STALE_S >= 15 * 60 and f.heart_rate == 70.0 and f.hrv == 15.0
    assert f.hr_history == [(1.0, 70.0), (2.0, 71.0)]


def test_autopilot_off_also_switches_off_the_pod3_level_suggestions():
    import asyncio
    c = _client()
    c._user_id = "u"
    calls = []
    state = {"autopilotMode": "automatic", "autopilotEnabled": True, "autopilotOptions": {"a": 1}}

    async def fake(method, url, params=None, json_body=None, **kw):
        calls.append((method, url.rsplit("/", 1)[-1], json_body))
        if url.endswith("level-suggestions-mode"):
            if method == "GET":
                return dict(state)
            state.update(json_body)
            return {}
        if url.endswith("temperature") and method == "GET":
            return {"smart": {"bedTimeLevel": 50}}
        return {}

    c._request = fake
    asyncio.run(c.set_autopilot(False))
    put = [b for m, u, b in calls if m == "PUT" and u == "level-suggestions-mode"]
    assert put == [{"autopilotMode": "automatic", "autopilotEnabled": False,
                    "autopilotOptions": {"a": 1}}]                  # mode and options kept
    assert asyncio.run(c.set_level_suggestions(False)) is False     # already off: no write


def test_the_app_alarm_is_read_and_its_pattern_kept_for_the_smart_wake():
    import asyncio
    from types import SimpleNamespace
    c = _client()
    c._user_id = "u"
    alarm = {"id": "a1", "enabled": True, "time": "07:30:00", "nextTimestamp": "2026-12-02T12:30:00Z",
             "vibration": {"enabled": True, "powerLevel": 100, "pattern": "RISE"},
             "repeat": {"enabled": True, "weekDays": {}}}
    puts = []

    async def fake(method, url, params=None, json_body=None, **kw):
        if method == "GET" and url.endswith("/alarms"):
            return {"alarms": [alarm, {"id": "a2", "enabled": False, "time": "06:00:00"}]}
        if method == "PUT":
            puts.append(json_body)
        return {}

    c._request = fake
    a = asyncio.run(c.refresh_app_alarm())
    assert a["time"] == "07:30" and a["vibration"]["powerLevel"] == 100
    asyncio.run(c.set_wake_alarm(SimpleNamespace(time="07:30", vibration_power=60, window_min=30)))
    assert puts[-1]["vibration"]["pattern"] == "RISE" and puts[-1]["time"] == "07:30:00"


def test_eight_sleep_history_is_backfilled_in_chunks_and_kept_whole(tmp_path):
    import asyncio
    import sqlite3
    from sleepctl.learning.wearable_consensus import store_eight_nights
    c = _client()
    c._user_id = "u"
    windows = []
    # A night inside the 90 days asked for, counted back from today (a fixed 2026-12-01 was
    # only inside them until March).
    from datetime import date, timedelta
    day = (date.today() - timedelta(days=14)).isoformat()
    night = {"day": day, "sessions": [{"ts": f"{day}T04:01:00.000Z",
              "stages": [{"stage": "light", "duration": 600}],
              "timeseries": {"heartRate": [[f"{day}T04:30:00.000Z", 70]]}}]}

    async def fake(method, url, params=None, **kw):
        windows.append((params["from"], params["to"]))
        return {"days": [night] if params["from"] <= day < params["to"] else
                [{"day": params["from"], "sessions": []}]}

    c._request = fake
    days = asyncio.run(c.backfill_history(days_back=90, chunk_days=30))
    assert len(windows) == 3 and [d["day"] for d in days] == [day]
    assert c.pod_hypnogram and c.pod_hypnogram[0]["stage"]
    conn = sqlite3.connect(str(tmp_path / "e.db"))
    assert store_eight_nights(conn, days) == 1 and store_eight_nights(conn, days) == 0
    night["sessions"][0]["timeseries"]["heartRate"].append([f"{day}T04:35:00.000Z", 71])
    assert store_eight_nights(conn, days) == 1                  # the night grew: replaced
    assert conn.execute("SELECT n_sessions FROM eight_nights").fetchone()[0] == 1
