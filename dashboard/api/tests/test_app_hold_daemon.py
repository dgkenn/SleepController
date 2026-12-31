"""The temperature you set in the app goes on the bed and stays there for its window.

The whole daemon runs here, second by second, against a bed that fights back: slow, deaf,
erroring, switched off, moved by the Eight Sleep app, its schedule and its phases.
"""
import random
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from sleepctl.controller.calibration import level_to_fahrenheit
from test_bed_delivery_daemon import Bed, _run, _setup

import app_hold


class World:
    """``control_tick`` every minute, the lock's own looks in between: the real run loop."""

    def __init__(self, monkeypatch, session=True):
        self.bed = bed = Bed(-20)
        self.d, self.repo, self.clock, _ = _setup(monkeypatch, bed)
        d, clock = self.d, self.clock
        import live_daemon
        monkeypatch.setattr(app_hold, "datetime", live_daemon.datetime)
        t0 = clock.t
        monkeypatch.setattr(app_hold, "time", SimpleNamespace(
            monotonic=lambda: (clock.t - t0).total_seconds()))
        self.parked = []
        self.lag = None               # seconds until a write shows (None = at once)
        self.queue = []
        self.fail = False
        self.log = []
        d._log = lambda m, *a, **k: self.log.append(m)

        async def put(level, duration_s=0):
            if self.fail:
                raise RuntimeError("503 Service Unavailable")
            bed.writes.append(level)
            if bed.deaf:
                return
            if self.lag:
                self.queue.append((clock.t + timedelta(seconds=self.lag), level))
            else:
                bed.target, bed.off = level, False

        async def update(*a, **k):
            pass

        async def update_device():
            pass

        async def park(level):
            self.parked.append(level)
            return {"changed": False, "level": level, "before": {}}
        d.client.set_heating_level, d.client.update = put, update
        d.client.update_device, d.client.park_phase_levels = update_device, park
        d._read_frame = bed.frame
        self.last_control = clock.t
        if not session:
            d._session_running = lambda: False

    def tap(self, level, kind="nudge_temp"):
        from app import bridge
        f = float(level_to_fahrenheit(level))
        base = float(level_to_fahrenheit(self.bed.target))
        p = {"target_f": f} if kind == "set_temp" else {"delta_f": f - base, "from_f": base}
        bridge.enqueue_command(self.repo.conn, kind, p)
        _run(self.d.command_tick())
        return self.d._app_hold["level"]

    def run(self, seconds, each=None):
        """Advance 2 s at a time; returns the seconds the bed was NOT at the held level."""
        wrong, end = 0, self.clock.t + timedelta(seconds=seconds)
        while self.clock.t < end:
            self.clock.on(2)
            for item in [q for q in self.queue if q[0] <= self.clock.t]:
                self.queue.remove(item)
                self.bed.target, self.bed.off = item[1], False
            if each:
                each(self)
            if (self.clock.t - self.last_control).total_seconds() >= 60:
                self.last_control = self.clock.t
                _run(self.d.control_tick())
            elif self.d._hold_look_due():
                _run(self.d.hold_tick())
            h = self.d._app_hold
            if h and (self.bed.off or abs(self.bed.target - h["level"]) >= 3):
                wrong += 2
        return wrong


def test_it_goes_on_and_nothing_else_moves_it_for_the_hour(monkeypatch):
    w = World(monkeypatch)
    lv = w.tap(20)
    assert abs(lv - 20) <= 1 and w.bed.target == lv
    assert w.run(59 * 60) == 0
    assert set(w.bed.writes) == {lv}                     # the controller wrote nothing else
    assert w.parked and set(w.parked) == {lv}            # the Pod's phases point there too
    h = w.d._app_hold_summary()
    assert h["state"] == "on" and h["taken_s"] is not None and h["defended"] == 0
    w.run(3 * 60)
    assert w.d._app_hold is None                         # then the night goes on by itself


@pytest.mark.parametrize("what", ["other", "ours", "off", "cold", "phase", "max"])
def test_whatever_moves_it_is_put_back_within_half_a_minute(monkeypatch, what):
    w = World(monkeypatch)
    lv = w.tap(20)
    w.run(60)

    def move(x):
        if what == "off":
            x.bed.off = True
        else:
            x.bed.target = {"other": 44, "ours": -20, "cold": -90, "phase": -5, "max": 100}[what]
            if what == "phase":
                x.d._eight_phase_levels = [-5, -5, -5]
    for _ in range(5):                                   # every five minutes, five times
        move(w)
        assert w.run(300) <= 24
    assert w.d._app_hold["defended"] == 5 and w.bed.target == lv and not w.bed.off
    assert w.d._user_override["level"] == lv and not w.d._user_override["side_off"]


def test_a_slow_cloud_and_a_lost_write(monkeypatch):
    w = World(monkeypatch)
    w.lag = 40
    lv = w.tap(20)
    assert w.run(120) <= 42 and w.bed.target == lv and w.d._app_hold["state"] == "on"
    w = World(monkeypatch)
    w.bed.deaf = True
    lv = w.tap(20)
    w.run(6)
    w.bed.deaf = False
    assert w.run(120) <= 8 and w.bed.target == lv


def test_errors_and_a_long_outage_never_end_it(monkeypatch):
    w = World(monkeypatch)
    w.fail = True
    lv = w.tap(20)                                       # Eight Sleep down as you tap
    w.run(20 * 60)
    assert w.d._app_hold["state"] == "not_following"
    assert "bed_not_following" in w.d.events_seen
    w.fail = False
    assert w.run(120) <= 34 and w.bed.target == lv
    assert w.d._app_hold["state"] == "on"


def test_going_to_sleep_the_night_ending_and_a_nap_keep_it(monkeypatch):
    w = World(monkeypatch)
    lv = w.tap(20)
    w.run(60)
    w.d._start_induce()
    assert w.run(180) == 0 and w.bed.target == lv
    w.d._session_went_idle()
    assert w.run(180) == 0 and w.d._user_override["level"] == lv
    w.d._start_nap(20)
    # keep it a nap: replanned on the harness's 2 h old onset it was over at once and released
    # the hold -- unnoticed until the release brought the bed back to Auto's limit
    w.d._nap_replanned = True
    assert w.run(180) == 0 and w.bed.target == lv


def test_a_nap_running_out_does_not_end_it(monkeypatch):
    """The nap's end is not you: the temperature stays for its whole window, then Auto's limit."""
    w = World(monkeypatch)
    lv = w.tap(20)                                       # 87F, above Auto's 78F limit
    w.run(60)
    w.d._start_nap(20)
    assert w.run(45 * 60) == 0 and w.bed.target == lv
    assert w.d.session_mode == "night"                   # the nap is over
    assert w.d._app_hold is not None and w.d._user_override["level"] == lv
    w.run(20 * 60)
    assert w.d._app_hold is None


def test_a_very_cold_choice_gets_its_whole_window(monkeypatch):
    w = World(monkeypatch)
    w.d.cycle.controller.comfort_profile = {"neutral_f": 80.0, "warm_edge_f": 86.0,
                                            "cool_edge_f": 78.0}
    lv = w.tap(-70)
    assert w.run(58 * 60) == 0 and w.bed.target == lv
    assert (w.d._app_hold["until"] - w.d._app_hold["at"]) == timedelta(minutes=60)


def test_a_new_change_replaces_it_and_the_same_one_starts_its_hour_again(monkeypatch):
    w = World(monkeypatch)
    w.tap(20)
    w.run(30 * 60)
    lv = w.tap(40)
    assert w.run(120) == 0 and w.bed.target == lv
    until = w.d._app_hold["until"]
    w.run(10 * 60)
    w.tap(40)
    assert w.d._app_hold["until"] > until
    assert w.d._user_override["until"] >= until + timedelta(minutes=9)


def test_five_taps_in_a_row_land_on_the_last(monkeypatch):
    w = World(monkeypatch)
    w.lag = 15
    for lv in (-10, 0, 10, 20, 30):
        last = w.tap(lv)
        w.run(2)
    w.run(60)
    assert w.bed.target == last == w.d._app_hold["level"]
    assert w.run(600) == 0


@pytest.mark.parametrize("cmd", ["power_off", "stop", "away_on"])
def test_only_you_end_it_early(monkeypatch, cmd):
    from app import bridge
    w = World(monkeypatch)

    async def off():
        w.bed.off = True

    async def away(on):
        w.bed.off = on
    w.d.client.turn_off_side, w.d.client.set_away_mode = off, away
    w.tap(20)
    w.run(60)
    n = len(w.bed.writes)
    bridge.enqueue_command(w.repo.conn, cmd, {})
    _run(w.d.command_tick())
    assert w.d._app_hold is None
    w.run(300)
    assert w.bed.off and len(w.bed.writes) == n


def test_before_the_night_starts_it_is_locked_too(monkeypatch):
    """Outside a night a change is held for its window like in one (it used to switch the bed to
    Manual, which never ends: 2026-12-30, test_bed_prep.py); nothing guarded that before."""
    w = World(monkeypatch, session=False)
    lv = w.tap(20)
    assert w.d.mode == "auto"
    w.run(60)
    w.bed.target = -40
    assert w.run(120) <= 24 and w.bed.target == lv


def test_manual_is_locked_the_same_way(monkeypatch):
    w = World(monkeypatch)
    w.d.mode, w.d.manual_target_f = "manual", 78.0
    lv = w.tap(20, "set_temp")
    assert w.d.mode == "manual"
    w.run(60)
    for bad in (-60, 50):
        w.bed.target = bad
        assert w.run(120) <= 24 and w.bed.target == lv
    w.bed.off = True
    assert w.run(120) <= 24 and not w.bed.off


def test_it_survives_a_restart(monkeypatch):
    w = World(monkeypatch)
    lv = w.tap(20)
    w.run(300)
    until = w.d._app_hold["until"]
    w.d.__dict__["_app_hold_rec"] = None                 # a new process...
    w.d.__dict__["_uo_state"] = None
    w.bed.target = -51                                   # ...and the bed moved meanwhile
    w.d._restore_app_hold()
    assert w.d._app_hold["until"] == until and w.d._user_override["level"] == lv
    assert w.run(120) <= 6 and w.bed.target == lv


@pytest.mark.parametrize("seed", range(6))
def test_an_hour_of_everything_at_once(monkeypatch, seed):
    """Random trouble about every 40 s, sometimes with the cloud down: whenever Eight Sleep
    answers, the bed is on your temperature, and at the end it still is."""
    rnd = random.Random(seed)
    w = World(monkeypatch)
    lv = w.tap(rnd.choice([-60, -30, 10, 45, 80]))
    down = {"until": None}

    def trouble(x):
        now = x.clock.t
        if down["until"] and now >= down["until"]:
            x.fail = x.bed.deaf = False
            down["until"] = None
        if rnd.random() < 0.05:
            k = rnd.choice(["move", "off", "fail", "deaf", "idle", "lag", "side"])
            if k == "move":
                x.bed.target = rnd.randint(-100, 100)
            elif k == "off":
                x.bed.off = True
            elif k in ("fail", "deaf") and not down["until"]:
                if k == "fail":
                    x.fail = True
                else:
                    x.bed.deaf = True
                down["until"] = now + timedelta(seconds=rnd.randint(5, 60))
            elif k == "idle":
                x.d._session_went_idle()
            elif k == "lag":
                x.lag = rnd.choice([None, 5, 15])
            elif k == "side":
                x.bed.side = rnd.choice(["left", "right"])
    w.run(55 * 60, trouble)
    assert w.d._app_hold is not None and w.d._app_hold["level"] == lv
    w.fail = w.bed.deaf = False
    w.run(60)
    assert w.bed.target == lv and not w.bed.off
    assert set(w.bed.writes) == {lv}


def _steer_ahead(d, probs):
    """Every look-ahead move switched on, and a "usual change" window open all day long."""
    c = d.cycle.controller
    policy = {"moves": {"anticipate": {"status": "on", "windows": [
        {"start_min": 0, "end_min": 1439, "f": -1.5}]}}}
    policy["moves"].update({m: {"status": "on"} for m in ("ahead_deep", "ahead_rem", "protect")})
    c.set_look_ahead(policy)
    c.set_look_ahead = lambda *a, **k: None          # the daemon's own (watch only: no record)
    c._steer_probs = lambda frame: probs
    return c


@pytest.mark.parametrize("probs", [{"deep": 0.95, "awake": 0.02, "rem": 0.02, "light": 0.01},
                                   {"deep": 0.02, "awake": 0.02, "rem": 0.95, "light": 0.01}])
@pytest.mark.parametrize("level", [-60, 20])
def test_steering_ahead_never_moves_what_you_set(monkeypatch, probs, level):
    """docs/LOOK_AHEAD.md: with all of it on and pulling, the bed stays on your temperature for
    the whole window, and what moves it is still put back."""
    w = World(monkeypatch)
    c = _steer_ahead(w.d, probs)
    lv = w.tap(level)
    assert w.run(30 * 60) == 0
    w.bed.target = lv - 25
    assert w.run(120) <= 24
    assert w.run(26 * 60) == 0
    assert set(w.bed.writes) == {lv} and set(w.parked) == {lv}
    assert c.look_ahead.policy["anticipate"]["status"] == "on"      # it was never off
    assert not c.thermal.look_ahead_f                              # ...and it yielded


def test_without_a_hand_on_it_the_same_steering_does_move_the_bed(monkeypatch):
    """The test above would mean nothing if these settings never moved anything."""
    w = World(monkeypatch)
    c = _steer_ahead(w.d, {"deep": 0.02, "awake": 0.02, "rem": 0.02, "light": 0.94})
    w.run(40 * 60)
    assert c.thermal.look_ahead_f < -0.5


def test_the_window_is_reported_with_its_time_zone(monkeypatch):
    """A phone in another zone read a bare local time as its own and took the window for over
    (the iPhone lane, 2026-12-23: Manual, held, and the phone did not say so)."""
    from datetime import datetime as real
    w = World(monkeypatch)
    w.tap(20)
    said = w.d._app_hold_summary()
    for k in ("at", "until"):
        t = real.fromisoformat(said[k])
        assert t.utcoffset() is not None
        assert t.replace(tzinfo=None) == w.d._app_hold[k]
