"""Snooze: the bed stops vibrating, the lights go off, then it all starts again."""
from __future__ import annotations

from datetime import datetime

from sleepctl.models import SleepStage

from test_wake_night_e2e import (_clock, _cmd, _daemon, _restart, _run, _sleeper,  # noqa: F401
                                 _until, Clock, FakePod)


class SnoozePod(FakePod):
    async def stop_ringing(self):
        self.log.append(("stop", Clock.t.strftime("%H:%M")))
        return True


def _surface_at(hh, mm):
    return {datetime(2026, 12, 4, hh, mm): lambda dd: setattr(
        dd.client, "frame_fn", _sleeper(SleepStage.LIGHT, movement=0.5, hr=66)),
        datetime(2026, 12, 4, hh, mm + 1): lambda dd: setattr(dd.client, "frame_fn", _sleeper())}


def _wipe_snooze(d):
    d._save_snooze(None)


def test_snooze_stops_the_ring_and_lights_then_rings_again():
    d = _daemon(SnoozePod(), hue=True)
    _wipe_snooze(d)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    at = _surface_at(6, 40)
    at[datetime(2026, 12, 4, 6, 42)] = lambda dd: _cmd(dd, "snooze", {"minutes": 9})
    _until(d, 6, 50, at=at)
    rings = d.client.calls("ring")
    assert len(rings) == 1
    # put back WITHOUT skipping 07:00: the deadline is after the snooze, so it still rings
    assert d.client.calls("restore") == [("restore", "06:42", False)]
    assert d.client.calls("cancel") == []
    assert d.hue_driver.therapy and d.hue_driver.therapy[-1] is False      # lamp off
    assert d._snoozing() and d._wake_alert_status()["snoozed_until"]
    _until(d, 6, 53)
    rings = d.client.calls("ring")
    assert len(rings) == 2 and rings[1][1] in ("06:51", "06:52") and rings[1][2] == 60
    assert not d._snoozing() and d._wake_alert_status()["snooze_count"] == 1
    assert d.hue_driver.sunrises[-1] in ("06:51", "06:52")               # lights back on


def test_a_snooze_over_the_deadline_skips_the_deadline_ring():
    d = _daemon(SnoozePod())
    _wipe_snooze(d)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    at = _surface_at(6, 52)
    at[datetime(2026, 12, 4, 6, 55)] = lambda dd: _cmd(dd, "snooze", {"minutes": 9})
    _until(d, 7, 2, at=at)
    assert d.client.calls("restore")[0] == ("restore", "06:55", True)
    assert d.client.calls("cancel") == [("cancel", "06:55", "07:00", True)]
    _until(d, 7, 6)
    assert len(d.client.calls("ring")) == 2                                # the snooze's own ring


def test_a_restart_mid_snooze_still_rings_at_its_end():
    d = _daemon(SnoozePod())
    _wipe_snooze(d)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    at = _surface_at(6, 40)
    at[datetime(2026, 12, 4, 6, 42)] = lambda dd: _cmd(dd, "snooze", {"minutes": 5})
    _until(d, 6, 44, at=at)
    d = _restart(d)
    _until(d, 6, 49)
    assert len(d.client.calls("ring")) == 2


def test_im_awake_during_a_snooze_ends_it_for_good():
    d = _daemon(SnoozePod())
    _wipe_snooze(d)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    at = _surface_at(6, 40)
    at[datetime(2026, 12, 4, 6, 42)] = lambda dd: _cmd(dd, "snooze", {"minutes": 9})
    at[datetime(2026, 12, 4, 6, 45)] = lambda dd: _cmd(dd, "woke_up")
    _until(d, 7, 10, at=at)
    assert len(d.client.calls("ring")) == 1 and not d._snoozing()


def test_snoozing_the_deadline_alarm_itself_dismisses_it():
    d = _daemon(SnoozePod())
    _wipe_snooze(d)
    d.client.frame_fn = _sleeper(SleepStage.DEEP, hr=52)        # never surfaces: no smart ring
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    at = {datetime(2026, 12, 4, 7, 1): lambda dd: _cmd(dd, "snooze", {})}
    _until(d, 7, 5, at=at)
    assert d.client.calls("stop") == [("stop", "07:01")]
    assert d._snooze_state()["minutes"] == 9
    _until(d, 7, 12)
    assert d.client.calls("ring")                                # rang again at 07:10


def test_snooze_minutes_are_bounded():
    d = _daemon(SnoozePod())
    _wipe_snooze(d)
    _run(d._snooze(500))
    assert d._snooze_state()["minutes"] == 30
    _run(d._snooze("x"))
    assert d._snooze_state()["minutes"] == 9 and d._snooze_state()["count"] == 2
    d._end_snooze("test")



def test_alarm_off_stops_everything_and_lets_you_sleep_in():
    d = _daemon(SnoozePod(), hue=True)
    _wipe_snooze(d)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    at = _surface_at(6, 40)
    at[datetime(2026, 12, 4, 6, 42)] = lambda dd: _cmd(dd, "alarm_off")
    _until(d, 7, 30, at=at)
    assert len(d.client.calls("ring")) == 1                      # never rings again
    assert d.hue_driver.therapy and d.hue_driver.therapy[-1] is False   # lamp off
    assert not d.hue_driver.sunrises or d.hue_driver.sunrises[-1] < "06:43"   # no new sunrise
    assert not d._snoozing() and not d._wake_alert_status()["ringing"]
    assert d._session_running()                                  # the night goes on

