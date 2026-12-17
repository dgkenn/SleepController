"""One-tap logging's undo, the check-ins a notification button sends, and the data-coverage
meter (app/quick_log.py, app/coverage.py)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone


def _repo():
    from app.db import get_repo
    return get_repo()


def _meals(repo) -> list:
    return repo.conn.execute("SELECT id, data FROM events WHERE code = 'meal' ORDER BY id").fetchall()


# ------------------------------------------------------------------ undo
def test_new_endpoints_need_login(client):
    client.cookies.clear()
    assert client.delete("/meal/last").status_code == 401
    assert client.post("/log/undo", json={"kind": "caffeine", "start": "2026-12-16T08:00:00Z"}).status_code == 401
    assert client.post("/checkin/comfort", json={"temperature": "right"}).status_code == 401
    assert client.post("/checkin/evening", json={"drinks": 0}).status_code == 401
    assert client.get("/checkin/evening").status_code == 401
    assert client.get("/coverage").status_code == 401


def test_undo_removes_the_meal_just_logged_and_only_that(auth_client):
    repo = _repo()
    try:
        before = len(_meals(repo))
        assert auth_client.post("/meal", json={"kind": "meal"}).status_code == 200
        assert auth_client.post("/meal", json={"kind": "snack"}).status_code == 200
        assert len(_meals(repo)) == before + 2
        r = auth_client.delete("/meal/last")
        assert r.status_code == 200 and r.json()["removed"] == 1
        left = _meals(repo)
        assert len(left) == before + 1 and json.loads(left[-1][1])["kind"] == "meal"
        assert auth_client.delete("/meal/last").json()["removed"] == 1
        assert len(_meals(repo)) == before
    finally:
        repo.close()


def test_undo_with_nothing_recent_is_accepted_and_removes_nothing(auth_client):
    """A second tap on Undo, or one long after the meal: 200 and nothing removed (the app's
    button must never be refused)."""
    from app import quick_log
    repo = _repo()
    try:
        repo.conn.execute("DELETE FROM events WHERE code = 'meal'")
        repo.conn.commit()
        r = auth_client.delete("/meal/last")
        assert r.status_code == 200 and r.json() == {"ok": True, "removed": 0}
        old = (datetime.now() - timedelta(minutes=40)).isoformat()
        repo.conn.execute("INSERT INTO events (ts, category, severity, code, message, data) "
                          "VALUES (?,?,?,?,?,?)", (old, "wellness", "info", "meal", "meal logged",
                                                   '{"kind": "meal"}'))
        repo.conn.commit()
        out = quick_log.undo_last_meal(repo)
        assert out["removed"] == 0 and len(_meals(repo)) == 1       # 40 min ago: not a slip
    finally:
        repo.close()


def test_undo_a_health_log_the_app_just_sent(auth_client):
    start = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    r = auth_client.post("/apple/shortcut", json={"kind": "caffeine", "start": [start],
                                                  "value": ["95.000"], "source": ["SleepCtl"]})
    assert r.status_code == 200 and r.json()["stored"] == 1, r.text
    repo = _repo()
    try:
        def rows():
            return repo.conn.execute("SELECT COUNT(*) FROM apple_health WHERE metric = "
                                     "'dietary_caffeine' AND received >= ?",
                                     ((datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),)
                                     ).fetchone()[0]
        assert rows() == 1
        # another kind, or another time: nothing
        assert auth_client.post("/log/undo", json={"kind": "alcohol", "start": start}).json()["removed"] == 0
        assert auth_client.post("/log/undo", json={"kind": "caffeine",
                                                   "start": "2026-01-01T08:00:00Z"}).json()["removed"] == 0
        assert rows() == 1
        r = auth_client.post("/log/undo", json={"kind": "caffeine", "start": start})
        assert r.status_code == 200 and r.json() == {"ok": True, "removed": 1}
        assert rows() == 0
        assert auth_client.post("/log/undo", json={"kind": "caffeine", "start": start}).json()["removed"] == 0
    finally:
        repo.close()
    assert auth_client.post("/log/undo", json={"kind": "heart_rate", "start": start}).status_code == 422


def test_undo_cannot_reach_history(auth_client):
    """Only rows received in the last few minutes: a sample synced an hour ago stays."""
    from app import quick_log
    repo = _repo()
    try:
        ts = "2026-12-10T08:00:00+00:00"
        received = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        repo.conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
                          "VALUES (?,?,?,?,?)", (ts, "alcoholic_beverages", 1.0, "{}", received))
        repo.conn.commit()
        assert quick_log.undo_health_log(repo, "alcohol", "2026-12-10T08:00:00Z")["removed"] == 0
        assert repo.conn.execute("SELECT COUNT(*) FROM apple_health WHERE ts = ? AND metric = "
                                 "'alcoholic_beverages'", (ts,)).fetchone()[0] == 1
    finally:
        repo.close()


# ------------------------------------------------------------------ check-ins
def test_comfort_answer_keeps_a_review_already_filed(auth_client):
    from app import wake_review
    r = auth_client.post("/tonight/wake-review", json={"rested": 4, "onset_feel": "fast",
                                                        "note": "woke 3:10"})
    assert r.status_code == 200, r.text
    night = r.json()["night_date"]
    r = auth_client.post("/checkin/comfort", json={"temperature": "too_warm"})
    assert r.status_code == 200 and r.json()["night_date"] == night
    repo = _repo()
    try:
        got = wake_review.get_review(repo, night)
        assert got["temperature"] == "too_warm"
        assert got["rested"] == 4 and got["onset_feel"] == "fast" and got["note"] == "woke 3:10"
    finally:
        repo.close()
    assert auth_client.post("/checkin/comfort", json={"temperature": "boiling"}).status_code == 422


def test_comfort_answer_alone_makes_the_review_the_learner_reads(auth_client):
    r = auth_client.post("/checkin/comfort", json={"temperature": "too_cold",
                                                   "night_date": "2026-12-01"})
    assert r.status_code == 200, r.text
    repo = _repo()
    try:
        row = repo.conn.execute("SELECT temperature, rested FROM wake_review WHERE night_date = ?",
                                ("2026-12-01",)).fetchone()
        assert row[0] == "too_cold" and row[1] is None
    finally:
        repo.close()
    # the review sheet still opens for that night
    assert auth_client.get("/tonight/wake-review?date=2026-12-01").status_code == 200


def test_evening_checkin_one_answer_at_a_time(auth_client):
    d = auth_client.get("/checkin/evening").json()
    assert d["done"] is False and d["missing"] == ["drinks", "last_meal_done", "stress"]
    r = auth_client.post("/checkin/evening", json={"drinks": 0})
    assert r.status_code == 200, r.text
    assert r.json()["answers"] == {"drinks": 0} and r.json()["done"] is False
    auth_client.post("/checkin/evening", json={"last_meal_done": True})
    r = auth_client.post("/checkin/evening", json={"stress": "high"})
    d = r.json()
    assert d["answers"] == {"drinks": 0, "last_meal_done": True, "stress": "high"}
    assert d["done"] is True and d["missing"] == []
    assert auth_client.get("/checkin/evening").json()["done"] is True
    repo = _repo()
    try:
        ctx = repo.get_context(d["date"])
        assert ctx.alcohol is not None and not ctx.alcohol      # an explicit "none"
        assert ctx.stress == 8.0
    finally:
        repo.close()
    # a second answer replaces the first
    r = auth_client.post("/checkin/evening", json={"drinks": 2, "stress": "low"})
    assert r.json()["answers"]["drinks"] == 2
    repo = _repo()
    try:
        ctx = repo.get_context(d["date"])
        assert ctx.alcohol and ctx.stress == 2.0
    finally:
        repo.close()


def test_evening_checkin_belongs_to_the_night_it_leads_into():
    from app.quick_log import evening_date
    assert evening_date(datetime(2026, 12, 16, 20, 30)) == "2026-12-16"
    assert evening_date(datetime(2026, 12, 17, 0, 30)) == "2026-12-16"     # still last evening
    assert evening_date(datetime(2026, 12, 16, 13, 0)) == "2026-12-16"


def test_evening_checkin_refuses_nonsense(auth_client):
    for body in ({"drinks": -1}, {"drinks": 99}, {"stress": "extreme"}, {"date": "tomorrow"},
                 {"drinks": 1.5}):
        assert auth_client.post("/checkin/evening", json=body).status_code == 422, body


def test_evening_checkin_does_not_touch_the_morning_answers(auth_client):
    """Rested / grogginess from the morning stay when the evening's answers arrive for the
    same date (context keeps what a save leaves out)."""
    from sleepctl.models import ContextRecord
    repo = _repo()
    try:
        day = "2026-11-20"
        ctx = ContextRecord(date=day)
        ctx.subjective_quality = 8.0
        ctx.grogginess = 2.0
        repo.save_context(ctx)
    finally:
        repo.close()
    assert auth_client.post("/checkin/evening", json={"date": day, "drinks": 1}).status_code == 200
    repo = _repo()
    try:
        got = repo.get_context(day)
        assert got.subjective_quality == 8.0 and got.grogginess == 2.0 and got.alcohol
    finally:
        repo.close()


# ------------------------------------------------------------------ coverage
def test_coverage_shape(auth_client):
    r = auth_client.get("/coverage")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["window_days"] == 7 and 0 <= d["pct"] <= 100
    items = d["feeds"]["items"]
    assert d["feeds"]["total"] == len(items) >= 15
    assert d["feeds"]["fed"] == sum(1 for f in items if f["has_data"])
    for f in items:
        assert {"key", "source", "label", "unlocks", "has_data", "last"} <= set(f)
        assert f["unlocks"] and (f["last"] is None) == (not f["has_data"])
    assert {s["key"] for s in d["sources"]} == {f["source"] for f in items}
    for s in d["sources"]:
        assert 0 <= s["fed"] <= s["total"]
    bio = d["biomarkers"]
    assert bio["total"] >= bio["with_data"] >= 0
    assert len(bio["waiting"]) == bio["total"] - bio["with_data"]
    for w in bio["waiting"]:
        assert w["key"] and w["reason"]


def test_coverage_follows_the_data(auth_client):
    from app import coverage
    from sleepctl.learning import room_climate
    repo = _repo()
    try:
        for sql in ("DELETE FROM apple_health", "DELETE FROM room_climate",
                    "DELETE FROM events WHERE code = 'meal'"):
            try:
                repo.conn.execute(sql)
            except Exception:
                pass
        repo.conn.commit()

        def feeds():
            return {f["key"]: f for f in coverage.coverage(repo.conn)["feeds"]["items"]}

        f = feeds()
        assert not f["wrist_temperature"]["has_data"] and not f["room"]["has_data"]
        assert not f["meals"]["has_data"] and not f["caffeine"]["has_data"]
        before = coverage.coverage(repo.conn)["pct"]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        old = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat(timespec="seconds")
        repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                          "VALUES (?,?,?,?,?)", (now, "apple_sleeping_wrist_temperature", 35.1,
                                                 "{}", now))
        # caffeine logged 20 days ago is not "in the last 7 days"
        repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                          "VALUES (?,?,?,?,?)", (old, "dietary_caffeine", 95.0, "{}", now))
        repo.conn.commit()
        room_climate.record(repo.conn, 68.0, 45.0)
        repo.log_event("wellness", "info", "meal", "meal logged", {"kind": "meal"})
        f = feeds()
        assert f["wrist_temperature"]["has_data"] and f["wrist_temperature"]["last"] == now[:10]
        assert f["room"]["has_data"] and f["meals"]["has_data"]
        assert not f["caffeine"]["has_data"]
        out = coverage.coverage(repo.conn)
        assert out["pct"] > before
        watch = next(s for s in out["sources"] if s["key"] == "watch")
        assert watch["fed"] >= 1 and watch["total"] == 3
    finally:
        repo.close()


def test_coverage_survives_a_database_with_nothing_in_it():
    import sqlite3
    from app import coverage
    conn = sqlite3.connect(":memory:")
    try:
        d = coverage.coverage(conn)
    finally:
        conn.close()
    assert d["feeds"]["fed"] == 0 and d["feeds"]["total"] == len(coverage.FEEDS)
    assert all(not f["has_data"] for f in d["feeds"]["items"])
