"""Autopilot in the daemon: tonight's offsets reach the controller, one plan per night, the
whole-night dose trial stands down, and the dashboard switch turns it off."""

from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "dashboard", "daemon"))

from sleepctl.config import AppConfig  # noqa: E402
from sleepctl.learning import autopilot  # noqa: E402
from sleepctl.loop.live import SimulatedLiveClient  # noqa: E402

from app.db import get_repo  # noqa: E402
from live_daemon import LiveDashboardDaemon  # noqa: E402


@pytest.fixture()
def daemon():
    repo = get_repo()
    repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'autopilot%'")
    repo.conn.commit()
    d = LiveDashboardDaemon(AppConfig.default(), SimulatedLiveClient(scenario="normal", seed=7),
                            repo, dry_run=False, verbose=False)
    yield d
    repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'autopilot%'")
    repo.conn.commit()


def test_tonights_offsets_reach_the_controller_and_the_dose_trial_stands_down(daemon):
    daemon._apply_autopilot()
    assert daemon.cycle.controller.autopilot_offsets == autopilot.RESEARCH_PRESET
    daemon._apply_thermal_dose_trial()
    assert daemon.thermal_trial_arm is None
    plan = daemon.autopilot_plan
    daemon._apply_autopilot()                                  # a restart: same plan
    assert daemon.autopilot_plan["planned_at"] == plan["planned_at"]
    assert daemon._autopilot_status()["tonight"] == autopilot.RESEARCH_PRESET


def test_the_switch_turns_it_off(daemon):
    autopilot.set_enabled(daemon.repo.conn, False)
    daemon._apply_autopilot()
    assert daemon.cycle.controller.autopilot_offsets is None


def test_a_restart_mid_night_reapplies_tonights_plan(daemon):
    """2026-12-02 23:06: a deploy restarted the daemon mid-night and the rest of the night ran
    the fixed schedule. Startup now re-applies the (reused) plan when a session is running."""
    import inspect
    from live_daemon import LiveDashboardDaemon as D
    src = inspect.getsource(D.run)
    i = src.index("self._restore_session_state()")
    assert "self._apply_autopilot()" in src[i:i + 600]
    daemon._apply_autopilot()
    first = daemon.autopilot_plan
    d2 = D(daemon.cfg, daemon.client, daemon.repo, dry_run=False, verbose=False)
    assert d2.cycle.controller.autopilot_offsets is None          # a fresh process: nothing yet
    d2._apply_autopilot()
    assert d2.cycle.controller.autopilot_offsets == first["offsets"]
    assert d2.autopilot_plan["planned_at"] == first["planned_at"]  # the same plan, not a new draw


def test_the_weather_bias_never_falls_during_a_night(daemon):
    """2026-12-03: the cold-night bias eased 1.2 -> 0.5 F toward morning (the forecast hours
    ahead warm) and the bed cooled into the wake. During a night it may rise, never fall."""
    from datetime import datetime
    from sleepctl.models import ControllerState
    d = daemon
    d.cycle.controller.sm.state = ControllerState.MAINTENANCE
    seq = iter([1.2, 0.5, 1.4])

    class W:
        def overnight_forecast(self, from_dt=None):
            return {"hours": [{"temp_f": 30.0}], "trend": "warming"}
    d.weather = W()
    import live_daemon as LD
    orig = LD.compute_precompensation
    LD.compute_precompensation = lambda fc, cfg: {"bias_f": next(seq), "trend": "warming"}
    try:
        got = []
        for _ in range(3):
            d._precomp_checked = -1e9
            d._refresh_precomp(datetime.now())
            got.append(round(d.cycle.controller.thermal.ambient_bias_f, 2))
    finally:
        LD.compute_precompensation = orig
    assert got[0] == 1.2 and got[1] == 1.2 and got[2] == 1.4
