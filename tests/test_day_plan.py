"""learning.day_plan: the morning's PUSH / MAINTAIN / RECOVER call and what follows (synthetic)."""
from datetime import datetime

from sleepctl.learning import day_plan as dp

TONIGHT = {"in_bed_by": "22:45", "asleep_by": "23:00", "lights_down_by": "21:45", "wake": "07:00"}


def _r(score=70, hrv=0.0, rhr=0.0, ill=False, signals=(), load=None):
    return {"score": score, "z": {"hrv": hrv, "rhr": rhr}, "illness_watch": ill,
            "illness_signals": list(signals), "training_load": load, "reasons": []}


def test_push_day_when_recovered():
    p = dp.build(_r(85, hrv=1.2, rhr=-0.8), tonight=TONIGHT, debt_h=0.5, sleep_h=7.8,
                 focus_window="09:30–11:45")
    assert p["call"] == "PUSH" and p["label"] == "Push"
    assert p["training"]["intensity"] == "hard"
    assert p["bedtime"]["target"] == "22:45" and p["bedtime"]["wind_down"] == "21:45"
    assert p["caffeine_cutoff"] == "14:00"            # 8 h before 22:45 is later than 14:00
    assert "09:30–11:45" in p["actions"][0] and 1 <= len(p["actions"]) <= 2
    assert "HRV above your usual" in p["why"]


def test_push_needs_a_measured_baseline_and_no_blockers():
    assert dp.build({"score": 85, "z": {}}, tonight=TONIGHT)["call"] == "MAINTAIN"
    assert dp.build(_r(85, hrv=1.0), tonight=TONIGHT, debt_h=3.5)["call"] == "MAINTAIN"
    assert dp.build(_r(85, hrv=1.0, load=1.6), tonight=TONIGHT)["call"] == "MAINTAIN"


def test_recover_on_low_readiness_or_short_night():
    p = dp.build(_r(48, hrv=-1.0), tonight=TONIGHT, debt_h=2.5, sleep_h=7.0,
                 now=datetime(2026, 12, 15, 8, 0))
    assert p["call"] == "RECOVER" and p["training"]["intensity"] == "easy"
    assert p["bedtime"]["target"] == "22:15" and p["bedtime"]["earlier_by_min"] == 30
    assert p["bedtime"]["wind_down"] == "21:15"
    # 10 h before 22:15
    assert p["caffeine_cutoff"] == "12:15" and p["caffeine"]["hours_before_bed"] == 10.0
    assert p["caffeine"]["at_bed_fraction"] == 0.25
    short = dp.build(_r(70), tonight=TONIGHT, sleep_h=5.5, now=datetime(2026, 12, 15, 8, 0))
    assert short["call"] == "RECOVER" and any("nap" in a for a in short["actions"])
    assert dp.build(_r(70), tonight=TONIGHT, debt_h=6.0)["call"] == "RECOVER"


def test_illness_is_rest_early_night_and_a_warmer_bed():
    p = dp.build(_r(66, ill=True, signals=["wrist temperature +0.7°C", "resting heart rate up"]),
                 tonight=TONIGHT)
    assert p["call"] == "RECOVER" and p["illness"]
    assert p["training"]["intensity"] == "rest"
    assert p["bedtime"]["target"] == "22:00" and p["bedtime"]["earlier_by_min"] == 45
    assert "warmer" in p["tonight_comfort"] and "warmer" in p["actions"][1]
    assert p["actions"][0].startswith("Ease off")
    # an episode flagged by the daytime watch counts even if this morning's readiness missed it
    q = dp.build(_r(75), tonight=TONIGHT, illness={"level": "likely"})
    assert q["call"] == "RECOVER" and q["illness"]


def test_maintain_with_debt_moves_caffeine_earlier_for_an_early_bed():
    early = {"in_bed_by": "21:30", "asleep_by": "21:45", "wake": "06:00"}
    p = dp.build(_r(70), tonight=early, debt_h=2.4)
    assert p["call"] == "MAINTAIN"
    assert p["caffeine_cutoff"] == "12:30"            # 9 h before 21:30
    assert "debt" in p["actions"][0]
    assert p["training"]["intensity"] == "moderate"


def test_after_midnight_bedtime_and_experiment_cutoff():
    late = {"in_bed_by": "00:30", "asleep_by": "00:45", "wake": "08:30"}
    p = dp.build(_r(70), tonight=late)
    assert p["caffeine_cutoff"] == "14:00" and p["caffeine"]["source"] == "latest"
    assert p["caffeine"]["hours_before_bed"] == 10.5
    q = dp.build(_r(70), tonight=late, experiment_cutoff="12:00")
    assert q["caffeine_cutoff"] == "12:00" and q["caffeine"]["source"] == "experiment"
    r = dp.build(_r(48), tonight=late)
    assert r["bedtime"]["target"] == "00:00" and r["bedtime"]["wind_down"] == "23:00"


def test_no_plan_falls_back_to_the_body_clock_or_nothing():
    p = dp.build(None, natural_wake="07:00")
    assert p["call"] == "MAINTAIN" and p["bedtime"]["target"] == "22:45"
    assert p["bedtime"]["source"] == "body_clock"
    none = dp.build(None)
    assert none["bedtime"] is None and none["caffeine_cutoff"] == "14:00"
    assert none["actions"]
