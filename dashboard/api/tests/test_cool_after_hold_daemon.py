"""The daemon side of "after a cooler change, the bed does not go back" (2026-12-23): offsets
applied on the way to the bed, the log line, the restart, the night cold limit, the steady
hold, and which nights the comfort learners read."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit
from sleepctl.models import ControllerState, SensorFrame, SleepStage

from test_live_daemon import _daemon

BAND = {"cool_edge_f": 80.0, "neutral_f": 82.0, "warm_edge_f": 85.0}


def _night():
    d, client, repo = _daemon()
    for key in ("session_bounds", "user_override_hold"):
        repo.conn.execute("DELETE FROM settings_kv WHERE key=?", (key,))
    repo.conn.commit()
    d.__dict__.pop("_bounds_saved", None)
    d.mode, d.power_on, d.paused, d.away = "auto", True, False, False
    ctl = d.cycle.controller
    ctl.thermal.set_measured_neutral(82.0)
    ctl.comfort_profile = dict(BAND)
    ctl.sm.state = ControllerState.MAINTENANCE
    d.logs = []
    d._log = d.logs.append
    d._ours_recently = lambda lvl, now: False
    return d, repo


def _tonight(d, start):
    for minutes, ours, observed in ((-81, 0, 30), (-78, 30, -40), (0, -3, -23), (2, -23, -34),
                                    (15, -34, -64), (47, -64, -74)):
        d._adopt_user_override(observed, ours, start + timedelta(minutes=minutes),
                               explicit=True, action_logged=True)


def _frame(ts, level):
    return SensorFrame(timestamp=ts, stage=SleepStage.LIGHT, stage_confidence=0.7,
                       heart_rate=58.0, hrv=40.0, respiratory_rate=13.0, movement=0.02,
                       presence=True, data_age_seconds=5.0, target_level=level,
                       device_level=level)


def test_tonight_replayed_the_bed_stays_at_the_ceiling_with_the_strategy_offset_on():
    """05:10-08:00: the controller, then the offset on its way to the bed (+2.5 F tonight:
    wrist, room trend and wake warm-up), with an awakening at 07:20."""
    d, repo = _night()
    start = datetime.now() - timedelta(hours=1)
    _tonight(d, start)
    ctl = d.cycle.controller
    ctl._sleep_onset_time = start - timedelta(hours=1)
    ctl._bed_entry_time = start - timedelta(hours=1, minutes=30)
    ctl._last_target_f = level_to_fahrenheit(-74)
    d._user_override = None                    # the 60 minutes are over
    d._strategy_extra_f = 2.5
    top = int(fahrenheit_to_level(72.5))
    recent, level = [], -74
    for k in range(170):
        now = start + timedelta(minutes=95 + k)
        if k == 130:
            ctl.note_declared_awakening(now, "unexplained")
        f = _frame(now, level)
        dec = ctl.decide(f, d.context, recent[-30:], now)
        recent.append(f)
        dec = d._strategy_actuate(dec, now)
        level = dec.target_level
        assert dec.target_temp_f <= 72.5 and level <= top, (k, dec.reason)


def test_the_log_states_the_ceiling_really_in_force():
    d, repo = _night()
    _tonight(d, datetime.now() - timedelta(hours=1))
    last = [m for m in d.logs if "by hand" in m and "cooler" in m][-1]
    assert f"ceiling moves to {d.cycle.controller.session_ceiling_f:.1f}F" in last
    assert "72.3F" in last


def test_bounds_survive_a_daemon_restart_into_the_same_night():
    d, repo = _night()
    _tonight(d, datetime.now() - timedelta(hours=1))
    ceiling = d.cycle.controller.session_ceiling_f
    fresh, _, _ = _daemon()
    fresh.cycle.controller.sm.state = ControllerState.MAINTENANCE
    fresh._restore_session_bounds()
    assert fresh.cycle.controller.session_ceiling_f == ceiling
    assert fresh.cycle.controller._hand_cooled()
    # ...but not into a daemon with no session
    idle, _, _ = _daemon()
    idle.cycle.controller.sm.state = ControllerState.IDLE
    idle._restore_session_bounds()
    assert idle.cycle.controller.session_ceiling_f is None
    # ...and a session ending empties the record
    d.cycle.controller._reset_bed_session("test")
    d._save_session_bounds()
    row = repo.conn.execute("SELECT value FROM settings_kv WHERE key='session_bounds'").fetchone()
    assert row[0] == ""


def test_manual_cold_limit_eases_back_to_tonights_ceiling_not_the_cool_edge():
    d, repo = _night()
    d._persist_power_state = lambda: None
    d.cycle.controller.session_ceiling_f = 72.3
    d.mode, d.manual_target_f = "manual", 64.6
    t = datetime(2026, 12, 23, 5, 0)
    d._limit_night_cold_manual(t)
    d._limit_night_cold_manual(t + timedelta(minutes=45))
    assert d.manual_target_f == 72.3


def test_manual_cold_limit_never_cools_a_setting_already_above_the_ceiling():
    d, repo = _night()
    d._persist_power_state = lambda: None
    d.cycle.controller.session_ceiling_f = 70.0
    d.mode, d.manual_target_f = "manual", 74.0
    t = datetime(2026, 12, 23, 5, 0)
    d._limit_night_cold_manual(t)
    d._limit_night_cold_manual(t + timedelta(minutes=45))
    assert d.manual_target_f == 74.0


def test_the_steady_hold_may_not_warm_past_the_ceiling():
    d, repo = _night()
    d.cycle.controller.session_ceiling_f = 72.3
    cap = d.cycle.controller.thermal.to_level(72.3)
    assert d._cap_hold_level(cap + 10, cap - 3) == cap
    assert d._cap_hold_level(cap + 10, cap + 4) == cap + 4      # your own level stands


def test_nights_on_a_switched_off_side_are_dropped_before_the_band_is_learned():
    """The 80-85 F band came from nights watched on the wrong, switched-off side."""
    from sleepctl.learning import bed_faults, comfort_revealed as cr
    from sleepctl.learning.comfort_correlates import _excluded
    d, repo = _night()
    conn = repo.conn
    conn.execute("DELETE FROM state_history")
    conn.execute("DELETE FROM events WHERE code='user_override_adopted'")
    for key in ("bed_fault_nights", "comfort_revealed"):
        conn.execute("DELETE FROM settings_kv WHERE key=?", (key,))
    now = datetime.now()
    base = (now - timedelta(days=3)).replace(hour=23, minute=0, second=0, microsecond=0)
    for day, level, activity in ((0, -20, "schedule"), (1, 30, "off")):
        for k in range(90):
            conn.execute(
                "INSERT INTO state_history (ts, state, mode, extra) VALUES (?,?,?,?)",
                ((base + timedelta(days=day, minutes=k)).isoformat(), "maintenance", "manual",
                 json.dumps({"manual_target_f": level_to_fahrenheit(level),
                             "device": {"external_schedule": {"activity": activity}}})))
    # a summary stored before the night was known to be faulty
    cr.update(conn, now)
    conn.commit()
    d._attach_profiles(d.cycle.controller)
    bad = bed_faults.night_of(base + timedelta(days=1))
    assert bad in bed_faults.nights(conn) and bad in _excluded(conn)
    rev = cr.revealed(conn, now)
    good = level_to_fahrenheit(-20)
    assert rev["neutral_f"] == round(good, 2) and rev["latest_f"] == good
    assert rev["prev_neutral_f"] is None
    assert d.cycle.controller.comfort_profile["neutral_f"] < level_to_fahrenheit(30)


def test_a_cold_manual_setting_from_our_app_is_not_eased_back():
    import asyncio
    d, repo = _night()
    d.mode, d.manual_target_f = "manual", 72.0       # 8 F under the range's cool edge
    asyncio.run(d._app_manual_set())
    now = datetime.now()
    for minutes in (0, 61, 180):
        t = now + timedelta(minutes=minutes)
        if (t - timedelta(hours=12)).date() != (now - timedelta(hours=12)).date():
            break                                    # the choice stands for this night only
        d._limit_night_cold_manual(t)
        assert d.manual_target_f == 72.0
    # ...and a restart keeps both the temperature and the choice
    fresh, _, _ = _daemon()
    fresh._restore_power_state()
    assert fresh.mode == "manual" and fresh.manual_target_f == 72.0
    assert fresh._cold_choice_waived(datetime.now())


def test_far_below_your_range_follows_your_own_cooling_tonight():
    d, repo = _night()
    assert d._night_cold_threshold_f() == (76.0, 80.0)
    d.cycle.controller.session_ceiling_f = 72.3
    threshold, edge = d._night_cold_threshold_f()
    assert edge == 72.3 and threshold == 68.3
