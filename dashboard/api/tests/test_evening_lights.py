"""Room lights in the evening and at night: a warm, dim wind-down an hour before tonight's
in-bed time (once), and the dimmest path light when out of bed after falling asleep -- once per
trip, off back in bed or after a timeout, never left on, handed to the sunrise at the wake."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "dashboard", "daemon"))

import pytest  # noqa: E402

from sleepctl.config import AppConfig  # noqa: E402
from sleepctl.loop.live import SimulatedLiveClient  # noqa: E402
from sleepctl.models import ControllerState  # noqa: E402

from app.db import get_repo  # noqa: E402
from live_daemon import LiveDashboardDaemon  # noqa: E402

KEYS = ("wake_once", "path_light_state", "path_light_done", "hue_therapy_ours")


class FakeHue:
    def __init__(self):
        self.targets = ["1"]
        self.calls = []

    def wind_down(self, s):
        self.calls.append(("wind_down", s))
        return True

    def path_on(self):
        self.calls.append(("path", True))
        return ["7", "8"]

    def path_off(self, lights):
        self.calls.append(("path", False, tuple(lights)))
        return len(lights)


def _wipe():
    repo = get_repo()
    repo.conn.execute(f"DELETE FROM settings_kv WHERE key IN ({','.join('?' * len(KEYS))})", KEYS)
    repo.conn.commit()


@pytest.fixture(autouse=True)
def _clean():
    _wipe()
    yield
    _wipe()


def _daemon(monkeypatch, path_light=True):
    d = LiveDashboardDaemon(AppConfig.default(), SimulatedLiveClient(scenario="normal", seed=7),
                            get_repo(), dry_run=False, verbose=False)
    d.hue_driver = FakeHue()
    d._hue_flags = {"wind_down": True, "path_light": path_light}
    monkeypatch.setattr(d, "_hue_async", lambda fn, what: fn())   # bridge calls inline
    return d


def _dec(state):
    return SimpleNamespace(state=state, log_payload={})


OUT = SimpleNamespace(presence=False)
IN = SimpleNamespace(presence=True)
M = _dec(ControllerState.MAINTENANCE)


def test_wind_down_fires_once_at_lights_down(monkeypatch):
    d = _daemon(monkeypatch)
    from sleepctl.learning import schedule_audit
    monkeypatch.setattr(schedule_audit, "audit", lambda conn, wake_time=None, wake_is_usual=False, latency_fallback_min=None: {
        "tonight": {"lights_down_by": "21:30", "in_bed_by": "22:30"}})
    d.wake = {"wake_time": "06:30"}
    d._hue_evening(_dec(ControllerState.IDLE), None, datetime(2026, 12, 3, 21, 0))
    assert d.hue_driver.calls == []
    at = datetime(2026, 12, 3, 21, 40)
    d._hue_evening(_dec(ControllerState.IDLE), None, at)
    d._hue_evening(_dec(ControllerState.IDLE), None, at + timedelta(minutes=5))
    assert d.hue_driver.calls == [("wind_down", d.WIND_DOWN_FADE_S)]


def test_no_wind_down_once_asleep(monkeypatch):
    d = _daemon(monkeypatch)
    from sleepctl.learning import schedule_audit
    monkeypatch.setattr(schedule_audit, "audit", lambda conn, wake_time=None, wake_is_usual=False, latency_fallback_min=None: {
        "tonight": {"lights_down_by": "21:30"}})
    d.wake = {"wake_time": "06:30"}
    d._hue_evening(M, None, datetime(2026, 12, 3, 21, 40))
    assert d.hue_driver.calls == []


def test_path_light_on_when_up_and_off_a_minute_after_back_in_bed(monkeypatch):
    d = _daemon(monkeypatch)
    d._saw_sleep = True
    t = datetime(2026, 12, 4, 3, 0)
    d._hue_evening(M, OUT, t)                          # one absent reading: nothing
    assert d.hue_driver.calls == []
    d._hue_evening(M, OUT, t + timedelta(seconds=30))  # two: on
    assert d.hue_driver.calls == [("path", True)]
    d._hue_evening(M, IN, t + timedelta(minutes=3))
    d._hue_evening(M, IN, t + timedelta(minutes=3, seconds=30))
    assert d.hue_driver.calls[-1] == ("path", True)    # back 30 s: still on
    d._hue_evening(M, IN, t + timedelta(minutes=4, seconds=5))
    assert d.hue_driver.calls[-1] == ("path", False, ("7", "8"))
    assert d._path_state() is None


def test_never_before_sleep_and_a_timeout_does_not_relight_until_back_in_bed(monkeypatch):
    d = _daemon(monkeypatch)
    t = datetime(2026, 12, 4, 0, 30)
    for k in range(4):
        d._hue_evening(_dec(ControllerState.INDUCTION), OUT, t + timedelta(seconds=30 * k))
    assert d.hue_driver.calls == []
    d._saw_sleep = True
    d._hue_evening(M, OUT, t)
    d._hue_evening(M, OUT, t + timedelta(seconds=30))
    for k in range(60):                                # up for an hour, a tick a minute
        d._hue_evening(M, OUT, t + timedelta(minutes=21 + k))
    assert d.hue_driver.calls == [("path", True), ("path", False, ("7", "8"))]
    d._hue_evening(M, IN, t + timedelta(minutes=90))   # back in bed: re-armed
    d._hue_evening(M, OUT, t + timedelta(minutes=120))
    d._hue_evening(M, OUT, t + timedelta(minutes=121))
    assert d.hue_driver.calls[-1] == ("path", True)


def test_a_lit_path_light_is_turned_off_even_after_the_switch_is_turned_off(monkeypatch):
    d = _daemon(monkeypatch)
    d._saw_sleep = True
    t = datetime(2026, 12, 4, 3, 0)
    d._hue_evening(M, OUT, t)
    d._hue_evening(M, OUT, t + timedelta(seconds=30))
    d._hue_flags = {"wind_down": True, "path_light": False}
    d._hue_evening(M, OUT, t + timedelta(minutes=1))
    assert d.hue_driver.calls[-1] == ("path", False, ("7", "8"))


def test_the_path_light_survives_a_restart_and_is_still_turned_off(monkeypatch):
    d = _daemon(monkeypatch)
    d._saw_sleep = True
    t = datetime(2026, 12, 4, 3, 0)
    d._hue_evening(M, OUT, t)
    d._hue_evening(M, OUT, t + timedelta(seconds=30))
    d2 = _daemon(monkeypatch)                          # a restart (or a Hue driver rebuild)
    d2._hue_evening(M, IN, t + timedelta(minutes=2))
    d2._hue_evening(M, IN, t + timedelta(minutes=3, seconds=5))
    assert d2.hue_driver.calls == [("path", False, ("7", "8"))]


def test_back_in_bed_as_the_wake_window_opens_still_turns_it_off(monkeypatch):
    d = _daemon(monkeypatch)
    d._saw_sleep = True
    t = datetime(2026, 12, 4, 5, 58)
    d._hue_evening(M, OUT, t)
    d._hue_evening(M, OUT, t + timedelta(seconds=30))
    w = _dec(ControllerState.WAKE_WINDOW)
    d._hue_evening(w, IN, t + timedelta(minutes=2))
    d._hue_evening(w, IN, t + timedelta(minutes=3, seconds=5))
    assert d.hue_driver.calls[-1] == ("path", False, ("7", "8"))


def test_the_sunrise_takes_the_bulbs_over(monkeypatch):
    d = _daemon(monkeypatch)
    d._saw_sleep = True
    t = datetime(2026, 12, 4, 6, 0)
    d._hue_evening(M, OUT, t)
    d._hue_evening(M, OUT, t + timedelta(seconds=30))
    d._release_path_light()                            # the wake's sunrise started
    d._hue_evening(_dec(ControllerState.WAKE_WINDOW), IN, t + timedelta(minutes=5))
    assert d.hue_driver.calls == [("path", True)]


def test_a_timed_out_path_light_is_not_relit_after_a_restart_on_the_same_trip(monkeypatch):
    """Bug 15: "done for this trip" lived only in memory, so a restart after the 20-minute
    timeout lit the path again while the user was still up."""
    d = _daemon(monkeypatch)
    d._saw_sleep = True
    t = datetime(2026, 12, 4, 3, 0)
    for k in range(25):
        d._hue_evening(M, OUT, t + timedelta(minutes=k))
    assert d.hue_driver.calls == [("path", True), ("path", False, ("7", "8"))]
    d2 = _daemon(monkeypatch)                          # a deploy while still up
    d2._saw_sleep = True
    for k in range(25, 30):
        d2._hue_evening(M, OUT, t + timedelta(minutes=k))
    assert d2.hue_driver.calls == []
    d2._hue_evening(M, IN, t + timedelta(minutes=31))  # back in bed: the next trip may light
    d2._hue_evening(M, OUT, t + timedelta(minutes=60))
    d2._hue_evening(M, OUT, t + timedelta(minutes=61))
    assert d2.hue_driver.calls == [("path", True)]


def test_the_lamp_the_user_turned_on_is_left_on_after_a_restart(monkeypatch):
    """Bug 13: after a restart the first tick switched off a therapy lamp the user had turned on.
    A dose WE lit before the restart is still ours to switch off; "Light off" always is."""
    import sleepctl.adapters.hue as hue
    sent = []
    monkeypatch.setattr(hue, "set_power", lambda ip, tok, ids, on: sent.append(on) or True)

    def lamp_daemon():
        d = _daemon(monkeypatch)
        d.hue_driver = hue.HueDawnDriver("1.2.3.4", "tok", ["1"], therapy_ids=["9"])
        return d
    d = lamp_daemon()
    d._drive_dawn(None)                                # afternoon, no dose: not ours, left on
    assert sent == []
    d._start_light_dose("manual", minutes=5, manual=True)
    assert sent == [True]
    d2 = lamp_daemon()                                 # restart mid-dose
    d2._drive_dawn(None)                               # the dose is gone: ours, so off
    assert sent == [True, False]
    d3 = lamp_daemon()
    d3._drive_dawn(None)
    assert sent == [True, False]                       # already off: nothing more
    d3._stop_light_dose("manual", force=True)          # the user's own "Light off"
    assert sent == [True, False, False]


# ------------------------------------------------------------------ bedtime lights out
class FakeHueOut(FakeHue):
    def lights_out(self, s):
        self.calls.append(("lights_out", s))
        return True


class FakePlug:
    def __init__(self):
        self.offs = 0

    def off(self):
        self.offs += 1


def test_going_to_sleep_fades_lights_and_lamp_off(monkeypatch):
    d = _daemon(monkeypatch)
    d.hue_driver = FakeHueOut()
    d.plug_driver = FakePlug()
    d._hue_flags["lights_out"] = True
    d._bedtime_lights_out()
    assert ("lights_out", 60.0) in d.hue_driver.calls
    assert d.plug_driver.offs == 1


def test_lights_out_can_be_turned_off(monkeypatch):
    d = _daemon(monkeypatch)
    d.hue_driver = FakeHueOut()
    d.plug_driver = FakePlug()
    d._hue_flags["lights_out"] = False
    d._bedtime_lights_out()
    assert d.hue_driver.calls == [] and d.plug_driver.offs == 0


def test_hue_lights_out_fades_with_bridge_transition(monkeypatch):
    from sleepctl.adapters import hue
    sent = []
    monkeypatch.setattr(hue, "_put_state", lambda ip, tok, targets, kind, st: sent.append(st) or True)
    drv = hue.HueDawnDriver("10.0.0.2", "t", ["3"], kind="group")
    assert drv.lights_out(60.0)
    assert sent == [{"on": False, "transitiontime": 600}]


def test_wind_down_waits_until_you_are_home(monkeypatch):
    d = _daemon(monkeypatch)
    from sleepctl.learning import schedule_audit
    from app import services
    monkeypatch.setattr(schedule_audit, "audit", lambda conn, wake_time=None, wake_is_usual=False, latency_fallback_min=None: {
        "tonight": {"lights_down_by": "21:30", "in_bed_by": "22:30"}})
    d.wake = {"wake_time": "06:30"}
    state = {"at_home": False}
    monkeypatch.setattr(services, "presence_state", lambda repo: state)
    d._hue_evening(_dec(ControllerState.IDLE), None, datetime(2026, 12, 3, 21, 40))
    assert d.hue_driver.calls == []                         # out: wait
    state["at_home"] = True
    d._wind_down_not_before = datetime(2026, 12, 3, 22, 13)  # arrived 22:10
    d._hue_evening(_dec(ControllerState.IDLE), None, datetime(2026, 12, 3, 22, 11))
    assert d.hue_driver.calls == []                         # lights being switched on
    d._hue_evening(_dec(ControllerState.IDLE), None, datetime(2026, 12, 3, 22, 14))
    assert d.hue_driver.calls == [("wind_down", d.WIND_DOWN_FADE_S)]
