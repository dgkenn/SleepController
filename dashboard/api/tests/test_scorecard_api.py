"""GET /scorecard, keeping the nights' facts, the Sunday line and the published side files."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from app import night_export, scorecard_api, services

NOW = datetime(2026, 6, 10, 15, 0)


@pytest.fixture()
def repo(tmp_path):
    import sqlite3
    from app import db as app_db
    from sleepctl.insight import synthetic
    from sleepctl.storage.repository import Repository

    r = Repository(str(tmp_path / "card.db"), check_same_thread=False)
    r.conn.row_factory = sqlite3.Row
    r.conn.executescript(app_db._DASHBOARD_DDL)
    app_db._apply_migrations(r.conn)
    synthetic.tables(r.conn)
    r.conn.commit()
    yield r
    r.close()


def _session(repo, night, n=200):
    t0 = datetime.fromisoformat(night) + timedelta(hours=23)
    for i in range(n):
        repo.conn.execute("INSERT INTO raw_samples (ts, night_date, controller_state, heart_rate)"
                          " VALUES (?,?,?,?)",
                          ((t0 + timedelta(minutes=i)).isoformat(), night, "maintenance", 60))
    repo.conn.commit()


def test_the_route(client, auth_client):
    r = auth_client.get("/scorecard")
    assert r.status_code == 200, r.text
    got = r.json()
    assert {"available", "headline", "week", "items", "weeks", "freeze", "changes"} <= set(got)
    assert len(got["items"]) == 6
    client.cookies.clear()
    assert client.get("/scorecard").status_code == 401


def test_the_tick_writes_the_nights_facts(repo):
    from sleepctl.insight import night_facts
    _session(repo, "2026-06-09")
    assert scorecard_api.tick(repo, NOW) == ["2026-06-09"]
    row = night_facts.load(repo.conn)["2026-06-09"]
    assert row["hr_share"] == 1.0 and row["asked"] == 0        # the real bed report was read


def test_the_tick_waits_while_a_session_runs(repo, monkeypatch):
    _session(repo, "2026-06-09")
    monkeypatch.setattr(services, "_in_session", lambda r: True)
    assert scorecard_api.tick(repo, NOW) == []


def test_the_sunday_line_needs_a_comparison(repo):
    from sleepctl.insight import night_facts
    night_facts.ensure(repo.conn)
    assert scorecard_api.weekly_line(repo, NOW) == ""
    for i in range(42):
        d = (NOW.date() - timedelta(days=i + 1)).isoformat()
        repo.conn.execute("INSERT INTO night_facts (night, hand_changes) VALUES (?,?)", (d, 1))
    repo.conn.commit()
    assert scorecard_api.weekly_line(repo, NOW) == "About the same as your last weeks."


def test_the_sunday_push_carries_the_line(repo, monkeypatch):
    monkeypatch.setattr(services, "weekly_review",
                        lambda r, n: {"nights": 7, "headline": "x" * 500})
    monkeypatch.setattr(scorecard_api, "weekly_line", lambda r, n=None: "Better: awakenings.")
    sunday = datetime(2026, 6, 14, services.WEEKLY_NUDGE_HOURS[0], 5)
    assert sunday.weekday() == services.WEEKLY_NUDGE_DAY
    body = [n for n in services.due_nudges(repo, sunday) if n["kind"] == "weekly"][0]["body"]
    assert body.endswith("Better: awakenings.") and len(body) <= 400


def test_published_events_are_operational_recent_and_scrubbed(repo):
    now = datetime(2026, 6, 10, 12, 0)

    def ev(hours_ago, category, code, message, data=None):
        repo.conn.execute("INSERT INTO events (ts, category, severity, code, message, data) "
                          "VALUES (?,?,?,?,?,?)",
                          ((now - timedelta(hours=hours_ago)).isoformat(), category, "info", code,
                           message, data))

    ev(1, "lifecycle", "daemon_started", "daemon started", json.dumps({"hr": 61}))
    ev(2, "alert", "remote_access_down", "cannot reach https://box.example.ts.net/x")
    ev(3, "device", "idle_bed_off", "mail owner@example.com")
    ev(4, "wellness", "evening_checkin", "felt fine")
    ev(5, "sleep", "awakening", "woke")
    ev(6, "presence", "auto_away", "away")
    ev(7, "device", "pod_side_moved", "the side we read changed")
    ev(100, "lifecycle", "daemon_stopping", "too old")
    repo.conn.commit()
    got = night_export.public_events(repo.conn, now)
    assert [e["code"] for e in got] == ["idle_bed_off", "remote_access_down", "daemon_started"]
    text = json.dumps(got)
    assert "example" not in text and "@" not in text and "hr" not in got[-1]
    assert set(got[0]) == {"ts", "category", "severity", "code", "message"}


def test_the_side_files_are_written_beside_the_nights(tmp_path, repo):
    from app import usage
    usage.add(repo.conn, datetime.now().date().isoformat(), {"health": 2})
    out = str(tmp_path / "out")
    night_export.write_exports(repo.db_path if hasattr(repo, "db_path")
                               else str(tmp_path / "card.db"), out)
    with open(f"{out}/usage.json") as fh:
        assert json.load(fh) == {"days": 30, "screens": {"health": 2}}
    with open(f"{out}/scorecard.json") as fh:
        assert len(json.load(fh)["items"]) == 6
    with open(f"{out}/events.json") as fh:
        assert json.load(fh) == {"events": []}
