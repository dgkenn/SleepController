"""Wellness nudges (stale bedroom air, no daylight by late morning, the Sunday weekly review)
and their endpoints. services.due_nudges / wellness_nudges."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def _repo():
    from app.db import get_repo
    return get_repo()


def _reset(repo):
    for sql in ("DELETE FROM settings_kv WHERE key IN ('nudges_config', 'nudges_sent')",
                "DELETE FROM room_climate", "DELETE FROM apple_health WHERE extra = 'nudge-test'"):
        try:
            repo.conn.execute(sql)
        except Exception:
            pass
    repo.conn.commit()


def test_stale_air_nudge_in_the_evening_once(auth_client):
    from app import services
    from sleepctl.learning import room_climate
    repo = _repo()
    try:
        _reset(repo)
        room_climate.record(repo.conn, 68.0, 45.0, co2_ppm=1450)
        evening = datetime.now().replace(hour=21, minute=0)
        due = [n for n in services.due_nudges(repo, evening) if n["kind"] == "air"]
        assert due and "1450" in due[0]["body"]
        services.wellness_nudges(repo, evening)
        later = evening + timedelta(minutes=30)
        assert not [n for n in services.due_nudges(repo, later) if n["kind"] == "air"]
        # never in the morning
        _reset(repo)
        room_climate.record(repo.conn, 68.0, 45.0, co2_ppm=1450)
        morning = datetime.now().replace(hour=9, minute=0)
        assert not [n for n in services.due_nudges(repo, morning) if n["kind"] == "air"]
    finally:
        _reset(repo)
        repo.close()


def test_daylight_nudge_needs_live_health_data(auth_client):
    from app import services
    repo = _repo()
    try:
        _reset(repo)
        late_morning = datetime.now().replace(hour=11, minute=0)
        # no Health sync lately: silence (missing data is not "stayed inside")
        repo.conn.execute("DELETE FROM apple_health WHERE ts >= ?",
                          ((datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(),))
        repo.conn.commit()
        assert not [n for n in services.due_nudges(repo, late_morning) if n["kind"] == "daylight"]
        now_iso = datetime.now(timezone.utc).isoformat()
        repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                          "VALUES (?,?,?,?,?)", (now_iso, "step_count", 500, "nudge-test", now_iso))
        repo.conn.commit()
        due = [n for n in services.due_nudges(repo, late_morning) if n["kind"] == "daylight"]
        assert due
        # turned off: nothing
        services.nudges_config_update(repo, {"daylight": False})
        assert not [n for n in services.due_nudges(repo, late_morning) if n["kind"] == "daylight"]
    finally:
        _reset(repo)
        repo.close()


def test_weekly_review_and_nudge_settings_endpoints(auth_client):
    r = auth_client.get("/review/weekly")
    assert r.status_code == 200, r.text
    assert "headline" in r.json()
    r = auth_client.put("/nudges/config", json={"air": False})
    assert r.status_code == 200 and r.json() == {"air": False, "daylight": True, "weekly": True,
                                                    "caffeine_cutoff": True, "wind_down": True,
                                                    "easy_day": True}
    assert auth_client.get("/nudges/config").json()["air"] is False
    r = auth_client.post("/room/climate", json={"co2_ppm": 800})
    assert r.status_code == 200, r.text
    assert auth_client.post("/room/climate", json={"co2_ppm": 20}).status_code == 422
    repo = _repo()
    try:
        _reset(repo)
    finally:
        repo.close()
