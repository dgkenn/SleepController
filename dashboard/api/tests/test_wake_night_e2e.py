"""Whole nights through the real LiveDashboardDaemon: a fake clock, a fake Pod that records every
alarm write, ring, put-back and disarm, and a fake Hue driver. No network.

Each test is one of the wake/lights failures found end to end: the bed must buzz when it should
and never when it should not."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from datetime import datetime, timedelta

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "dashboard", "daemon"))

from sleepctl.config import AppConfig  # noqa: E402
from sleepctl.loop.live import SimulatedLiveClient  # noqa: E402
from sleepctl.models import SensorFrame, SleepStage  # noqa: E402

from app import bridge  # noqa: E402
from app.db import get_repo  # noqa: E402
import live_daemon  # noqa: E402
from live_daemon import LiveDashboardDaemon  # noqa: E402

KEYS = ("pod_ring_state", "wake_once", "daemon_wake_state", "wake_cleared", "path_light_state",
        "path_light_done", "hue_therapy_ours", "daemon_session_state", "daemon_power_state",
        "phone_alarm_last_run")


class Clock:
    t = datetime(2026, 12, 3, 22, 0)


_real_datetime = datetime


class _Meta(type(datetime)):
    def __instancecheck__(cls, obj):
        return isinstance(obj, _real_datetime)


class FakeDT(datetime, metaclass=_Meta):
    @classmethod
    def now(cls, tz=None):
        return Clock.t if tz is None else Clock.t.astimezone(tz)


def _wipe():
    repo = get_repo()
    repo.conn.execute(f"DELETE FROM settings_kv WHERE key IN ({','.join('?' * len(KEYS))})", KEYS)
    repo.conn.execute("UPDATE commands SET status='applied' WHERE status='pending'")
    repo.conn.commit()


@pytest.fixture(autouse=True)
def _clock(monkeypatch, tmp_path):
    # A database of its own: the rest of the suite seeds nights, sessions and settings that
    # change how the controller runs a night.
    from app import db as app_db
    path = str(tmp_path / "night.db")
    monkeypatch.setattr(app_db.settings, "db_path", path)
    app_db.init_schema(path)
    _wipe()
    monkeypatch.setattr(live_daemon, "datetime", FakeDT)
    Clock.t = datetime(2026, 12, 3, 22, 0)
    yield
    _wipe()


class FakePod(SimulatedLiveClient):
    def __init__(self):
        super().__init__(scenario="normal", seed=7)
        self.log = []
        self.frame_fn = _sleeper()
        self.app_alarm = None
        self._ring_restore = None

    async def update(self, user=True, device=True):
        return None

    def now(self):
        return Clock.t

    def read_frame(self):
        return self.frame_fn(Clock.t)

    async def set_wake_alarm(self, spec):
        self.log.append(("alarm", Clock.t.strftime("%H:%M"), spec.time.strftime("%H:%M"),
                         spec.vibration_power))

    async def ring_now(self, power):
        fire = (Clock.t + timedelta(seconds=45)).replace(second=0, microsecond=0) \
            + timedelta(minutes=1)
        self._ring_restore = self._ring_restore or {"id": "a1", "time": "07:00:00"}
        self.log.append(("ring", Clock.t.strftime("%H:%M"), power))
        return {"fire": fire.isoformat(), "fire_unix": fire.timestamp(),
                "orig": dict(self._ring_restore)}

    async def restore_alarm(self, skip_today=True, orig=None, deadline_unix=None):
        self.log.append(("restore", Clock.t.strftime("%H:%M"), skip_today))
        self._ring_restore = None
        return {"time": (orig or {}).get("time"), "skip_next": skip_today}

    async def cancel_wake_alarm(self, deadline_unix=None, ours=False):
        self.log.append(("cancel", Clock.t.strftime("%H:%M"),
                         datetime.fromtimestamp(deadline_unix).strftime("%H:%M")
                         if deadline_unix else None, ours))
        return {"cancelled": True}

    def calls(self, kind):
        return [c for c in self.log if c[0] == kind]


class FakeHue:
    targets = ["1"]
    therapy_ids = ["9"]

    def __init__(self):
        self.sunrises, self.therapy = [], []

    def set_level(self, v):
        pass

    def set_therapy(self, on, force=False):
        self.therapy.append(bool(on))

    def sunrise(self, duration_s):
        self.sunrises.append(Clock.t.strftime("%H:%M"))
        return True

    def release(self):
        pass

    def path_on(self):
        return []

    def path_off(self, lights):
        return 0

    def wind_down(self, s):
        return True


def _sleeper(stage=SleepStage.LIGHT, presence=True, hr=58.0, movement=0.05):
    def fn(t):
        return SensorFrame(timestamp=t, stage=stage, stage_confidence=0.8, heart_rate=hr,
                           hrv=55.0, respiratory_rate=14.0, movement=movement,
                           presence=presence, bed_temp_f=80.0, room_temp_f=68.0,
                           data_age_seconds=20.0, device_level=0, target_level=0)
    return fn


def _daemon(client=None, hue=False):
    d = LiveDashboardDaemon(AppConfig.default(), client or FakePod(), get_repo(),
                            dry_run=False, verbose=False)
    d.logged = []
    d._log = lambda msg: d.logged.append((Clock.t.strftime("%H:%M"), msg))
    if hue:
        d.hue_driver = FakeHue()
        d._refresh_hue = lambda: None
        d._hue_flags = {"wind_down": False, "path_light": False}
        d._hue_async = lambda fn, what: fn()
    return d


def _run(coro):
    loop = asyncio.new_event_loop()      # closed here, not whenever the collector gets to it
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _cmd(d, t, p=None):
    bridge.enqueue_command(d.repo.conn, t, p or {})


def _tick(d, minutes=1.0):
    _run(d.control_tick())
    Clock.t = Clock.t + timedelta(minutes=minutes)


def _until(d, hh, mm, day=4, at=None):
    end = datetime(2026, 12, day, hh, mm)
    while Clock.t < end:
        if at and Clock.t in at:
            at[Clock.t](d)
        _tick(d)


def _restart(d):
    client = d.client
    client._ring_restore = None                  # process memory is gone
    nd = _daemon(client, hue=d.hue_driver is not None)
    nd._restore_wake()
    nd._restore_power_state()
    nd._restore_session()
    nd._restore_session_state()
    return nd


@pytest.fixture
def no_threads(monkeypatch):
    """The sunrise runs on a thread: run it inline so the night is deterministic."""
    class _T:
        def __init__(self, target=None, name=None, daemon=None):
            self.t = target

        def start(self):
            self.t()
    monkeypatch.setattr(live_daemon.threading, "Thread", _T)
    yield
    monkeypatch.setattr(live_daemon.threading, "Thread", threading.Thread)


# ---------------------------------------------------------------------------------------------
def test_the_usual_wake_guess_never_buzzes_lights_or_rings_the_phone(no_threads):
    """Bug 1: the usual-time guess is "warm-up only, never a buzz", but the Pod's deadline alarm
    took the tunable's strength (50) and the sunrise, lamp and phone alarm all fired."""
    d = _daemon(hue=True)
    phone = []
    d._start_phone_alarm = lambda why, **k: phone.append(why) or True
    d.client.frame_fn = _sleeper(SleepStage.DEEP, hr=52)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 0, "source": "usual"})
    _until(d, 7, 10)
    assert d.client.calls("alarm") and all(c[3] == 0 for c in d.client.calls("alarm"))
    assert d.client.calls("ring") == []
    assert phone == []
    assert d.hue_driver.sunrises == [] and True not in d.hue_driver.therapy
    assert d._light_dose_until is None


def test_the_deadline_alarm_takes_the_wakes_own_strength_even_after_a_restart_mid_ring():
    """The deadline alarm used the tunable (50), and a restart mid-escalation rewrote it at the
    orchestrator's full 100, for a wake armed at 60."""
    d = _daemon()
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})

    def surface(dd):
        dd.client.frame_fn = _sleeper(SleepStage.LIGHT, movement=0.5, hr=66)

    def settle(dd):
        dd.client.frame_fn = _sleeper(SleepStage.LIGHT)
    _until(d, 6, 44, at={datetime(2026, 12, 4, 6, 40): surface,
                         datetime(2026, 12, 4, 6, 41): settle})
    d = _restart(d)
    _until(d, 7, 5)
    assert [c[3] for c in d.client.calls("alarm")] and all(
        c[3] == 60 for c in d.client.calls("alarm"))


def test_one_out_of_bed_glitch_mid_ring_keeps_the_deadline_backstop():
    """Bug 3: one presence=False reading during a ring was taken as "up": the alarm was put back
    with today's ring skipped, while the sleeper lay asleep in bed."""
    d = _daemon()
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    at = {datetime(2026, 12, 4, 6, 40): lambda dd: setattr(
              dd.client, "frame_fn", _sleeper(SleepStage.LIGHT, movement=0.5, hr=66)),
          datetime(2026, 12, 4, 6, 41): lambda dd: setattr(dd.client, "frame_fn", _sleeper()),
          datetime(2026, 12, 4, 6, 43): lambda dd: setattr(
              dd.client, "frame_fn", _sleeper(presence=False)),
          datetime(2026, 12, 4, 6, 44): lambda dd: setattr(dd.client, "frame_fn", _sleeper())}
    _until(d, 7, 0, at=at)
    assert d.client.calls("ring")
    assert d.client.calls("restore") and d.client.calls("restore")[0][2] is False


def test_im_awake_with_nothing_ringing_does_not_stand_down_the_next_nights_ring():
    """Bug 4: "I'm awake" with no ring out left the flag set; the next night's ring was put back
    after a minute with the deadline skipped."""
    d = _daemon()
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    _until(d, 6, 20)
    _cmd(d, "woke_up")
    _tick(d)
    assert d._pod_ring_awake is False
    Clock.t = datetime(2026, 12, 4, 22, 0)
    d.client.log.clear()
    d.client.frame_fn = _sleeper(SleepStage.LIGHT)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    _until(d, 7, 5, day=5, at={
        datetime(2026, 12, 5, 6, 40): lambda dd: setattr(
            dd.client, "frame_fn", _sleeper(SleepStage.LIGHT, movement=0.5, hr=66)),
        datetime(2026, 12, 5, 6, 41): lambda dd: setattr(dd.client, "frame_fn", _sleeper())})
    rest = d.client.calls("restore")
    assert d.client.calls("ring") and rest and rest[0][2] is False        # backstop kept
    assert rest[0][1] > "06:45"                                             # not after a minute


def test_clearing_the_alarm_mid_ring_stops_the_bed():
    """Bug 6: clearing never disarmed the alarm we wrote, and a ring in progress was put back
    with today's ring NOT skipped."""
    d = _daemon()
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    at = {datetime(2026, 12, 4, 6, 40): lambda dd: setattr(
              dd.client, "frame_fn", _sleeper(SleepStage.LIGHT, movement=0.5, hr=66)),
          datetime(2026, 12, 4, 6, 41): lambda dd: (setattr(dd.client, "frame_fn", _sleeper()),
                                                    _cmd(dd, "clear_wake"))}
    _until(d, 7, 30, at=at)
    assert d.client.calls("ring")
    assert d.client.calls("restore") == [("restore", "06:41", True)]
    assert d.client.calls("cancel") == [("cancel", "06:41", "07:00", True)]
    assert d._pod_ring_state() is None
    assert d.cycle.controller.pending_wake_alarm is None


def test_clearing_inside_the_window_disarms_the_deadline_we_wrote():
    d = _daemon()
    d.client.frame_fn = _sleeper(SleepStage.DEEP, hr=52)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    _until(d, 6, 35)
    assert d.client.calls("alarm")
    _cmd(d, "clear_wake")
    _until(d, 7, 30)
    assert d.client.calls("cancel") == [("cancel", "06:35", "07:00", True)]
    assert len(d.client.calls("alarm")) == 1              # never re-armed


def test_a_restart_just_after_the_deadline_keeps_this_mornings_wake():
    """Bug 7: a persisted wake at or just behind the deadline was dropped on restart."""
    d = _daemon()
    d.client.frame_fn = _sleeper(SleepStage.DEEP, hr=52)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    _until(d, 7, 0)
    Clock.t = datetime(2026, 12, 4, 7, 0, 20)
    d = _restart(d)
    assert d.context.required_wake_time == datetime(2026, 12, 4, 7, 0)
    Clock.t = datetime(2026, 12, 4, 8, 1)                 # past the window's close: dropped
    d2 = _restart(d)
    assert d2.context.required_wake_time is None


def test_light_off_holds_through_the_deadline(no_threads):
    """Bug 12: "Light off" at 06:50, and the deadline started a fresh 30-minute dose at 07:00."""
    d = _daemon(hue=True)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    at = {datetime(2026, 12, 4, 6, 40): lambda dd: setattr(
              dd.client, "frame_fn", _sleeper(SleepStage.AWAKE, movement=0.6, hr=70)),
          datetime(2026, 12, 4, 6, 50): lambda dd: _cmd(dd, "light_off")}
    _until(d, 6, 51, at=at)
    n = len(d.hue_driver.therapy)
    _until(d, 7, 15)
    assert True not in d.hue_driver.therapy[n:]
    assert d._light_dose_until is None


@pytest.mark.parametrize("source", ["eight_sleep_app", "usual"])
def test_a_cleared_auto_alarm_stays_cleared_after_a_restart(source, monkeypatch):
    """Bug 10: an alarm armed from the app (or the usual-time guess) and cleared on the
    dashboard was armed again by the next process."""
    from sleepctl.learning import habitual_wake
    Clock.t = datetime(2026, 12, 3, 21, 0)
    d = _daemon()
    if source == "eight_sleep_app":
        d.client.app_alarm = {"time": "06:15", "next": "2026-12-04T06:15:00",
                              "vibration": {"enabled": True, "powerLevel": 40}, "smart": {}}
    else:
        monkeypatch.setattr(habitual_wake, "usual_wake", lambda conn, morning, now: "06:15")
        Clock.t = datetime(2026, 12, 3, 20, 30)
    for _ in range(3):
        _tick(d)
    assert d.wake and d.wake["source"] == source
    _cmd(d, "clear_wake")
    _tick(d)
    _tick(d)
    assert d.wake is None
    d = _restart(d)
    for _ in range(3):
        _tick(d)
    assert d.wake is None and d.context.required_wake_time is None


def test_a_malformed_set_wake_leaves_the_armed_wake_and_bounds_are_clamped():
    """Bugs 8/9: "7:00 AM" wiped the armed alarm; a 900-min window and strength 150 were
    taken as given."""
    d = _daemon()
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 60})
    _tick(d)
    armed = d.context.required_wake_time
    for bad in ("7:00 AM", "24:00", "garbage", None):
        _cmd(d, "set_wake", {"wake_time": bad})
        _tick(d)
        assert d.context.required_wake_time == armed and d.wake["wake_time"] == "07:00"
    _cmd(d, "set_wake", {"wake_time": "07:15:00", "window_min": 900, "vibration_power": 150})
    _tick(d)
    assert d.wake["wake_time"] == "07:15" and d.context.required_wake_time.minute == 15
    assert d.wake["window_min"] == 60 and d.wake["vibration_power"] == 100
    assert d.cycle.controller.effective_wake_window_min() == 60


def test_a_restart_after_noon_keeps_a_lie_in_one_session_under_its_own_night():
    """A session running past noon is recorded under the night it STARTED, but a restart looked
    it up under the noon-cutoff date of now: the night was dropped, and whatever ran after the
    restart was filed as the next day's "night" -- one with no sleep onset in it."""
    d = _daemon()
    d.client.frame_fn = _sleeper(SleepStage.LIGHT, hr=56)
    _until(d, 12, 20)
    assert d.cycle.controller.sm.state.value == "maintenance"
    d = _restart(d)
    assert d.cycle.controller.sm.state.value == "maintenance"
    _until(d, 12, 30)
    nights = {r[0] for r in d.repo.conn.execute(
        "SELECT DISTINCT night_date FROM raw_samples WHERE controller_state != 'idle'")}
    assert nights == {"2026-12-03"}, nights
