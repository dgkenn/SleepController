"""AutoSleep's morning Shortcut totals (Sleep Rings / Readiness) land as one row per night."""
import json
import sqlite3


def test_autosleep_rings_are_stored_for_the_night_before():
    from app.apple_health import ingest_autosleep
    conn = sqlite3.connect(":memory:")
    out = ingest_autosleep(conn, {"date": "2026-12-03",
                                  "rings": {"Sleep": "7.1", "Quality": 5.2, "Deep": 2.0,
                                            "bpm": 54, "SleepRating": 88, "nested": {"x": 1}},
                                  "readiness": '{"HRV": 48, "BaselineHRV": 45}'})
    assert out["ok"] and out["night_date"] == "2026-12-02"
    row = conn.execute("SELECT data FROM autosleep_nights").fetchone()
    data = json.loads(row[0])
    assert data["rings"]["Sleep"] == 7.1 and "nested" not in data["rings"]
    assert data["readiness"]["HRV"] == 48
    assert ingest_autosleep(conn, {"date": "2026-12-03"})["ok"] is False
    assert ingest_autosleep(conn, {"date": "nope", "rings": {"Sleep": 7}})["ok"] is False
