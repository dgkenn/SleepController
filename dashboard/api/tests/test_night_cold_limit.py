"""Night cold limit (2026-12-06): Manual adopted a Pod change to max cold and held 56 F for two
hours until the user woke cold. A cold extreme at night is now honoured for 45 min, then eased
back to the comfort range's cool edge -- in Manual as in Auto."""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "dashboard", "daemon"))

from sleepctl.config import AppConfig  # noqa: E402
from sleepctl.loop.live import SimulatedLiveClient  # noqa: E402
from sleepctl.models import ControllerState  # noqa: E402

from app.db import get_repo  # noqa: E402
from live_daemon import LiveDashboardDaemon  # noqa: E402

T0 = datetime(2026, 12, 6, 3, 46)


def _daemon(state=ControllerState.MAINTENANCE):
    repo = get_repo()
    client = SimulatedLiveClient(scenario="normal", seed=7)
    d = LiveDashboardDaemon(AppConfig.default(), client, repo, verbose=False)
    d.cycle.controller.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0,
                                          "neutral_f": 81.0}
    d.cycle.controller.sm.state = state
    d._persist_power_state = lambda: None
    return d


def test_manual_max_cold_is_eased_back_after_45_min():
    d = _daemon()
    d.mode = "manual"
    d.manual_target_f = 56.0
    d._limit_night_cold_manual(T0)
    d._limit_night_cold_manual(T0 + timedelta(minutes=44))
    assert d.manual_target_f == 56.0                    # honoured meanwhile
    d._limit_night_cold_manual(T0 + timedelta(minutes=45))
    assert d.manual_target_f == 79.0


def test_a_pod_change_adopted_in_manual_is_limited_too():
    d = _daemon()
    d.mode = "manual"
    d.manual_target_f = 96.7
    d._user_override = {"level": -99, "until": T0 + timedelta(hours=1), "side_off": False}
    d._limit_night_cold_manual(T0)
    d._limit_night_cold_manual(T0 + timedelta(minutes=46))
    assert d.manual_target_f == 79.0
    assert d._user_override is None                     # not re-adopted from the Pod


def test_a_moderately_cool_choice_is_left_alone():
    d = _daemon()
    d.manual_target_f = 76.0                            # above 79 - 4
    d._limit_night_cold_manual(T0)
    d._limit_night_cold_manual(T0 + timedelta(hours=3))
    assert d.manual_target_f == 76.0


def test_not_outside_a_night_and_can_be_switched_off():
    d = _daemon(state=ControllerState.IDLE)
    d.manual_target_f = 56.0
    d._limit_night_cold_manual(T0)
    d._limit_night_cold_manual(T0 + timedelta(hours=2))
    assert d.manual_target_f == 56.0
    d = _daemon()
    d.cfg.tunables.night_cold_limit_enabled = False
    d.manual_target_f = 56.0
    d._limit_night_cold_manual(T0)
    d._limit_night_cold_manual(T0 + timedelta(hours=2))
    assert d.manual_target_f == 56.0


def test_auto_holds_a_cold_extreme_for_45_min_not_an_hour():
    d = _daemon()
    d.mode = "auto"
    d._ours_recently = lambda lvl, now: False
    d._adopt_user_override(-99, 2, T0)
    assert d._user_override["until"] == T0 + timedelta(minutes=45)
    d._user_override = None
    d._adopt_user_override(-20, 2, T0)                  # ~77 F: inside the margin
    assert d._user_override["until"] == T0 + timedelta(minutes=60)


def test_a_second_cold_choice_the_same_night_stands():
    # 2026-12-11: the user set -2.5, -3 and -2 on purpose; the limit warmed each back.
    d = _daemon()
    d.mode = "manual"
    d.manual_target_f = 74.0
    d._limit_night_cold_manual(T0)
    d._limit_night_cold_manual(T0 + timedelta(minutes=45))
    assert d.manual_target_f == 79.0 and d._manual_limit_f == 79.0
    d.manual_target_f = 73.0                            # chosen cold again
    d._limit_night_cold_manual(T0 + timedelta(minutes=70))
    d._limit_night_cold_manual(T0 + timedelta(minutes=200))
    assert d.manual_target_f == 73.0                    # left alone for the rest of the night
    # the next night the limit is back
    nxt = T0 + timedelta(days=1)
    d.manual_target_f = 70.0
    d._limit_night_cold_manual(nxt)
    d._limit_night_cold_manual(nxt + timedelta(minutes=46))
    assert d.manual_target_f == 79.0


def test_the_limits_own_setting_is_not_a_comfort_choice():
    import json
    import sqlite3
    from sleepctl.learning import comfort_revealed as cr
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE state_history (ts TEXT, state TEXT, mode TEXT, extra TEXT)")
    conn.execute("CREATE TABLE events (ts TEXT, code TEXT, data TEXT)")
    t = datetime(2026, 12, 12, 1, 0)
    for k in range(60):
        conn.execute("INSERT INTO state_history VALUES (?,?,?,?)",
                     ((t + timedelta(minutes=k)).isoformat(), "maintenance", "manual",
                      json.dumps({"manual_target_f": 83.0, "manual_by_limit": True})))
    conn.commit()
    got = cr._samples(conn, t - timedelta(hours=2))
    assert not any(v for night in got.values() for v in night.values())
