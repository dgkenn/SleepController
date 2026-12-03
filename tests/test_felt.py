"""Which measured outcomes follow the morning rating."""
import sqlite3

from sleepctl.learning import felt, recovery


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("CREATE TABLE context (date TEXT PRIMARY KEY, subjective_quality REAL, "
              "grogginess REAL)")
    recovery.ensure_schema(c)
    return c


def test_collects_until_enough_nights_are_rated():
    c = _conn()
    c.execute("INSERT INTO context VALUES ('2026-11-01', 7, 2)")
    c.execute("INSERT INTO night_reference (date, waso_min) VALUES ('2026-11-01', 20)")
    out = felt.analyse(c)
    assert out["status"] == "collecting" and out["rated_with_measurements"] == 1


def test_time_awake_tracks_feeling_rested_and_deep_does_not():
    c = _conn()
    import random
    rnd = random.Random(3)
    for i in range(14):
        d = f"2026-11-{i + 1:02d}"
        waso = 10 + 5 * i
        c.execute("INSERT INTO context VALUES (?, ?, NULL)", (d, 10 - i * 0.6))
        c.execute("INSERT INTO night_reference (date, waso_min, deep_min, wake_events) "
                  "VALUES (?,?,?,?)", (d, waso, rnd.uniform(40, 90), 2))
        felt.remember_extra(c, d, awakenings_felt=1, onset_feel="normal")
    out = felt.analyse(c)
    assert out["status"] == "ready"
    top = out["measures"][0]
    assert top["measure"] == "waso_min" and top["rho"] < -0.9
    assert top["strength"] == "strong" and top["as_expected"]
    deep = next(m for m in out["measures"] if m["measure"] == "deep_min")
    assert abs(deep["rho"]) < abs(top["rho"])
    assert out["awakenings_remembered_vs_measured"] == {
        "nights": 14, "remembered_mean": 1.0, "measured_mean": 2.0}


def test_spearman_handles_ties():
    assert abs(felt.spearman([1, 2, 2, 3], [1, 2, 2, 3]) - 1.0) < 1e-9
    assert felt.spearman([1, 1, 1], [1, 2, 3]) is None


def test_a_resubmitted_check_in_keeps_earlier_answers():
    c = _conn()
    c.execute("INSERT INTO context VALUES ('2026-11-01', 7, NULL)")
    felt.remember_extra(c, "2026-11-01", awakenings_felt=2, onset_feel="slow")
    felt.remember_extra(c, "2026-11-01", awakenings_felt=None, onset_feel=None)
    assert felt.ratings(c)["2026-11-01"]["awakenings_felt"] == 2
