"""The day: nap coach, shower timing, work-room air, monthly report (app/day_coach.py)."""
from __future__ import annotations

import json
from datetime import datetime


def _repo():
    from app.db import get_repo
    return get_repo()


def _clear(repo):
    for sql in ("DELETE FROM settings_kv WHERE key IN ('day_nudges_config', 'day_nudges_sent')",
                "DELETE FROM room_air", "DELETE FROM room_air_prompts"):
        try:
            repo.conn.execute(sql)
        except Exception:
            pass
    repo.conn.commit()


def test_nap_coach_endpoint_shape(auth_client):
    r = auth_client.get("/day/nap-coach")
    assert r.status_code == 200
    d = r.json()
    for k in ("suggest", "why_not", "duration_min", "cutoff", "can_arm", "wake", "bed"):
        assert k in d
    assert d["duration_min"] == 20 and d["cutoff"] == "15:00"


def test_nap_coach_arm_queues_the_existing_nap(auth_client, monkeypatch):
    from app import day_coach, services
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    r = auth_client.post("/day/nap-coach/arm", json={"override": True})
    assert r.status_code == 200, r.text
    assert r.json()["queued"] == "start_nap"
    repo = _repo()
    try:
        row = repo.conn.execute("SELECT type, payload FROM commands WHERE id=?",
                                (r.json()["command_id"],)).fetchone()
        assert row[0] == "start_nap" and json.loads(row[1])["duration_min"] == 20
        assert day_coach._sent(repo).get("nap_armed") == datetime.now().date().isoformat()
    finally:
        _clear(repo)
        repo.close()
    # longer than a power nap is refused by validation (grogginess zone)
    assert auth_client.post("/day/nap-coach/arm", json={"duration_min": 30}).status_code == 422


def test_nap_coach_arm_refused_after_15_without_override(auth_client, monkeypatch):
    from app import day_coach, services

    class Late(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 15, 16, 0)

    monkeypatch.setattr(day_coach, "datetime", Late)
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    r = auth_client.post("/day/nap-coach/arm", json={})
    assert r.status_code == 409 and "15:00" in r.json()["detail"]


def test_room_climate_work_room_air_kept_apart_from_bedroom(auth_client):
    repo = _repo()
    try:
        _clear(repo)
        from sleepctl.learning import room_climate
        before = room_climate.latest(repo.conn, max_age_min=10_000)
        r = auth_client.post("/room/climate", json={"room": "work", "temp_f": 66.0,
                                                    "humidity": 40, "co2_ppm": 1300})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["room"] == "work" and d["co2"] == "stuffy" and d["available"]
        assert room_climate.latest(repo.conn, max_age_min=10_000) == before   # bed untouched
        air = auth_client.get("/day/air").json()
        assert air["latest"]["co2_ppm"] == 1300 and air["latest"]["room"] == "work"
        # the bedroom path is unchanged
        assert auth_client.post("/room/climate", json={"temp_f": 68.0}).json() == {"ok": True}
    finally:
        _clear(repo)
        repo.close()


def test_work_air_prompt_is_claimed_once(auth_client, monkeypatch):
    from app import day_coach, services
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    repo = _repo()
    try:
        _clear(repo)
        from sleepctl.learning import work_air
        work_air.record(repo.conn, "work", 70.0, 45.0, co2_ppm=1500)
        t = datetime.now().replace(hour=10, minute=0)
        first = day_coach.day_air(repo, now=t, claim=True)
        assert first["prompt"] and first["prompt"]["ppm"] == 1500
        assert day_coach.day_air(repo, now=t, claim=True)["prompt"] is None
    finally:
        _clear(repo)
        repo.close()


def test_shower_endpoint_shape(auth_client):
    d = auth_client.get("/day/shower").json()
    assert "status" in d and d["water_f"] == [104.0, 108.5]
    assert d["bed_warmup"]["supported"] is False


def test_monthly_report_endpoint(auth_client):
    r = auth_client.get("/reports/monthly")
    assert r.status_code == 200
    d = r.json()
    for k in ("metrics", "headline", "focus", "missing", "from", "to"):
        assert k in d
    if d["focus"] and d["focus"].get("template"):
        assert "cool" not in d["focus"]["template"]


def test_breathing_daytime_context(auth_client):
    r = auth_client.post("/breathing", json={"minutes": 2, "rate_bpm": 6, "context": "daytime",
                                             "trigger": "stress_prompt"})
    assert r.status_code == 200


def test_day_nudges_once_each_and_switchable(auth_client, monkeypatch):
    from app import day_coach, services
    sent = []
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    monkeypatch.setattr(services, "_phone_push",
                        lambda repo, title, body, tag, level="active": sent.append(tag))
    monkeypatch.setattr(day_coach, "_audit",
                        lambda repo: {"debt_h": 5.0, "tonight": {"in_bed_by": "23:00"}})
    monkeypatch.setattr(day_coach, "monthly",
                        lambda repo, today=None: {"nights": 20, "metrics": [{}],
                                                  "headline": "Last 30 days.",
                                                  "focus": {"title": "More sleep"}})
    repo = _repo()
    try:
        _clear(repo)
        noon = datetime(2026, 12, 15, 13, 0)
        assert [n["kind"] for n in day_coach.send_day_nudges(repo, noon)] == ["nap"]
        assert day_coach.send_day_nudges(repo, noon) == []
        evening = datetime(2026, 12, 15, 21, 25)
        assert [n["kind"] for n in day_coach.send_day_nudges(repo, evening)] == ["shower"]
        first = datetime(2027, 1, 1, 10, 0)
        assert "monthly" in [n["kind"] for n in day_coach.due_day_nudges(repo, first)]
        assert sent == ["sleepctl-day-nap", "sleepctl-day-shower"]
        # off switch
        r = auth_client.put("/day/nudges/config", json={"monthly": False})
        assert r.json() == {"nap": True, "shower": True, "monthly": False}
        assert "monthly" not in [n["kind"] for n in day_coach.due_day_nudges(repo, first)]
        # never during a sleep session
        monkeypatch.setattr(services, "_in_session", lambda repo: True)
        _clear(repo)
        assert day_coach.due_day_nudges(repo, noon) == []
    finally:
        _clear(repo)
        repo.close()
