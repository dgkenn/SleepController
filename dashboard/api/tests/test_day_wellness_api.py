"""The daytime wellness endpoints: /day/caffeine, /day/light, /day/meals, /insights/alcohol,
/insights/mood. Shape + that logged Health/meals flow through to each answer."""
from __future__ import annotations

from datetime import datetime, timedelta

from app.db import get_repo


def _repo():
    return get_repo()


def _clean(repo):
    for sql in ("DELETE FROM apple_health WHERE metric IN "
                "('dietary_caffeine','time_in_daylight','alcoholic_beverages','state_of_mind',"
                "'workout_minutes')",
                "DELETE FROM events WHERE code='meal'"):
        try:
            repo.conn.execute(sql)
        except Exception:
            pass
    repo.conn.commit()


def test_day_caffeine_shape_and_totals(auth_client):
    repo = _repo()
    try:
        _clean(repo)
        now = datetime.now()
        for h, mg in ((8, 95), (13, 63)):
            ts = now.replace(hour=h, minute=0, second=0, microsecond=0)
            repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                              "VALUES (?, 'dietary_caffeine', ?, '{}', '')", (ts.isoformat(), mg))
        repo.conn.commit()
        r = auth_client.get("/day/caffeine")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["total_mg"] == 158
        assert "curve" in d and "review" in d and "personalisation" in d
        assert d["half_life_h"] >= 4
    finally:
        _clean(repo)
        repo.close()


def test_day_light_shape(auth_client):
    repo = _repo()
    try:
        _clean(repo)
        now = datetime.now()
        repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                          "VALUES (?, 'time_in_daylight', 22, '{}', '')",
                          (now.replace(hour=8, minute=0, second=0, microsecond=0).isoformat(),))
        repo.conn.commit()
        r = auth_client.get("/day/light")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["total_min"] == 22 and "score" in d and "drift" in d
    finally:
        _clean(repo)
        repo.close()


def test_day_meals_window(auth_client):
    repo = _repo()
    try:
        _clean(repo)
        # "Today" for meals runs 04:00 to 04:00 (a snack after midnight belongs to the evening
        # it followed), so the meals go on that day, not the calendar one: between midnight and
        # 04:00 the two differ, and the endpoint (rightly) reported none logged.
        day = datetime.now() - timedelta(hours=4)
        for h in (8, 19):
            repo.conn.execute("INSERT INTO events (ts, category, severity, code, message, data) "
                              "VALUES (?, 'wellness', 'info', 'meal', 'meal', '{}')",
                              (day.replace(hour=h, minute=0, second=0, microsecond=0).isoformat(),))
        repo.conn.commit()
        r = auth_client.get("/day/meals")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["meals_logged"] == 2 and d["first_meal"] == "08:00"
        assert "evidence" in d      # kitchen_closes only when tonight's bedtime is known
    finally:
        _clean(repo)
        repo.close()


def test_insights_alcohol_and_mood_shape(auth_client):
    r = auth_client.get("/insights/alcohol")
    assert r.status_code == 200, r.text
    assert "buckets" in r.json() and "min_n" in r.json()
    r = auth_client.get("/insights/mood")
    assert r.status_code == 200, r.text
    assert "factors" in r.json() and "min_days" in r.json()
