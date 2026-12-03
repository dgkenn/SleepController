"""Room lights in the evening and at night: a warm, dim wind-down an hour before tonight's
in-bed time (once), and the dimmest path light when out of bed after falling asleep."""

from __future__ import annotations

import os
import sys
import threading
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


class FakeHue:
    def __init__(self):
        self.targets = ["1"]
        self.calls = []
        self._path_on = False

    def wind_down(self, s):
        self.calls.append(("wind_down", s))
        return True

    def path_light(self, on):
        self.calls.append(("path", on))
        if on:
            self._path_on = True
        else:
            self._path_on = False
        return True


@pytest.fixture(autouse=True)
def _clean():
    yield
    repo = get_repo()
    repo.conn.execute("DELETE FROM settings_kv WHERE key = 'wake_once'")
    repo.conn.commit()


def _daemon(monkeypatch):
    repo = get_repo()
    repo.conn.execute("DELETE FROM settings_kv WHERE key = 'wake_once'")
    repo.conn.commit()
    d = LiveDashboardDaemon(AppConfig.default(), SimulatedLiveClient(scenario="normal", seed=7),
                            repo, dry_run=False, verbose=False)
    d.hue_driver = FakeHue()
    d._hue_flags = {"wind_down": True, "path_light": True}
    # run the bridge calls inline
    monkeypatch.setattr(d, "_hue_async", lambda fn, what: fn())
    return d


def _dec(state):
    return SimpleNamespace(state=state, log_payload={})


def test_wind_down_fires_once_at_lights_down(monkeypatch):
    d = _daemon(monkeypatch)
    from sleepctl.learning import schedule_audit
    monkeypatch.setattr(schedule_audit, "audit", lambda conn, wake_time=None, wake_is_usual=False: {
        "tonight": {"lights_down_by": "21:30", "in_bed_by": "22:30"}})
    d.wake = {"wake_time": "06:30"}
    before = datetime(2026, 12, 3, 21, 0)
    d._hue_evening(_dec(ControllerState.IDLE), None, before)
    assert d.hue_driver.calls == []
    at = datetime(2026, 12, 3, 21, 40)
    d._hue_evening(_dec(ControllerState.IDLE), None, at)
    d._hue_evening(_dec(ControllerState.IDLE), None, at + timedelta(minutes=5))
    assert d.hue_driver.calls == [("wind_down", d.WIND_DOWN_FADE_S)]


def test_no_wind_down_once_asleep(monkeypatch):
    d = _daemon(monkeypatch)
    from sleepctl.learning import schedule_audit
    monkeypatch.setattr(schedule_audit, "audit", lambda conn, wake_time=None, wake_is_usual=False: {
        "tonight": {"lights_down_by": "21:30"}})
    d.wake = {"wake_time": "06:30"}
    d._hue_evening(_dec(ControllerState.MAINTENANCE), None, datetime(2026, 12, 3, 21, 40))
    assert d.hue_driver.calls == []


def test_path_light_on_when_up_in_the_night_and_off_back_in_bed(monkeypatch):
    d = _daemon(monkeypatch)
    d.cfg.tunables  # noqa: B018
    d._saw_sleep = True
    t = datetime(2026, 12, 4, 3, 0)
    out = SimpleNamespace(presence=False)
    inb = SimpleNamespace(presence=True)
    m = _dec(ControllerState.MAINTENANCE)
    d._hue_evening(m, out, t)                          # one absent reading: nothing
    assert d.hue_driver.calls == []
    d._hue_evening(m, out, t + timedelta(seconds=30))  # two: on
    assert d.hue_driver.calls == [("path", True)]
    d._hue_evening(m, inb, t + timedelta(minutes=3))
    d._hue_evening(m, inb, t + timedelta(minutes=3, seconds=30))
    assert d.hue_driver.calls[-1] == ("path", True)    # back for 30 s: still on
    d._hue_evening(m, inb, t + timedelta(minutes=4, seconds=5))
    assert d.hue_driver.calls[-1] == ("path", False)


def test_path_light_never_before_falling_asleep_and_times_out(monkeypatch):
    d = _daemon(monkeypatch)
    d._saw_sleep = False
    out = SimpleNamespace(presence=False)
    t = datetime(2026, 12, 4, 0, 30)
    for k in range(4):
        d._hue_evening(_dec(ControllerState.INDUCTION), out, t + timedelta(seconds=30 * k))
    assert d.hue_driver.calls == []
    d._saw_sleep = True
    m = _dec(ControllerState.MAINTENANCE)
    d._hue_evening(m, out, t)
    d._hue_evening(m, out, t + timedelta(seconds=30))
    d._hue_evening(m, out, t + timedelta(minutes=21))
    assert d.hue_driver.calls == [("path", True), ("path", False)]
