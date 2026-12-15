"""Nap coach (learning.nap_coach): when to offer a 20-minute nap, and the 15:00 cutoff."""
from datetime import datetime

from sleepctl.controller.nap import NapStrategy, nap_strategy
from sleepctl.learning import nap_coach as nc

NOON = datetime(2026, 12, 15, 13, 10)


def test_high_debt_early_afternoon_suggests_a_20_min_nap():
    out = nc.suggest(4.2, NOON)
    assert out["suggest"] and out["can_arm"] and not out["late"]
    assert out["duration_min"] == 20
    assert "4.2 h" in out["reason"]
    assert out["wake"]["method"] == "pod_vibration"


def test_short_last_night_alone_is_enough():
    out = nc.suggest(0.5, NOON, last_sleep_h=5.2)
    assert out["suggest"] and "5.2 h" in out["reason"]


def test_no_debt_no_suggestion():
    out = nc.suggest(0.8, NOON, last_sleep_h=7.6)
    assert not out["suggest"] and "debt" in out["why_not"]


def test_after_cutoff_no_suggestion_and_arming_needs_override():
    late = NOON.replace(hour=15, minute=30)
    out = nc.suggest(5.0, late)
    assert not out["suggest"] and out["late"] and out["override_needed"]
    assert not out["can_arm"]
    assert nc.check_arm(late, 20) is not None
    assert nc.check_arm(late, 20, override=True) is None


def test_too_early_and_session_and_already_napped():
    assert not nc.suggest(5.0, NOON.replace(hour=9))["suggest"]
    assert not nc.suggest(5.0, NOON, session_running=True)["suggest"]
    assert not nc.suggest(5.0, NOON, napped_today=True)["suggest"]
    assert nc.check_arm(NOON, 20, session_running=True) is not None


def test_arm_length_stays_a_power_nap():
    assert nc.check_arm(NOON, 20) is None
    assert nc.check_arm(NOON, 25) is None
    assert nc.check_arm(NOON, 30) is not None        # the grogginess zone
    # and the existing nap engine runs a 20-min request as a light POWER nap
    plan = nap_strategy(20, now_hour=13)
    assert plan.strategy is NapStrategy.POWER and plan.keep_light and plan.target_sleep_min == 20


def test_vibration_denied_falls_back_to_phone_alarm():
    out = nc.suggest(4.0, NOON, vibration_ok=False)
    assert out["wake"]["method"] == "phone_alarm"
