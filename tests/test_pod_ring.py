"""Smart-wake vibration on the Pod: the alarm is moved to ring at the controller's chosen moment
(RISE, exact, no Pod smart window) and put back afterwards, skipping today's ring only when the
original time is still to come today."""

import asyncio
from datetime import datetime

from sleepctl.adapters.eightsleep_direct import EightSleepDirectClient
from sleepctl.adapters.hue import HueDawnDriver

ORIG = {"id": "a1", "enabled": True, "time": "06:00:00",
        "repeat": {"enabled": True, "weekDays": {"monday": True}},
        "vibration": {"enabled": True, "powerLevel": 100, "pattern": "RISE"},
        "thermal": {"enabled": False, "level": 0},
        "smart": {"lightSleepEnabled": True, "sleepCapEnabled": True, "sleepCapMinutes": 30},
        "audio": {"enabled": False, "trackId": "x", "level": 0}, "snoozing": False,
        "nextTimestamp": "2026-12-03T11:00:00Z", "skippedUntil": None}


def _client(now: datetime):
    c = EightSleepDirectClient("u@example.com", "pw", timezone="America/New_York", side="right")
    c._user_id = "U"
    calls = []

    async def req(method, url, json_body=None, **kw):
        calls.append((method, url, json_body))
        if method == "GET":
            return {"alarms": [dict(ORIG)]}
        return {}
    c._request = req
    c._local_now = lambda: now
    return c, calls


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_ring_now_moves_the_alarm_a_minute_ahead_exact_and_building():
    c, calls = _client(datetime(2026, 12, 3, 5, 41, 30))
    res = _run(c.ring_now(100))
    put = [b for m, u, b in calls if m == "PUT"][-1]
    assert put["id"] == "a1"
    assert put["time"] == "05:43:00"              # next whole minute at least 45 s ahead
    assert put["vibration"] == {"enabled": True, "powerLevel": 100, "pattern": "RISE"}
    assert put["smart"]["lightSleepEnabled"] is False    # rings exactly then
    assert put["audio"]["enabled"] is False
    assert res["orig"]["time"] == "06:00:00"
    assert "nextTimestamp" not in res["orig"]     # server fields are never written back


def test_restore_skips_today_only_when_the_alarm_is_still_ahead_today():
    c, calls = _client(datetime(2026, 12, 3, 5, 50))
    _run(c.ring_now(100))
    out = _run(c.restore_alarm(skip_today=True))
    put = [b for m, u, b in calls if m == "PUT" and not u.endswith("/dismiss")][-1]
    assert put["time"] == "06:00:00" and put["smart"] == ORIG["smart"]
    assert out["skip_next"] is True
    assert any(u.endswith("/a1/dismiss") for m, u, b in calls)
    # after the original time: nothing to skip (the next ring is tomorrow's)
    c, calls = _client(datetime(2026, 12, 3, 6, 10))
    _run(c.ring_now(100))
    assert _run(c.restore_alarm(skip_today=True))["skip_next"] is False
    # still in bed: no skip, the deadline rings as the backstop
    c, calls = _client(datetime(2026, 12, 3, 5, 50))
    _run(c.ring_now(100))
    assert _run(c.restore_alarm(skip_today=False))["skip_next"] is False


def test_restore_works_from_a_persisted_copy_after_a_restart():
    c, calls = _client(datetime(2026, 12, 3, 5, 50))
    out = _run(c.restore_alarm(skip_today=True, orig=dict(ORIG)))
    put = [b for m, u, b in calls if m == "PUT" and not u.endswith("/dismiss")][-1]
    assert put["time"] == "06:00:00" and "nextTimestamp" not in put
    assert out["skip_next"] is True


def test_the_deadline_alarm_has_no_pod_smart_window():
    from types import SimpleNamespace
    c, calls = _client(datetime(2026, 12, 2, 22, 0))
    c._alarm_id = "a1"
    _run(c.set_wake_alarm(SimpleNamespace(time="06:00:00", vibration_power=100, window_min=30)))
    put = [b for m, u, b in calls if m == "PUT"][-1]
    assert put["smart"]["lightSleepEnabled"] is False and put["time"] == "06:00:00"


def test_hue_never_switches_off_lights_it_did_not_turn_on(monkeypatch):
    import sleepctl.adapters.hue as hue
    sent = []
    monkeypatch.setattr(hue, "apply", lambda ip, tok, t, level, kind="group", **k:
                        sent.append(level) or True)
    d = HueDawnDriver("1.2.3.4", "tok", ["1"])
    d.set_level(0.0)                  # startup, outside the wake window
    assert sent == []
    d.set_level(0.4)                  # our sunrise
    d.set_level(0.0)                  # alarm cleared: undo our sunrise
    assert sent == [0.4, 0.0]
    d.set_level(1.0)                  # the wake: full
    d.release()
    d.set_level(0.0)                  # after the wake: left on
    assert sent == [0.4, 0.0, 1.0]


def test_the_sunrise_starts_at_the_dimmest_warm_light_and_the_bridge_fades_it(monkeypatch):
    import sleepctl.adapters.hue as hue
    sent = []
    monkeypatch.setattr(hue, "_req", lambda m, url, body=None, timeout=4.0: sent.append(body))
    monkeypatch.setattr(hue.time, "sleep", lambda s: None)
    d = HueDawnDriver("1.2.3.4", "tok", ["1"])
    assert d.sunrise(600.0)
    first, second = sent
    assert first["on"] and first["bri"] == 1 and first["ct"] >= 450 and first["transitiontime"] == 0
    assert second["bri"] == 254 and second["ct"] == 250 and second["transitiontime"] == 6000
    d.release()
    d.set_level(0.0)                    # after the wake the lights are the user's
    assert len(sent) == 2


def test_the_pods_own_phase_levels_are_parked_at_ours_in_one_write():
    c, calls = _client(datetime(2026, 12, 3, 12, 0))
    smart = {"enabled": False, "bedTimeLevel": 50, "initialSleepLevel": -20, "finalSleepLevel": 20}

    async def req(method, url, json_body=None, **kw):
        calls.append((method, url, json_body))
        if method == "GET":
            return {"smart": dict(smart)}
        smart.update(json_body["smart"])
        return {}
    c._request = req
    res = _run(c.park_phase_levels(-41))
    assert res["changed"] and res["before"]["finalSleepLevel"] == 20
    put = [b for m, u, b in calls if m == "PUT"][-1]["smart"]
    assert put == {"enabled": False, "bedTimeLevel": -41, "initialSleepLevel": -41,
                   "finalSleepLevel": -41}
    assert _run(c.park_phase_levels(-43))["changed"] is False     # within tolerance: no write
