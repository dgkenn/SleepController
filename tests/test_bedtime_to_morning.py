"""Cool at bedtime, warm by morning: what the owner chooses night after night (2026-12-31)."""
from datetime import datetime, timedelta

import pytest

from sleepctl.controller import warm_limit
from sleepctl.learning.autopilot import offset_at, ramp_min
from sleepctl.models import ContextRecord, ControllerState, SleepStage, ThermalIntent, NightObjective
from test_thermal_schedule import _ctrl, _frame

NIGHT = datetime(2026, 12, 29, 22, 0)
WAKE = datetime(2026, 12, 30, 7, 40)


def _night(cooler_at=None, restart_at=None, stage=lambda t: SleepStage.LIGHT):
    c = _ctrl()
    c.thermal.set_measured_neutral(75.0)
    c.comfort_profile = {"neutral_f": 75.0, "cool_edge_f": 68.0, "warm_edge_f": 86.5}
    c.autopilot_offsets = {"early": -5.0, "middle": 0.0, "late": 10.0}
    c.restore_session_state("maintenance", NIGHT - timedelta(minutes=30), {})
    c._sleep_onset_time = NIGHT
    ctx = ContextRecord(date="2026-12-29", required_wake_time=WAKE)
    recent, out, t = [], {}, NIGHT
    while t < WAKE - timedelta(minutes=45):
        t += timedelta(minutes=1)
        if cooler_at is not None and t == cooler_at:
            c.note_user_override(75.0, warmer=False, level=-60, now=t)       # to about 68 F
        if t == restart_at:
            saved = c.bounds_state()
            c.session_ceiling_f, c.user_overrides, c.morning_begun_at = None, [], None
            c.restore_bounds(saved)
        f = _frame(t, stage=stage(t), hr=55.0, move=0.0)
        d = c.decide(f, ctx, recent, t)
        recent = (recent + [f])[-60:]
        out[t.strftime("%H:%M")] = d.target_temp_f
    return c, out


def test_cool_early_warm_late_without_a_jump():
    _, got = _night()
    assert abs(got["22:40"] - 70.0) < 1.0
    assert abs(got["02:30"] - 75.0) < 1.0
    assert abs(got["05:30"] - 85.0) < 1.0
    v = list(got.values())
    assert max(abs(b - a) for a, b in zip(v[40:], v[41:])) <= 1.0


@pytest.mark.parametrize("restart", [None, datetime(2026, 12, 30, 1, 0),
                                     datetime(2026, 12, 30, 5, 0)])
def test_cooling_the_bed_at_bedtime_does_not_hold_the_morning_down(restart):
    c, got = _night(cooler_at=NIGHT + timedelta(minutes=30), restart_at=restart)
    assert got["02:00"] <= 72.5                       # tonight's ceiling holds through the night
    assert abs(got["05:30"] - 85.0) < 1.0
    assert c.session_ceiling_f is None


def test_a_cooler_change_in_the_morning_itself_holds():
    c, got = _night(cooler_at=datetime(2026, 12, 30, 5, 0))
    assert max(v for k, v in got.items() if "05:02" <= k < "07:00") <= 74.5


def test_a_cooler_change_just_before_the_morning_gets_its_two_hours():
    _, got = _night(cooler_at=datetime(2026, 12, 30, 3, 0))
    assert got["04:50"] <= 74.5 and got["06:20"] > 80.0


def test_a_rescue_early_in_the_night_does_not_jump_up_to_the_neutral():
    th = _ctrl().thermal
    th.set_measured_neutral(75.0)
    th.phase_offset_f = -5.0
    for additive in (False, True):
        th.settle_additive = additive
        t = th.target_for(ThermalIntent.SETTLE_COOL, NightObjective.OPTIMIZE, False, 70.0,
                          settle_nudge_f=0.5)
        assert 70.0 <= t <= 71.0


def test_a_big_change_is_spread_out_and_a_small_one_is_as_before():
    assert ramp_min(0.0, 1.0) == 20.0 and ramp_min(0.0, 10.0) == 60.0
    o = {"early": -5.0, "middle": 0.0, "late": 10.0}
    prev = offset_at(o, 0.0, 560.0)
    for m in range(1, 560):
        cur = offset_at(o, float(m), 560.0 - m)
        assert abs(cur - prev) <= 0.3
        prev = cur
    assert prev == 10.0


def test_the_bedtime_curve_goes_to_the_temperature_you_choose_at_bedtime():
    c = _ctrl()
    c.cfg.tunables.bedtime_curve_enabled = True
    c._induction_entered_at = NIGHT
    late = NIGHT + timedelta(minutes=40)
    before, _ = c._bedtime_curve_target(ControllerState.INDUCTION, late, c.cfg)
    c.learned_bedtime_f = 69.0
    after, why = c._bedtime_curve_target(ControllerState.INDUCTION, late, c.cfg)
    assert before > 80.0 and after == 69.0 and "you choose at bedtime" in why
    c.learned_bedtime_f = 95.0                        # never warmer than your bedtime setting
    assert c._bedtime_curve_target(ControllerState.INDUCTION, late, c.cfg)[0] == before


def test_the_limit_toward_morning():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    at = lambda h, m=0: datetime(2026, 12, 30, h, m)
    assert warm_limit.in_force(conn, at(3)) == 78.0 and warm_limit.in_force(conn, at(3, 30)) == 78.0
    assert warm_limit.in_force(conn, at(3, 45)) == 83.0        # a degree every 3 minutes
    assert warm_limit.in_force(conn, at(4)) == 88.0
    assert warm_limit.in_force(conn, at(12)) == 78.0
    assert warm_limit.in_force(conn, at(5), session=False) == 78.0
    conn.execute("INSERT INTO settings_kv VALUES ('auto_morning_max_f', '0')")
    assert warm_limit.in_force(conn, at(5)) == 78.0            # 0: the night's limit all night
    conn.execute("INSERT INTO settings_kv VALUES ('auto_max_f', '92')")
    assert warm_limit.in_force(conn, at(5)) == 92.0            # never below the night's


def test_sleeping_in_without_an_alarm_keeps_the_mornings_warmth():
    c = _ctrl()
    c.thermal.set_measured_neutral(75.0)
    c.autopilot_offsets = {"early": -5.0, "middle": 0.0, "late": 10.0}
    c._sleep_onset_time = NIGHT
    c.habitual_wake_min_of_day = 7 * 60 + 40.0
    at = lambda h, m=0, day=30: c._phase_offset_f(datetime(2026, 12, day, h, m), None, c.cfg)
    assert at(23, 0, 29) == -5.0 and at(2) == 0.0
    assert at(6) == at(7, 41) == at(9) == at(10, 30) == 10.0


def _fastest(got, minutes=10):
    keys = list(got)
    at = [i for i, k in enumerate(keys) if "02:00" <= k < "06:50"]
    return max(got[keys[i]] - got[keys[i - minutes]] for i in at)


def test_the_evenings_ceiling_lets_go_gradually():
    """Found by simulation 2026-12-31: lifted at once, 6 F in 10 minutes under a sleeper."""
    _, got = _night(cooler_at=NIGHT + timedelta(minutes=30))
    assert _fastest(got) <= 3.5 and abs(got["05:30"] - 85.0) < 1.0
    _, got = _night(cooler_at=NIGHT + timedelta(minutes=30),
                    restart_at=datetime(2026, 12, 30, 4, 0))
    assert _fastest(got) <= 3.5 and abs(got["05:30"] - 85.0) < 1.0


def test_after_deep_sleep_the_bed_catches_up_gently():
    deep = lambda t: (SleepStage.DEEP if datetime(2026, 12, 30, 3, 10) <= t
                      < datetime(2026, 12, 30, 4, 10) else SleepStage.LIGHT)
    _, got = _night(cooler_at=NIGHT + timedelta(minutes=30), stage=deep)
    assert _fastest(got) <= 3.5 and got["06:00"] > 83.0
