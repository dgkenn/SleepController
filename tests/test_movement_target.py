"""Daily movement target, movement-break quiet times and meal walks (synthetic data only)."""

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sleepctl.learning import movement_breaks as mb
from sleepctl.learning import movement_target as mt

NOW = datetime(2026, 6, 30, 13, 0)


def _hourly(days=14, per_day=8000, today_so_far=None):
    """Steps spread evenly over 08:00-20:00 each day; today up to NOW."""
    rows = []
    for d in range(1, days + 1):
        day = NOW.date() - timedelta(days=d)
        for h in range(8, 20):
            rows.append((datetime.combine(day, datetime.min.time()).replace(hour=h), per_day / 12))
    if today_so_far is not None:
        rows.append((NOW.replace(hour=9), today_so_far))
    return rows


def test_modes_scale_your_own_median():
    rows = _hourly(per_day=8000, today_so_far=0)
    assert mt.plan(rows, NOW, "Ready")["steps"]["target"] == 8800
    assert mt.plan(rows, NOW, "Normal day")["steps"]["target"] == 8000
    r = mt.plan(rows, NOW, "Easy day")
    assert r["mode"] == "recover" and r["steps"]["target"] == 6400
    assert mt.plan(rows, NOW, None)["mode"] == "maintain"


def test_drawer_days_do_not_drag_the_median_down():
    rows = _hourly(days=10, per_day=9000)
    rows += [(datetime.combine(NOW.date() - timedelta(days=d), datetime.min.time()).replace(hour=12), 200)
             for d in range(11, 20)]
    assert mt.plan(rows, NOW, "Normal day")["steps"]["usual"] == 9000


def test_starter_target_without_a_week():
    r = mt.plan(_hourly(days=3), NOW, "Normal day")
    assert r["steps"]["target"] == int(mt.DEFAULT_STEPS) and r["steps"]["personal"] is False


def test_pace_follows_your_daily_rhythm():
    # usual: 5 of 12 waking hours done by 13:00 -> 5/12 of 8000 = 3333 expected
    on = mt.plan(_hourly(today_so_far=3300), NOW, "Normal day")["steps"]
    assert on["pace"] == "on pace" and 3200 <= on["expected_by_now"] <= 3400
    assert mt.plan(_hourly(today_so_far=1000), NOW, "Normal day")["steps"]["pace"] == "behind"
    assert mt.plan(_hourly(today_so_far=5000), NOW, "Normal day")["steps"]["pace"] == "ahead"
    assert mt.plan(_hourly(today_so_far=9000), NOW, "Normal day")["steps"]["pace"] == "done"
    early = mt.plan(_hourly(today_so_far=0), NOW.replace(hour=7), "Normal day")["steps"]
    assert early["pace"] == "early"


def test_profile_is_cumulative_and_ends_at_one():
    p = mt.hourly_profile(_hourly(), [NOW.date() - timedelta(days=1)])
    assert p[7] == 0 and p[-1] == 1.0
    assert all(a <= b for a, b in zip(p, p[1:]))


def test_active_energy_target_when_sent():
    energy = [(datetime.combine(NOW.date() - timedelta(days=d), datetime.min.time()).replace(hour=12), 500)
              for d in range(1, 10)]
    r = mt.plan(_hourly(), NOW, "Ready", energy)
    assert r["active_energy"]["target_kcal"] == 550


def _db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
                 "received TEXT, UNIQUE(ts, metric))")
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, "
                 "severity TEXT, code TEXT, message TEXT, data TEXT)")
    return conn


def _u(t):
    return t.astimezone().astimezone(timezone.utc).isoformat(timespec="seconds")


def test_day_movement_prefers_hourly_totals_over_raw_samples():
    conn = _db()
    for t, v in _hourly(per_day=6000, today_so_far=2000):
        conn.execute("INSERT INTO apple_health VALUES (?, 'steps_hourly', ?, '{}', '')", (_u(t), v))
        conn.execute("INSERT INTO apple_health VALUES (?, 'step_count', ?, '{}', '')", (_u(t), v * 2))
    r = mt.day_movement(conn, NOW, "Normal day")
    assert r["source"] == "hourly_totals" and r["steps"]["usual"] == 6000
    assert r["steps"]["so_far"] == 2000
    conn.execute("DELETE FROM apple_health WHERE metric = 'steps_hourly'")
    raw = mt.day_movement(conn, NOW, "Normal day")
    assert raw["source"] == "raw_step_samples" and "note" in raw


def test_quiet_hours_wrap_midnight():
    assert mb.in_quiet(NOW.replace(hour=22))
    assert mb.in_quiet(NOW.replace(hour=3))
    assert not mb.in_quiet(NOW.replace(hour=8, minute=0))
    assert not mb.in_quiet(NOW.replace(hour=21, minute=29))


def test_busy_blocks_merge_and_skip_all_day():
    ev = lambda h0, m0, h1, m1, all_day=False: SimpleNamespace(  # noqa: E731
        start=NOW.replace(hour=h0, minute=m0), end=NOW.replace(hour=h1, minute=m1), all_day=all_day)
    events = [ev(9, 0, 10, 0), ev(10, 3, 10, 30), ev(14, 0, 15, 0), ev(0, 0, 23, 59, True),
              SimpleNamespace(start=NOW - timedelta(days=1), end=None, all_day=False)]
    blocks = mb.busy_today(events, NOW)
    assert [(s.hour, s.minute, e.hour, e.minute) for s, e in blocks] == [(9, 0, 10, 30), (14, 0, 15, 0)]
    d = mb.day_busy(events, NOW.replace(hour=9, minute=30))
    assert d["in_meeting"] and not d["prompts_ok"] and len(d["busy"]) == 2
    assert mb.day_busy(events, NOW)["prompts_ok"]
    assert not mb.day_busy([], NOW, sleeping=True)["prompts_ok"]
    assert not mb.day_busy([], NOW, away=True)["prompts_ok"]


def test_meal_walks_walked_pending_missed():
    meals = [(NOW.replace(hour=8), "meal"), (NOW.replace(hour=11, minute=30), "meal"),
             (NOW.replace(hour=12, minute=55), "meal")]
    steps = [(NOW.replace(hour=8, minute=15), 600), (NOW.replace(hour=8, minute=25), 400),
             (NOW.replace(hour=11, minute=40), 100)]
    w = mb.meal_walks(meals, steps, NOW)
    assert [x["status"] for x in w] == ["walked", "missed", "pending"]
    assert w[0]["steps_after"] == 1000


def test_recent_steps_takes_one_source_not_the_sum():
    conn = _db()
    t = NOW.replace(hour=12, minute=10)
    conn.execute("INSERT INTO apple_health VALUES (?, 'step_count', 900, ?, '')",
                 (_u(t), '{"source": "Watch"}'))
    conn.execute("INSERT INTO apple_health VALUES (?, 'step_count', 700, ?, '')",
                 (_u(t + timedelta(seconds=30)), '{"source": "iPhone"}'))
    s = mb.recent_steps(conn, NOW.replace(hour=12), NOW)
    assert sum(v for _, v in s) == 900


def test_todays_meals_from_events():
    conn = _db()
    conn.execute("INSERT INTO events (ts, code, data) VALUES (?, 'meal', ?)",
                 (NOW.replace(hour=12).isoformat(), '{"kind": "meal"}'))
    conn.execute("INSERT INTO events (ts, code, data) VALUES (?, 'meal', ?)",
                 ((NOW - timedelta(days=1)).isoformat(), '{"kind": "snack"}'))
    assert mb.todays_meals(conn, NOW) == [(NOW.replace(hour=12), "meal")]
