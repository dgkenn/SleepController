"""The evening Watch-battery reminder (app/battery_reminder.py): about two hours before the usual
bedtime, a push when the Watch will not last the night -- honest about an old reading, never
twice an evening, never during a session, switchable, quiet in quiet hours."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest


def _repo():
    from app.db import get_repo
    return get_repo()


def _kv(repo, key, value):
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))
    repo.conn.commit()


def _utc(local_naive: datetime) -> str:
    return local_naive.astimezone(timezone.utc).isoformat()


def _day(h, m=0):
    return datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)


def _reading(repo, pct, at_local: datetime):
    _kv(repo, "wearable_battery:apple_watch",
        {"pct": pct, "ts": _utc(at_local), "source": "apple_watch"})


def _history(repo, pairs):
    _kv(repo, "wearable_battery_history:apple_watch",
        [{"pct": p, "ts": _utc(t)} for p, t in pairs])


@pytest.fixture
def env(auth_client, monkeypatch):
    from app import battery_reminder as br, services
    repo = _repo()
    keys = ("wearable_battery:apple_watch", "wearable_battery_history:apple_watch",
            "battery_reminder_sent", "notification_prefs", "notification_queue",
            "notification_ledger")
    for k in keys:
        repo.conn.execute("DELETE FROM settings_kv WHERE key=?", (k,))
    repo.conn.commit()
    pushes: list = []

    def fake(repo_, title, body, tag, level="active", subscriptions=None):
        pushes.append((title, body, tag, level))
        from app import push_sender
        return push_sender.PushResult(ok=True, sent=1)

    monkeypatch.setattr(services, "_phone_push_now", fake)
    monkeypatch.setattr(services, "_in_session", lambda r: False)
    monkeypatch.setattr(services, "_usual_onset_min", lambda r: 23 * 60)        # bed 23:00
    monkeypatch.setattr(br, "_wake_clock", lambda r: (6, 30))                    # wake 06:30
    try:
        yield br, repo, pushes
    finally:
        for k in keys:
            repo.conn.execute("DELETE FROM settings_kv WHERE key=?", (k,))
        repo.conn.commit()
        repo.close()


# ------------------------------------------------------------------ the arithmetic
def test_projection_uses_the_watchs_own_figures_not_the_armbands(env):
    from app import services
    br = env[0]
    # The armband's measured runtime is its own; the Watch has separate constants.
    assert br.WATCH_NIGHT_DRAIN_PCT_H != 100.0 / services.WEARABLE_FULL_RUNTIME_H
    left = br.project(pct=30, age_h=0.2, hours_to_bed=2.0, sleep_h=7.5, day_rate=None)
    assert left["rate_measured"] is None
    # 30 - 0.2*day - 2*day - 7.5*night, with the documented defaults
    want = 30 - 2.2 * br.WATCH_DAY_DRAIN_PCT_H - 7.5 * br.WATCH_NIGHT_DRAIN_PCT_H
    assert left["at_wake_pct"] == pytest.approx(want, abs=0.6)


def test_a_measured_rate_comes_from_the_watchs_own_declines(env):
    br, repo, _ = env
    t = _day(12)
    _history(repo, [(80, t - timedelta(hours=10)), (60, t - timedelta(hours=5)),
                    (95, t - timedelta(hours=4)),          # a charge: ignored
                    (91, t - timedelta(hours=3))])         # 4 pts in 1 h
    rate = br.measured_rate(repo)
    assert rate is not None and 3.0 <= rate <= 4.5          # the 4 and the 4 %/h declines


def test_no_history_means_no_measured_rate(env):
    br, repo, _ = env
    assert br.measured_rate(repo) is None


# ------------------------------------------------------------------ when it fires
def test_a_low_watch_two_hours_before_bed_gets_one_push_with_figures(env):
    br, repo, pushes = env
    _reading(repo, 30, _day(20, 30))
    assert br.tick(repo, _day(20, 55)) is None              # before 21:00: too early
    out = br.tick(repo, _day(21, 5))
    assert out and len(pushes) == 1
    title, body, tag, level = pushes[0]
    assert tag == "sleepctl-watch-battery" and level == "active"
    assert "30%" in body and "charger" in body.lower()
    assert "06:30" in body
    assert body.count("\n") == 0 and len(body) < 260
    assert br.tick(repo, _day(21, 40)) is None and len(pushes) == 1       # once an evening


def test_a_healthy_watch_is_left_alone(env):
    br, repo, pushes = env
    _reading(repo, 92, _day(20, 30))
    assert br.tick(repo, _day(21, 5)) is None and pushes == []


def test_the_measured_rate_is_named_when_there_is_one(env):
    br, repo, pushes = env
    _history(repo, [(90, _day(8)), (50, _day(18))])          # 4 %/h awake
    _reading(repo, 50, _day(18))
    out = br.tick(repo, _day(21, 5))
    assert out and "4%" in pushes[0][1] and "hour" in pushes[0][1]


def test_an_old_reading_is_called_old_not_guessed(env):
    br, repo, pushes = env
    yday = _day(9) - timedelta(days=1)
    _reading(repo, 22, yday)                                  # ~36 h old, and low
    out = br.tick(repo, _day(21, 5))
    assert out
    body = pushes[0][1]
    assert "haven't heard from your Watch since yesterday" in body
    assert "22%" in body


def test_an_old_but_high_reading_stays_quiet(env):
    br, repo, pushes = env
    _reading(repo, 96, _day(7, 30))                           # 13.5 h old, nearly full
    assert br.tick(repo, _day(21, 5)) is None and pushes == []


def test_no_reading_ever_or_a_long_abandoned_watch_is_quiet(env):
    br, repo, pushes = env
    assert br.tick(repo, _day(21, 5)) is None
    _reading(repo, 5, _day(9) - timedelta(days=9))
    assert br.tick(repo, _day(21, 5)) is None and pushes == []


def test_unknown_bedtime_is_quiet(env, monkeypatch):
    from app import services
    br, repo, pushes = env
    monkeypatch.setattr(services, "_usual_onset_min", lambda r: None)
    _reading(repo, 20, _day(20, 30))
    assert br.tick(repo, _day(21, 5)) is None and pushes == []


def test_not_while_a_session_is_running(env, monkeypatch):
    from app import services
    br, repo, pushes = env
    monkeypatch.setattr(services, "_in_session", lambda r: True)
    _reading(repo, 20, _day(20, 30))
    assert br.tick(repo, _day(21, 5)) is None and pushes == []


def test_bedtime_after_midnight_counts_from_the_evening(env, monkeypatch):
    from app import services
    br, repo, pushes = env
    monkeypatch.setattr(services, "_usual_onset_min", lambda r: 30)       # 00:30
    _reading(repo, 20, _day(21, 0))
    assert br.tick(repo, _day(22, 0)) is None             # window opens 22:30
    assert br.tick(repo, _day(22, 40)) is not None and len(pushes) == 1


def test_its_own_switch_turns_it_off(env):
    br, repo, pushes = env
    _kv(repo, "notification_prefs", {"kinds": {"watch_battery": False}})
    _reading(repo, 20, _day(20, 30))
    br.tick(repo, _day(21, 5))
    assert pushes == []


def test_quiet_hours_keep_it_quiet_and_it_is_not_held_for_morning(env):
    br, repo, pushes = env
    _kv(repo, "notification_prefs", {"quiet": {"enabled": True, "start": "20:30", "end": "23:30"}})
    _reading(repo, 20, _day(20, 0))
    assert br.tick(repo, _day(21, 5)) is None and pushes == []
    q = repo.conn.execute("SELECT value FROM settings_kv WHERE key='notification_queue'").fetchone()
    assert q is None or "watch_battery" not in q[0]


def test_catalog_entry_exists_on_by_default_in_the_bed_group():
    from app import notification_prefs as np
    e = np.BY_KEY["watch_battery"]
    assert e["group"] == "bed" and not e.get("urgent")
    assert np.kind_for("sleepctl-watch-battery")["key"] == "watch_battery"


# ------------------------------------------------------------------ the Watch's own reading is kept
def test_a_watch_battery_report_is_stored_per_source_and_leaves_the_armbands_alone(env):
    from app import services
    br, repo, _ = env
    services.ingest_hr(repo, {"battery_pct": 61, "source": "apple_watch"})
    b = br.watch_battery(repo)
    assert b["pct"] == 61 and b["age_h"] is not None and b["age_h"] < 0.1
    h = services._kv_get_json(repo, "wearable_battery_history:apple_watch")
    assert h and h[-1]["pct"] == 61
    # the armband's history is not fed by the Watch's reading
    armband = services._kv_get_json(repo, "wearable_battery_history") or []
    services.ingest_hr(repo, {"battery_pct": 33, "source": "verity"})
    assert br.watch_battery(repo)["pct"] == 61
    assert (services._kv_get_json(repo, "wearable_battery_history") or [])[-1]["pct"] == 33
    assert len(armband) <= len(services._kv_get_json(repo, "wearable_battery_history"))
