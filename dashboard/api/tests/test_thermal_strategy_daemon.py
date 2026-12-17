"""The thermal strategy through the real LiveDashboardDaemon (fake clock, fake Pod, a database of
its own per night): what the bed is commanded with and without each signal, and the bed-surface
loop in shadow. Synthetic values only (public repo)."""
from __future__ import annotations

import json
import random
from datetime import date, datetime, timedelta

from sleepctl.learning import thermal_strategy as ts
from sleepctl.models import SensorFrame, SleepStage

from app import db as app_db
from test_wake_night_e2e import Clock, FakePod, _clock, _cmd, _daemon, _run, _wipe  # noqa: F401


class RecPod(FakePod):
    """Records every level written; the Pod follows it (its target and water read back what we
    last wrote), as the real one does, unless the frame says otherwise."""

    def __init__(self, frame_fn, echo=True):
        super().__init__()
        self.frame_fn = frame_fn
        self.echo = echo
        self.writes = []

    def read_frame(self):
        f = self.frame_fn(Clock.t)
        if self.echo and self.writes:
            f.target_level = f.device_level = self.writes[-1][1]
        return f

    async def set_heating_level(self, level: int, duration_s: int = 0) -> None:
        self.writes.append((Clock.t.strftime("%d %H:%M"), int(level)))
        await super().set_heating_level(level, duration_s)


def _frame(room=None, bed=None, presence=True, target_level=0):
    def fn(t):
        r = room(t) if callable(room) else room
        b = bed(t) if callable(bed) else bed
        p = presence(t) if callable(presence) else presence
        return SensorFrame(timestamp=t, stage=SleepStage.LIGHT, stage_confidence=0.8,
                           heart_rate=58.0, hrv=55.0, respiratory_rate=14.0, movement=0.05,
                           presence=p, bed_temp_f=b, room_temp_f=r, data_age_seconds=20.0,
                           device_level=0, target_level=target_level)
    return fn


def _fresh_db(monkeypatch, tmp_path, name):
    path = str(tmp_path / f"{name}.db")
    monkeypatch.setattr(app_db.settings, "db_path", path)
    app_db.init_schema(path)
    _wipe()
    Clock.t = datetime(2026, 12, 3, 22, 0)


def _night(monkeypatch, tmp_path, name, frame_fn, until=datetime(2026, 12, 4, 7, 10),
           patch=None, seed=None, curve=True):
    _fresh_db(monkeypatch, tmp_path, name)
    if seed:
        seed(app_db.get_repo().conn)
    pod = RecPod(frame_fn)
    d = _daemon(pod)
    d.cfg.tunables.bedtime_curve_enabled = curve
    _owner(d)
    if patch:
        patch(d)
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 0})
    decisions = []
    while Clock.t < until:
        _run(d.control_tick())
        dec = d._last_decision
        if dec is not None:
            decisions.append((Clock.t.strftime("%d %H:%M"), dec.state.value,
                              round(dec.target_temp_f, 3)))
        Clock.t = Clock.t + timedelta(minutes=1)
    return d, pod, decisions


def _owner(d):
    """As the live bed runs: a measured neutral (no population hot-sleeper prior) of 82 F in an
    80-85 F band (a cold-sensitive sleeper)."""
    ctl = d.cycle.controller
    ctl.thermal.set_measured_neutral(82.0)
    ctl.comfort_profile = {"cool_edge_f": 80.0, "warm_edge_f": 85.0, "neutral_f": 82.0}


def _today(d):
    d._apply_thermal_strategy = lambda frame, now: None
    d._surface_shadow_tick = lambda frame, decision, now: None


# --------------------------------------------------------------------------- identical to today
def test_with_every_signal_missing_the_bed_gets_exactly_what_it_got_before(monkeypatch, tmp_path):
    fn = _frame(room=None, bed=None)
    _, a, da = _night(monkeypatch, tmp_path, "today", fn, patch=_today)
    d, b, db = _night(monkeypatch, tmp_path, "strategy", fn)
    assert a.writes and a.writes == b.writes
    assert da == db
    st = d._strategy
    assert st["status"] == "on" and st["extra_f"] == 0.0
    assert all(v == 0.0 for v in st["terms"].values())


def test_the_surface_loop_computes_every_tick_but_never_moves_the_bed(monkeypatch, tmp_path):
    def bed(t):                    # a sleeper heating up under the duvet after 01:00
        m = (t - datetime(2026, 12, 4, 1, 0)).total_seconds() / 60.0
        return 86.0 + (0.03 * m if m > 0 else 0.0)
    fn = _frame(room=68.0, bed=bed)
    _, a, da = _night(monkeypatch, tmp_path, "noshadow", fn,
                      patch=lambda d: setattr(d, "_surface_shadow_tick",
                                              lambda frame, decision, now: None))
    d, b, db = _night(monkeypatch, tmp_path, "shadow", fn)
    assert d.cfg.tunables.surface_loop_live is False
    assert a.writes == b.writes and da == db                       # never actuates
    s = d._surface_loop.summary()
    assert s["active_ticks"] > 60 and s["rise_episodes"] >= 1
    assert s["max_abs_div_f"] > 0.25                               # it would have done something
    # the per-tick record sits beside the real command on the decision's telemetry
    rows = d.repo.conn.execute("SELECT log_payload FROM decisions WHERE log_payload LIKE "
                               "'%surface_shadow%'").fetchall()
    assert rows and "shadow_f" in json.loads(rows[-1][0])["surface_shadow"]
    assert d.repo.conn.execute("SELECT COUNT(*) FROM events WHERE code = "
                               "'surface_rise_uncommanded'").fetchone()[0] >= 1


# --------------------------------------------------------------------------- wrist
def _seed_wrist(last_c, rhr=None, resp=None):
    def seed(conn):
        rng = random.Random(4)
        tonight = date(2026, 12, 3)
        for i in range(2, 24):
            n = tonight - timedelta(days=i)
            for metric, v, h in (("apple_sleeping_wrist_temperature",
                                  34.6 + rng.uniform(-0.06, 0.06), 4),
                                 ("resting_heart_rate", 55 + rng.uniform(-1, 1), 8),
                                 ("respiratory_rate", 14 + rng.uniform(-0.2, 0.2), 4)):
                at = datetime(n.year, n.month, n.day) + timedelta(days=1, hours=h)
                conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, received) "
                             "VALUES (?,?,?,?)", (at.isoformat(), metric, v, at.isoformat()))
        last = tonight - timedelta(days=1)
        for metric, v, h in (("apple_sleeping_wrist_temperature", last_c, 4),
                             ("resting_heart_rate", rhr, 8), ("respiratory_rate", resp, 4)):
            if v is not None:
                at = datetime(last.year, last.month, last.day) + timedelta(days=1, hours=h)
                conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, received) "
                             "VALUES (?,?,?,?)", (at.isoformat(), metric, v, at.isoformat()))
        conn.commit()
    return seed


def test_a_cold_wrist_last_night_starts_tonight_warmer_never_colder(monkeypatch, tmp_path):
    fn = _frame(room=None, bed=None)
    end = datetime(2026, 12, 4, 3, 0)
    _, _, da = _night(monkeypatch, tmp_path, "nowrist", fn, until=end)
    d, _, db = _night(monkeypatch, tmp_path, "coldwrist", fn, until=end, seed=_seed_wrist(34.0))
    st = d._strategy
    w = st["terms"]["wrist"]
    assert 0 < w <= ts.WRIST_MAX_WARM_F * ts.WRIST_UNVALIDATED_SCALE   # half strength: unvalidated
    assert st["wrist"]["direction"] == "warmer" and st["wrist"]["validated"] is False
    assert d._strategy_extra_f == w and d._strategy_curve[0] == w
    # the controller's own bias is untouched: the offset rides on the command it decided
    assert d.cycle.controller.thermal.ambient_bias_f == 0.0
    diffs = [b[2] - a[2] for a, b in zip(da, db)]
    assert len(da) == len(db) and min(diffs) >= -1e-6                  # never colder
    assert max(diffs) > 0.2 and max(diffs) <= ts.STRATEGY_MAX_EXTRA_F + 1e-6


def test_a_warm_wrist_alone_does_not_cool_the_bed(monkeypatch, tmp_path):
    fn = _frame(room=None, bed=None)
    end = datetime(2026, 12, 4, 0, 30)
    _, _, da = _night(monkeypatch, tmp_path, "base", fn, until=end)
    d, _, db = _night(monkeypatch, tmp_path, "warmwrist", fn, until=end, seed=_seed_wrist(35.3))
    assert d._strategy["terms"]["wrist"] == 0.0 and da == db


def test_a_fever_night_widens_the_warm_side_and_is_kept_out_of_learning(monkeypatch, tmp_path):
    fn = _frame(room=None, bed=None)
    d, _, _ = _night(monkeypatch, tmp_path, "fever", fn, until=datetime(2026, 12, 3, 22, 30),
                     seed=_seed_wrist(35.5, rhr=64, resp=16.8))
    st = d._strategy
    assert st["fever"]["on"] is True and st["terms"]["wrist"] == 0.0
    assert d.cycle.controller.comfort_warm_widen_f == ts.FEVER_WARM_WIDEN_F
    assert {"2026-12-02", "2026-12-03"} <= ts.excluded_nights(d.repo.conn)


# --------------------------------------------------------------------------- room
def test_a_falling_room_raises_the_bed_ahead_and_a_cold_room_warms_the_wake_earlier(
        monkeypatch, tmp_path):
    def room(t):                   # 68 F at midnight, falling 1.2 F/h toward morning
        h = (t - datetime(2026, 12, 4, 0, 0)).total_seconds() / 3600.0
        return 68.0 - 1.2 * max(0.0, h)
    fn = _frame(room=room, bed=None)
    seen = {}

    def spy(d):
        real = d._apply_thermal_strategy

        def wrapped(frame, now):
            real(frame, now)
            seen[now.strftime("%H:%M")] = dict(d._strategy.get("terms") or {})
        d._apply_thermal_strategy = wrapped
    _, _, da = _night(monkeypatch, tmp_path, "roomtoday", fn, patch=_today)
    d, _, db = _night(monkeypatch, tmp_path, "roomtrend", fn, patch=spy)
    trend = [v["room_trend"] for k, v in seen.items() if "03:00" <= k <= "05:00"]
    assert trend and max(trend) > 0 and max(trend) <= ts.TREND_MAX_F
    # a cold room (about 7 F under the usual 70 F by 06:00): the wake warm-up starts before
    # the 30-min window opens at 06:30, and is stronger inside it
    assert seen["06:20"]["wake_room"] > 0
    assert seen["06:45"]["wake_room"] >= seen["06:20"]["wake_room"]
    assert seen["06:45"]["wake_room"] <= ts.WAKE_EXTRA_MAX_F
    diffs = [b[2] - a[2] for a, b in zip(da, db)]
    assert len(da) == len(db) and min(diffs) >= -1e-6                  # never colder
    assert max(diffs) > 0.2


def test_a_cold_room_starts_the_pre_warm_earlier_only_if_that_warms(monkeypatch, tmp_path):
    _fresh_db(monkeypatch, tmp_path, "prewarm")
    Clock.t = datetime(2026, 12, 3, 19, 20)
    pod = RecPod(_frame(room=62.0, bed=None, presence=False, target_level=-50), echo=False)
    d = _daemon(pod)
    d.cfg.tunables.bedtime_curve_enabled = True
    now = Clock.t
    assert d._pre_bed_window(now) is False                             # 19:20: before 20:00
    d._refresh_room(pod.read_frame(), now)
    d._apply_thermal_strategy(pod.read_frame(), now)
    assert d._prewarm_lead_min == ts.PREBED_LEAD_MAX_MIN
    assert d._pre_bed_window(now) is True                              # cold room: from 19:00
    assert d._strategy_curve[1] == ts.RAMP_SPEEDUP_MAX
    _run(d.control_tick())
    assert pod.writes and pod.writes[-1][1] >= -20                     # the get-in hold
    assert d._prewarm_state.get("target_level") == pod.writes[-1][1]
    # the Pod already set warmer than the hold: not started early (it would cool the bed)
    pod.frame_fn = _frame(room=62.0, bed=None, presence=False, target_level=30)
    d._apply_thermal_strategy(pod.read_frame(), now)
    assert d._pre_bed_window(now) is False
    # an ordinary room: the usual 20:00
    pod.frame_fn = _frame(room=70.0, bed=None, presence=False, target_level=-50)
    d._refresh_room(pod.read_frame(), now)
    d._apply_thermal_strategy(pod.read_frame(), now)
    assert d._prewarm_lead_min == 0.0 and d._pre_bed_window(now) is False


# --------------------------------------------------------------------------- off switches
def test_switched_off_or_in_simple_mode_it_is_today(monkeypatch, tmp_path):
    _fresh_db(monkeypatch, tmp_path, "off")
    _seed_wrist(34.0)(app_db.get_repo().conn)
    pod = RecPod(_frame(room=62.0))
    d = _daemon(pod)
    d.cfg.tunables.thermal_strategy_enabled = False
    d._apply_thermal_strategy(pod.read_frame(), Clock.t)
    assert d._strategy_extra_f == 0.0 and d._strategy_curve == (0.0, 0.0)
    assert d._prewarm_early_ok_min == 0.0
    d.cfg.tunables.thermal_strategy_enabled = True
    d._apply_thermal_strategy(pod.read_frame(), Clock.t)
    assert d._strategy_extra_f > 0                                    # on: the cold wrist counts
    d._simple = lambda: True
    d._apply_thermal_strategy(pod.read_frame(), Clock.t)
    assert d._strategy_extra_f == 0.0 and d._strategy["status"].startswith("simple mode")


def test_a_failure_falls_back_to_todays_bias(monkeypatch, tmp_path):
    _fresh_db(monkeypatch, tmp_path, "fail")
    pod = RecPod(_frame(room=62.0))
    d = _daemon(pod)
    d._strategy_extra_f = 1.0
    monkeypatch.setattr(ts, "wrist_offset", lambda *a, **k: 1 / 0)
    d._strategy_cache = {}
    d._apply_thermal_strategy(pod.read_frame(), Clock.t)
    assert d._strategy_extra_f == 0.0 and d._strategy["status"].startswith("error")
    # ...and a failure on the way to the bed leaves the controller's decision as it is
    sentinel = object()
    monkeypatch.setattr(ts, "offset_target", lambda *a, **k: 1 / 0)
    assert d._strategy_actuate(sentinel, Clock.t) is sentinel
