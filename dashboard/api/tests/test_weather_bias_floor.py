"""The cold-weather bias may rise during a night but never fall (2026-12-03: it eased from +1.1 F
to +0.5 F toward morning and the bed cooled into the wake)."""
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


def test_bias_holds_through_the_night_and_resets_after(monkeypatch):
    import asyncio
    asyncio.set_event_loop(asyncio.new_event_loop())   # _refresh_precomp reads the loop clock
    d = LiveDashboardDaemon(AppConfig.default(), SimulatedLiveClient(scenario="normal", seed=7),
                            get_repo(), dry_run=True, verbose=False)
    d.weather = type("W", (), {"overnight_forecast": lambda self, from_dt=None: []})()
    seq = iter([1.13, 0.9, 0.47, 1.4, 0.2])
    # patch the function's own globals: another test may have imported the daemon module
    # under a different name
    monkeypatch.setitem(LiveDashboardDaemon._refresh_precomp.__globals__, "compute_precompensation",
                        lambda fc, cfg: {"bias_f": next(seq), "trend": "x"})
    applied = []
    monkeypatch.setattr(d.cycle.controller.thermal, "set_ambient_bias", lambda b: applied.append(b))
    running = {"v": True}
    monkeypatch.setattr(d, "_session_running", lambda: running["v"])
    for _ in range(4):
        d._precomp_checked = -1e9
        d._refresh_precomp(datetime(2026, 12, 3, 5, 0))
    assert applied == [1.13, 1.13, 1.13, 1.4]          # never falls, may rise
    running["v"] = False
    d._precomp_checked = -1e9
    d._refresh_precomp(datetime(2026, 12, 3, 12, 0))
    assert applied[-1] == 0.2 and d._night_bias_floor is None


def test_the_hold_survives_a_restart_mid_night(monkeypatch):
    import asyncio
    asyncio.set_event_loop(asyncio.new_event_loop())
    repo = get_repo()
    repo.conn.execute("DELETE FROM settings_kv WHERE key = 'night_bias_floor'")
    repo.conn.commit()
    g = LiveDashboardDaemon._refresh_precomp.__globals__
    seq = iter([1.13, 0.47])
    # the constructor also calls it (with no forecast): only forecast calls take the sequence
    monkeypatch.setitem(g, "compute_precompensation", lambda fc, cfg: (
        {"bias_f": 0.0} if fc is None else {"bias_f": next(seq), "trend": "x"}))
    applied = []
    t = datetime(2026, 12, 3, 2, 0)
    for k in range(2):                                  # before and after a restart
        d = LiveDashboardDaemon(AppConfig.default(), SimulatedLiveClient(scenario="normal", seed=7),
                                repo, dry_run=True, verbose=False)
        d.weather = type("W", (), {"overnight_forecast": lambda self, from_dt=None: []})()
        monkeypatch.setattr(d.cycle.controller.thermal, "set_ambient_bias",
                            lambda b: applied.append(b))
        monkeypatch.setattr(d, "_session_running", lambda: True)
        d._precomp_checked = -1e9
        d._refresh_precomp(t)
    assert applied == [1.13, 1.13]
    repo.conn.execute("DELETE FROM settings_kv WHERE key = 'night_bias_floor'")
    repo.conn.commit()
