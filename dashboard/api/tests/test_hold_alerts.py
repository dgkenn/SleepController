"""A temperature you set that is not taken, not reached or not kept: one push, in plain words."""
from datetime import datetime, timedelta, timezone

from test_app_hold_daemon import World

from app import services


def _problem(w):
    return (w.d._app_hold or {}).get("problem")


def test_reached_and_held_raises_nothing(monkeypatch):
    w = World(monkeypatch)
    w.tap(20)
    w.run(20 * 60)
    assert _problem(w) is None and w.d._app_hold["reached_at"] is not None


def test_not_reached_in_its_time_is_a_problem(monkeypatch):
    w = World(monkeypatch)
    real = w.bed.frame

    def stuck():                      # the bed accepts the level; the water never gets there
        f = real()
        f.device_level = -20
        return f
    w.bed.frame = stuck
    w.d._read_frame = stuck
    w.tap(20)
    w.run(5 * 60)
    assert _problem(w) is None                 # still within its time
    w.run(40 * 60)
    assert _problem(w) == "slow"


def test_drifting_for_ten_minutes_is_a_problem_and_a_blip_is_not(monkeypatch):
    w = World(monkeypatch)
    level = {"v": None}
    real = w.bed.frame

    def frame():
        f = real()
        if level["v"] is not None:
            f.device_level = level["v"]
        return f
    w.d._read_frame = frame
    lv = w.tap(20)
    w.run(10 * 60)
    level["v"] = lv - 12
    w.run(3 * 60)
    level["v"] = None
    w.run(10 * 60)
    assert _problem(w) is None
    level["v"] = lv - 7                         # the water's own overshoot (2026-12-23): fine
    w.run(20 * 60)
    assert _problem(w) is None
    level["v"] = lv - 12
    w.run(12 * 60)
    assert _problem(w) == "drift"


def test_the_start_and_end_of_a_hold_are_on_record(monkeypatch):
    w = World(monkeypatch)
    w.tap(20)
    w.run(62 * 60)
    assert "app_hold_start" in w.d.events_seen and "app_hold_end" in w.d.events_seen


# ------------------------------------------------------------------ the one push
def _rt(monkeypatch, hold):
    rt = {"extra": {"live": True, "dry_run": False, "power_on": True, "app_hold": hold,
                    "device": {"online": True}, "bed_delivery": {"state": "failed"}},
          "updated": datetime.now(timezone.utc).isoformat()}
    monkeypatch.setattr(services.bridge, "read_runtime_state", lambda *a, **k: rt)
    monkeypatch.setattr(services, "_in_night_window", lambda now: False)
    sent = []
    monkeypatch.setattr(services, "_phone_push",
                        lambda repo, title, body, **kw: sent.append((title, body, kw["tag"])))
    return rt, sent


def test_one_push_per_hold(monkeypatch):
    from app.db import get_repo
    repo = get_repo()
    repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'night_failure%'")
    repo.conn.commit()
    hold = {"at": "2026-01-01T22:00:00-05:00", "target_f": 68.0, "state": "on",
            "problem": None, "bed_f": 72.4}
    rt, sent = _rt(monkeypatch, hold)
    services.check_and_alert_failures(repo)
    assert sent == []                               # the hold speaks for itself, when it must
    hold["problem"] = "drift"
    services.check_and_alert_failures(repo)
    services.check_and_alert_failures(repo)
    assert len(sent) == 1
    title, body, tag = sent[0]
    assert tag.startswith("sleepctl-night-") and "68" in body and "Eight Sleep app" in body
    from app import notification_prefs
    assert notification_prefs.kind_for(tag, "time-sensitive")["key"] == "night_failure"
    hold["problem"] = "not_taken"                   # the same hold: not said again
    services.check_and_alert_failures(repo)
    assert len(sent) == 1
    hold.update(at="2026-01-01T23:30:00-05:00", problem="not_taken", state="not_following")
    services.check_and_alert_failures(repo)
    assert len(sent) == 2
    said = [e for e in repo.recent_events(limit=20, category="alert")
            if e["code"] == "bed_temp_alert"]
    assert len(said) >= 2 and said[0]["data"]["kind"] == "not_taken"
    repo.close()


def test_a_bed_that_did_not_switch_off_is_pushed_once_by_day_with_the_power_off(monkeypatch):
    from app.db import get_repo
    repo = get_repo()
    repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'night_failure%'")
    repo.conn.commit()
    rt, sent = _rt(monkeypatch, None)
    since = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    rt["extra"].update(power_on=False, bed_delivery=None, app_hold=None,
                       off_pending={"kind": "power_off", "since": since})
    services.check_and_alert_failures(repo)
    services.check_and_alert_failures(repo)
    assert [t for t, _, _ in sent] == ["Your bed is still on"]
    repo.close()
