"""Preheat / pre-cool before you get in, and no temperature left running on an empty bed.

2026-12-30: a temperature set at 07:14, two minutes after the night ended, switched the bed to
Manual. It held an empty bed at 91 F all day and was still in force at bedtime.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import bridge
from sleepctl.controller.calibration import level_to_fahrenheit
from test_app_hold_daemon import World
from test_bed_delivery_daemon import _run

import bed_prep


class Idle(World):
    """The same bed with no night running, its live sensor, and the clock at ``hour``."""

    def __init__(self, monkeypatch, hour=14, present=False):
        super().__init__(monkeypatch, session=False)
        import live_daemon
        self.clock.t = self.clock.t.replace(hour=hour, minute=0, second=0, microsecond=0)
        self.last_control = self.clock.t
        t0 = self.clock.t
        monkeypatch.setattr(bed_prep, "datetime", live_daemon.datetime)
        import app_hold
        monkeypatch.setattr(app_hold, "time", SimpleNamespace(
            monotonic=lambda: (self.clock.t - t0).total_seconds()))
        self.present = present
        self.offs = 0
        self.d.client.live = SimpleNamespace(presence=lambda: self.present, summary=lambda: {})
        self.d.repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('bed_prep','bed_rest','bed_up_off')")
        self.d.repo.conn.commit()

        async def off():
            self.offs += 1
            self.bed.off = True
        self.d.client.turn_off_side = off

        async def away(on):
            pass
        self.d.client.set_away_mode = away
        self.bed.off = True                     # by day the side is off
        self.d.cfg.tunables.bedtime_curve_enabled = True         # as run_daemon.py sets it live

    def send(self, kind, payload=None):
        bridge.enqueue_command(self.repo.conn, kind, payload or {})
        _run(self.d.command_tick())


@pytest.mark.parametrize("dial", [3, -3])
def test_it_goes_there_at_once_holds_and_switches_off_when_nobody_came(monkeypatch, dial):
    w = Idle(monkeypatch)
    w.send("bed_prep", {"dial": dial})
    st = w.d._prep_status()
    assert st["active"] and st["dial"] == dial
    assert abs(st["target_f"] - float(level_to_fahrenheit(dial * 10))) < 0.1
    assert not w.bed.off and abs(w.bed.target - dial * 10) <= 1 and w.d.mode == "auto"
    assert w.run(88 * 60) == 0 and w.offs == 0
    assert w.d._prep_status()["reached"] is True
    w.run(5 * 60)
    assert w.offs == 1 and w.bed.off and w.d._prep_status()["active"] is False
    n = len(w.bed.writes)
    w.run(60 * 60)
    assert w.offs == 1 and len(w.bed.writes) == n        # and it stays off


def test_stop_switches_an_empty_bed_off_now(monkeypatch):
    w = Idle(monkeypatch)
    w.send("bed_prep", {"dial": 3})
    w.run(120)
    w.send("bed_prep_stop")
    assert w.offs == 1 and w.d._app_hold is None and w.d._prep_status()["active"] is False
    w.run(600)
    assert w.offs == 1


def test_switching_over_and_a_temperature_of_your_own_replace_it(monkeypatch):
    w = Idle(monkeypatch)
    w.send("bed_prep", {"dial": 3})
    w.send("bed_prep", {"dial": -3})
    assert w.d._prep_status()["dial"] == -3 and abs(w.bed.target + 30) <= 1
    w.send("set_temp", {"target_f": 80.0})
    assert w.d._prep_status()["active"] is False
    assert w.d.mode == "auto" and abs(w.d._app_hold["target_f"] - 80.0) < 0.1


def test_a_bed_someone_may_be_on_is_never_switched_off(monkeypatch):
    for who in (True, None):
        w = Idle(monkeypatch, present=who)
        w.send("bed_prep", {"dial": 3})
        w.run(100 * 60)
        assert w.offs == 0
        # ...but Auto's limit applies again once the time is up
        assert w.bed.target <= -11
        w.present = False
        w.run(180)
        assert w.offs == 1


def test_getting_in_keeps_it_until_the_time_is_up_then_auto(monkeypatch):
    w = Idle(monkeypatch, hour=19)
    w.send("bed_prep", {"dial": 3})
    lv = w.d._app_hold["level"]
    w.run(30 * 60)
    w.present, w.d._session_running = True, lambda: True
    assert w.run(55 * 60) == 0 and w.bed.target == lv
    w.run(10 * 60)
    assert w.offs == 0 and w.d.mode == "auto" and w.d._app_hold is None
    assert w.d._prep_state() is None and w.bed.target < lv


def test_in_the_evening_the_bedtime_wait_takes_over(monkeypatch):
    w = Idle(monkeypatch, hour=20)
    w.send("bed_prep", {"dial": 3})
    assert w.run(85 * 60) == 0
    w.run(10 * 60)
    assert w.offs == 0 and not w.bed.off and w.bed.target < 0


def test_preheating_on_the_way_home_is_not_cut_short_by_your_phone_being_away(monkeypatch):
    w = Idle(monkeypatch, hour=21)
    w.d._phone_says_away = lambda: True
    w.send("bed_prep", {"dial": 3})
    assert w.run(85 * 60) == 0 and w.offs == 0


def test_it_survives_a_restart(monkeypatch):
    w = Idle(monkeypatch)
    w.send("bed_prep", {"dial": 3})
    w.run(60)
    for k in ("_app_hold_rec", "_prep_rec"):
        w.d.__dict__.pop(k, None)
    w.d._restore_app_hold()
    assert w.d._prep_status()["active"] is True
    w.run(92 * 60)
    assert w.offs == 1


def test_not_during_a_night_and_only_real_dials(monkeypatch):
    w = Idle(monkeypatch)
    w.send("bed_prep", {"dial": 0})
    w.send("bed_prep", {"dial": 9})
    assert w.d._app_hold is None
    w.d._session_running = lambda: True
    w.send("bed_prep", {"dial": 3})
    assert w.d._app_hold is None


def test_the_day_the_bed_ran_at_91_does_not_happen_again(monkeypatch):
    """The same tap, two minutes after the night: an hour, then off. Never Manual."""
    w = Idle(monkeypatch, hour=7)
    w.send("set_temp", {"target_f": 91.0})
    assert w.d.mode == "auto"
    assert w.run(58 * 60) == 0                           # yours for the whole window
    w.run(5 * 60)
    assert w.offs == 1
    w.run(14 * 3600 - 65 * 60)                           # 21:00: the bedtime wait, not 91
    assert w.d.mode == "auto" and w.bed.target <= -11


def test_manual_you_chose_ends_on_an_empty_bed_by_day_but_not_at_bedtime(monkeypatch):
    w = Idle(monkeypatch, hour=9)
    w.send("set_temp", {"target_f": 91.0, "manual": True})
    assert w.d.mode == "manual"
    w.run(3 * 3600)
    assert w.d.mode == "manual"
    w.run(3600 + 300)
    assert w.d.mode == "auto" and w.offs == 1
    w = Idle(monkeypatch, hour=20)
    w.send("set_temp", {"target_f": 91.0, "manual": True})
    w.run(6 * 3600)
    assert w.d.mode == "manual" and w.offs == 0          # you may still be on your way to bed


def test_the_endpoints(auth_client):
    from app.main import app  # noqa: F401
    r = auth_client.post("/bed/prep", json={"dial": 3})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["queued"] == "bed_prep"
    assert auth_client.post("/bed/prep", json={"dial": 0}).status_code == 422
    assert auth_client.post("/bed/prep", json={"dial": 9}).status_code == 422
    r = auth_client.post("/bed/prep/stop")
    assert r.status_code == 200 and r.json()["queued"] == "bed_prep_stop"
    assert "bed_prep" in auth_client.get("/status").json()


def test_a_battery_report_is_not_a_recording_and_the_reason_is_kept(auth_client):
    from app import main, services
    from app.db import get_repo
    repo = get_repo()
    main._hds_last_link = -1e9
    repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'wearable_link%' OR key='watch_problem'")
    repo.conn.commit()
    r = auth_client.post("/watch/ingest", json={"samples": [], "battery_pct": 80,
                                                "note": "start failed: not allowed"})
    assert r.status_code == 200
    assert (services._kv_get_json(repo, "wearable_link:apple_watch") or {}).get("state") is None
    assert services._kv_get_json(repo, "watch_problem")["note"] == "start failed: not allowed"
    r = auth_client.post("/watch/ingest", json={"samples": [{"hr": 60, "worn": True}]})
    assert services._kv_get_json(repo, "wearable_link:apple_watch")["state"] == "connected"


def test_status_says_whether_your_phone_is_home(auth_client):
    for home in (False, True):
        assert auth_client.post("/presence", json={"at_home": home, "source": "phone"}
                                ).status_code == 200
        assert auth_client.get("/status").json()["owner_home"] is home


# --- after you get up --------------------------------------------------------------------------

def _got_up(monkeypatch, hour=7):
    w = Idle(monkeypatch, hour=hour, present=True)
    w.d._bed_alarm_status = lambda now=None: {"state": "none", "time": None}
    w.bed.off, night = False, [True]
    w.d._session_running = lambda: night[0]
    w.run(120)
    night[0] = False
    return w


def test_the_bed_goes_off_half_an_hour_after_you_get_up(monkeypatch):
    w = _got_up(monkeypatch)
    w.run(20 * 60)                               # still lying there
    assert w.offs == 0
    w.present = False
    w.run(28 * 60)
    assert w.offs == 0
    w.run(4 * 60)
    assert w.offs == 1 and w.bed.off
    w.run(3600)
    assert w.offs == 1


def test_back_to_bed_starts_the_half_hour_again_and_no_reading_leaves_it_on(monkeypatch):
    w = _got_up(monkeypatch)
    w.present = False
    w.run(25 * 60)
    w.present = True
    w.run(120)
    w.present = False
    w.run(25 * 60)
    assert w.offs == 0
    w = _got_up(monkeypatch)
    w.present = None
    w.run(2 * 3600)
    assert w.offs == 0


def test_not_before_the_pods_alarm_nor_up_in_the_night_nor_inside_your_temperature(monkeypatch):
    w = _got_up(monkeypatch)
    w.present = False
    w.d._bed_alarm_status = lambda now=None: {"state": "armed", "time": "08:00"}
    w.run(50 * 60)
    assert w.offs == 0
    w.run(45 * 60)
    assert w.offs == 1                           # 30 min after it rang
    w = _got_up(monkeypatch, hour=2)
    w.present = False
    w.run(2 * 3600)
    assert w.offs == 0
    w = _got_up(monkeypatch)
    w.present = False
    w.send("set_temp", {"target_f": 85.0})
    assert w.run(58 * 60) == 0 and w.offs == 0


def test_the_switch_off_survives_a_restart(monkeypatch):
    w = _got_up(monkeypatch)
    w.present = False
    w.d.__dict__.pop("_up_pending", None)
    w.run(32 * 60)
    assert w.offs == 1


def test_the_morning_limit(monkeypatch):
    w = Idle(monkeypatch, hour=2, present=True)
    w.d.repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'auto%max_f'")
    w.d._session_running = lambda: True
    assert w.d._auto_max_f() == 78.0
    w.clock.t = w.clock.t.replace(hour=4)
    assert w.d._auto_max_f() == 88.0
    w.d._session_running = lambda: False
    assert w.d._auto_max_f() == 78.0
    w.d._session_running = lambda: True
    w.d.repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES ('auto_max_f', '0')")
    w.d.__dict__.pop("_auto_max_cache")
    assert w.d._auto_max_f() == 0.0              # off is off, all night
    w.d.repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'auto%max_f'")
    w.d.repo.conn.commit()


def test_got_up_early_and_pressed_nothing_the_bed_still_goes_off_after_half_an_hour(monkeypatch):
    """The night itself would only have ended after an hour: 90 minutes on an empty bed."""
    w = Idle(monkeypatch, hour=6, present=True)
    w.d._bed_alarm_status = lambda now=None: {"state": "none", "time": None}
    w.bed.off, night, ended = False, [True], []
    w.d._session_running = lambda: night[0]
    w.d._end_session = lambda reason, **k: (ended.append((reason, k)), night.__setitem__(0, False))
    w.run(120)
    w.present = False
    w.run(28 * 60)
    assert w.offs == 0 and not ended
    w.run(4 * 60)
    assert w.offs == 1 and ended == [("you got up", {"by_you": False})]


def test_up_in_the_night_never_ends_it(monkeypatch):
    w = Idle(monkeypatch, hour=2, present=False)
    w.bed.off = False
    w.d._session_running = lambda: True
    w.d._end_session = lambda *a, **k: pytest.fail("ended")
    w.run(2 * 3600)
    assert w.offs == 0


def test_back_to_bed_after_it_went_off_brings_it_back_and_off_again(monkeypatch):
    w = _got_up(monkeypatch)
    w.bed.target = w.d._last_commanded_level = -10
    w.present = False
    w.run(32 * 60)
    assert w.offs == 1 and w.bed.off
    w.present = True
    w.run(60)
    assert w.bed.off                              # sitting down for a minute is not going back
    w.run(4 * 60)
    assert not w.bed.off and w.bed.target == -10
    w.present = False
    w.run(32 * 60)
    assert w.offs == 2 and w.bed.off


@pytest.mark.parametrize("how", ["got up", "preheat", "manual"])
def test_the_internet_down_at_that_moment_only_delays_the_switch_off(monkeypatch, how):
    """Found by simulation 2026-12-31: a failed switch-off was forgotten, the bed on all day."""
    if how == "got up":
        w, minutes = _got_up(monkeypatch), 32
        w.present = False
    else:
        w, minutes = Idle(monkeypatch), 92 if how == "preheat" else 182
        w.send("bed_prep", {"dial": 3}) if how == "preheat" else w.send("set_mode", {"mode": "manual"})
        w.bed.off = False
    works = w.d.client.turn_off_side

    async def broken():
        raise RuntimeError("503 Service Unavailable")
    w.d.client.turn_off_side = broken
    w.run(minutes * 60)
    assert w.offs == 0 and not w.bed.off
    w.run(10 * 60)
    w.d.client.turn_off_side = works
    w.run(3 * 60)
    assert w.offs == 1 and w.bed.off and w.d.mode == "auto"
