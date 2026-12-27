"""\"No alarm tonight\" silences the bed itself, whoever set the alarm, and says so only once the
bed has confirmed it (2026-12-27: an Eight Sleep app alarm cleared at 21:56 buzzed at 07:36)."""

from datetime import datetime, timedelta

import pytest

from sleepctl.adapters.eightsleep_direct import EightSleepDirectClient

from test_wake_night_e2e import (Clock, FakePod, _clock, _cmd, _daemon, _restart,  # noqa: F401
                                  _run, _tick, _until)

DAYS = {d: True for d in EightSleepDirectClient._WEEKDAYS}


class SlotPod(FakePod):
    """The night test's bed with the real client's alarm code over an in-memory server."""

    def __init__(self, slots, offline=False):
        super().__init__()
        self.slots = {s["id"]: dict(s) for s in slots}
        self.offline, self.dismissed = offline, []
        c = EightSleepDirectClient("u@example.com", "pw", timezone="America/New_York", side="left")
        c._user_id = "U"
        c._local_now = lambda: Clock.t

        async def req(method, url, json_body=None, **kw):
            if self.offline:
                raise ConnectionError("offline")
            if method == "GET":
                return {"alarms": [dict(s) for s in self.slots.values()]}
            sid = url.split("/alarms/")[1].split("/")[0]
            if url.endswith("/dismiss"):
                self.dismissed.append((sid, Clock.t.strftime("%H:%M")))
            else:
                self.slots[sid] = {**self.slots[sid], **json_body}
            return {}
        c._request = req
        self.real = c
        for name in ("quiet_alarms", "unquiet_alarms", "stop_any_ring", "due_alarms",
                     "ringing_alarms", "slot_ring_unix", "put_back_slot", "set_wake_alarm",
                     "cancel_wake_alarm"):
            setattr(self, name, getattr(c, name))

    slot_before = property(lambda s: s.real.slot_before,
                           lambda s, v: setattr(s.real, "slot_before", v))

    async def update(self, user=True, device=True):
        if not self.offline:
            self.app_alarm = await self.real.refresh_app_alarm()

    def would_buzz(self, at):
        """Would the bed itself buzz at ``at``?"""
        return [s["id"] for s in self.slots.values()
                if s["enabled"] and not s.get("skipNext") and s["time"][:5] == at.strftime("%H:%M")
                and s["repeat"]["weekDays"][EightSleepDirectClient._WEEKDAYS[at.weekday()]]]


def _slot(sid="a", hhmm="07:36", nxt="2026-12-04", **kw):
    return {"id": sid, "enabled": True, "time": f"{hhmm}:00",
            "repeat": {"enabled": True, "weekDays": dict(DAYS)},
            "vibration": {"enabled": True, "powerLevel": 50, "pattern": "RISE"},
            "smart": {}, "nextTimestamp": f"{nxt}T{hhmm}:00", **kw}


RING = datetime(2026, 12, 4, 7, 36)


def _bed(d):
    return d._bed_alarm_status()


def _ticks(d, n):
    for _ in range(n):
        _run(d.client.update())
        _tick(d)


def _night(client):
    d = _daemon(client)
    _ticks(d, 3)
    return d


def test_clearing_an_eight_sleep_app_alarm_silences_the_bed():
    d = _night(SlotPod([_slot()]))
    assert d.wake["source"] == "eight_sleep_app"
    assert _bed(d)["state"] == "armed" and _bed(d)["time"] == "07:36"
    _cmd(d, "clear_wake")
    _ticks(d, 1)
    assert d.client.would_buzz(RING) == []
    assert _bed(d)["state"] == "off_tonight"
    assert d.client.slots["a"]["enabled"] is True          # tomorrow's alarm is still the user's
    d = _restart(d)
    _ticks(d, 3)
    assert d.wake is None and d.client.would_buzz(RING) == []


def test_off_is_not_claimed_until_the_bed_has_it_and_is_retried():
    d = _night(SlotPod([_slot()]))
    d.client.offline = True
    _cmd(d, "clear_wake")
    _ticks(d, 3)
    assert _bed(d)["state"] == "still_on" and d.client.would_buzz(RING)
    d = _restart(d)                                          # the retry survives a restart
    d.client.offline = False
    _ticks(d, 1)
    assert _bed(d)["state"] == "off_tonight" and d.client.would_buzz(RING) == []


def test_an_alarm_nobody_armed_here_shows_the_stop_buttons_and_alarm_off_stops_it():
    pod = SlotPod([_slot()])
    Clock.t = datetime(2026, 12, 4, 7, 30)                   # too late to be adopted
    d = _night(pod)
    assert d.wake is None and d._wake_alert_status()["ringing"] is False
    Clock.t = datetime(2026, 12, 4, 7, 37)
    _ticks(d, 1)
    assert d._wake_alert_status()["ringing"] is True
    _cmd(d, "alarm_off")
    _ticks(d, 1)
    assert [s for s, _ in pod.dismissed] == ["a"]
    assert d._wake_alert_status()["ringing"] is False


def test_alarm_off_stops_the_deadline_alarm_itself():
    """The deadline alarm (not a smart-wake ring) was never dismissed by "Alarm off"."""
    pod = SlotPod([_slot()])
    d = _night(pod)
    Clock.t = datetime(2026, 12, 4, 7, 37)
    _cmd(d, "alarm_off")
    _ticks(d, 1)
    assert [s for s, _ in pod.dismissed] == ["a"]


@pytest.mark.parametrize("hour,quiet", [(6, True), (21, False)])
def test_im_awake_silences_the_morning_but_not_from_the_evening(hour, quiet):
    d = _night(SlotPod([_slot()]))
    Clock.t = datetime(2026, 12, 4 if hour < 12 else 3, hour, 30)
    _cmd(d, "woke_up")
    _ticks(d, 1)
    assert (d.client.would_buzz(RING) == []) is quiet


def test_turning_it_back_on_rings_again():
    d = _night(SlotPod([_slot()]))
    _cmd(d, "clear_wake")
    _ticks(d, 2)
    _cmd(d, "set_wake", {"wake_time": "07:36", "vibration_power": 50})
    _ticks(d, 1)
    assert _bed(d)["state"] == "armed" and d.client.would_buzz(RING) == ["a"]


def test_a_new_alarm_in_the_eight_sleep_app_after_the_clear_is_a_new_alarm():
    d = _night(SlotPod([_slot()]))
    _cmd(d, "clear_wake")
    _ticks(d, 2)
    d.client.slots["b"] = _slot("b", "06:15")
    d._quiet_mono = -1e9                                     # the periodic look happens now
    _ticks(d, 3)
    assert d.client.would_buzz(datetime(2026, 12, 4, 6, 15)) == ["b"]
    assert d.wake and d.wake["wake_time"] == "06:15"
    assert d.client.would_buzz(RING) == []


def test_an_alarm_skipped_in_the_eight_sleep_app_is_not_armed():
    d = _night(SlotPod([_slot(skippedUntil="2026-12-04T07:36:00", skipNext=True)]))
    assert d.wake is None


def test_a_one_night_alarm_leaves_the_bed_as_it_was():
    """An alarm set here for one night stayed in the bed's daily slot and rang every morning."""
    d = _daemon(SlotPod([_slot(hhmm="09:00", enabled=False)]))
    _cmd(d, "set_wake", {"wake_time": "07:36", "vibration_power": 50})
    _until(d, 7, 10)                                         # the whole night, minute by minute
    assert d.client.slots["a"]["time"] == "07:36:00" and d.client.slots["a"]["enabled"]
    d = _restart(d)
    Clock.t = datetime(2026, 12, 4, 8, 40)
    _ticks(d, 2)
    assert d.client.slots["a"]["time"] == "09:00:00" and d.client.slots["a"]["enabled"] is False
    assert d.client.would_buzz(RING + timedelta(days=1)) == []
