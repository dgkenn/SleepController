"""The wake orchestrator: light-sleep early fire, deep-sleep hold, escalation, hard deadline,
stale fallback, already-up backoff, and gym-driven deadline."""

from datetime import datetime, timedelta

from sleepctl.controller.wake_orchestrator import (
    WakeConfig, WakeOrchestrator, choose_wake_window)
from sleepctl.controller.sleep_wake import SleepWakeClassifier
from sleepctl.gym_advisor import GymDecision, wake_target_from_decision
from sleepctl.models import SensorFrame, SleepStage


WAKE = datetime(2026, 6, 29, 7, 0)


def _f(stage, t, movement=0.05, presence=True, hr=58.0):
    return SensorFrame(timestamp=t, stage=stage, heart_rate=hr, movement=movement,
                       presence=presence, data_age_seconds=10.0)


def test_holds_in_deep_sleep_runs_dawn_ramp():
    o = WakeOrchestrator(WakeConfig(window_min=30, thermal_dawn_min=20))
    now = WAKE - timedelta(minutes=15)            # in window, in dawn
    a = o.evaluate(now, _f(SleepStage.DEEP, now), [], WAKE)
    assert a.should_wake is False
    assert a.phase == "dawn"                       # warming, but not waking out of deep


def test_fires_gently_on_light_sleep_in_window():
    o = WakeOrchestrator(WakeConfig(window_min=30, wait_for_surfacing=False))
    now = WAKE - timedelta(minutes=20)
    a = o.evaluate(now, _f(SleepStage.LIGHT, now), [], WAKE)
    assert a.should_wake is True
    assert 0 < a.vibration_power <= 30             # gentle to start
    assert a.phase == "gentle"


def test_escalation_ladder_then_max_at_deadline():
    cfg = WakeConfig(window_min=30, escalate_gentle_s=120, escalate_strong_s=240,
                     wait_for_surfacing=False)
    o = WakeOrchestrator(cfg)
    start = WAKE - timedelta(minutes=15)
    o.evaluate(start, _f(SleepStage.LIGHT, start), [], WAKE)          # engage gentle
    mid = start + timedelta(seconds=150)
    a_mid = o.evaluate(mid, _f(SleepStage.LIGHT, mid), [], WAKE)
    assert a_mid.vibration_power == cfg.strong_vibration              # escalated
    a_dl = o.evaluate(WAKE, _f(SleepStage.LIGHT, WAKE), [], WAKE)
    assert a_dl.vibration_power == cfg.max_vibration and a_dl.phase == "fire"


def test_hard_deadline_fires_even_from_deep():
    o = WakeOrchestrator(WakeConfig())
    a = o.evaluate(WAKE, _f(SleepStage.DEEP, WAKE), [], WAKE)
    assert a.should_wake is True and a.vibration_power == 100


def test_stale_data_falls_back_to_stage_only():
    # No classifier + stale: a light stage still lifts; deep still holds.
    o = WakeOrchestrator(WakeConfig(window_min=30))
    now = WAKE - timedelta(minutes=10)
    deep = o.evaluate(now, _f(SleepStage.DEEP, now), [], WAKE, data_stale=True)
    assert deep.should_wake is False


def test_backs_off_once_user_is_up():
    o = WakeOrchestrator(WakeConfig())
    now = WAKE - timedelta(minutes=10)
    first = o.evaluate(now, _f(SleepStage.AWAKE, now, movement=0.6, presence=False), [], WAKE)
    assert first.phase != "done"          # one out-of-bed reading is not yet "up"
    later = now + timedelta(minutes=3)
    a = o.evaluate(later, _f(SleepStage.AWAKE, later, movement=0.6, presence=False), [], WAKE)
    assert a.should_wake is True and a.vibration_power == 0 and a.phase == "done"


def test_one_out_of_bed_glitch_does_not_confirm_the_wake():
    """A single presence=False reading mid-wake (a Pod glitch, a roll to the edge) used to
    confirm the wake on the spot: the ring stood down and the deadline backstop was skipped
    while the sleeper lay asleep in bed."""
    o = WakeOrchestrator(WakeConfig(window_min=30, wait_for_surfacing=False))
    t = WAKE - timedelta(minutes=20)
    assert o.evaluate(t, _f(SleepStage.LIGHT, t), [], WAKE).should_wake is True
    t += timedelta(minutes=1)
    glitch = o.evaluate(t, _f(SleepStage.LIGHT, t, presence=False), [], WAKE)
    assert glitch.phase not in ("post_wake", "done")
    for _ in range(5):                    # back in bed, asleep: still being woken
        t += timedelta(minutes=1)
        a = o.evaluate(t, _f(SleepStage.LIGHT, t), [], WAKE)
        assert a.phase not in ("post_wake", "done") and a.vibration_power > 0


def test_a_new_wake_time_starts_a_new_wake():
    """Confirmed up early for 07:00, then a new alarm (07:45) is set: its wake starts from
    scratch. The old confirmation used to carry over, so the new alarm lit the room at its
    dawn while the sleeper was asleep and never rang."""
    o = WakeOrchestrator(WakeConfig(window_min=30, confirm_ticks=1))
    t = WAKE - timedelta(minutes=15)
    o.evaluate(t, _f(SleepStage.AWAKE, t, movement=0.6), [], WAKE)
    assert o.evaluate(t + timedelta(minutes=1), _f(SleepStage.AWAKE, t, movement=0.6), [],
                      WAKE).phase in ("post_wake", "done")
    new = WAKE + timedelta(minutes=45)
    t = new - timedelta(minutes=10)
    a = o.evaluate(t, _f(SleepStage.DEEP, t), [], new)
    assert a.phase not in ("post_wake", "done")
    fire = o.evaluate(new, _f(SleepStage.DEEP, new), [], new)
    assert fire.phase == "fire" and fire.vibration_power > 0


def test_last_resort_engages_when_still_deep_near_deadline():
    o = WakeOrchestrator(WakeConfig(window_min=30, last_resort_min=6))
    now = WAKE - timedelta(minutes=4)             # still deep, but < last_resort
    a = o.evaluate(now, _f(SleepStage.DEEP, now), [], WAKE)
    assert a.should_wake is True                   # can't wait any longer


def test_classifier_lifts_on_high_p_wake_before_stage_flips():
    # Stage still says LIGHT but the classifier sees clear surfacing -> liftable earlier.
    clf = SleepWakeClassifier()
    o = WakeOrchestrator(WakeConfig(window_min=30, p_wake_liftable=0.45), classifier=clf)
    now = WAKE - timedelta(minutes=18)
    # an arousing frame: elevated HR + movement should push p_wake up
    f = _f(SleepStage.LIGHT, now, movement=0.5, hr=72.0)
    a = o.evaluate(now, f, [], WAKE)
    assert a.should_wake is True


def test_waits_for_predicted_light_window_instead_of_forcing_deep_wake():
    # Deep, inside the last-resort window, but the cycle predictor says a light ascent is imminent
    # -> wait for the gentler wake rather than forcing a deep-sleep wake.
    o = WakeOrchestrator(WakeConfig(window_min=30, last_resort_min=6, hard_buffer_s=120))
    deep_start = WAKE - timedelta(minutes=24)
    o.evaluate(deep_start, _f(SleepStage.DEEP, deep_start), [], WAKE)   # observe the deep bout
    now = WAKE - timedelta(minutes=5)                                   # ~19 min into deep
    a = o.evaluate(now, _f(SleepStage.DEEP, now), [], WAKE)
    assert a.phase == "wait_cycle" and a.should_wake is False


def test_confirmation_requires_sustained_wake_and_reescalates_on_relapse():
    o = WakeOrchestrator(WakeConfig(window_min=30, confirm_ticks=2))
    t = WAKE - timedelta(minutes=15)
    o.evaluate(t, _f(SleepStage.LIGHT, t), [], WAKE)                    # engage gentle
    # one stir, then a relapse to sleep -> NOT confirmed, alarm keeps going
    a1 = o.evaluate(t + timedelta(seconds=30), _f(SleepStage.AWAKE, t, movement=0.6), [], WAKE)
    assert a1.should_wake is True and a1.vibration_power > 0           # not done after one tick
    relapse = o.evaluate(t + timedelta(seconds=60), _f(SleepStage.LIGHT, t, movement=0.05), [], WAKE)
    assert relapse.phase != "done"                                     # re-engaged
    # two sustained surfacing ticks -> confirmed up, stands down
    o.evaluate(t + timedelta(seconds=90), _f(SleepStage.AWAKE, t, movement=0.6), [], WAKE)
    done = o.evaluate(t + timedelta(seconds=120), _f(SleepStage.AWAKE, t, movement=0.6), [], WAKE)
    assert done.phase == "done" and done.vibration_power == 0


def test_high_debt_narrows_window_to_protect_sleep():
    # A light moment 25 min early wakes a rested user but NOT a heavily indebted one (squeeze sleep).
    now = WAKE - timedelta(minutes=25)
    rested = WakeOrchestrator(WakeConfig(window_min=30, wait_for_surfacing=False))
    a_rest = rested.evaluate(now, _f(SleepStage.LIGHT, now), [], WAKE, debt_min=0.0)
    indebt = WakeOrchestrator(WakeConfig(window_min=30, wait_for_surfacing=False))
    a_debt = indebt.evaluate(now, _f(SleepStage.LIGHT, now), [], WAKE, debt_min=400.0)
    assert a_rest.should_wake is True
    assert a_debt.should_wake is False


def test_light_ramps_through_the_dawn_window():
    o = WakeOrchestrator(WakeConfig(window_min=30, thermal_dawn_min=20, light_enabled=True))
    early = o.evaluate(WAKE - timedelta(minutes=10), _f(SleepStage.DEEP, WAKE), [], WAKE)
    late = o.evaluate(WAKE - timedelta(minutes=2), _f(SleepStage.DEEP, WAKE), [], WAKE)
    assert 0.0 < early.light_level < 1.0
    assert late.light_level > early.light_level


def test_post_wake_light_dose_holds_then_stands_down():
    # After confirmed wake, the bright light dose is held for post_wake_light_min, then the
    # lights stand down. Drives the dawn bulbs + therapy lamp past the wake moment.
    o = WakeOrchestrator(WakeConfig(window_min=30, light_enabled=True, post_wake_light_min=20,
                                    confirm_ticks=1))
    # Surface and confirm at the deadline (presence True, high movement -> signs up).
    awake = _f(SleepStage.AWAKE, WAKE, movement=0.6)
    o.evaluate(WAKE, awake, [], WAKE)                      # confirms (confirm_ticks=1)
    held = o.evaluate(WAKE + timedelta(minutes=10), _f(SleepStage.AWAKE, WAKE, movement=0.6),
                      [], WAKE)
    assert held.phase == "post_wake"
    assert held.light_level == 1.0 and held.should_wake is True   # bright dose + therapy on
    assert held.thermal_intent.name == "NEUTRAL"                  # stop warming (sleep-permissive)
    done = o.evaluate(WAKE + timedelta(minutes=25), _f(SleepStage.AWAKE, WAKE, movement=0.6),
                      [], WAKE)
    assert done.phase == "done" and done.light_level == 0.0       # dose over -> lights off


def test_post_wake_dose_ends_on_bed_exit():
    o = WakeOrchestrator(WakeConfig(window_min=30, light_enabled=True, post_wake_light_min=20,
                                    confirm_ticks=1))
    o.evaluate(WAKE, _f(SleepStage.AWAKE, WAKE, movement=0.6), [], WAKE)       # confirm
    out = o.evaluate(WAKE + timedelta(minutes=5),
                     _f(SleepStage.AWAKE, WAKE, presence=False), [], WAKE)     # left the bed
    assert out.phase == "done" and out.light_level == 0.0     # empty room -> no dose


def test_vibration_is_rhythmic_not_a_flat_buzz():
    o = WakeOrchestrator(WakeConfig(window_min=30, wait_for_surfacing=False))
    gentle = o.evaluate(WAKE - timedelta(minutes=20), _f(SleepStage.LIGHT, WAKE), [], WAKE)
    assert gentle.should_wake is True and gentle.vibration_pulse == "slow"
    fire = o.evaluate(WAKE, _f(SleepStage.LIGHT, WAKE), [], WAKE)
    assert fire.vibration_pulse == "continuous"


def test_controller_set_dawn_light_toggles_the_ramp():
    # The daemon enables the sunrise ramp only when Hue dawn bulbs are configured; verify the
    # controller setter flips the orchestrator flag both ways so the lights ride the wake logic.
    from sleepctl.config import AppConfig
    from sleepctl.controller.controller import SleepController
    c = SleepController(AppConfig.default())
    assert c.wake_orch.cfg.light_enabled is False     # off until a dawn driver is wired
    c.set_dawn_light(True)
    assert c.wake_orch.cfg.light_enabled is True
    c.set_dawn_light(False)
    assert c.wake_orch.cfg.light_enabled is False


def test_window_selection_adapts_to_the_night():
    # rested normal night -> full window; short/work night, gym, or debt -> narrower.
    assert choose_wake_window("normal", debt_min=0, base=30) == 30
    assert choose_wake_window("constrained", debt_min=0, base=30) == 15
    assert choose_wake_window("normal", debt_min=0, gym_go=True, base=30) == 20
    assert choose_wake_window("normal", debt_min=400, base=30) == 18
    assert choose_wake_window("normal", debt_min=0, base=30) >= choose_wake_window(
        "work", debt_min=0, base=30)


def test_gym_go_moves_the_deadline_earlier():
    go = GymDecision(recommend="go", go_score=0.8, confidence=0.7, headline="go")
    sleep_in = GymDecision(recommend="sleep_in", go_score=0.2, confidence=0.7, headline="rest")
    assert wake_target_from_decision(go, WAKE, 75) == WAKE - timedelta(minutes=75)
    assert wake_target_from_decision(sleep_in, WAKE, 75) == WAKE


def test_a_low_confidence_deep_label_does_not_hold_the_wake():
    """2026-09-08 04:14: DEEP at 0.45 on a single 61 bpm tick inside the wake window."""
    o = WakeOrchestrator(WakeConfig(window_min=30, wait_for_surfacing=False))
    now = WAKE - timedelta(minutes=20)
    f = _f(SleepStage.DEEP, now)
    f.stage_confidence = 0.45
    a = o.evaluate(now, f, [], WAKE)
    assert a.should_wake is True


def test_a_confident_deep_label_still_holds_the_wake():
    o = WakeOrchestrator(WakeConfig(window_min=30, thermal_dawn_min=20))
    now = WAKE - timedelta(minutes=15)
    f = _f(SleepStage.DEEP, now)
    f.stage_confidence = 0.7
    a = o.evaluate(now, f, [], WAKE)
    assert a.should_wake is False


def test_a_movement_cluster_with_the_heart_rate_up_is_a_surfacing_moment():
    """In the wake window a turn with the heart rate 5 bpm over baseline is liftable even
    when the heart-rate-only stager still says DEEP."""
    o = WakeOrchestrator(WakeConfig(window_min=30))
    now = WAKE - timedelta(minutes=20)
    f = _f(SleepStage.DEEP, now, hr=64.0)
    f.stage_confidence = 0.7
    t0 = now.timestamp()
    f.activity_history = [(t0 - k, 6.0 if k < 100 and k % 30 < 4 else 0.5) for k in range(0, 300, 2)]
    f.activity_units = "counts"
    a = o.evaluate(now, f, [], WAKE, hr_base=58.0)
    assert a.should_wake is True
    f.heart_rate = 59.0                 # no HR rise: a turn alone does not wake you
    o2 = WakeOrchestrator(WakeConfig(window_min=30, thermal_dawn_min=20))
    a = o2.evaluate(now, f, [], WAKE, hr_base=58.0)
    assert a.should_wake is False



# ---- surfacing first (2026-12-03) ----------------------------------------------------------
def test_light_sleep_waits_for_surfacing_then_falls_back_late_in_the_window():
    """Late-night sleep is labelled light ~90% of the time: light alone used to mean the window's
    first minute. Now it waits for a sign of surfacing until the last 40% of the window."""
    o = WakeOrchestrator(WakeConfig(window_min=30))
    early = WAKE - timedelta(minutes=25)
    a = o.evaluate(early, _f(SleepStage.LIGHT, early), [], WAKE)
    assert a.should_wake is False and a.phase == "watch"
    late = WAKE - timedelta(minutes=11)                   # inside the last 12 min
    a = o.evaluate(late, _f(SleepStage.LIGHT, late), [], WAKE)
    assert a.should_wake is True and "last part" in a.reason


def test_a_turn_in_light_sleep_wakes_at_once():
    o = WakeOrchestrator(WakeConfig(window_min=30))
    now = WAKE - timedelta(minutes=25)
    a = o.evaluate(now, _f(SleepStage.LIGHT, now, movement=0.5, hr=72.0), [], WAKE)
    assert a.should_wake is True and "surfacing" in a.reason


def test_rem_and_deep_still_hold_and_the_deadline_still_fires():
    o = WakeOrchestrator(WakeConfig(window_min=30))
    now = WAKE - timedelta(minutes=20)
    assert o.evaluate(now, _f(SleepStage.REM, now), [], WAKE).should_wake is False
    a = o.evaluate(WAKE, _f(SleepStage.DEEP, WAKE), [], WAKE)
    assert a.should_wake is True
