"""Auto is never warmer than your limit (default 78 F); what you set by hand is not limited."""
import json
from datetime import datetime, timedelta

import pytest

from sleepctl.controller import warm_limit
from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit
from sleepctl.models import (ControllerState, CorrectionAction, Decision, NightObjective,
                             ThermalIntent)
from test_app_hold_daemon import World
from test_bed_delivery_daemon import _run

CAP = warm_limit.cap_level(78.0)


def lv(f):
    return fahrenheit_to_level(float(f))


def _set(repo, value):
    repo.conn.execute("INSERT OR REPLACE INTO settings_kv (key, value) VALUES (?, ?)",
                      (warm_limit.KEY, value if isinstance(value, str) else json.dumps(value)))
    repo.conn.commit()


@pytest.fixture(autouse=True)
def _clean():
    from app.db import get_repo

    def wipe():
        repo = get_repo()
        repo.conn.execute("DELETE FROM settings_kv WHERE key IN "
                          "('auto_max_f', 'auto_morning_max_f', 'app_hold', 'user_override_hold', 'bed_rest')")
        repo.conn.commit()
        repo.close()
    wipe()
    yield
    wipe()


def _world(monkeypatch, f=90.0):
    """A night in Auto whose controller wants ``f``."""
    w = World(monkeypatch)
    # late evening whatever the real time is: toward morning a higher limit applies
    w.clock.t = w.last_control = w.clock.t.replace(hour=22, minute=0)
    w.d._last_command_at = w.clock.t - timedelta(minutes=10)
    w.d.cycle.controller.restore_session_state("maintenance", w.clock.t - timedelta(hours=2),
                                               {"deep_min": 10.0})
    import app_hold
    import auto_limit
    monkeypatch.setattr(auto_limit, "time", app_hold.time)   # the same pretend clock
    w.d._log = lambda m, *a, **k: w.log.append(m)
    want = {"f": f}

    def decide(frame, context, now):
        return Decision(timestamp=now, state=ControllerState.INDUCTION,
                        objective=NightObjective.OPTIMIZE,
                        thermal_intent=ThermalIntent.ONSET_WARM, action=CorrectionAction.WARMER,
                        target_temp_f=want["f"], target_level=lv(want["f"]), confidence=0.9,
                        reason="warm pulse")
    w.d.cycle.decide = decide
    w.want = want
    return w


def test_rounding_never_goes_over():
    for tenth in range(650, 951):
        f = tenth / 10
        assert level_to_fahrenheit(warm_limit.cap_level(f)) <= f


@pytest.mark.parametrize("stored", ["garbage", '"off"', "false", "null", "200", "-5", ""])
def test_an_unreadable_setting_means_78_not_off(monkeypatch, stored):
    w = World(monkeypatch)
    _set(w.repo, stored)
    assert warm_limit.read(w.repo.conn) == 78.0


def test_a_90f_induction_demand_reaches_the_bed_as_78(monkeypatch):
    w = _world(monkeypatch)
    w.run(10 * 60)
    assert w.bed.writes and max(w.bed.writes) == CAP
    assert w.parked and max(w.parked) <= CAP
    s = w.d._auto_limit_status()
    assert s == {"max_f": 78.0, "on": True, "limiting": True}
    assert sum("held at your 78F limit" in m for m in w.log) == 1       # said once
    assert w.d._last_decision.target_temp_f == 78.0


def test_every_write_path_in_auto_is_limited(monkeypatch):
    """Whatever calls them, the two functions that reach the bed clamp."""
    w = _world(monkeypatch)
    d = w.d
    for level in (lv(79), lv(90), 100):
        _run(d._set_level(level))
    assert set(w.bed.writes) == {CAP}
    d._last_commanded_level = lv(90)
    _run(d._park_phase_levels("test"))
    assert w.parked[-1] == CAP
    d.cfg.tunables.bedtime_get_in_dial = 4.0               # the bedtime wait
    d._session_running = lambda: False
    d._pre_bed_written = None
    d.cycle.controller.thermal.profile.neutral_f = 90.0
    w.bed.writes.clear()
    d._last_commanded_level = None
    d._user_override = None
    _run(d._hold_pre_bed_level(None, d.client.now().replace(hour=21)))
    assert w.bed.writes == [CAP]
    assert d._cap_hold_level(lv(84), CAP) == CAP           # steady hold correction


def test_no_path_writes_to_the_pod_around_the_clamp():
    """A new direct device write in the daemon must be looked at: these are the only ones."""
    import inspect
    import re

    import live_daemon
    src = inspect.getsource(live_daemon)
    calls = re.findall(r"client\.(set_heating_level|set_smart_level|park_phase_levels|"
                       r"set_thermal_alarm)\b", src)
    # _set_level (clamped), and comfort calibration, which is you rating temperatures.
    assert sorted(calls) == ["set_heating_level", "set_heating_level"]


def test_a_phase_level_a_shade_over_the_limit_is_still_brought_down(monkeypatch):
    w = _world(monkeypatch)
    asked = []

    async def park(level, tolerance=3):
        asked.append((level, tolerance))
        return {"changed": tolerance == 0, "level": level,
                "before": {"bedTimeLevel": CAP + 2}}
    w.d.client.park_phase_levels = park
    _run(w.d._park_capped(CAP))
    assert asked == [(CAP, 3), (CAP, 0)]


def test_a_hand_temperature_of_85_is_held_its_whole_window_then_auto_returns(monkeypatch):
    w = _world(monkeypatch)
    level = w.tap(lv(85))
    assert level_to_fahrenheit(level) > 84
    assert w.run(59 * 60) == 0
    assert set(w.bed.writes) == {level} and w.d._auto_limit_status()["limiting"] is False
    w.bed.writes.clear()
    w.run(3 * 60)
    assert w.d._app_hold is None
    assert w.bed.target == CAP and max(w.bed.writes) == CAP


def test_a_change_on_the_pod_is_honoured_then_brought_back(monkeypatch):
    w = _world(monkeypatch)
    w.run(5 * 60)
    w.bed.target = lv(86)                                   # a hand on the Pod
    w.run(10 * 60)
    assert w.bed.target == lv(86)
    w.run(60 * 60)
    assert w.bed.target == CAP


def test_manual_86_is_untouched(monkeypatch):
    w = _world(monkeypatch)
    w.d.mode, w.d.manual_target_f = "manual", 86.0
    w.run(10 * 60)
    assert w.bed.target == lv(86)


def test_the_setting_can_change_during_the_night_and_survives_a_restart(monkeypatch):
    w = _world(monkeypatch, f=84.0)
    _set(w.repo, 0)
    w.run(5 * 60)
    assert w.bed.target == lv(84)
    _set(w.repo, 76.0)
    w.run(90)                                               # within a minute or so
    assert w.bed.target == warm_limit.cap_level(76.0)
    assert warm_limit.read(w.repo.conn) == 76.0


def test_a_cold_night_floor_does_not_lift_the_limit(monkeypatch):
    w = _world(monkeypatch)
    w.d.cycle.controller.session_floor_f = 84.0
    w.run(10 * 60)
    assert max(w.bed.writes) == CAP
    assert sum("set the bed warmer earlier" in m for m in w.log) == 1


def test_settings_and_status(auth_client):
    r = auth_client.get("/settings").json()
    assert r["defaults"]["auto_max_f"] == 78.0
    for bad in (50, 99, -1):
        assert auth_client.put("/settings", json={"values": {"auto_max_f": bad}}).status_code == 422
    assert auth_client.put("/settings", json={"values": {"auto_max_f": 80}}).status_code == 200
    assert auth_client.get("/status").json()["auto_limit"] == {
        "max_f": 80.0, "on": True, "limiting": False, "morning_max_f": 88.0, "in_force_f": 80.0}
    for bad in (50, 99, -1):
        assert auth_client.put("/settings", json={"values": {"auto_morning_max_f": bad}}
                               ).status_code == 422
    assert auth_client.put("/settings", json={"values": {"auto_morning_max_f": 84}}).status_code == 200
    assert auth_client.get("/status").json()["auto_limit"]["morning_max_f"] == 84.0
    auth_client.put("/settings", json={"values": {"auto_max_f": 0}})
    assert auth_client.get("/status").json()["auto_limit"]["on"] is False


def test_by_day_a_warm_idle_target_is_not_reported_as_limiting(monkeypatch):
    w = _world(monkeypatch)
    w.d._session_running = lambda: False
    d = w.d._limit_decision(w.d.cycle.decide(None, None, w.clock.t))
    assert d.target_temp_f == 78.0 and w.d._auto_limit_status()["limiting"] is False


def test_steady_hold_never_warms_past_your_level_above_the_limit(monkeypatch):
    w = _world(monkeypatch)
    level = w.tap(lv(85))
    w.d._end_app_hold()                       # a change still honoured, without the app's lock
    assert w.d._cap_hold_level(level + 6, level) == level


def test_toward_morning_auto_may_go_to_the_morning_limit(monkeypatch):
    w = _world(monkeypatch, 95.0)
    w.run(5 * 60)
    assert w.bed.target == CAP
    w.clock.t = w.last_control = (w.clock.t + timedelta(days=1)).replace(hour=4)
    w.run(5 * 60)
    assert w.bed.target == warm_limit.cap_level(88.0) and max(w.bed.writes) <= lv(88)
    w.clock.t = w.last_control = w.clock.t.replace(hour=12, minute=1)
    w.run(5 * 60)
    assert w.bed.target == CAP
