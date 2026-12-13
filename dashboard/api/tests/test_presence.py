from datetime import datetime, timedelta

from app import services
from app.bridge import write_runtime_state
from app.db import get_repo


def _rt(**extra):
    repo = get_repo()
    try:
        write_runtime_state(repo.conn, {"state": "IDLE", "objective": "OPTIMIZE", "mode": "auto",
                                        "target_temp_f": 80.0, "bed_temp_f": 80.0, "room_temp_f": 68.0,
                                        "stage": "unknown", "confidence": 0.5, "target_level": 0,
                                        "daemon_alive": True, "extra": {"live": True, **extra}})
    finally:
        repo.close()


def _cmds(repo):
    return [r[0] for r in repo.conn.execute("SELECT type FROM commands WHERE status='pending' "
                                            "ORDER BY id").fetchall()]


def _reset(repo):
    repo.conn.execute("DELETE FROM commands")
    repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('presence','shift_plan')")
    repo.conn.commit()


def test_a_night_away_turns_away_mode_on_and_back_off():
    repo = get_repo()
    try:
        _reset(repo)
        _rt(away=False, bed_presence=False)
        t = datetime(2026, 12, 12, 18, 0)
        services.presence_update(repo, False, now=t)
        assert services.check_presence_automation(repo, now=t + timedelta(hours=2)) is None  # 20:00
        assert services.check_presence_automation(repo, now=t + timedelta(hours=4)) == "away_on"
        assert services.check_presence_automation(repo, now=t + timedelta(hours=5)) is None  # once
        assert _cmds(repo) == ["away_on"]
        out = services.presence_update(repo, True, now=t + timedelta(days=1))
        assert out["actions"] == ["arrived_home", "away_off"]
    finally:
        _reset(repo)
        repo.close()


def test_short_evening_out_does_nothing():
    repo = get_repo()
    try:
        _reset(repo)
        _rt(away=False, bed_presence=False)
        t = datetime(2026, 12, 12, 21, 0)
        services.presence_update(repo, False, now=t)
        assert services.check_presence_automation(repo, now=t + timedelta(minutes=90)) is None
        services.presence_update(repo, True, now=t + timedelta(minutes=100))
        assert "away_on" not in _cmds(repo)
    finally:
        _reset(repo)
        repo.close()


def test_someone_in_bed_undoes_auto_away():
    repo = get_repo()
    try:
        _reset(repo)
        _rt(away=False, bed_presence=False)
        t = datetime(2026, 12, 12, 18, 0)
        services.presence_update(repo, False, now=t)
        services.check_presence_automation(repo, now=t + timedelta(hours=5))
        _rt(away=True, bed_presence=True)
        assert services.check_presence_automation(repo, now=t + timedelta(hours=6)) == "away_off"
        assert services.presence_state(repo)["at_home"] is True
    finally:
        _reset(repo)
        repo.close()


def test_presence_endpoint(auth_client):
    r = auth_client.post("/presence", json={"at_home": True, "source": "watch"})
    assert r.status_code == 200 and r.json()["at_home"] is True
    assert auth_client.get("/presence").json()["at_home"] is True
    repo = get_repo()
    try:
        _reset(repo)
    finally:
        repo.close()


def test_room_climate_endpoints(auth_client):
    assert auth_client.post("/room/climate", json={"temp_f": 67.5, "humidity": 48}).status_code == 200
    assert auth_client.post("/room/climate", json={"temp_f": 167}).status_code == 422
    d = auth_client.get("/room/climate").json()
    assert d["latest"]["temp_f"] == 67.5
    repo = get_repo()
    try:                       # the room tests share this database: leave no thermostat behind
        repo.conn.execute("DELETE FROM room_climate")
        repo.conn.commit()
    finally:
        repo.close()
