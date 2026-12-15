"""Evening shower timing (learning.shower_timing): 1-2 h before the planned bedtime."""
from datetime import datetime

from sleepctl.learning import shower_timing as st


def test_window_is_one_to_two_hours_before_bed():
    p = st.plan("23:00", datetime(2026, 12, 15, 18, 0))
    assert p["available"] and p["status"] == "upcoming"
    assert p["window"] == {"start": "21:00", "end": "22:00"} and p["best"] == "21:30"
    assert p["water_c"] == [40.0, 42.5]
    assert p["bed_warmup"]["supported"] is False


def test_now_and_passed():
    assert st.plan("23:00", datetime(2026, 12, 15, 21, 20))["status"] == "now"
    assert st.plan("23:00", datetime(2026, 12, 15, 22, 30))["status"] == "passed"


def test_bedtime_after_midnight_belongs_to_tonight():
    p = st.plan("00:30", datetime(2026, 12, 15, 22, 45))
    assert p["status"] == "now" and p["bedtime_iso"].startswith("2026-12-16T00:30")


def test_no_bedtime():
    p = st.plan(None, datetime(2026, 12, 15, 18, 0))
    assert not p["available"] and p["status"] == "no_bedtime"


def test_nudge_window():
    now = datetime(2026, 12, 15, 21, 25)
    p = st.plan("23:00", now)
    assert st.nudge_due(p, now)
    assert not st.nudge_due(p, datetime(2026, 12, 15, 21, 5))
    late = datetime(2026, 12, 15, 22, 5)
    assert not st.nudge_due(st.plan("23:00", late), late)
