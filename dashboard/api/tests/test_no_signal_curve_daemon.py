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


# ---------------------------------------------------------------- no-Watch mode (docs/NO_WATCH.md)
def _feed(live, seconds, t0=0.0):
    import json
    for t in range(seconds):
        live.add_line(json.dumps({"type": "piezo", "timestamp": "x",
                                  "samples": [0.2, 0.3] * 5}), now=t0 + t)


def test_the_daemon_gives_the_controller_one_epoch_a_minute_and_the_shared_flag(monkeypatch):
    import time
    from sleepctl.adapters.eight_live import LiveState
    d, _ = _daemon()
    live = LiveState()
    d.client.live = live
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    _feed(live, 70, t0=940.0)
    d._split_out = {"separate": True}
    d._no_watch_tick(datetime(2026, 12, 7, 0, 1))
    ctl = d.cycle.controller
    assert ctl.no_watch.last_ts == datetime(2026, 12, 7, 0, 1) and ctl.no_watch_shared is True
    clock[0] += 30.0
    d._no_watch_tick(datetime(2026, 12, 7, 0, 1, 30))            # a 30 s tick adds no epoch
    assert ctl.no_watch.last_ts == datetime(2026, 12, 7, 0, 1)
    assert ctl.no_watch_acting == {"onset": False, "awake": False}      # no gate yet: shadow


def test_a_passing_replay_gate_lets_it_act_and_the_switch_overrides_it():
    import json
    d, repo = _daemon()
    gate = {"onset": {"passed": True, "why": "w"}, "awake": {"passed": False, "why": "w"},
            "nights": 12, "evaluated_at": "2026-12-20T03:00:00"}
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES ('no_watch_gate', ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(gate),))
    repo.conn.execute("DELETE FROM settings_kv WHERE key='no_watch_mode'")
    repo.conn.commit()
    d._nw_cfg = None
    d._no_watch_tick(datetime(2026, 12, 7, 0, 1))
    assert d.cycle.controller.no_watch_acting == {"onset": True, "awake": False}
    st = d._no_watch_status()
    assert st["mode"] == "auto" and st["gate"]["onset"] is True and st["gate"]["nights"] == 12
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES ('no_watch_mode', ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps("off"),))
    repo.conn.commit()
    d._nw_cfg = None
    d._nw_last_mono = None
    d._no_watch_tick(datetime(2026, 12, 7, 0, 2))
    assert d.cycle.controller.no_watch_acting == {"onset": False, "awake": False}
    repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('no_watch_gate','no_watch_mode')")
    repo.conn.commit()
