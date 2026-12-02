"""The night score after the restorative-sleep review (docs/RESTORATIVE_SLEEP.md §4)."""
from datetime import datetime, timedelta

from sleepctl.benchmarks import (NightMode, hrv_component, perfect_sleep_index,
                                 regularity_component, targets_for)
from sleepctl.models import NightSummary


def _night(date="2026-12-02", tst=420, deep=70, rem=95, bed=(23, 0), wake=(6, 45), hrv=None,
           eff=0.92, waso=15, wakes=1, sol=10):
    d = datetime.fromisoformat(date)
    return NightSummary(date=date, bedtime=(d - timedelta(days=1)).replace(hour=bed[0], minute=bed[1]),
                        wake_time=d.replace(hour=wake[0], minute=wake[1]), total_sleep_min=tst,
                        deep_min=deep, rem_min=rem, sleep_efficiency=eff, waso_min=waso,
                        wake_events=wakes, sleep_onset_latency_min=sol, avg_hrv=hrv)


def test_every_mode_weighs_continuity_and_regularity_above_stages():
    for m in NightMode:
        w = targets_for(m).weights
        assert abs(sum(w.values()) - 1.0) < 1e-9
        assert "regularity" in w
        assert w["deep"] + w["rem"] < w.get("waso", 0) + w.get("awakenings", 0)


def test_a_short_night_is_not_punished_for_the_rem_the_alarm_removed():
    """5 h asleep: REM is back-loaded, so ~45 min is a full score there; 7.5 h needs more."""
    short = perfect_sleep_index(_night(tst=300, deep=60, rem=45), NightMode.CONSTRAINED)
    assert short["components"]["rem"] >= 0.99
    full = perfect_sleep_index(_night(tst=450, deep=60, rem=45), NightMode.NORMAL)
    assert full["components"]["rem"] < 0.5


def test_a_stage_surplus_earns_nothing_extra():
    a = perfect_sleep_index(_night(deep=100), NightMode.NORMAL)
    b = perfect_sleep_index(_night(deep=140), NightMode.NORMAL)
    assert a["components"]["deep"] == b["components"]["deep"] == 1.0


def test_regularity_rewards_the_usual_schedule_across_midnight():
    hist = [_night(date=f"2026-11-{20 + i}", bed=(23, 50) if i % 2 else (0, 10), wake=(6, 40))
            for i in range(7)]
    usual = _night(bed=(0, 5), wake=(6, 50))
    late = _night(bed=(2, 30), wake=(9, 30))
    assert regularity_component(usual, hist) >= 0.99
    assert regularity_component(late, hist) == 0.0
    assert regularity_component(usual, hist[:2]) is None
    psi = perfect_sleep_index(late, NightMode.NORMAL, history=hist)
    assert psi["components"]["regularity"] == 0.0


def test_hrv_is_scored_against_the_personal_baseline():
    hist = [_night(date=f"2026-11-{20 + i}", hrv=v) for i, v in enumerate([30, 32, 28, 31, 29, 33])]
    assert abs(hrv_component(_night(hrv=30.5), hist) - 0.75) < 0.1
    assert hrv_component(_night(hrv=45), hist) == 1.0
    assert hrv_component(_night(hrv=30), []) == 30 / 70.0          # no baseline: old anchor
