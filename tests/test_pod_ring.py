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


WEEKDAYS_ONLY = {"monday": True, "tuesday": True, "wednesday": True, "thursday": True,
                 "friday": True, "saturday": False, "sunday": False}


def _slot_client(now: datetime, slot: dict):
    """A client over one alarm slot that PUTs write back to (so a GET sees the last write)."""
    c = EightSleepDirectClient("u@example.com", "pw", timezone="America/New_York", side="right")
    c._user_id = "U"
    store = {"a": dict(slot)}
    calls = []

    async def req(method, url, json_body=None, **kw):
        calls.append((method, url, json_body))
        if method == "GET":
            return {"alarms": [dict(store["a"])]}
        if not url.endswith("/dismiss"):
            store["a"] = dict(json_body)
        return {}
    c._request = req
    c._local_now = lambda: now
    return c, calls, store


def _puts(calls):
    return [b for m, u, b in calls if m == "PUT" and not u.endswith("/dismiss")]


def test_the_deadline_alarm_keeps_the_slots_repeat_days():
    """Bug 2: the deadline write had no weekdays, so a weekday-only alarm became daily. Its days
    are kept; only the deadline's own day is added when the slot is off that day."""
    from types import SimpleNamespace
    slot = {**ORIG, "repeat": {"enabled": True, "weekDays": dict(WEEKDAYS_ONLY)}}
    c, calls, _ = _slot_client(datetime(2026, 12, 3, 22, 0), slot)        # Thursday night
    _run(c.set_wake_alarm(SimpleNamespace(time=datetime(2026, 12, 4, 7, 0), vibration_power=50)))
    assert _puts(calls)[-1]["repeat"]["weekDays"] == WEEKDAYS_ONLY       # Friday: unchanged
    assert _puts(calls)[-1]["skipNext"] is False                          # armed for tonight
    c, calls, _ = _slot_client(datetime(2026, 12, 4, 22, 0), slot)        # Friday night
    _run(c.set_wake_alarm(SimpleNamespace(time=datetime(2026, 12, 5, 7, 0), vibration_power=50)))
    assert _puts(calls)[-1]["repeat"]["weekDays"] == {**WEEKDAYS_ONLY, "saturday": True}


def test_a_ring_on_a_day_the_slot_is_off_still_sounds():
    slot = {**ORIG, "repeat": {"enabled": True, "weekDays": dict(WEEKDAYS_ONLY)}}
    c, calls, _ = _slot_client(datetime(2026, 12, 5, 6, 40), slot)        # Saturday morning
    _run(c.ring_now(60))
    assert _puts(calls)[-1]["repeat"]["weekDays"]["saturday"] is True
    _run(c.restore_alarm(skip_today=False))
    assert _puts(calls)[-1]["repeat"]["weekDays"] == WEEKDAYS_ONLY       # put back as it was


def test_a_no_vibration_wake_never_writes_a_buzz_and_leaves_the_users_alarm_alone():
    """Bug 1 (the Pod's half): a wake at strength 0 does not rewrite the slot; a slot that would
    buzz at this deadline has its vibration switched off."""
    from types import SimpleNamespace
    spec = SimpleNamespace(time=datetime(2026, 12, 4, 7, 0), vibration_power=0)
    c, calls, _ = _slot_client(datetime(2026, 12, 3, 22, 0), {**ORIG, "time": "06:15:00"})
    _run(c.set_wake_alarm(spec))
    assert _puts(calls) == []                         # the user's 06:15 alarm is theirs
    c, calls, _ = _slot_client(datetime(2026, 12, 3, 22, 0),
                               {**ORIG, "vibration": {"enabled": False, "powerLevel": 0}})
    _run(c.set_wake_alarm(spec))
    assert _puts(calls) == []                         # cannot buzz: nothing to write
    c, calls, _ = _slot_client(datetime(2026, 12, 3, 22, 0), {**ORIG, "time": "07:00:00"})
    _run(c.set_wake_alarm(spec))
    put = _puts(calls)[-1]
    assert put["time"] == "07:00:00" and put["vibration"]["enabled"] is False


def test_a_deadline_already_past_is_not_written():
    from types import SimpleNamespace
    c, calls, _ = _slot_client(datetime(2026, 12, 4, 7, 1), dict(ORIG))
    _run(c.set_wake_alarm(SimpleNamespace(time=datetime(2026, 12, 4, 7, 0), vibration_power=60)))
    assert _puts(calls) == []                         # it would only arm tomorrow's ring


def test_restore_skip_is_judged_against_the_real_deadline_across_midnight():
    """Bug 14: rung 23:50 for a 00:10 alarm, up at 23:55 -- 00:10 is not "later today", so the
    alarm was put back without skipping and rang 15 minutes later."""
    slot = {**ORIG, "time": "00:10:00"}
    c, calls, _ = _slot_client(datetime(2026, 12, 3, 23, 50), slot)
    _run(c.ring_now(60))
    c._local_now = lambda: datetime(2026, 12, 3, 23, 55)
    deadline = datetime(2026, 12, 4, 0, 10).timestamp()
    assert _run(c.restore_alarm(skip_today=True, deadline_unix=deadline))["skip_next"] is True
    c, calls, _ = _slot_client(datetime(2026, 12, 3, 23, 50), slot)       # no deadline given
    _run(c.ring_now(60))
    c._local_now = lambda: datetime(2026, 12, 3, 23, 55)
    assert _run(c.restore_alarm(skip_today=True))["skip_next"] is True
    c, calls, _ = _slot_client(datetime(2026, 12, 4, 0, 5), slot)         # deadline passed
    _run(c.ring_now(60))
    c._local_now = lambda: datetime(2026, 12, 4, 0, 20)
    out = _run(c.restore_alarm(skip_today=True, deadline_unix=deadline))
    assert out["skip_next"] is False                   # the next ring is tomorrow's


def test_cancel_skips_only_the_deadline_we_wrote():
    """Bug 6 (the Pod's half): a cleared wake's deadline alarm is skipped -- only ours, only
    while still ahead; the slot keeps its time and days."""
    from types import SimpleNamespace
    deadline = datetime(2026, 12, 4, 7, 0)
    c, calls, store = _slot_client(datetime(2026, 12, 4, 6, 35), dict(ORIG))
    _run(c.set_wake_alarm(SimpleNamespace(time=deadline, vibration_power=60)))
    out = _run(c.cancel_wake_alarm(deadline.timestamp()))
    assert out["cancelled"] is True
    assert store["a"]["skipNext"] is True and store["a"]["time"] == "07:00:00"
    # not ours (a fresh process, no word from the daemon): left alone
    c, calls, store = _slot_client(datetime(2026, 12, 4, 6, 35), {**ORIG, "time": "07:00:00"})
    assert _run(c.cancel_wake_alarm(deadline.timestamp()))["cancelled"] is False
    assert _run(c.cancel_wake_alarm(deadline.timestamp(), ours=True))["cancelled"] is True
    # another time, or a deadline already past: nothing to skip
    c, calls, store = _slot_client(datetime(2026, 12, 4, 6, 35), {**ORIG, "time": "06:15:00"})
    assert _run(c.cancel_wake_alarm(deadline.timestamp(), ours=True))["cancelled"] is False
    c, calls, store = _slot_client(datetime(2026, 12, 4, 7, 5), {**ORIG, "time": "07:00:00"})
    assert _run(c.cancel_wake_alarm(deadline.timestamp(), ours=True))["cancelled"] is False


def test_hue_never_switches_off_a_therapy_lamp_it_did_not_turn_on(monkeypatch):
    """Bug 13: after any restart the lamp state is unknown, and "off" went out on the first
    tick -- switching off a lamp the user had turned on."""
    import sleepctl.adapters.hue as hue
    sent = []
    monkeypatch.setattr(hue, "set_power", lambda ip, tok, ids, on: sent.append(on) or True)
    d = HueDawnDriver("1.2.3.4", "tok", ["1"], therapy_ids=["9"])
    d.set_therapy(False)
    assert sent == []                                  # not ours: left on
    d.set_therapy(True)
    d.set_therapy(False)
    assert sent == [True, False]                       # ours: switched off
    d2 = HueDawnDriver("1.2.3.4", "tok", ["1"], therapy_ids=["9"])
    d2.set_therapy(False, force=True)                  # the user's own "Light off"
    assert sent[-1] is False and len(sent) == 3
    d3 = HueDawnDriver("1.2.3.4", "tok", ["1"], therapy_ids=["9"])
    d3.adopt_therapy_on()                              # lit by us before a restart
    d3.set_therapy(False)
    assert len(sent) == 4 and sent[-1] is False


# ------------------------------------------------------------ "no alarm tonight" means no alarm
class _Slots:
    """The alarm endpoints with several slots; ``ignore_skip``: the server drops skipNext."""

    def __init__(self, now, slots, ignore_skip=False):
        self.slots = {s["id"]: dict(s) for s in slots}
        self.dismissed, self.puts, self.now = [], [], now
        self.c = EightSleepDirectClient("u@example.com", "pw", timezone="America/New_York",
                                        side="left")
        self.c._user_id = "U"
        self.c._local_now = lambda: self.now

        async def req(method, url, json_body=None, **kw):
            if method == "GET":
                return {"alarms": [dict(s) for s in self.slots.values()]}
            sid = url.split("/alarms/")[1].split("/")[0]
            if url.endswith("/dismiss"):
                self.dismissed.append(sid)
                return {}
            assert not set(json_body) & set(EightSleepDirectClient._ALARM_SERVER_FIELDS)
            self.puts.append(dict(json_body))
            body = dict(json_body)
            if ignore_skip:
                body.pop("skipNext", None)
            self.slots[sid] = {**self.slots[sid], **body}
            return {}
        self.c._request = req


def _slot(sid, hhmm, **kw):
    return {**ORIG, "id": sid, "time": f"{hhmm}:00",
            "repeat": {"enabled": True, "weekDays": {d: True for d in WEEKDAYS_ONLY}}, **kw}


NIGHT = datetime(2026, 12, 26, 21, 56)
NOON = datetime(2026, 12, 27, 12, 0).timestamp()


def test_quiet_silences_every_alarm_whoever_set_it_and_keeps_the_slots():
    """2026-12-27: a 07:36 alarm set in the Eight Sleep app, cleared at 21:56, still buzzed."""
    w = _Slots(NIGHT, [_slot("a", "07:36"), _slot("b", "09:00"), _slot("c", "13:00"),
                       _slot("d", "08:00", enabled=False)])
    out = _run(w.c.quiet_alarms(NOON))
    assert out == {"times": ["07:36", "09:00"], "still_on": [], "paused": []}
    assert w.slots["a"]["skipNext"] and w.slots["a"]["enabled"] and w.slots["a"]["time"] == "07:36:00"
    assert "skipNext" not in w.slots["c"] and "skipNext" not in w.slots["d"]
    assert _run(w.c.quiet_alarms(NOON))["times"] == [] and len(w.puts) == 2   # nothing twice


def test_quiet_switches_an_alarm_off_when_the_skip_does_not_take_and_back_on_later():
    w = _Slots(NIGHT, [_slot("a", "07:36")], ignore_skip=True)
    out = _run(w.c.quiet_alarms(NOON))
    assert out["paused"] == ["a"] and out["still_on"] == []
    assert w.slots["a"]["enabled"] is False
    _run(w.c.unquiet_alarms(paused=["a"], keep_skip=True))
    assert w.slots["a"]["enabled"] is True


def test_quiet_leaves_an_alarm_set_since():
    w = _Slots(NIGHT, [_slot("a", "07:36"), _slot("b", "08:15")])
    assert _run(w.c.quiet_alarms(NOON, only=["07:36"]))["times"] == ["07:36"]
    assert "skipNext" not in w.slots["b"]
    _run(w.c.unquiet_alarms(times=["07:36"]))
    assert w.slots["a"]["skipNext"] is False


def test_a_buzzing_alarm_is_stopped_and_only_a_buzzing_one():
    w = _Slots(datetime(2026, 12, 27, 7, 38), [_slot("a", "07:36"), _slot("b", "09:00")])
    assert _run(w.c.stop_any_ring()) == ["07:36"] and w.dismissed == ["a"]
    assert w.c.ringing_alarms() == []                 # stopped: no Stop buttons any more
    w = _Slots(datetime(2026, 12, 27, 7, 20), [_slot("a", "07:36")])
    assert _run(w.c.stop_any_ring()) == [] and w.dismissed == []


def test_a_one_night_alarm_does_not_stay_in_the_daily_slot():
    """The slot repeats every day: a one-night time written into it rang every morning after."""
    from types import SimpleNamespace
    slot = _slot("a", "08:30", enabled=False)
    w = _Slots(datetime(2026, 12, 25, 22, 0), [slot])
    for _ in range(2):                                # written twice: still the user's own kept
        _run(w.c.set_wake_alarm(SimpleNamespace(time=datetime(2026, 12, 26, 7, 36),
                                                vibration_power=50)))
    assert w.slots["a"]["time"] == "07:36:00" and w.slots["a"]["enabled"] is True
    w.now = datetime(2026, 12, 26, 8, 0)
    assert _run(w.c.put_back_slot(datetime(2026, 12, 26, 12, 0).timestamp()))["put_back"]
    assert w.slots["a"]["time"] == "08:30:00" and w.slots["a"]["enabled"] is False
    assert w.c.slot_before is None
    # an 08:30 alarm that was on does not buzz again this same morning
    w = _Slots(datetime(2026, 12, 25, 22, 0), [_slot("a", "08:30")])
    _run(w.c.set_wake_alarm(SimpleNamespace(time=datetime(2026, 12, 26, 7, 36), vibration_power=50)))
    w.now = datetime(2026, 12, 26, 8, 0)
    _run(w.c.put_back_slot(datetime(2026, 12, 26, 12, 0).timestamp()))
    assert w.slots["a"]["time"] == "08:30:00" and w.slots["a"]["skipNext"] is True


def test_a_slot_changed_in_the_eight_sleep_app_since_is_left_alone():
    from types import SimpleNamespace
    w = _Slots(datetime(2026, 12, 25, 22, 0), [_slot("a", "08:30")])
    _run(w.c.set_wake_alarm(SimpleNamespace(time=datetime(2026, 12, 26, 7, 36), vibration_power=50)))
    w.slots["a"]["time"] = "06:45:00"
    assert _run(w.c.put_back_slot(NOON)) == {"put_back": False}
    assert w.slots["a"]["time"] == "06:45:00" and w.c.slot_before is None
