"""The bed waits at your get-in temperature in the evening (docs/BEDTIME_CURVE.md)."""
from __future__ import annotations

import asyncio
import json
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
    repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'bedtime_%'")
    repo.conn.commit()
    cfg = AppConfig.default()
    cfg.tunables.bedtime_curve_enabled = True               # as run_daemon.py sets it live
    d = LiveDashboardDaemon(cfg, SimulatedLiveClient(scenario="normal", seed=7),
                            repo, verbose=False)
    d.power_on, d.paused, d.away, d.mode, d.dry_run = True, False, False, "auto", False
    writes = []

    async def _set_level(level):
        writes.append(level)
        d._last_commanded_level = level
    d._set_level = _set_level
    return d, repo, writes


def _run(coro):
    loop = asyncio.new_event_loop()      # closed here, not whenever the collector gets to it
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_evening_window_and_not_by_day_or_in_a_session():
    d, _, _ = _daemon()
    assert d._pre_bed_window(datetime(2026, 12, 7, 21, 0))
    assert d._pre_bed_window(datetime(2026, 12, 8, 1, 30))
    assert not d._pre_bed_window(datetime(2026, 12, 7, 14, 0))
    d.mode = "manual"
    assert not d._pre_bed_window(datetime(2026, 12, 7, 21, 0))


def test_holds_the_get_in_dial_once_and_primes_the_curve():
    d, _, writes = _daemon()
    now = datetime(2026, 12, 7, 21, 0)
    _run(d._hold_pre_bed_level(None, now))
    _run(d._hold_pre_bed_level(None, now))
    assert writes == [-20]                                  # dial -2, written once
    from sleepctl.controller.calibration import level_to_fahrenheit
    assert d.cycle.controller._last_target_f == float(level_to_fahrenheit(-20))


def test_settings_change_the_curve():
    d, repo, writes = _daemon()
    repo.conn.execute("INSERT OR REPLACE INTO settings_kv (key, value) VALUES (?, ?)",
                      ("bedtime_get_in_dial", json.dumps(-3)))
    repo.conn.commit()
    d._bedtime_settings()
    assert d.cfg.tunables.bedtime_get_in_dial == -3.0
    _run(d._hold_pre_bed_level(None, datetime(2026, 12, 7, 21, 0)))
    assert writes == [-30]
    repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'bedtime_%'")
    repo.conn.commit()


def test_after_a_session_tonight_the_bed_waits_warm_not_at_the_get_in_cool():
    """2026-12-09: a session ended at 00:20 with the sleeper in bed; the get-in hold then kept
    them at dial -2 for four hours."""
    from datetime import timedelta
    d, _, writes = _daemon()
    d.cycle.controller.thermal.set_measured_neutral(84.0)
    d._last_session_seen_at = datetime(2026, 12, 10, 0, 15)
    _run(d._hold_pre_bed_level(None, datetime(2026, 12, 10, 0, 25)))
    from sleepctl.controller import warm_limit
    # deliberate (2026-12-25): the wait is Auto, so a warm neutral stops at the 78 F limit
    assert writes == [warm_limit.cap_level(78.0)]
    # ...but the next evening starts cool again
    d2, _, w2 = _daemon()
    d2._last_session_seen_at = datetime(2026, 12, 10, 0, 15)
    _run(d2._hold_pre_bed_level(None, datetime(2026, 12, 10, 21, 0)))
    assert w2 == [-20]
