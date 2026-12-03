"""Personal disruptors: nights with vs without each factor, permutation-tested."""
import sqlite3

from sleepctl.learning import disruptors, recovery


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE context (date TEXT PRIMARY KEY, caffeine INT, alcohol INT, "
              "late_night_work INT, stress REAL, illness INT, travel INT, "
              "subjective_quality REAL, night_type TEXT)")
    c.execute("CREATE TABLE raw_samples (ts TEXT, sample_ts TEXT, night_date TEXT, stage TEXT, "
              "room_temp_f REAL)")
    recovery.ensure_schema(c)
    return c


def test_alcohol_nights_with_more_time_awake_stand_out():
    c = _conn()
    for i in range(16):
        d = f"2026-11-{i + 1:02d}"
        drink = i % 3 == 0
        c.execute("INSERT INTO context (date, alcohol, subjective_quality) VALUES (?,?,?)",
                  (d, int(drink), 4 if drink else 7))
        c.execute("INSERT INTO night_reference (date, waso_min, wake_events, total_sleep_min) "
                  "VALUES (?,?,?,?)", (d, 55 + i % 2 if drink else 20 + i % 3, 3, 420))
    out = disruptors.analyse(c)
    top = out["factors"][0]
    assert top["factor"] == "alcohol" and top["with"] == 6 and top["without"] == 10
    waso = next(e for e in top["effects"] if e["outcome"] == "waso_min")
    assert waso["worse"] and waso["verdict"] == "likely" and waso["diff"] > 30
    assert "Alcohol" in top["headline"]
    # caffeine was never ticked: not judged
    assert any(f["factor"] == "caffeine" for f in out["not_enough"])


def test_no_difference_is_no_clear_link():
    a = [10.0, 12.0, 11.0, 13.0]
    assert disruptors.permutation_p(a, list(reversed(a))) > 0.5
