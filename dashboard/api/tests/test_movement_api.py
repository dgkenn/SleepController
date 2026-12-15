"""/fitness/trend, /day/movement, /day/busy and the meal-walk prompt (synthetic data only)."""

from datetime import datetime, timedelta, timezone

from app import services
from app.db import get_repo


def test_fitness_trend_endpoint_shape(auth_client):
    r = auth_client.get("/fitness/trend")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["verdict"] in ("improving", "steady", "slipping", "unknown")
    assert len(d["weeks"]) == 8 and "headline" in d and "evidence" in d


def test_fitness_and_movement_need_login(client):
    client.cookies.clear()
    for path in ("/fitness/trend", "/day/movement", "/day/busy"):
        assert client.get(path).status_code == 401, path


def test_day_movement_from_hourly_steps(auth_client):
    repo = get_repo()
    now = datetime.now()
    try:
        repo.conn.execute("DELETE FROM apple_health WHERE metric = 'steps_hourly'")
        for d in range(1, 11):
            t = (now - timedelta(days=d)).replace(hour=12, minute=0, second=0, microsecond=0)
            repo.conn.execute(
                "INSERT INTO apple_health (ts, metric, value, extra, received) "
                "VALUES (?, 'steps_hourly', 7000, '{}', '')",
                (t.astimezone().astimezone(timezone.utc).isoformat(timespec="seconds"),))
        repo.conn.commit()
        r = auth_client.get("/day/movement")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["mode"] in ("push", "maintain", "recover")
        assert d["steps"]["usual"] == 7000 and d["steps"]["personal"] is True
        assert d["steps"]["target"] == int(round(7000 * d["multiplier"] / 100) * 100)
        assert len(d["profile"]) == 24 and isinstance(d["meal_walks"], list)
    finally:
        repo.conn.execute("DELETE FROM apple_health WHERE metric = 'steps_hourly'")
        repo.conn.commit()
        repo.close()


def test_hourly_steps_ingest_through_the_shortcut_endpoint(auth_client):
    t = datetime(2026, 6, 1, 9, tzinfo=timezone.utc).isoformat()
    r = auth_client.post("/apple/shortcut", json={"kind": "steps_hourly", "start": [t],
                                                  "value": ["1234"], "source": ["Health"]})
    assert r.status_code == 200 and r.json()["stored"] == 1, r.text
    repo = get_repo()
    try:
        row = repo.conn.execute("SELECT value FROM apple_health WHERE metric = 'steps_hourly' "
                                "AND ts LIKE '2026-06-01T09%'").fetchone()
        assert row[0] == 1234
        repo.conn.execute("DELETE FROM apple_health WHERE metric = 'steps_hourly'")
        repo.conn.commit()
    finally:
        repo.close()


def test_day_busy_meetings_and_flags(monkeypatch, auth_client):
    from sleepctl.adapters.calendar import IcsEvent
    now = datetime.now()

    class Src:
        def refresh(self, force=False):
            return [IcsEvent(start=now - timedelta(minutes=10), end=now + timedelta(minutes=20),
                             summary="Standup"),
                    IcsEvent(start=now.replace(hour=0, minute=0), summary="Holiday", all_day=True)]
    monkeypatch.setattr(services, "_get_ics_source", lambda repo: Src())
    r = auth_client.get("/day/busy")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["calendar"] is True and len(d["busy"]) == 1 and d["in_meeting"] is True
    assert d["prompts_ok"] is False
    assert d["quiet"] == {"start": "21:30", "end": "08:00"} and d["sit_min"] == 50


def test_day_busy_without_a_calendar(monkeypatch, auth_client):
    monkeypatch.setattr(services, "_get_ics_source", lambda repo: None)
    d = auth_client.get("/day/busy").json()
    assert d["calendar"] is False and d["busy"] == [] and d["in_meeting"] is False


def test_meal_returns_the_walk_prompt_and_shows_in_day_movement(auth_client):
    r = auth_client.post("/meal", json={"kind": "meal"})
    assert r.status_code == 200, r.text
    assert r.json()["walk_prompt"]["after_min"] == 12
    assert "walk_prompt" not in auth_client.post("/meal", json={"kind": "snack"}).json()
    walks = auth_client.get("/day/movement").json()["meal_walks"]
    assert walks and walks[-1]["status"] in ("pending", "walked", "missed")
