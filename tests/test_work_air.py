"""Work-room air (learning.work_air): stored apart from the bedroom, assessed, prompts limited."""
import sqlite3
from datetime import datetime, timedelta, timezone

from sleepctl.learning import work_air as wa


def _c():
    return sqlite3.connect(":memory:")


def test_bedroom_names():
    assert wa.is_bedroom(None) and wa.is_bedroom("Bedroom") and not wa.is_bedroom("work")


def test_record_latest_and_assess():
    c = _c()
    wa.record(c, "work", 66.0, 25.0, co2_ppm=1250)
    r = wa.latest(c, "work")
    assert r["co2_ppm"] == 1250 and r["room"] == "work"
    a = wa.assess(r)
    assert a["co2"] == "stuffy" and a["temp"] == "cool" and a["humidity"] == "dry"
    assert len(a["advice"]) == 3 and "window" in a["text"]
    assert wa.assess(None)["available"] is False


def test_stale_reading_is_none():
    c = _c()
    wa.record(c, "work", 70.0, 45.0, now=datetime.now(timezone.utc) - timedelta(hours=3))
    assert wa.latest(c, "work") is None


def test_prompt_rate_limited_and_daytime_only():
    c = _c()
    reading = {"co2_ppm": 1300.0}
    t = datetime(2026, 12, 15, 9, 0)
    p = wa.prompt_due(c, reading, t)
    assert p and p["ppm"] == 1300
    wa.claim(c, p, t)
    assert wa.prompt_due(c, reading, t + timedelta(minutes=30)) is None
    sent = 1
    for k in range(1, 10):
        tt = t + timedelta(minutes=wa.PROMPT_EVERY_MIN * k)
        if tt.hour >= 20:
            break
        q = wa.prompt_due(c, reading, tt)
        if q:
            wa.claim(c, q, tt)
            sent += 1
    assert sent == wa.PROMPTS_PER_DAY
    assert wa.prompt_due(c, reading, datetime(2026, 12, 15, 22, 0)) is None
    assert wa.prompt_due(c, {"co2_ppm": 700.0}, datetime(2026, 12, 16, 10, 0)) is None
    assert wa.prompt_due(c, reading, datetime(2026, 12, 16, 10, 0), session_running=True) is None
    assert wa.prompt_due(c, reading, datetime(2026, 12, 16, 10, 0)) is not None
