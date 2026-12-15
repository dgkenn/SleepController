"""A session ends once its sleeper is up -- and never while they are asleep.

The health report for the week to 2026-12-14 showed two sessions over 11 hours (2026-12-11 to
12:12, 2026-12-13 to 07:24) and a night export whose bed-exit detector judged 2281 ticks without
one carrying any evidence. Read against the code, the exits a morning actually produces were
invisible:

  * up and about at 70-90 bpm with the Watch on and the Pod's presence UNKNOWN (its trends lag
    30-40 min; since 2026-12-15 10-60 min reads unknown): under the 95 bpm lying ceiling, and
    the orthostatic rise alone never qualified -- so with an alarm the session ran to the
    window's close, and without one it never ended at all;
  * the Pod reading the bed EMPTY on a morning with no alarm: the Watch is not fused while the
    bed reads empty, the empty-bed exit required an armed alarm, and the mid-night pause opens
    none after 07:00 -- so only the abandon timer, an hour later, ended it;
  * an evening lie-down opened on the wearable, then walking about: no sleeping baseline yet,
    so nothing could see it, and the session ran on into the night.

All values are synthetic.
"""
from datetime import datetime, timedelta

from sleepctl.config import AppConfig
from sleepctl.controller.controller import SleepController
from sleepctl.models import ContextRecord, ControllerState, SensorFrame, SleepStage

SLEEP_HR = 56.0


def _f(t, hr, stage, presence=None, movement=0.03):
    return SensorFrame(timestamp=t, stage=stage, stage_confidence=0.6, heart_rate=hr,
                       hrv=(50.0 if hr is not None else None), movement=movement,
                       presence=presence, data_age_seconds=5.0)


def _asleep(onset, until, wake=None):
    """A controller in MAINTENANCE since ``onset`` that has slept until ``until`` (the lying
    baseline builds from the night, before the wake-up time)."""
    c = SleepController(AppConfig())
    c.restore_session_state("maintenance", onset, {"deep_min": 30.0})
    ctx = ContextRecord(date=(onset - timedelta(hours=12)).date().isoformat(),
                        required_wake_time=wake)
    recent = []
    start = min(until - timedelta(hours=2), onset + timedelta(hours=4))
    for i in range(int((until - start).total_seconds() // 60)):
        t = start + timedelta(minutes=i)
        f = _f(t, SLEEP_HR + (i % 3), SleepStage.LIGHT)
        c.decide(f, ctx, recent, t)
        recent = (recent + [f])[-30:]
    assert c.sm.state is not ControllerState.IDLE
    assert c.bed_exit_detector.lying_baseline is not None
    return c, ctx, recent


def _run(c, ctx, recent, start, minutes, make):
    """Tick minute by minute; return (time the session ended or None, recent)."""
    for i in range(minutes):
        t = start + timedelta(minutes=i)
        f = make(t, i)
        c.decide(f, ctx, recent, t)
        recent = (recent + [f])[-30:]
        if c.sm.state is ControllerState.IDLE:
            return t, recent
    return None, recent


def _up(hr=80.0):
    return lambda t, i: _f(t, hr + (i % 4), SleepStage.AWAKE)


# ------------------------------------------------------------------------- the exits it missed
def test_up_at_a_normal_heart_rate_after_the_alarm_ends_before_the_window_closes():
    """2026-12-13's shape: the alarm at 07:00, up and about at ~80 bpm with the Watch on and the
    Pod's presence unknown. It used to run to the window's close (08:00)."""
    wake = datetime(2026, 12, 14, 7, 0)
    c, ctx, recent = _asleep(datetime(2026, 12, 14, 0, 0), wake - timedelta(minutes=10), wake)
    ended, _ = _run(c, ctx, recent, wake - timedelta(minutes=10), 120, _up())
    assert ended is not None
    assert ended >= wake + timedelta(minutes=AppConfig().tunables.bed_exit_wake_window_persist_min)
    assert ended < wake + timedelta(minutes=30)
    assert "hr_up_after_wake" in c.sm.reason


def test_up_on_a_morning_with_no_alarm_ends_the_session():
    """2026-12-11's shape: no alarm, up at 09:30 at ~80 bpm, presence unknown. It used to run
    until the Watch came off and the abandon timer expired an hour after that."""
    c, ctx, recent = _asleep(datetime(2026, 12, 12, 1, 0), datetime(2026, 12, 12, 9, 30))
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 12, 9, 30), 240, _up())
    assert ended is not None and ended <= datetime(2026, 12, 12, 10, 0)
    assert "bed exit" in c.sm.reason


def test_the_pod_reading_empty_on_a_morning_with_no_alarm_ends_the_session():
    """While the bed reads empty the Watch is not fused (no heart rate in the frame). This used
    to end only on the abandon timer, 60 min later."""
    c, ctx, recent = _asleep(datetime(2026, 12, 12, 1, 0), datetime(2026, 12, 12, 9, 30))
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 12, 9, 30), 120,
                    lambda t, i: _f(t, None, SleepStage.UNKNOWN, presence=False))
    need = AppConfig().tunables.morning_empty_end_min
    assert ended is not None
    assert ended <= datetime(2026, 12, 12, 9, 30) + timedelta(minutes=need + 1)
    assert c.sm.reason == "bed empty after the wake time"


def test_a_nap_ends_when_the_bed_reads_empty():
    """A nap ends when you get up; it used to wait for its deadline."""
    c = SleepController(AppConfig())
    c.set_session("nap_cycle")
    t0 = datetime(2026, 12, 14, 15, 0)
    ctx = ContextRecord(date="2026-12-14", required_wake_time=t0 + timedelta(minutes=95))
    recent = []
    for i in range(20):
        t = t0 + timedelta(minutes=i)
        f = _f(t, 60.0 + (i % 3), SleepStage.LIGHT, presence=True)
        c.decide(f, ctx, recent, t)
        recent.append(f)
    assert c.sm.state is not ControllerState.IDLE
    ended, _ = _run(c, ctx, recent, t0 + timedelta(minutes=20), 40,
                    lambda t, i: _f(t, None, SleepStage.UNKNOWN, presence=False))
    assert ended is not None and ended < ctx.required_wake_time
    assert c.sm.reason == "bed empty after the nap"


def _evening_entry():
    c = SleepController(AppConfig())
    ctx = ContextRecord(date="2026-12-14", required_wake_time=datetime(2026, 12, 15, 7, 0))
    recent = []
    t0 = datetime(2026, 12, 14, 17, 30)
    for i in range(15):
        t = t0 + timedelta(minutes=i)
        f = _f(t, 64.0 + (i % 4), SleepStage.AWAKE, movement=0.02)
        c.decide(f, ctx, recent, t)
        recent = (recent + [f])[-30:]
    assert c.sm.state is ControllerState.INDUCTION
    assert "wearable bed entry" in c.sm.reason
    return c, ctx, recent


def test_an_evening_lie_down_opened_on_the_wearable_ends_when_they_get_up():
    """The 17:30 lie-down, then up and about at 18:23: it used to run on into the night."""
    c, ctx, recent = _evening_entry()
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 14, 18, 23), 120,
                    lambda t, i: _f(t, 85.0 + (i % 7), SleepStage.AWAKE,
                                    movement=(0.5 if i % 3 else 0.1)))
    assert ended is not None and ended <= datetime(2026, 12, 14, 19, 0)


def test_lying_awake_and_restless_before_sleep_does_not_end_the_session():
    c, ctx, recent = _evening_entry()
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 14, 17, 45), 120,
                    lambda t, i: _f(t, 68.0 + (i % 6), SleepStage.AWAKE,
                                    movement=(0.5 if i % 4 == 0 else 0.03)))
    assert ended is None


def test_an_explicit_help_me_fall_asleep_is_not_ended_by_the_pre_sleep_rule():
    c = SleepController(AppConfig())
    c.set_session("induce")
    ctx = ContextRecord(date="2026-12-14", required_wake_time=datetime(2026, 12, 15, 7, 0))
    ended, _ = _run(c, ctx, [], datetime(2026, 12, 14, 21, 0), 60,
                    lambda t, i: _f(t, 85.0 + (i % 7), SleepStage.AWAKE,
                                    movement=(0.5 if i % 3 else 0.1)))
    assert ended is None


# ------------------------------------------------------------------------- never while asleep
def test_asleep_through_the_wake_window_is_never_ended_early():
    wake = datetime(2026, 12, 14, 7, 0)
    c, ctx, recent = _asleep(datetime(2026, 12, 14, 0, 0), wake - timedelta(minutes=30), wake)
    close = AppConfig().tunables.wake_window_close_min
    ended, _ = _run(c, ctx, recent, wake - timedelta(minutes=30), int(30 + close - 2),
                    lambda t, i: _f(t, SLEEP_HR + (i % 3), SleepStage.LIGHT))
    assert ended is None


def test_a_lie_in_with_no_alarm_is_never_ended():
    c, ctx, recent = _asleep(datetime(2026, 12, 12, 2, 0), datetime(2026, 12, 12, 9, 0))
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 12, 9, 0), 180,
                    lambda t, i: _f(t, SLEEP_HR + (i % 3), SleepStage.LIGHT))
    assert ended is None


def test_awake_in_bed_after_the_wake_time_at_a_resting_rate_is_not_an_exit():
    c, ctx, recent = _asleep(datetime(2026, 12, 12, 1, 0), datetime(2026, 12, 12, 9, 30))
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 12, 9, 30), 120, _up(SLEEP_HR + 8.0))
    assert ended is None


def test_the_morning_rule_never_acts_before_the_wake_time():
    """A racing heart at 03:00 with the alarm at 07:00 -- awake, heart rate up 25 bpm, the
    stager calling it awake -- is not ended by the morning rule (the night rules are as they
    were: neither ceiling nor a second channel is met)."""
    wake = datetime(2026, 12, 14, 7, 0)
    c, ctx, recent = _asleep(datetime(2026, 12, 14, 0, 0), datetime(2026, 12, 14, 3, 0), wake)
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 14, 3, 0), 90, _up(SLEEP_HR + 25.0))
    assert ended is None
    assert "hr_up_after_wake" not in (c.last_bed_exit.reasons or [])
    assert not c.night_pauses


def test_a_moderate_rise_the_stager_calls_asleep_is_not_up():
    """+19 bpm after the wake time, staged LIGHT: below the "sure" excess the stager decides.
    And the morning does not feed the night's lying baseline (it would climb to the rate it is
    judging within the hour)."""
    c, ctx, recent = _asleep(datetime(2026, 12, 12, 1, 0), datetime(2026, 12, 12, 9, 30))
    base = c.bed_exit_detector.lying_baseline
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 12, 9, 30), 90,
                    lambda t, i: _f(t, SLEEP_HR + 19.0 + (i % 4), SleepStage.LIGHT))
    assert ended is None
    assert c.bed_exit_detector.lying_baseline == base


def test_an_empty_bed_in_the_night_hours_still_pauses_rather_than_ends():
    """No alarm, 03:00, the bed empty: the mid-night pause, not the morning exit."""
    c, ctx, recent = _asleep(datetime(2026, 12, 12, 0, 0), datetime(2026, 12, 12, 3, 0))
    _run(c, ctx, recent, datetime(2026, 12, 12, 3, 0), 20,
         lambda t, i: _f(t, None, SleepStage.UNKNOWN, presence=False))
    assert c.sm.state is not ControllerState.IDLE
    assert c.night_pauses


# ------------------------------------------------------------------------- and it stays ended
def test_sitting_still_after_getting_up_does_not_reopen_a_session():
    """Still, under 95 bpm, the Watch on, the Pod's presence unknown: breakfast looks exactly
    like lying down to wearable bed entry."""
    c, ctx, recent = _asleep(datetime(2026, 12, 12, 1, 0), datetime(2026, 12, 12, 9, 30))
    ended, recent = _run(c, ctx, recent, datetime(2026, 12, 12, 9, 30), 240, _up())
    assert ended is not None
    reopened, _ = _run(c, ctx, recent, ended + timedelta(minutes=1), 60,
                       lambda t, i: _f(t, 66.0 + (i % 4), SleepStage.AWAKE, movement=0.02))
    assert c.sm.state is ControllerState.IDLE
    assert c.last_bed_entry_block == "the user ended the session"
    # ...while an explicit start still works
    c.set_session("induce")
    assert c.sm.state is ControllerState.INDUCTION


def test_restart_past_noon_finds_the_session_under_the_night_it_started():
    """A session running past noon is labelled with the night it started; a restart used to
    look it up under the noon-cutoff date of NOW, drop it, and label the rest as a new night."""
    import sqlite3
    from sleepctl.controller.session_recovery import live_session_night, recover_session_state
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE raw_samples (id INTEGER PRIMARY KEY, ts TEXT, night_date TEXT, "
                 "controller_state TEXT, stage TEXT)")
    t = datetime(2026, 12, 12, 3, 0)
    while t <= datetime(2026, 12, 12, 12, 10):
        conn.execute("INSERT INTO raw_samples (ts, night_date, controller_state, stage) "
                     "VALUES (?,?,?,?)", (t.isoformat(), "2026-12-11", "maintenance", "light"))
        t += timedelta(minutes=1)
    now = datetime(2026, 12, 12, 12, 14)
    assert live_session_night(conn, now) == "2026-12-11"
    assert recover_session_state(conn, "2026-12-12", now) is None     # the old lookup
    assert recover_session_state(conn, live_session_night(conn, now), now) is not None
    # stale, or ended: nothing to resume
    assert live_session_night(conn, now + timedelta(hours=1)) is None
    conn.execute("INSERT INTO raw_samples (ts, night_date, controller_state, stage) "
                 "VALUES (?,?,?,?)", (now.isoformat(), "2026-12-11", "idle", "awake"))
    assert live_session_night(conn, now) is None


# ------------------------------------------------------------------------- the starved baseline
def _asleep_unstaged(onset, until, wake=None):
    """As ``_asleep``, but the way this Pod delivers frames: its own stage UNKNOWN (the trends
    run 30-40 min behind), the controller's vitals stager supplying the stage."""
    c = SleepController(AppConfig())
    c.restore_session_state("maintenance", onset, {"deep_min": 30.0})
    ctx = ContextRecord(date=(onset - timedelta(hours=12)).date().isoformat(),
                        required_wake_time=wake)
    recent = []
    start = until - timedelta(hours=3)
    for i in range(180):
        t = start + timedelta(minutes=i)
        f = _f(t, SLEEP_HR + (i % 3), SleepStage.UNKNOWN, movement=0.02)
        c.decide(f, ctx, recent, t)
        recent = (recent + [f])[-30:]
    return c, ctx, recent


def test_a_night_staged_by_the_controller_builds_the_lying_baseline():
    """The baseline was fed from the frame BEFORE the vitals stage was written onto it, so on a
    Pod reporting no stage of its own it was fed nothing, all night -- and with no baseline the
    orthostatic rule never runs."""
    c, _ctx, recent = _asleep_unstaged(datetime(2026, 12, 12, 1, 0), datetime(2026, 12, 12, 7, 0))
    assert any(f.stage in (SleepStage.LIGHT, SleepStage.DEEP, SleepStage.REM) for f in recent)
    assert c.bed_exit_detector.lying_baseline is not None
    assert abs(c.bed_exit_detector.lying_baseline - SLEEP_HR) <= 3.0


def test_the_unstaged_morning_ends_once_they_are_up():
    c, ctx, recent = _asleep_unstaged(datetime(2026, 12, 12, 1, 0), datetime(2026, 12, 12, 9, 30))
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 12, 9, 30), 240,
                    lambda t, i: _f(t, 82.0 + (i % 4), SleepStage.UNKNOWN, movement=0.03))
    assert ended is not None and ended <= datetime(2026, 12, 12, 10, 15)


def test_a_restless_awakening_in_the_night_never_ends_it():
    """03:00, alarm at 07:00: awake, tossing (most of the window moving) at +20 bpm for 25 min,
    then back to sleep. With the baseline now built this can at most PAUSE the night (the fast
    path's two channels); it must not end it, and the night carries on afterwards."""
    wake = datetime(2026, 12, 14, 7, 0)
    c, ctx, recent = _asleep_unstaged(datetime(2026, 12, 14, 0, 0),
                                      datetime(2026, 12, 14, 3, 0), wake)
    ended, recent = _run(c, ctx, recent, datetime(2026, 12, 14, 3, 0), 25,
                         lambda t, i: _f(t, SLEEP_HR + 20.0 + (i % 4), SleepStage.UNKNOWN,
                                         movement=(0.6 if i % 4 else 0.05)))
    assert ended is None
    ended, _ = _run(c, ctx, recent, datetime(2026, 12, 14, 3, 25), 60,
                    lambda t, i: _f(t, SLEEP_HR + (i % 3), SleepStage.UNKNOWN, movement=0.02))
    assert ended is None
    assert c.sm.state is not ControllerState.IDLE
    assert c._away_since is None                  # any pause has closed
