"""Every temperature is checked on the bed, sent again if it was lost, and reported if it fails.

2026-12-21/22: the account moved to the left side while the controller watched the right (off).
Each tap was read back as "switched off by hand" and held off for an hour. Before that, a tap
the cloud was slow to show was cancelled as "back at our level".
"""
import asyncio
from datetime import datetime, timedelta

import pytest
from sleepctl.models import SensorFrame, SleepStage
from test_live_daemon import _daemon      # puts dashboard/daemon on the path

import live_daemon


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class Bed:
    """A Pod whose cloud may be slow, or deaf, on one or both sides."""

    def __init__(self, level=-20, off=False, deaf=False, side="right"):
        self.target, self.off, self.deaf, self.side = level, off, deaf, side
        self.writes = []

    def status(self):
        return {"online": True, "side": self.side, "assigned_side": self.side,
                "side_on": not self.off, "device_target_level": self.target,
                "external_schedule": {"activity": "off" if self.off else "temperatureControl",
                                      "target_level": 0 if self.off else self.target}}

    def frame(self):
        t = 0 if self.off else self.target
        return SensorFrame(timestamp=datetime.now(), stage=SleepStage.LIGHT, heart_rate=60.0,
                           presence=True, target_level=t, device_level=t, data_age_seconds=5.0)

    def take(self):
        self.target, self.off = self.writes[-1], False


class Clock:
    def __init__(self, monkeypatch):
        self.t = datetime.now()
        clock = self

        class _DT(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.t if tz is None else datetime.now(tz)
        monkeypatch.setattr(live_daemon, "datetime", _DT)

    def on(self, s):
        self.t += timedelta(seconds=s)


def _no_warm_limit(repo):
    """For tests of write mechanics that use levels above Auto's 78 F limit as stand-ins for
    "the controller's level": switch the limit off (its own tests: test_auto_limit.py)."""
    repo.conn.execute("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('auto_max_f', '0')")
    repo.conn.commit()


def _setup(monkeypatch, bed):
    d, client, repo = _daemon()
    for k in ("pod_guard", "pod_our_levels", "user_override_hold", "bed_fault_nights", "app_hold",
              "auto_max_f"):
        repo.conn.execute("DELETE FROM settings_kv WHERE key=?", (k,))
    repo.conn.commit()
    d._our_levels, d._user_override, d._guard_enabled_cache = [], None, None
    clock = Clock(monkeypatch)

    async def set_heating_level(level, duration_s=0):
        bed.writes.append(level)
        if not bed.deaf:
            bed.take()
    client.set_heating_level = set_heating_level
    client.device_status = bed.status
    client.now = lambda: clock.t
    d.power_on, d.paused, d.away, d.mode = True, False, False, "auto"
    d.cycle.controller.restore_session_state("maintenance", clock.t - timedelta(hours=2),
                                             {"deep_min": 10.0})
    d.cycle.controller.comfort_profile = None
    d._last_commanded_level = -20
    d._last_command_at = clock.t - timedelta(minutes=10)
    d._our_levels = [(-20, d._last_command_at)]
    events = []
    d._emit_event = lambda cat, sev, code, msg, data=None: events.append(code)
    d.events_seen = events

    def tick(seconds=30):
        clock.on(seconds)
        _run(d._check_delivery(bed.frame()))
        return _run(d._guard_pod(bed.frame(), clock.t))
    return d, repo, clock, tick


def _tap(d, level):
    from sleepctl.controller.calibration import level_to_fahrenheit
    _run(d._app_override({"target_f": level_to_fahrenheit(level), "source": "ios"}, "set_temp"))


def test_a_tap_the_cloud_is_slow_to_show_is_not_cancelled(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    tick()
    bed.deaf = True                       # accepted by the cloud, not on the bed yet
    _tap(d, 20)
    asked = bed.writes[-1]
    tick(20)
    assert d._user_override and d._user_override["level"] == asked
    assert d._last_commanded_level == asked
    bed.take()
    tick(10)
    assert d._delivery.state == "ok" and d._user_override["level"] == asked
    assert len(bed.writes) == 1


def test_a_lost_write_of_the_controllers_is_sent_again_within_a_minute(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    tick()
    bed.deaf = True
    _run(d._set_level(20))
    bed.deaf = False
    tick(30)
    assert len(bed.writes) == 1
    tick(30)
    assert len(bed.writes) == 2 and bed.writes[0] == bed.writes[1]
    tick(30)
    assert d._delivery.state == "ok"


def test_a_write_that_raises_is_retried_and_not_taken_for_a_hand(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    _no_warm_limit(repo)
    tick()
    good = d.client.set_heating_level

    async def boom(level, duration_s=0):
        raise RuntimeError("502")
    d.client.set_heating_level = boom
    try:
        _run(d._set_level(20))
    except RuntimeError:
        pass
    d.client.set_heating_level = good
    tick(30), tick(30)
    assert bed.writes == [20] and bed.target == 20
    assert "user_override_adopted" not in d.events_seen and not d._user_override


def test_a_bed_that_stays_off_is_retried_then_reported_then_recovers(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    _no_warm_limit(repo)
    bed.off = bed.deaf = True             # off before we wrote: it never heard us
    _run(d._check_delivery(bed.frame()))
    _run(d._set_level(20))
    for _ in range(12):
        tick(30)
    assert not d._user_override and d._delivery.state == "failed"
    assert d.events_seen.count("bed_not_following") == 1
    assert 4 <= len(bed.writes) <= 5
    bed.deaf = False
    for _ in range(25):
        tick(30)
    assert bed.target == 20 and not bed.off and d._delivery.state == "ok"
    assert "bed_following_again" in d.events_seen
    from sleepctl.learning import bed_faults
    assert d.cycle.night_date(clock.t) in bed_faults.nights(repo.conn)


def test_switching_the_bed_off_after_it_took_the_controllers_level_is_still_your_hand(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    tick()
    _run(d._set_level(20))
    tick()
    n = len(bed.writes)
    bed.off = True
    for _ in range(6):
        tick(30)
    assert d._user_override["side_off"] is True and len(bed.writes) == n


def test_a_hand_on_the_bed_right_after_our_write_still_wins(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    tick()
    bed.deaf = True
    _run(d._set_level(-30))
    bed.target = 40                      # neither ours nor what was there: a person
    for _ in range(5):
        tick(30)
    assert d._user_override and d._user_override["level"] == 40
    assert bed.writes == [-30]


def test_moving_to_the_other_side_resends_instead_of_standing_down(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    tick()
    bed.side, bed.off = "left", True     # the account moved; that side is off
    tick(30)
    assert "pod_side_moved" in d.events_seen and "pod_side_off" not in d.events_seen
    assert bed.writes == [-20] and not bed.off
    tick(30)
    assert d._delivery.state == "ok" and not d._user_override


def test_moving_side_ends_a_hold_taken_from_the_wrong_side(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    tick()
    bed.off = True
    tick()
    assert d._user_override["side_off"]
    bed.side, bed.off, bed.target = "left", False, -20
    tick(30)
    assert not d._user_override and d._last_commanded_level == -20


def test_nothing_is_chased_by_day_or_with_the_power_off(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    tick()
    bed.deaf = True
    _run(d._set_level(-30))
    d.power_on = False
    for _ in range(6):
        tick(60)
    assert bed.writes == [-30] and d._delivery.state == "idle"


def test_the_snapshot_says_whether_the_bed_took_it(monkeypatch):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    tick()
    bed.deaf = True
    _run(d._set_level(-30))
    clock.on(5)
    _run(d._check_delivery(bed.frame()))
    dv = d._snapshot(None, bed.frame())["extra"]["bed_delivery"]
    assert dv["state"] == "pending" and dv["asked_level"] == -30 and dv["bed_target_level"] == -20


def test_each_tick_reads_the_side_you_sleep_on_from_the_first(monkeypatch):
    """2026-12-26: every start read the empty right side once, then "moved" to the left."""
    from sleepctl.controller import split_sides
    from sleepctl.controller.thermal_latency import side_since
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    repo.conn.execute("DELETE FROM settings_kv WHERE key='bed_side'")
    split_sides.set_sleep_side(repo.conn, "left")
    seen = []

    class Stop(Exception):
        pass

    async def update(*a, **k):
        seen.append(d.client.sleep_side)
        raise Stop
    d.client.sleep_side, d.client.update = None, update
    with pytest.raises(Stop):
        _run(d.control_tick())
    assert seen == ["left"]
    tick()
    since = side_since(repo.conn)
    assert since
    d._noted_bed_side = None                  # a restart on the same side
    tick()
    assert side_since(repo.conn) == since
    bed.side = "left" if bed.side == "right" else "right"
    tick()
    assert side_since(repo.conn) > since
    split_sides.set_sleep_side(repo.conn, None)


# ------------------------------------------------------------------ the other side
class Partner:
    def __init__(self, d, separate=True):
        self.level, self.on, self.separate, self.writes, self.fail = 0, False, separate, [], None
        c = d.client
        c.other_side_status = lambda: {"side": "right", "separate": self.separate,
                                       "level": self.level, "target_level": self.level,
                                       "on": self.on}
        c.sleep_side = None

        async def put(level, duration_s=0):
            if self.fail:
                raise RuntimeError(self.fail)
            self.writes.append(level)
            self.level, self.on = level, True

        async def off():
            self.writes.append("off")
            self.level, self.on = 0, False
        c.set_other_side_level, c.turn_off_other_side = put, off


def _split(monkeypatch, **kw):
    bed = Bed(-20)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    for k in ("split_sides", "sleep_side", "split_side_by_hand"):
        repo.conn.execute("DELETE FROM settings_kv WHERE key=?", (k,))
    repo.conn.commit()
    return d, repo, clock, bed, Partner(d, **kw)


def _save(repo, clock, **kw):
    from sleepctl.controller import split_sides
    split_sides.save(repo.conn, {**split_sides.load(repo.conn), **kw}, clock.t)


def _ticks(d, clock, n, s=30):
    for _ in range(n):
        clock.on(s)
        _run(d._split_tick())
    return d._split_out


def test_the_other_side_is_never_written_until_the_split_is_used(monkeypatch):
    d, repo, clock, bed, p = _split(monkeypatch)
    out = _ticks(d, clock, 5)
    assert p.writes == [] and out["state"] == "unused" and out["separate"] is True


def test_split_holds_its_own_temperature_and_leaves_yours_alone(monkeypatch):
    d, repo, clock, bed, p = _split(monkeypatch)
    _save(repo, clock, mode="split", temp_f=88.0)
    out = _ticks(d, clock, 4)
    assert len(p.writes) == 1 and p.writes[0] > 0 and bed.writes == []
    assert out["state"] == "ok" and abs(out["bed_target_f"] - 88.0) < 1.5


def test_switching_the_split_off_matches_your_side(monkeypatch):
    d, repo, clock, bed, p = _split(monkeypatch)
    _save(repo, clock, mode="split", temp_f=88.0)
    _ticks(d, clock, 2)
    _save(repo, clock, mode="match")
    _ticks(d, clock, 2)
    assert p.level == -20
    bed.target = -35
    _ticks(d, clock, 2)
    assert p.level == -35
    bed.off = True
    _ticks(d, clock, 2)
    assert p.on is False


def test_alone_on_the_bed_nothing_is_sent_and_it_says_why(monkeypatch):
    d, repo, clock, bed, p = _split(monkeypatch, separate=False)
    _save(repo, clock, mode="split")
    assert _ticks(d, clock, 3)["state"] == "needs_person" and p.writes == []
    p.separate = True                     # the other person joined: it starts by itself
    _ticks(d, clock, 2)
    assert len(p.writes) == 1


def test_a_refusal_is_shown_and_does_not_disturb_your_side(monkeypatch):
    d, repo, clock, bed, p = _split(monkeypatch)
    p.fail = "PUT failed: 403 Forbidden"
    _save(repo, clock, mode="split")
    out = _ticks(d, clock, 3)
    assert out["state"] == "refused" and "did not allow" in out["detail"]
    p.fail = None
    _ticks(d, clock, 25)
    assert p.writes


def test_a_hand_change_on_the_other_side_survives_a_restart(monkeypatch):
    d, repo, clock, bed, p = _split(monkeypatch)
    _save(repo, clock, mode="split", temp_f=88.0)
    _ticks(d, clock, 2)
    p.level = -40
    _ticks(d, clock, 2)
    assert p.level > 0                    # set back once
    p.level = -40
    assert _ticks(d, clock, 2)["state"] == "by_hand" and p.level == -40
    del d.__dict__["_other_side"]         # the daemon starts again
    n = len(p.writes)
    assert _ticks(d, clock, 3)["state"] == "by_hand" and len(p.writes) == n
    _save(repo, clock, mode="split", temp_f=90.0)
    _ticks(d, clock, 1)
    assert p.level > 0


def test_dry_run_writes_nothing_and_the_emergency_stop_covers_both_sides(monkeypatch):
    d, repo, clock, bed, p = _split(monkeypatch)
    _save(repo, clock, mode="split")
    d.dry_run = True
    assert _ticks(d, clock, 3)["state"] == "read_only" and p.writes == []
    d.dry_run = False
    _ticks(d, clock, 2)
    from sleepctl.controller import split_sides
    _run(d._stop_other_side())
    assert p.writes[-1] == "off" and split_sides.load(repo.conn)["on"] is False


def test_the_bed_not_following_is_an_alert():
    from app import services

    class R:
        class conn:
            @staticmethod
            def execute(*a):
                class C:
                    @staticmethod
                    def fetchone():
                        return None
                return C()
    now = datetime.now().astimezone()
    rt = {"extra": {"bed_delivery": {"state": "failed", "side_off": True}, "device": {"online": True}}}
    codes = [c["code"] for c in services._detect_failure_conditions(rt, R, now)]
    assert codes == ["bed_not_following"]
    rt["extra"]["device"]["online"] = False
    assert [c["code"] for c in services._detect_failure_conditions(rt, R, now)] == ["device_offline"]
    rt = {"extra": {"bed_delivery": {"state": "pending"}, "device": {"online": True}}}
    assert services._detect_failure_conditions(rt, R, now) == []


def test_the_sides_endpoint(auth_client):
    from app.db import get_repo
    repo = get_repo()
    for k in ("split_sides", "sleep_side"):
        repo.conn.execute("DELETE FROM settings_kv WHERE key=?", (k,))
    repo.conn.commit()
    assert auth_client.get("/bed/sides").json()["split"] is False
    r = auth_client.put("/bed/sides", json={"my_side": "left"}).json()
    assert r["my_side"] == "left" and r["split"] is False
    from sleepctl.controller import split_sides
    assert split_sides.load(repo.conn)["mode"] is None       # choosing a side starts nothing
    r = auth_client.put("/bed/sides", json={"split": True, "temp_f": 84, "off_at": "07:30"}).json()
    assert r["split"] is True and r["temp_f"] == 84 and r["off_at"] == "07:30" and r["on"] is True
    row = repo.conn.execute("SELECT type FROM commands ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == "set_sides"
    r = auth_client.put("/bed/sides", json={"on": False}).json()
    assert r["on"] is False
    assert auth_client.put("/bed/sides", json={"temp_f": 82}).json()["on"] is False
    assert auth_client.put("/bed/sides", json={"off_at": ""}).json()["off_at"] is None
    assert auth_client.put("/bed/sides", json={"split": False}).json()["split"] is False
    assert split_sides.load(repo.conn)["mode"] == "match"
    for bad in ({"temp_f": 40}, {"off_at": "25:00"}, {"my_side": "middle"}):
        assert auth_client.put("/bed/sides", json=bad).status_code == 422
