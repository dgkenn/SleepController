"""Exercise counted once and only when it was exercise; the week's effort; the evening's line."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from sleepctl.insight import synthetic
from sleepctl.learning import (day_plan, disruptors, evening_recap, passive_factors,
                               training_load, workouts)

DAY = datetime(2026, 6, 10)


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    synthetic.tables(c)
    c.execute("CREATE TABLE IF NOT EXISTS health_sleep (start TEXT, end TEXT, stage TEXT, "
              "source TEXT DEFAULT '', received TEXT)")
    yield c
    c.close()


def put(c, t: datetime, metric: str, v: float):
    c.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) VALUES "
              "(?,?,?,'{}','')", (t.astimezone().isoformat(), metric, v))


def sleep(c, a: datetime, b: datetime):
    c.execute("INSERT INTO health_sleep (start, end, stage, received) VALUES (?,?,'core','')",
              tuple(t.astimezone(timezone.utc).isoformat() for t in (a, b)))


def hr(c, a: datetime, minutes: int, bpm: float, step: int = 1):
    for m in range(0, minutes, step):
        put(c, a + timedelta(minutes=m), "heart_rate", bpm)


def test_a_workout_two_apps_recorded_counts_once(conn):
    put(conn, DAY.replace(hour=18), "workout_minutes", 40)
    put(conn, DAY.replace(hour=18, minute=2), "workout_minutes", 37)
    put(conn, DAY.replace(hour=20), "workout_minutes", 15)
    assert [s["min"] for s in workouts.sessions(conn)] == [40, 15]
    assert disruptors._health_by_day(conn, "workout_minutes") == {"2026-06-10": 55}


def test_back_to_back_workouts_both_count(conn):
    put(conn, DAY.replace(hour=18), "workout_minutes", 30)
    put(conn, DAY.replace(hour=18, minute=28), "workout_minutes", 30)
    assert len(workouts.sessions(conn)) == 2


def test_a_workout_left_running_ends_when_your_heart_rate_came_down(conn):
    a = DAY.replace(hour=19)
    put(conn, a, "workout_minutes", 720)
    hr(conn, a, 45, 140)
    hr(conn, a + timedelta(minutes=45), 675, 62, step=5)
    sleep(conn, DAY.replace(hour=23), DAY + timedelta(hours=30))
    assert [s["min"] for s in workouts.sessions(conn)] == [45]


def test_a_workout_left_running_does_not_swallow_the_next_mornings(conn):
    a, b = DAY.replace(hour=20), DAY.replace(hour=8) + timedelta(days=1)
    put(conn, a, "workout_minutes", 780)                  # left on until 09:00
    put(conn, b, "workout_minutes", 71)
    hr(conn, a, 45, 140)
    hr(conn, a + timedelta(minutes=45), 675, 62, step=5)
    hr(conn, b, 71, 145)
    assert [(s["start"], s["min"]) for s in workouts.sessions(conn)] == [(a, 45), (b, 71)]


def test_a_workout_that_was_only_sleep_is_not_one(conn):
    a = DAY.replace(hour=21)
    put(conn, a, "workout_minutes", 600)
    sleep(conn, DAY.replace(hour=22), DAY + timedelta(hours=30))
    assert workouts.sessions(conn) == []
    hr(conn, a, 600, 58, step=5)
    assert workouts.sessions(conn) == []
    # the day still had data: no evening workout, not "unknown"
    assert disruptors._health_by_day(conn, "workout_minutes") == {"2026-06-10": 0}


def test_a_long_real_hike_is_kept(conn):
    a = DAY.replace(hour=8)
    put(conn, a, "workout_minutes", 360)
    hr(conn, a, 360, 118)
    assert [s["min"] for s in workouts.sessions(conn)] == [360]


def test_exercise_minutes_while_asleep_or_at_rest_are_not_exercise(conn):
    for m in range(0, 600):                    # a stuck workout: a minute every minute
        put(conn, DAY.replace(hour=17) + timedelta(minutes=m), "apple_exercise_time", 1)
    hr(conn, DAY.replace(hour=17), 30, 130)
    hr(conn, DAY.replace(hour=17, minute=30), 390, 66, step=5)
    sleep(conn, DAY + timedelta(days=1), DAY + timedelta(hours=31))
    got = workouts.by_day(conn, "apple_exercise_time")
    assert 28 <= got["2026-06-10"] <= 38
    assert passive_factors.late_exertion(conn)["2026-06-10"] == 0


def test_an_ordinary_days_minutes_are_untouched(conn):
    for m in range(35):
        put(conn, DAY.replace(hour=7) + timedelta(minutes=m), "apple_exercise_time", 1)
    hr(conn, DAY.replace(hour=7), 35, 70)      # under 90 a day: Apple's word stands
    assert workouts.by_day(conn, "apple_exercise_time") == {"2026-06-10": 35}


# ------------------------------------------------------------------ the week's effort
def week(c, n: int, minutes: float, bpm: float, times: int = 3):
    for i in range(times):
        a = DAY - timedelta(days=7 * n + 1 + 2 * i) + timedelta(hours=9)
        put(c, a, "workout_minutes", minutes)
        hr(c, a, int(minutes), bpm)


def test_effort_counts_how_hard_not_only_how_long(conn):
    for n in (1, 2, 3, 4):
        week(conn, n, 40, 125)
    week(conn, 0, 40, 125)
    v = training_load.view(conn, now=DAY)
    assert v["ratio"] == 1.0 and v["level"] == "steady" and "about your usual" in v["text"]
    week(conn, 0, 40, 165)                     # the same minutes, much harder
    v = training_load.view(conn, now=DAY)
    assert v["ratio"] > 1.5 and v["level"] == "high" and v["hard_min"] == 120
    assert v["workouts"] == 3 and v["week_min"] == 120


def test_no_usual_until_there_are_weeks_of_it(conn):
    assert training_load.view(conn, now=DAY) is None
    week(conn, 0, 40, 130)
    week(conn, 1, 40, 130)
    v = training_load.view(conn, now=DAY)
    assert v["ratio"] is None and v["level"] is None and "four weeks" in v["text"]


def test_a_hard_week_means_recover_only_when_hrv_agrees():
    def r(load, z):
        return {"score": 80, "z": {"hrv": z, "rhr": 0.0}, "training_load": load}
    assert day_plan.decide(r(1.7, -0.7))["call"] == "RECOVER"
    assert day_plan.decide(r(1.7, 0.4))["call"] == "MAINTAIN"
    assert day_plan.decide(r(1.0, 0.6))["call"] == "PUSH"


# ------------------------------------------------------------------ the evening's line
def on(*keys, status="unknown"):
    return [{"factor": k, "active_tonight": True, "evidence_status": status} for k in keys]


def test_the_evening_line():
    b = evening_recap.build
    r = b(on("late_caffeine"), "22:30")
    assert r["text"] == "Late caffeine today, so aim for bed at 23:00, not 22:30."
    assert r["bed"] == "23:00" and not r["quiet"]
    r = b(on("late_caffeine", "short_sleep"), "22:30")
    assert r["bed"] == "22:30" and "short on sleep" in r["text"]
    assert b(on("alcohol", "late_meal"), "23:45")["text"].startswith(
        "A drink and a late meal today: be in bed by 23:45.")
    assert b(on("late_caffeine"), "23:45")["bed"] == "00:15"
    assert b(on("illness_watch", "late_caffeine"), "22:00")["bed"] == "22:00"
    r = b([], "22:30")
    assert r["quiet"] and r["text"].endswith("In bed by 22:30.")
    assert b(on("late_caffeine"), None)["bed"] is None


def test_what_your_own_nights_say_makes_no_difference_is_left_out():
    assert evening_recap.build(on("late_caffeine", status="refuted"), "22:30")["quiet"]


def test_fractions_of_a_second_do_not_split_the_average(conn):
    a = DAY.replace(hour=9)
    for i in range(120):                       # 5 s apart, each with its own fraction, noisy
        put(conn, a + timedelta(seconds=5 * i, microseconds=1000 * i), "heart_rate",
            100 if i % 2 else 60)
    got = workouts.hr_minutes(conn, a, a + timedelta(hours=1), tens=True)
    assert [round(v) for _, v in got] == [80]


def test_impossible_values_are_not_believed(conn):
    for h, v in ((8, -20), (9, 1e9), (10, 30)):
        put(conn, DAY.replace(hour=h), "workout_minutes", v)
        put(conn, DAY.replace(hour=h), "apple_exercise_time", v)
    assert workouts.by_day(conn, "workout_minutes") == {"2026-06-10": 30}
    assert workouts.by_day(conn, "apple_exercise_time") == {"2026-06-10": 30}
