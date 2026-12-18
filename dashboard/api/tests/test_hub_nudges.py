"""Right-moment nudges (docs/HUB.md part 5): caffeine_cutoff, wind_down, easy_day, and the
daily cap of 2 wellness pushes."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest


def _repo():
    from app.db import get_repo
    return get_repo()


def _reset(repo):
    for sql in ("DELETE FROM settings_kv WHERE key IN ('nudges_config', 'nudges_sent', "
                "'hub_reminders')",
                "DELETE FROM apple_health WHERE extra = 'hub-nudge-test'"):
        try:
            repo.conn.execute(sql)
        except Exception:
            pass
    repo.conn.commit()


def _kv(repo, key, value):
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))
    repo.conn.commit()


def _caffeine(repo, at: datetime):
    iso = at.isoformat()
    repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                      "VALUES (?,?,?,?,?)", (iso, "dietary_caffeine", 95, "hub-nudge-test", iso))
    repo.conn.commit()


@pytest.fixture
def env(auth_client, monkeypatch):
    from app import services
    repo = _repo()
    _reset(repo)
    monkeypatch.setattr(services, "_in_session", lambda r: False)
    monkeypatch.setattr(services, "_caffeine_driver", lambda r, n: None)
    monkeypatch.setattr(services, "_usual_onset_min", lambda r: None)
    monkeypatch.setattr(services, "_readiness_call", lambda r, n: None)
    monkeypatch.setattr(services, "_health_live", lambda *a, **k: False)
    try:
        yield services, repo
    finally:
        _reset(repo)
        repo.close()


def _day(h, m=0):
    return datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)


def _kinds(services, repo, now):
    return [n["kind"] for n in services.due_nudges(repo, now)]


def test_caffeine_cutoff_window_logged_and_once(env):
    services, repo = env
    _kv(repo, "hub_reminders", {"caffeine_cutoff": "14:00"})
    _caffeine(repo, _day(9))
    assert "caffeine_cutoff" not in _kinds(services, repo, _day(13, 40))
    assert "caffeine_cutoff" in _kinds(services, repo, _day(13, 45))
    due = [n for n in services.due_nudges(repo, _day(13, 59)) if n["kind"] == "caffeine_cutoff"]
    assert due and "14:00" in due[0]["body"]
    assert "caffeine_cutoff" not in _kinds(services, repo, _day(14, 0))
    services.wellness_nudges(repo, _day(13, 50))
    assert "caffeine_cutoff" not in _kinds(services, repo, _day(13, 55))


def test_caffeine_cutoff_needs_caffeine_today(env):
    services, repo = env
    _kv(repo, "hub_reminders", {"caffeine_cutoff": "14:00"})
    assert "caffeine_cutoff" not in _kinds(services, repo, _day(13, 50))
    _caffeine(repo, _day(8))
    assert "caffeine_cutoff" in _kinds(services, repo, _day(13, 50))


def test_caffeine_cutoff_default_only_with_driver_and_names_effect(env, monkeypatch):
    services, repo = env
    _caffeine(repo, _day(8))
    assert "caffeine_cutoff" not in _kinds(services, repo, _day(13, 50))   # no setting, no driver
    monkeypatch.setattr(services, "_caffeine_driver", lambda r, n: {
        "confirmed": True, "effect": -18.2, "outcome": "deep_min", "unit": "min", "reason": "r"})
    due = [n for n in services.due_nudges(repo, _day(13, 50)) if n["kind"] == "caffeine_cutoff"]
    assert due and "14:00" in due[0]["body"] and "~18 min of deep sleep" in due[0]["body"]


def test_wind_down_window_session_and_once(env, monkeypatch):
    services, repo = env
    _kv(repo, "hub_reminders", {"wind_down": "21:30"})
    assert "wind_down" not in _kinds(services, repo, _day(21, 29))
    assert "wind_down" in _kinds(services, repo, _day(21, 30))
    assert "wind_down" in _kinds(services, repo, _day(21, 59))
    assert "wind_down" not in _kinds(services, repo, _day(22, 0))
    monkeypatch.setattr(services, "_in_session", lambda r: True)
    assert "wind_down" not in _kinds(services, repo, _day(21, 40))
    monkeypatch.setattr(services, "_in_session", lambda r: False)
    services.wellness_nudges(repo, _day(21, 40))
    assert "wind_down" not in _kinds(services, repo, _day(21, 50))


def test_wind_down_from_usual_onset(env, monkeypatch):
    services, repo = env
    monkeypatch.setattr(services, "_usual_onset_min", lambda r: 23 * 60)   # 23:00 -> 22:00
    assert "wind_down" not in _kinds(services, repo, _day(21, 55))
    due = [n for n in services.due_nudges(repo, _day(22, 10)) if n["kind"] == "wind_down"]
    assert due and "23:00" in due[0]["body"]


def test_easy_day_window_and_once(env, monkeypatch):
    services, repo = env
    monkeypatch.setattr(services, "_readiness_call", lambda r, n: "Easy day")
    assert "easy_day" not in _kinds(services, repo, _day(7, 29))
    assert "easy_day" in _kinds(services, repo, _day(7, 30))
    assert "easy_day" not in _kinds(services, repo, _day(11, 0))
    services.wellness_nudges(repo, _day(8))
    assert "easy_day" not in _kinds(services, repo, _day(9))
    monkeypatch.setattr(services, "_readiness_call", lambda r, n: "Normal day")
    _reset(repo)
    assert "easy_day" not in _kinds(services, repo, _day(8))


def test_switches_turn_kinds_off(env, monkeypatch):
    services, repo = env
    _kv(repo, "hub_reminders", {"caffeine_cutoff": "14:00", "wind_down": "13:50"})
    _caffeine(repo, _day(8))
    monkeypatch.setattr(services, "_readiness_call", lambda r, n: "Easy day")
    assert "caffeine_cutoff" in _kinds(services, repo, _day(13, 50))
    services.nudges_config_update(repo, {"caffeine_cutoff": False})
    assert "caffeine_cutoff" not in _kinds(services, repo, _day(13, 50))
    assert "wind_down" in _kinds(services, repo, _day(13, 50))
    services.nudges_config_update(repo, {"wind_down": False})
    assert "wind_down" not in _kinds(services, repo, _day(13, 50))
    services.nudges_config_update(repo, {"easy_day": False})
    assert "easy_day" not in _kinds(services, repo, _day(8))


def test_daily_cap_of_two_with_ranking(env, monkeypatch):
    services, repo = env
    # at 13:50 wind_down and caffeine_cutoff are both due, and easy_day was due this morning
    _kv(repo, "hub_reminders", {"caffeine_cutoff": "14:00", "wind_down": "13:45"})
    _caffeine(repo, _day(8))
    monkeypatch.setattr(services, "_readiness_call", lambda r, n: "Easy day")
    assert _kinds(services, repo, _day(8)) == ["easy_day"]
    services.wellness_nudges(repo, _day(8))
    both = _kinds(services, repo, _day(13, 50))
    assert both == ["caffeine_cutoff"]          # 1 used + 2 due -> room for the better-ranked one
    sent = services.wellness_nudges(repo, _day(13, 50))
    assert [n["kind"] for n in sent] == ["caffeine_cutoff"]
    assert _kinds(services, repo, _day(13, 55)) == []         # cap reached; wind_down held back
    # next day the count starts over
    assert "wind_down" in _kinds(services, repo, _day(13, 50) + timedelta(days=1))


def test_cap_ranks_when_all_due_at_once(env, monkeypatch):
    services, repo = env
    _kv(repo, "hub_reminders", {"caffeine_cutoff": "08:10", "wind_down": "08:00"})
    _caffeine(repo, _day(7))
    monkeypatch.setattr(services, "_readiness_call", lambda r, n: "Easy day")
    sent = services.wellness_nudges(repo, _day(8, 0))
    assert [n["kind"] for n in sent] == ["easy_day", "caffeine_cutoff"]


def test_old_config_bodies_still_accepted(auth_client):
    repo = _repo()
    try:
        _reset(repo)
        r = auth_client.put("/nudges/config", json={"air": False, "daylight": True,
                                                    "weekly": True})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["air"] is False
        assert body["caffeine_cutoff"] and body["wind_down"] and body["easy_day"]
        r = auth_client.put("/nudges/config", json={"wind_down": False, "easy_day": False})
        assert r.status_code == 200 and r.json()["wind_down"] is False
        assert r.json()["air"] is False                       # earlier choice kept
        assert auth_client.get("/nudges/config").json() == r.json()
    finally:
        _reset(repo)
        repo.close()


def test_caffeine_routine_counts_without_a_log(env):
    services, repo = env
    _kv(repo, "hub_reminders", {"caffeine_cutoff": "14:00"})
    now = _day(13, 50)
    assert "caffeine_cutoff" not in _kinds(services, repo, now)
    _kv(repo, "hub_routines", [{"id": "c1", "kind": "caffeine", "label": "Coffee",
                                "amount": 95, "time": "08:00", "days": [now.weekday()],
                                "on": True}])
    try:
        assert "caffeine_cutoff" in _kinds(services, repo, now)
    finally:
        repo.conn.execute("DELETE FROM settings_kv WHERE key='hub_routines'")
        repo.conn.commit()
