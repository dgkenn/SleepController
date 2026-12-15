"""Daylight score, meal timing, alcohol impact and mood insights (engine side)."""
import sqlite3
from datetime import datetime, timedelta

from sleepctl.learning import (alcohol_impact, daylight_score, meal_timing, mood_insights,
                               recovery, smalln)


def _health_conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")
    c.execute("CREATE TABLE nightly_summaries (date TEXT PRIMARY KEY, bedtime TEXT, "
              "sleep_onset_latency_min REAL)")
    c.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, code TEXT)")
    recovery.ensure_schema(c)
    return c


def _add(c, metric, when, value):
    c.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value) VALUES (?,?,?)",
              (when.isoformat(), metric, value))


# ---- small-n statistics ----
def test_bootstrap_diff_ci_excludes_zero_for_clear_separation():
    a = [60, 62, 58, 61, 59, 63, 60]
    b = [100, 98, 102, 101, 99, 103, 100]
    ci = smalln.bootstrap_diff_ci(a, b)
    assert ci[0] < 0 and smalln.ci_excludes_zero(ci)
    assert smalln.cohens_d(a, b) < -1


def test_spearman_monotonic():
    assert smalln.spearman([1, 2, 3, 4, 5], [2, 4, 5, 8, 11]) > 0.95


# ---- daylight ----
def test_daylight_morning_window_and_score():
    c = _health_conn()
    now = datetime.now().replace(hour=11, minute=0, second=0, microsecond=0)
    _add(c, "time_in_daylight", now.replace(hour=8), 15)
    _add(c, "time_in_daylight", now.replace(hour=9), 12)
    out = daylight_score.score(c, now=now, in_bed_by="23:00", scheduled_wake="07:00")
    assert out["morning_min"] == 27 and out["morning_status"] == "done"
    assert out["total_min"] == 27 and 0 <= out["score"] <= 100
    assert out["dim_from"] == "21:00"


def test_daylight_no_data():
    c = _health_conn()
    out = daylight_score.score(c, now=datetime.now().replace(hour=11))
    assert out["status"] == "no_data"


# ---- meals ----
def test_meal_window_and_kitchen_closes():
    c = _health_conn()
    now = datetime.now().replace(hour=20, minute=0, second=0, microsecond=0)
    for h in (8, 13, 19):
        c.execute("INSERT INTO events (ts, code) VALUES (?, 'meal')",
                  (now.replace(hour=h).isoformat(),))
    out = meal_timing.today(c, now=now, in_bed_by="23:00")
    assert out["first_meal"] == "08:00" and out["last_meal"] == "19:00"
    assert out["eating_window_h"] == 11.0
    assert out["kitchen_closes"] == "20:00"
    assert out["late_dinner"] is False     # 19:00 is 4 h before 23:00


def test_late_dinner_evidence_detects_onset_cost():
    c = _health_conn()
    base = datetime.now() - timedelta(days=24)
    for i in range(16):
        d = (base + timedelta(days=i)).date().isoformat()
        late = i % 2 == 0
        hour = 22 if late else 18
        ts = datetime.combine(datetime.fromisoformat(d), datetime.min.time()).replace(hour=hour)
        c.execute("INSERT INTO events (ts, code) VALUES (?, 'meal')", (ts.isoformat(),))
        c.execute("INSERT INTO nightly_summaries (date, bedtime, sleep_onset_latency_min) "
                  "VALUES (?,?,?)", (d, f"{d}T23:30:00", 35 if late else 12))
        c.execute("INSERT INTO night_reference (date, deep_min, hrv_mean) VALUES (?,?,?)",
                  (d, 80 if late else 105, 55 if late else 70))
    ev = meal_timing.evidence(c)
    onset = next(e for e in ev["effects"] if e["outcome"] == "time to fall asleep")
    assert onset["late"] > onset["other"] and onset["clear"] and onset["worse"]
    assert ev["headline"]


# ---- alcohol ----
def test_alcohol_dose_response():
    c = _health_conn()
    base = datetime.now() - timedelta(days=30)
    for i in range(24):
        d = (base + timedelta(days=i)).date().isoformat()
        drinks = (i % 3)          # 0,1,2 repeating
        if drinks:
            ts = datetime.combine(datetime.fromisoformat(d), datetime.min.time()).replace(hour=20)
            _add(c, "alcoholic_beverages", ts, float(drinks))
        deep = 110 - 25 * drinks
        hrv = 72 - 8 * drinks
        c.execute("INSERT INTO night_reference (date, deep_min, rem_min, hrv_mean, resting_hr, "
                  "wake_events, recovery_score) VALUES (?,?,?,?,?,?,?)",
                  (d, deep, 100, hrv, 52 + 3 * drinks, 1 + drinks, 55 - 8 * drinks))
    out = alcohol_impact.analyse(c)
    two = next(b for b in out["buckets"] if b["bucket"] == "two_plus")
    deep = next(e for e in two["effects"] if e["outcome"] == "deep_min")
    assert deep["diff"] < 0 and deep["clear"] and deep["worse"]
    est = alcohol_impact.drink_estimate(c, drinks=2)
    assert est and est["cost"] > 0 and "deep" in est["text"]


# ---- mood ----
def test_mood_links_to_deep_sleep():
    c = _health_conn()
    base = datetime.now() - timedelta(days=20)
    for i in range(16):
        day = (base + timedelta(days=i)).date()
        good = i % 2 == 0
        _add(c, "state_of_mind", datetime.combine(day, datetime.min.time()).replace(hour=12),
             0.6 if good else -0.4)
        # previous night's deep sleep tracks the mood
        prev = (day - timedelta(days=1)).isoformat()
        c.execute("INSERT OR REPLACE INTO night_reference (date, deep_min, total_sleep_min) "
                  "VALUES (?,?,?)", (prev, 115 if good else 70, 470 if good else 400))
    out = mood_insights.analyse(c)
    assert out["rated_days"] >= mood_insights.MIN_DAYS
    deep = next(f for f in out["factors"] if f["factor"] == "deep_last_night")
    assert deep["rho"] > 0 and deep["clear"]
    assert out["insight"]
