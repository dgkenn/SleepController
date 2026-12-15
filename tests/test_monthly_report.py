"""Monthly health report (learning.monthly_report), on synthetic data only."""
import sqlite3
from datetime import date, timedelta

from sleepctl.learning import monthly_report as mr
from sleepctl.learning import recovery

TODAY = date(2026, 12, 1)


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")
    recovery.ensure_schema(c)
    return c


def _fill(c, rhr_now=62, rhr_before=56, tst_now=410, tst_before=440, bp=False):
    for i in range(1, 61):
        d = TODAY - timedelta(days=i)
        cur = i <= 30
        ts = d.isoformat() + "T07:00:00-05:00"
        c.execute("INSERT INTO apple_health VALUES (?,?,?,?,?)",
                  (ts, "resting_heart_rate", rhr_now if cur else rhr_before, None, ts))
        c.execute("INSERT INTO apple_health VALUES (?,?,?,?,?)",
                  (ts, "heart_rate_variability", 40 if cur else 48, None, ts))
        c.execute("INSERT INTO apple_health VALUES (?,?,?,?,?)",
                  (ts, "body_mass", 80.0, None, ts))
        if bp:
            c.execute("INSERT INTO apple_health VALUES (?,?,?,?,?)",
                      (ts, "blood_pressure_systolic", 118, None, ts))
        c.execute("INSERT INTO night_reference (date, total_sleep_min, deep_min, rem_min, "
                  "recovery_score) VALUES (?,?,?,?,?)",
                  (d.isoformat(), tst_now if cur else tst_before, 60, 90, 45 if cur else 52))


def test_trends_and_a_safe_focus():
    c = _conn()
    _fill(c)
    out = mr.build(c, TODAY)
    m = {x["key"]: x for x in out["metrics"]}
    assert m["resting_hr"]["now"] == 62 and m["resting_hr"]["trend"] == "worse"
    assert m["hrv"]["trend"] == "worse" and m["weight"]["now"] == round(80 * mr.KG_TO_LB, 1)
    assert m["weight"]["trend"] == "steady"
    assert m["sleep_h"]["now"] == round(410 / 60, 1)
    assert len(m["resting_hr"]["series"]) == 30
    assert "Blood pressure (systolic)" in out["missing"]       # not in Health: left out
    f = out["focus"]
    assert f["template"] in mr.SAFE_TEMPLATES                  # never a cooler-bed experiment
    assert f["key"] == "sleep_h"                               # 6.8 h a night ranks first
    assert out["headline"].startswith("Last 30 days")


def test_blood_pressure_when_present():
    c = _conn()
    _fill(c, bp=True)
    keys = {x["key"] for x in mr.build(c, TODAY)["metrics"]}
    assert "bp_systolic" in keys


def test_recovery_focus_without_short_sleep():
    c = _conn()
    _fill(c, tst_now=470, tst_before=470)
    f = mr.build(c, TODAY)["focus"]
    assert f["template"] == "earlier_winddown"


def test_active_experiment_and_empty():
    c = _conn()
    _fill(c)
    assert mr.build(c, TODAY, active_experiment="Caffeine cutoff")["focus"]["template"] is None
    empty = mr.build(_conn(), TODAY)
    assert empty["metrics"] == [] and empty["focus"] is None


def test_no_cooler_template_is_ever_offered():
    assert not any("cool" in t for t in mr.SAFE_TEMPLATES)
    assert all(tpl in mr.SAFE_TEMPLATES for _, tpl, _ in mr.FOCUS.values())
