"""learning.energy_forecast: the three-process alertness curve, focus window, dip, events."""
from datetime import datetime, timedelta

from sleepctl.learning import energy_forecast as ef

D = datetime(2026, 12, 15)


def _mins(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def test_textbook_shape_for_a_seven_oclock_riser():
    f = ef.forecast(D.replace(hour=7), D.replace(hour=23), sleep_h=7.5, debt_h=0.0)
    pts = f["points"]
    assert len(pts) == 16 * 4 + 1 and pts[0]["t"] == "07:00" and pts[-1]["t"] == "23:00"
    assert pts[0]["alertness"] < 30                   # sleep inertia
    bw = f["best_window"]
    assert 8 * 60 <= _mins(bw["start"]) <= 10 * 60 + 30 and _mins(bw["end"]) <= 13 * 60
    assert _mins(bw["end"]) - _mins(bw["start"]) <= 180
    assert 13 * 60 + 30 <= _mins(f["dip"]["clock"]) <= 15 * 60 + 30
    assert len(f["peaks"]) >= 2 and 17 * 60 <= _mins(f["peaks"][1]["clock"]) <= 20 * 60
    assert pts[-1]["alertness"] < f["dip"]["alertness"]   # bedtime is the low of the day
    assert f["summary"].startswith("Best focus window")
    assert {p["zone"] for p in pts} >= {"peak", "dip"}


def test_short_sleep_and_debt_lower_the_whole_day():
    good = ef.forecast(D.replace(hour=7), D.replace(hour=23), sleep_h=8.0)
    bad = ef.forecast(D.replace(hour=7), D.replace(hour=23), sleep_h=5.0, debt_h=6.0)
    for g, b in zip(good["points"], bad["points"]):
        assert b["alertness"] <= g["alertness"]
    assert bad["best_window"]["alertness"] < good["best_window"]["alertness"] - 5


def test_body_clock_moves_the_curve():
    early = ef.forecast(D.replace(hour=7), D.replace(hour=23), cbtmin="03:30")
    late = ef.forecast(D.replace(hour=7), D.replace(hour=23), cbtmin="06:30")
    assert _mins(late["dip"]["clock"]) > _mins(early["dip"]["clock"])
    assert late["inputs"]["cbtmin_source"] == "body_clock"


def test_demanding_meeting_in_the_dip_is_warned_and_others_placed():
    base = ef.forecast(D.replace(hour=7), D.replace(hour=23), sleep_h=7.5)
    dip = datetime.combine(D.date(), datetime.strptime(base["dip"]["clock"], "%H:%M").time())
    peak = datetime.combine(D.date(), datetime.strptime(base["best_window"]["peak"], "%H:%M").time())
    events = [
        {"start": dip - timedelta(minutes=15), "end": dip + timedelta(minutes=45),
         "title": "Design review"},
        {"start": peak, "end": peak + timedelta(minutes=30), "title": "Standup"},
        {"start": D.replace(hour=7, minute=30), "end": D.replace(hour=17), "title": "Shift"},
        {"start": D - timedelta(days=1), "end": D - timedelta(hours=20), "title": "Yesterday"},
    ]
    f = ef.forecast(D.replace(hour=7), D.replace(hour=23), sleep_h=7.5, events=events,
                    caffeine_cutoff="14:00")
    evs = {e["title"]: e for e in f["events"]}
    assert set(evs) == {"Design review", "Standup", "Shift"}
    assert evs["Design review"]["zone"] == "dip" and evs["Design review"]["demanding"]
    assert "afternoon dip" in evs["Design review"]["warning"]
    assert evs["Standup"]["zone"] == "peak" and "warning" not in evs["Standup"]
    assert "warning" not in evs["Shift"]              # a whole shift is never a "move it" warning
    assert f["warnings"] == [evs["Design review"]["warning"]]


def test_now_marker_and_degenerate_bed():
    f = ef.forecast(D.replace(hour=7), D.replace(hour=5), now=D.replace(hour=10, minute=7))
    assert f["bed"] == "23:00" and f["now"]["clock"] == "10:00"
