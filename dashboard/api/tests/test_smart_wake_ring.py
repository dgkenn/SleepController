"""The daemon rings the Pod at the orchestrator's smart-wake moment, once, puts the alarm back on
bed exit (or after the hold), lights the room fully at the wake and leaves it lit."""

from __future__ import annotations

import asyncio
import threading
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "dashboard", "daemon"))

from sleepctl.config import AppConfig  # noqa: E402
from sleepctl.loop.live import SimulatedLiveClient  # noqa: E402

from app import bridge  # noqa: E402
from app.db import get_repo  # noqa: E402
from live_daemon import LiveDashboardDaemon  # noqa: E402


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_ring_left_behind():
    yield
    repo = get_repo()
    repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('pod_ring_state', 'wake_once')")
    repo.conn.commit()


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _daemon():
    repo = get_repo()
    repo.conn.execute("UPDATE commands SET status='applied' WHERE status='pending'")
    repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('pod_ring_state', 'wake_once')")
    repo.conn.commit()
    client = SimulatedLiveClient(scenario="normal", seed=7)
    calls = []

    async def ring_now(power):
        calls.append(("ring", power))
        fire = datetime.now() + timedelta(minutes=1)
        return {"fire": fire.isoformat(), "fire_unix": fire.timestamp(),
                "orig": {"id": "a1", "time": "06:00:00"}}

    async def restore_alarm(skip_today=True, orig=None):
        calls.append(("restore", skip_today, (orig or {}).get("time")))
        return {"time": "06:00:00", "skip_next": skip_today}
    client.ring_now, client.restore_alarm = ring_now, restore_alarm
    d = LiveDashboardDaemon(AppConfig.default(), client, repo, dry_run=False, verbose=False)
    d.wake = {"wake_time": "06:00", "vibration_power": 100, "source": "eight_sleep_app"}
    return d, calls


def _decision(should, deadline, phase="gentle"):
    la = {"should_wake": should, "phase": phase, "target_time": deadline.isoformat(),
          "reason": "light/surfacing moment in-window", "light_level": 0.5}
    return SimpleNamespace(log_payload={"wake_action": la})


def test_rings_once_at_the_moment_and_restores_on_bed_exit():
    d, calls = _daemon()
    now = datetime.now()
    deadline = now + timedelta(minutes=20)
    inbed = SimpleNamespace(presence=True)
    _run(d._tend_pod_ring(_decision(False, deadline, "hold"), inbed, now))
    assert calls == []                                   # not liftable yet: nothing
    _run(d._tend_pod_ring(_decision(True, deadline), inbed, now))
    assert calls == [("ring", 100)]
    assert d._pod_ring_state()["orig"]["time"] == "06:00:00"    # persisted before anything else
    _run(d._tend_pod_ring(_decision(True, deadline), inbed, now + timedelta(seconds=30)))
    assert calls == [("ring", 100)]                      # never twice
    _run(d._tend_pod_ring(_decision(True, deadline, "done"), SimpleNamespace(presence=False),
                          now + timedelta(minutes=3)))
    assert calls[-1] == ("restore", True, "06:00:00")    # up: today's deadline ring skipped
    assert d._pod_ring_state() is None


def test_still_in_bed_after_the_hold_leaves_the_deadline_armed():
    d, calls = _daemon()
    now = datetime.now()
    _run(d._tend_pod_ring(_decision(True, now + timedelta(minutes=25)),
                          SimpleNamespace(presence=True), now))
    later = now + timedelta(minutes=d.POD_RING_HOLD_MIN + 2)
    _run(d._tend_pod_ring(_decision(True, now + timedelta(minutes=25)),
                          SimpleNamespace(presence=True), later))
    assert calls[-1] == ("restore", False, "06:00:00")


def test_no_early_ring_at_the_deadline_or_for_a_warm_up_only_wake():
    d, calls = _daemon()
    now = datetime.now()
    _run(d._tend_pod_ring(_decision(True, now + timedelta(seconds=60), "fire"),
                          SimpleNamespace(presence=True), now))
    assert calls == []                  # the alarm at the deadline rings by itself
    d, calls = _daemon()
    d.wake["vibration_power"] = 0
    _run(d._tend_pod_ring(_decision(True, now + timedelta(minutes=20)),
                          SimpleNamespace(presence=True), now))
    assert calls == []


def test_a_restart_mid_ring_still_restores_from_the_stored_copy():
    d, calls = _daemon()
    now = datetime.now()
    _run(d._tend_pod_ring(_decision(True, now + timedelta(minutes=20)),
                          SimpleNamespace(presence=True), now))
    d2 = LiveDashboardDaemon(AppConfig.default(), d.client, d.repo, dry_run=False, verbose=False)
    _run(d2._tend_pod_ring(None, SimpleNamespace(presence=False), now + timedelta(minutes=3)))
    assert calls[-1] == ("restore", True, "06:00:00")


def test_app_alarm_is_not_re_adopted_while_our_ring_is_out():
    d, calls = _daemon()
    now = datetime.now()
    _run(d._tend_pod_ring(_decision(True, now + timedelta(minutes=20)),
                          SimpleNamespace(presence=True), now))
    d.client.app_alarm = {"time": "04:41", "next": (now + timedelta(hours=1)).isoformat(),
                          "vibration": {"enabled": True, "powerLevel": 100}}
    assert d._adopt_app_alarm(replacing="06:00") is False


class _Hue:
    def __init__(self):
        self.levels, self.therapy, self.released, self.sunrises = [], [], 0, []
        self.done = threading.Event()

    def set_level(self, v):
        self.levels.append(v)

    def set_therapy(self, on):
        self.therapy.append(on)

    def sunrise(self, duration_s):
        self.sunrises.append(duration_s)
        return True

    def release(self):
        self.released += 1
        self.done.set()


def test_the_wake_runs_the_room_sunrise_once_and_leaves_it_on():
    d, _ = _daemon()
    d.hue_driver = _Hue()
    deadline = datetime.now() + timedelta(minutes=20)
    d._drive_dawn(_decision(False, deadline, "dawn"))
    assert d.hue_driver.levels == [] and d.hue_driver.sunrises == []   # no light before the wake
    d._drive_dawn(_decision(True, deadline))
    assert d.hue_driver.done.wait(2)
    assert d.hue_driver.sunrises == [600.0] and d.hue_driver.released == 1
    assert d.hue_driver.therapy[-1] is True
    d._drive_dawn(_decision(True, deadline, "done"))
    assert d.hue_driver.sunrises == [600.0] and d.hue_driver.levels == []   # left alone after


def test_wake_test_command_runs_the_whole_sequence():
    d, calls = _daemon()
    d.hue_driver = _Hue()
    bridge.enqueue_command(d.repo.conn, "wake_test", {})
    _run(d._apply_commands())
    assert calls and calls[0][0] == "ring"
    assert d.hue_driver.done.wait(2) and d.hue_driver.sunrises == [180.0]
    assert d._pod_ring_state()["min_hold_min"] == 2.0


def test_the_sunrise_only_test_leaves_the_bed_and_the_lamp_alone():
    d, calls = _daemon()
    d.hue_driver = _Hue()
    bridge.enqueue_command(d.repo.conn, "wake_test", {"vibration": False, "lamp": False})
    _run(d._apply_commands())
    assert calls == []                                  # no vibration
    assert d.hue_driver.done.wait(2) and d.hue_driver.sunrises == [180.0]
    assert d.hue_driver.therapy == []                   # no lamp
    assert d._pod_ring_state() is None


def test_the_wake_test_endpoint_passes_the_parts(auth_client):
    r = auth_client.post("/wake/test", json={"vibration": False, "lamp": False})
    assert r.status_code == 200 and r.json()["queued"] == "wake_test"


def test_awake_in_bed_stops_the_ring_and_skips_the_backstop():
    """2026-12-03: rung at 07:43 from light sleep, awake in bed afterwards -- the deadline
    backstop must not buzz again at 08:00."""
    d, calls = _daemon()
    now = datetime.now()
    deadline = now + timedelta(minutes=17)
    _run(d._tend_pod_ring(_decision(True, deadline), SimpleNamespace(presence=True), now))
    _run(d._tend_pod_ring(_decision(True, deadline, "post_wake"), SimpleNamespace(presence=True),
                          now + timedelta(minutes=3)))
    assert calls[-1] == ("restore", True, "06:00:00")


def test_im_awake_stops_the_ring_and_skips_the_backstop():
    d, calls = _daemon()
    now = datetime.now()
    _run(d._tend_pod_ring(_decision(True, now + timedelta(minutes=17)),
                          SimpleNamespace(presence=True), now))
    d._pod_ring_awake = True
    _run(d._tend_pod_ring(None, SimpleNamespace(presence=True), now + timedelta(minutes=3)))
    assert calls[-1] == ("restore", True, "06:00:00")



def test_a_late_ring_is_back_in_place_a_minute_before_the_deadline():
    """Rung 8 min before the deadline and dismissed in bed: the original alarm must be back
    before the deadline, or the guaranteed deadline ring is lost (the restore after the 12-min
    hold saw the deadline as past and skipped to tomorrow)."""
    d, calls = _daemon()
    now = datetime.now()
    deadline = now + timedelta(minutes=8)
    _run(d._tend_pod_ring(_decision(True, deadline), SimpleNamespace(presence=True), now))
    st = d._pod_ring_state()
    assert abs(st["deadline_unix"] - deadline.timestamp()) < 2
    fire = st["fire_unix"]
    before = datetime.fromtimestamp(deadline.timestamp() - 90)
    _run(d._tend_pod_ring(_decision(True, deadline), SimpleNamespace(presence=True), before))
    assert calls[-1][0] == "ring"                       # not yet
    at = datetime.fromtimestamp(deadline.timestamp() - 55)
    _run(d._tend_pod_ring(_decision(True, deadline), SimpleNamespace(presence=True), at))
    assert calls[-1] == ("restore", False, "06:00:00")   # back, armed, before the deadline
    assert fire < deadline.timestamp()


def test_too_close_to_the_deadline_the_deadline_rings_by_itself():
    d, calls = _daemon()
    now = datetime.now()
    _run(d._tend_pod_ring(_decision(True, now + timedelta(minutes=4)),
                          SimpleNamespace(presence=True), now))
    assert calls == []


def test_a_wake_test_never_skips_the_next_real_ring():
    d, calls = _daemon()
    _run(d._wake_test(60, vibration=True, lamp_on=False, hue=False))
    assert d._pod_ring_state()["test"] is True
    later = datetime.now() + timedelta(minutes=3)
    _run(d._tend_pod_ring(None, SimpleNamespace(presence=False), later))
    assert calls[-1] == ("restore", False, "06:00:00")


def test_a_failed_ring_still_gets_the_alarm_put_back():
    d, calls = _daemon()

    async def boom(power):
        d.client._ring_restore = {"id": "a1", "time": "06:00:00"}
        raise RuntimeError("timeout")
    d.client.ring_now = boom
    now = datetime.now()
    _run(d._tend_pod_ring(_decision(True, now + timedelta(minutes=20)),
                          SimpleNamespace(presence=True), now))
    assert d._pod_ring_state()["failed"] is True
    _run(d._tend_pod_ring(None, SimpleNamespace(presence=False), now + timedelta(minutes=2)))
    assert calls[-1] == ("restore", True, "06:00:00")


def test_a_restart_in_the_wake_window_does_not_ring_or_light_again():
    d, calls = _daemon()
    now = datetime.now()
    deadline = now + timedelta(minutes=20)
    d.hue_driver = _Hue()
    _run(d._tend_pod_ring(_decision(True, deadline), SimpleNamespace(presence=True), now))
    d._drive_dawn(_decision(True, deadline))
    assert d.hue_driver.done.wait(2)
    d._save_pod_ring_state(None)                       # the ring was put back
    d2 = LiveDashboardDaemon(AppConfig.default(), d.client, d.repo, dry_run=False, verbose=False)
    d2.hue_driver = _Hue()
    n = len(calls)
    _run(d2._tend_pod_ring(_decision(True, deadline), SimpleNamespace(presence=True), now))
    d2._drive_dawn(_decision(True, deadline))
    assert len(calls) == n and d2.hue_driver.sunrises == []


def test_the_apps_plus_minus_in_auto_is_held_then_handed_back_and_learned():
    """In Auto during a night the app's +/- works like the Eight Sleep dial: held for an hour,
    recorded (event user_override_adopted, which Autopilot learns from), mode stays auto."""
    d, _ = _daemon()
    from sleepctl.models import ControllerState
    d.cycle.controller.sm.state = ControllerState.MAINTENANCE
    d.mode, d.last_target_f = "auto", 70.0
    d.repo.conn.execute("DELETE FROM events WHERE code='user_override_adopted'")
    d.repo.conn.commit()
    bridge.enqueue_command(d.repo.conn, "nudge_temp", {"delta_f": 1.0})
    _run(d._apply_commands())
    assert d.mode == "auto"
    uo = d._user_override
    assert uo and abs(uo["target_f"] - 71.0) < 1e-6 and uo["warmer"] is True
    assert d._user_override_active(d.client.now())
    n = d.repo.conn.execute("SELECT COUNT(*) FROM events WHERE code='user_override_adopted'"
                            ).fetchone()[0]
    assert n == 1
    # a second tap builds on the held value
    bridge.enqueue_command(d.repo.conn, "nudge_temp", {"delta_f": 1.0})
    _run(d._apply_commands())
    assert abs(d._user_override["target_f"] - 72.0) < 1e-6 and d.mode == "auto"


def test_outside_a_night_the_app_still_sets_manual():
    d, _ = _daemon()
    d.mode = "auto"
    bridge.enqueue_command(d.repo.conn, "nudge_temp", {"delta_f": 1.0})
    _run(d._apply_commands())
    assert d.mode == "manual"
