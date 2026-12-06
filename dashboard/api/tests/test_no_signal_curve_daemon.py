"""The daemon side of the no-live-signal curve: the learned latency, the status line."""
from __future__ import annotations

import os
import sys
from datetime import datetime

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "dashboard", "daemon"))

from sleepctl.config import AppConfig  # noqa: E402
from sleepctl.loop.live import SimulatedLiveClient  # noqa: E402

from app.db import get_repo  # noqa: E402
from live_daemon import LiveDashboardDaemon  # noqa: E402


def _daemon():
    repo = get_repo()
    client = SimulatedLiveClient(scenario="normal", seed=7)
    return LiveDashboardDaemon(AppConfig.default(), client, repo, verbose=False), repo


def test_latency_is_set_each_night_and_bounded():
    d, _ = _daemon()
    d._apply_curve_latency()
    lat = d.cycle.controller.assumed_onset_latency_min
    assert lat is not None and 5.0 <= lat <= 45.0


def test_status_says_when_the_curve_is_running():
    d, _ = _daemon()
    ctl = d.cycle.controller
    assert d._curve_status()["active"] is False
    ctl.curve_active = True
    ctl.onset_assumed = True
    ctl._sleep_onset_time = datetime(2026, 12, 7, 0, 20)
    st = d._curve_status()
    assert st["active"] is True and st["onset_assumed"] == "2026-12-07T00:20"
