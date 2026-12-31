"""Tonight's check (app/evening_check.py): the five items, when it runs, and its one push."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app import battery_reminder, evening_check, health_snapshot, services

NOW = datetime(2026, 6, 10, 21, 5)
NIGHT = "2026-06-09"


@pytest.fixture()
def repo(tmp_path):
    import sqlite3
    from app import db as app_db
    from sleepctl.insight import synthetic
    from sleepctl.storage.repository import Repository

    r = Repository(str(tmp_path / "evening.db"), check_same_thread=False)
    r.conn.row_factory = sqlite3.Row
    r.conn.executescript(app_db._DASHBOARD_DDL)
    app_db._apply_migrations(r.conn)
    synthetic.tables(r.conn)
    r.conn.commit()
    yield r
    r.close()


@pytest.fixture()
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(services, "_phone_push",
                        lambda repo, title, body, tag, level="active", **kw:
                        sent.append({"title": title, "body": body, "tag": tag}))
    return sent


def _utc(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat()


def _watch(repo, at, pct=90.0):
    repo.conn.execute("INSERT INTO sensor_samples (ts, hr, source) VALUES (?,?,?)",
                      (_utc(at), 60, "apple_watch"))
    battery_reminder._put(repo, battery_reminder.BATTERY_KEY, {"pct": pct, "ts": _utc(at)})


def _phone(repo, at):
    repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) VALUES "
                      "(?,?,?,?,?)", (_utc(at), "heart_rate", 60, "{}", _utc(at)))
    repo.conn.commit()


def _night(repo, hr_share=1.0, n=300):
    t0 = datetime(2026, 6, 9, 23, 0)
    for i in range(n):
        repo.conn.execute("INSERT INTO raw_samples (ts, night_date, controller_state, heart_rate) "
                          "VALUES (?,?,?,?)", ((t0 + timedelta(minutes=i)).isoformat(), NIGHT,
                                               "maintenance", 60 if i < n * hr_share else None))
    repo.conn.commit()


def _bed(repo, alarm=None, state="IDLE", age_s=0, **extra):
    updated = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()
    body = {"device": {"online": True, "has_water": True},
            "wake_alert": {"bed": alarm or {"state": "none", "time": None}}, **extra}
    repo.conn.execute("INSERT OR REPLACE INTO runtime_state (id, updated, state, daemon_alive, "
                      "extra) VALUES (1,?,?,1,?)", (updated, state, json.dumps(body)))
    repo.conn.commit()


def _all_good(repo):
    _night(repo)
    _watch(repo, datetime(2026, 6, 10, 7, 0))
    repo.conn.execute("INSERT INTO actigraphy (ts, pim, source) VALUES (?,?,?)",
                      (_utc(datetime(2026, 6, 10, 1, 0)), 0.1, "apple_watch"))
    _phone(repo, datetime(2026, 6, 10, 8, 0))
    _bed(repo)


def _items(result):
    return {i["key"]: i for i in result["items"]}


# ------------------------------------------------------------------ when it runs
def test_runs_at_nine_or_an_hour_before_bed_never_before_seven(repo, monkeypatch):
    for onset, want in ((None, 21 * 60), (23 * 60, 21 * 60), (30, 21 * 60), (21 * 60, 20 * 60),
                        (19 * 60, 19 * 60)):
        monkeypatch.setattr(services, "_usual_onset_min", lambda r, o=onset: o)
        assert evening_check.start_min(repo) == want, onset


def test_not_before_its_time_and_again_after_ten_minutes(repo, pushes):
    assert evening_check.tick(repo, NOW.replace(hour=20, minute=59)) is None
    assert evening_check.view(repo) == {"checked_at": None, "ok": None, "next": "21:00",
                                        "items": []}
    assert evening_check.tick(repo, NOW) is not None
    assert evening_check.tick(repo, NOW + timedelta(minutes=5)) is None
    assert evening_check.tick(repo, NOW + timedelta(minutes=10)) is not None
    assert evening_check.tick(repo, NOW.replace(day=11, hour=0, minute=30)) is None


# ------------------------------------------------------------------ the items
def test_nothing_known_is_not_a_problem(repo, pushes):
    got = evening_check.tick(repo, NOW)
    assert [i["key"] for i in got["items"]] == ["watch", "heart_rate", "bed", "alarm",
                                                "phone_link"]
    assert {i["state"] for i in got["items"]} == {"unknown"} and got["ok"] is True
    assert pushes == []
    assert datetime.fromisoformat(got["checked_at"]).tzinfo is not None
    assert all(set(i) == {"key", "title", "state", "detail", "fix"} for i in got["items"])


def test_all_good(repo, pushes):
    _all_good(repo)
    got = evening_check.tick(repo, NOW)
    assert [i["state"] for i in got["items"]] == ["ok"] * 5, got["items"]
    assert got["ok"] is True and pushes == []


def test_a_watch_silent_for_days(repo, pushes):
    _all_good(repo)
    repo.conn.execute("DELETE FROM sensor_samples")
    repo.conn.execute("DELETE FROM actigraphy")
    _watch(repo, NOW - timedelta(days=8))
    w = _items(evening_check.tick(repo, NOW))["watch"]
    assert w["state"] == "warn" and "since" in w["detail"] and "charger" in w["fix"]
    assert len(pushes) == 1 and pushes[0]["tag"] == evening_check.TAG
    assert "Watch" in pushes[0]["title"] + pushes[0]["body"].replace("watch", "Watch")


def test_a_night_the_watch_sent_nothing_of(repo, pushes):
    _night(repo)
    _watch(repo, datetime(2026, 6, 10, 18, 0))          # heard today, but not in the night
    w = _items(evening_check.tick(repo, NOW))["watch"]
    assert w["state"] == "warn" and "last night" in w["detail"]


def test_a_low_watch_battery(repo, pushes):
    _all_good(repo)
    battery_reminder._put(repo, battery_reminder.BATTERY_KEY,
                          {"pct": 12, "ts": _utc(NOW - timedelta(hours=1))})
    w = _items(evening_check.tick(repo, NOW))["watch"]
    assert w["state"] == "warn" and "12%" in w["detail"]
    assert len(pushes) == 1


def test_a_low_battery_already_reminded_is_not_pushed_again(repo, pushes):
    _all_good(repo)
    battery_reminder._put(repo, battery_reminder.BATTERY_KEY,
                          {"pct": 12, "ts": _utc(NOW - timedelta(hours=1))})
    battery_reminder._put(repo, battery_reminder.SENT_KV, {"key": "2026-06-10"})
    assert evening_check.tick(repo, NOW)["ok"] is False
    assert pushes == []
    _bed(repo, device={"online": False})                 # something else is wrong: that is said
    evening_check.tick(repo, NOW + timedelta(minutes=10))
    assert len(pushes) == 1 and "offline" in pushes[0]["body"]


def test_heart_rate_that_stopped_in_the_night(repo, pushes):
    _night(repo, hr_share=0.3)
    h = _items(evening_check.tick(repo, NOW))["heart_rate"]
    assert h["state"] == "warn" and "30%" in h["detail"] and "stopped at 00:29" in h["detail"]


@pytest.mark.parametrize("extra,words", [
    ({"device": {"online": False}}, "offline"),
    ({"device": {"online": True, "has_water": False}}, "water"),
    ({"bed_delivery": {"state": "failed"}}, "did not take"),
])
def test_bed_problems_fail(repo, pushes, extra, words):
    _bed(repo, **extra)
    got = evening_check.tick(repo, NOW)
    bed = _items(got)["bed"]
    assert bed["state"] == "fail" and words in bed["detail"] and bed["fix"]
    assert got["ok"] is False and len(pushes) == 1


def test_a_stale_daemon_fails_and_the_alarm_is_not_known(repo, pushes):
    _bed(repo, alarm={"state": "armed", "time": "07:00", "source": "app"}, age_s=3600)
    got = _items(evening_check.tick(repo, NOW))
    assert got["bed"]["state"] == "fail" and got["alarm"]["state"] == "unknown"


@pytest.mark.parametrize("alarm,state,words", [
    ({"state": "armed", "time": "07:00", "source": "app"}, "ok", "wake you at 07:00"),
    ({"state": "none", "time": None}, "ok", "will not wake you"),
    ({"state": "off_tonight", "time": "07:00"}, "ok", "off tonight"),
    ({"state": "still_on", "time": "07:00"}, "fail", "still has it on"),
    ({"state": "unknown", "time": None}, "unknown", "Cannot tell"),
])
def test_alarm_states(repo, pushes, alarm, state, words):
    _bed(repo, alarm=alarm)
    a = _items(evening_check.tick(repo, NOW))["alarm"]
    assert a["state"] == state and words in a["detail"]


def test_an_eight_sleep_app_alarm_is_warned_once_per_time(repo, pushes):
    alarm = {"state": "armed", "time": "07:36", "source": "eight_sleep_app"}
    _bed(repo, alarm=alarm)

    def state(at):
        _bed(repo, alarm=alarm)
        return _items(evening_check.tick(repo, at))["alarm"]["state"]

    assert state(NOW) == "warn"
    assert state(NOW + timedelta(minutes=10)) == "warn"       # the same evening
    assert state(NOW + timedelta(days=1)) == "ok"
    alarm = {**alarm, "time": "06:00"}
    assert state(NOW + timedelta(days=2)) == "warn"


def test_a_phone_not_synced_for_days(repo, pushes):
    _phone(repo, NOW - timedelta(hours=40))
    p = _items(evening_check.tick(repo, NOW))["phone_link"]
    assert p["state"] == "warn" and p["fix"]


# ------------------------------------------------------------------ the one push
def test_one_push_a_night(repo, pushes):
    _bed(repo, device={"online": False})
    evening_check.tick(repo, NOW)
    _bed(repo, device={"online": False})
    evening_check.tick(repo, NOW + timedelta(minutes=30))
    assert len(pushes) == 1
    _bed(repo, device={"online": False})
    evening_check.tick(repo, NOW + timedelta(days=1))
    assert len(pushes) == 2


def test_no_push_while_a_session_runs(repo, pushes):
    _bed(repo, state="maintenance", device={"online": False})
    assert evening_check.tick(repo, NOW)["ok"] is False
    assert pushes == []


def test_no_push_after_the_pre_bed_page(repo, pushes):
    _bed(repo, device={"online": False})
    repo.conn.execute("INSERT INTO events (ts, category, severity, code, message) VALUES "
                      "(?,?,?,?,?)", ("2026-06-10T19:30:00", "alert", "warn",
                                      "prebed_not_ready", "x"))
    evening_check.tick(repo, NOW)
    assert pushes == []


def test_switched_off_means_no_push(repo, pushes):
    from app import notification_prefs
    assert notification_prefs.kind_for(evening_check.TAG)["key"] == "evening_check"
    notification_prefs.update(repo, {"kinds": {"evening_check": False}})
    _bed(repo, device={"online": False})
    evening_check.tick(repo, NOW)
    assert pushes == []


def test_the_public_block_has_states_and_keys_only(repo, pushes):
    assert health_snapshot._evening_check_block(repo) == {"checked_at": None}
    _all_good(repo)
    evening_check.tick(repo, NOW)
    block = health_snapshot._evening_check_block(repo)
    assert set(block) == {"checked_at", "ok", "states"}
    assert block["states"] == dict.fromkeys(
        ["watch", "heart_rate", "bed", "alarm", "phone_link"], "ok")


def test_the_route_needs_a_login_and_answers(client, auth_client):
    r = auth_client.get("/evening-check")
    assert r.status_code == 200 and set(r.json()) == {"checked_at", "ok", "next", "items"}
    client.cookies.clear()
    assert client.get("/evening-check").status_code == 401


def test_the_same_warning_is_not_pushed_every_evening_but_a_failure_is(repo, pushes):
    _all_good(repo)
    repo.conn.execute("DELETE FROM sensor_samples")
    repo.conn.execute("DELETE FROM actigraphy")
    _watch(repo, NOW - timedelta(days=8))                 # the Watch stays on its charger
    items = [evening_check._item("watch", "warn", "Nothing from your Watch.", "Charge it.")]
    sent = [evening_check._push(repo, items, NOW + timedelta(days=d)) for d in range(4)]
    assert sent == [True, False, False, True]
    items = [evening_check._item("bed", "fail", "The bed is offline.", "Check the hub.")]
    assert [evening_check._push(repo, items, NOW + timedelta(days=d)) for d in (4, 5)] == [True] * 2
