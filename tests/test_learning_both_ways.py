"""The bed after a night that was turned down (2026-12-23): bedtime warmth is limited, a hot
sleeper is never pre-emptively warmed, and one experiment varies per night."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

from sleepctl.config import AppConfig
from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit
from sleepctl.controller.controller import SleepController
from sleepctl.learning import hand_changes, night_arbiter, prevention
from sleepctl.models import (ContextRecord, ControllerState, NightObjective, SensorFrame,
                             ThermalIntent)
import test_preempt_randomisation as r

ENTRY = datetime(2026, 12, 24, 20, 39)
NEUTRAL = 82.0


def _ctl():
    cfg = AppConfig()
    cfg.tunables.bedtime_curve_enabled = True
    c = SleepController(cfg)
    c.thermal.set_measured_neutral(NEUTRAL)
    c.thermal.set_ambient_bias(1.97)
    c.comfort_profile = {"cool_edge_f": 80.0, "neutral_f": NEUTRAL, "warm_edge_f": 85.0}
    c.assumed_onset_latency_min = 90.0
    c._last_target_f = float(level_to_fahrenheit(-20))
    return c


def _run(c, start, minutes):
    ctx = ContextRecord(date="2026-12-24")
    return [c.decide(SensorFrame(timestamp=t, presence=True, data_age_seconds=5.0), ctx, [], t)
            for t in (start + timedelta(minutes=m) for m in range(minutes))]


def test_bedtime_warmth_stops_2f_above_the_learned_temperature():
    ds = _run(_ctl(), ENTRY, 28)
    assert ds[-1].state is ControllerState.INDUCTION
    assert max(d.target_temp_f for d in ds) == NEUTRAL + 2.0        # it was 90.3 F (+30)
    assert "bedtime limit" in ds[-1].reason


def test_after_a_cooler_night_bedtime_does_not_go_above_it_at_all():
    c = _ctl()
    c.recent_cooler_hand = True
    assert max(d.target_temp_f for d in _run(c, ENTRY, 28)) == NEUTRAL


def test_the_first_cooler_change_while_falling_asleep_outlasts_its_hour():
    c = _ctl()
    _run(c, ENTRY, 28)
    c.note_user_override(84.0, False, level=fahrenheit_to_level(77.0),
                         now=ENTRY + timedelta(minutes=59))
    ds = _run(c, ENTRY + timedelta(minutes=60), 10)
    assert ds[-1].state is ControllerState.INDUCTION
    assert all(d.target_temp_f <= c.session_ceiling_f + 1e-6 for d in ds)


def test_a_warmer_choice_by_hand_still_wins():
    c = _ctl()
    c.recent_cooler_hand = True
    c.note_user_override(82.0, True, level=30, now=ENTRY)
    ds = _run(c, ENTRY, 28)
    assert max(d.target_temp_f for d in ds) > NEUTRAL + 5.0


# --------------------------------------------------------------------------- wake prevention


def _preempt(c):
    """One maintenance tick's pre-empt assignment and resulting command."""
    r._episode(c, c.cfg, True)
    c.thermal.preempt_cool_target_f = c._preempt_cool_target()
    return c.thermal.resolve(ThermalIntent.SETTLE_COOL, list(NightObjective)[0], True,
                             c._last_target_f, settle_nudge_f=c._preempt_nudge_f(c.cfg))[0]


def _asleep(hot):
    cfg = AppConfig.default()
    cfg.tunables.preempt_withhold_frac = 0.0
    c = SleepController(cfg)
    c.thermal.set_measured_neutral(78.0)
    c.running_hot = hot
    c._preempt_rng = SimpleNamespace(random=lambda: 0.9)
    c._last_target_f = 78.0
    return c


def test_a_hot_sleeper_is_cooled_not_warmed_and_it_is_recorded():
    c = _asleep(hot=True)
    assert _preempt(c) == 77.5
    assert c.pending_preempt_event["direction"] == "cool"
    assert c.pending_preempt_event["dose_f"] == 0.5
    c._last_target_f = 77.5
    assert _preempt(c) == 77.5            # the dose once, not a walk downwards
    cold = _asleep(hot=False)
    assert _preempt(cold) == 78.5 and cold.pending_preempt_event["direction"] == "warm"


def test_a_cooler_hand_tonight_means_no_warming_and_a_warmer_one_ends_it():
    c = _asleep(hot=False)
    c.note_user_override(80.0, False, level=fahrenheit_to_level(76.0))
    assert c._hot_now()
    c.note_user_override(76.0, True, level=fahrenheit_to_level(80.0))
    c.running_hot = True
    assert not c._hot_now()


def test_warm_and_cool_episodes_are_never_pooled():
    from sleepctl.storage.repository import Repository
    repo = Repository(":memory:")
    t = datetime.now() - timedelta(days=1)
    for i in range(20):
        for direction, woke in (("warm", 0), ("cool", 1)):
            repo.log_steer_event("2026-12-20", t + timedelta(minutes=i), "preempt", None, 0, 0, 45,
                                 applied=1, dose_f=1.0, direction=direction)
            repo.conn.execute("UPDATE steer_events SET resolved=1, caused_wake=? WHERE id="
                              "(SELECT MAX(id) FROM steer_events)", (woke,))
    repo.log_steer_event("2026-12-20", t, "preempt", None, 0, 0, 45, applied=1, dose_f=1.0,
                         direction="warm", randomised=0)
    repo.conn.execute("UPDATE steer_events SET resolved=1, caused_wake=1 WHERE randomised=0")
    s = prevention.summary(repo.conn)
    assert s["acted"] == 20 and s["wake_rate_acted"] == 0.0       # not the unrandomised one
    assert s["cool"]["acted"] == 20 and s["cool"]["wake_rate_acted"] == 1.0
    assert prevention.dose_policy(repo.conn, [1.0])[1.0] == (22.0, 2.0)


# --------------------------------------------------------------------------- hand history


def _db():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("CREATE TABLE state_history (id INTEGER PRIMARY KEY, ts TEXT, state TEXT, "
              "mode TEXT, extra TEXT)")
    c.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, code TEXT, data TEXT)")
    return c


def _turned(c, at, warmer):
    c.execute("INSERT INTO events (ts, code, data) VALUES (?, 'user_override_adopted', ?)",
              (at.isoformat(), json.dumps({"warmer": warmer, "observed_level": -20})))


def test_recent_hand_changes_say_whether_you_are_running_hot():
    now = datetime(2026, 12, 24, 21, 0)
    c = _db()
    _turned(c, datetime(2026, 12, 23, 21, 38), False)
    r = hand_changes.recent(c, now)
    assert r["recent_cooler"] and not r["running_hot"]      # one night is not a pattern
    _turned(c, datetime(2026, 12, 21, 2, 0), False)         # the night of the 20th
    assert hand_changes.recent(c, now)["running_hot"]
    _turned(c, datetime(2026, 12, 24, 20, 50), True)        # tonight, warmer
    assert not hand_changes.recent(c, now)["running_hot"]
    later = hand_changes.recent(c, datetime(2026, 12, 29, 21, 0))
    assert not later["recent_cooler"] and not later["running_hot"]


def test_a_manual_setting_turned_down_counts():
    c = _db()
    for minute, f in ((0, 78.0), (1, 72.0)):
        c.execute("INSERT INTO state_history (ts, state, mode, extra) VALUES (?,?,?,?)",
                  (datetime(2026, 12, 23, 23, minute).isoformat(), "maintenance", "manual",
                   json.dumps({"manual_target_f": f})))
    assert hand_changes.recent(c, datetime(2026, 12, 24, 21, 0))["recent_cooler"]


# --------------------------------------------------------------------------- one experiment


def test_one_experiment_a_night_yours_first_then_temperature():
    every = ["overnight", "preempt_dose", "efficacy", "wake_ramp"]
    assert night_arbiter.choose("2026-12-24", every) == "overnight"
    assert night_arbiter.choose("2026-12-24", every + ["user_experiment"]) == "user_experiment"
    both = {night_arbiter.choose(f"2026-12-{d}", ["bedtime", "overnight"]) for d in (24, 25)}
    assert both == {"bedtime", "overnight"}
    rest = {night_arbiter.choose(f"2026-12-{d}", ["preempt_dose", "wake_ramp"])
            for d in (24, 25)}
    assert rest == {"preempt_dose", "wake_ramp"}


def test_the_choice_is_kept_for_the_night_and_your_experiment_takes_it_over():
    c = _db()
    first = night_arbiter.decide(c, "2026-12-24", False, lambda: ["overnight"])
    assert first["new"] and first["owner"] == "overnight" and "preempt_dose" in first["held"]
    again = night_arbiter.decide(c, "2026-12-24", False, lambda: ["wake_ramp"])
    assert not again["new"] and again["owner"] == "overnight"
    assert night_arbiter.decide(c, "2026-12-24", True, list)["owner"] == "user_experiment"
