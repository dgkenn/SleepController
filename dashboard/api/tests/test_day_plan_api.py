"""GET /day/plan, /day/energy, /day/illness, the /watch/today fold-in, and the daytime illness
push (app/day_features.py). Synthetic data only."""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

from app import day_features, services
from app.db import get_repo

TAG = "dayplan-test"


def _clear(repo):
    repo.conn.execute("DELETE FROM apple_health WHERE extra = ?", (TAG,))
    repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('illness_episode', 'illness_dirty', "
                      "'illness_checked')")
    repo.conn.commit()
    day_features._forget_readiness()


def _put(repo, metric, when: datetime, v):
    ts = when.astimezone().astimezone(timezone.utc).isoformat()
    repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) VALUES "
                      "(?,?,?,?,?) ON CONFLICT(ts, metric) DO UPDATE SET value=excluded.value, "
                      "extra=excluded.extra", (ts, metric, v, TAG, ""))


def _sick(repo, today):
    """28 steady nights, then wrist temperature, resting HR and breathing up together."""
    rnd = random.Random(3)
    for k in range(2, 30):
        night = datetime.combine(today - timedelta(days=k + 1), datetime.min.time())
        _put(repo, "heart_rate_variability", night + timedelta(days=1, hours=3), 50 + rnd.uniform(-4, 4))
        _put(repo, "resting_heart_rate", night + timedelta(days=1, hours=8), 55 + rnd.uniform(-1.5, 1.5))
        _put(repo, "respiratory_rate", night + timedelta(days=1, hours=3), 14 + rnd.uniform(-0.4, 0.4))
        _put(repo, "apple_sleeping_wrist_temperature", night + timedelta(days=1, hours=3),
             35.0 + rnd.uniform(-0.15, 0.15))
    last = datetime.combine(today, datetime.min.time())
    _put(repo, "heart_rate_variability", last + timedelta(hours=3), 49)
    _put(repo, "respiratory_rate", last + timedelta(hours=3), 16.3)
    _put(repo, "apple_sleeping_wrist_temperature", last + timedelta(hours=3), 35.8)
    _put(repo, "resting_heart_rate", last + timedelta(hours=8), 63)
    repo.conn.commit()


def test_day_plan_endpoint_shape(auth_client):
    r = auth_client.get("/day/plan")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["call"] in ("PUSH", "MAINTAIN", "RECOVER")
    assert d["training"]["suggestion"] and d["caffeine_cutoff"]
    assert 1 <= len(d["actions"]) <= 2
    assert d["illness_watch"]["level"] in ("clear", "watch", "likely")


def test_day_energy_endpoint_shape(auth_client):
    r = auth_client.get("/day/energy")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["step_min"] == 15 and len(d["points"]) > 20
    assert all(0 <= p["alertness"] <= 100 for p in d["points"])
    assert d["best_window"] and d["best_window"]["start"] < d["best_window"]["end"]


def test_day_endpoints_need_login(client):
    client.post("/auth/logout")
    for path in ("/day/plan", "/day/energy", "/day/illness"):
        assert client.get(path).status_code == 401, path


def test_energy_overlays_todays_calendar(monkeypatch, auth_client):
    from sleepctl.adapters.calendar import IcsEvent
    today = datetime.now().date()

    class Src:
        def refresh(self, force=False):
            at = datetime.combine(today, datetime.min.time())
            return [IcsEvent(start=at.replace(hour=14), end=at.replace(hour=15),
                             summary="Quarterly review"),
                    IcsEvent(start=at.replace(hour=10), end=at.replace(hour=10, minute=30),
                             summary="Standup"),
                    IcsEvent(start=at + timedelta(days=1, hours=9), summary="Tomorrow")]
    monkeypatch.setattr(services, "_get_ics_source", lambda repo: Src())
    repo = get_repo()
    try:
        now = datetime.combine(today, datetime.min.time()).replace(hour=9)
        e = day_features.energy_view(repo, {"tonight": {"in_bed_by": "23:00", "wake": "07:00"}},
                                     now=now)
    finally:
        repo.close()
    titles = [x["title"] for x in e["events"]]
    assert "Quarterly review" in titles and "Standup" in titles and "Tomorrow" not in titles
    review = next(x for x in e["events"] if x["title"] == "Quarterly review")
    assert review["demanding"] and review["zone"] in ("dip", "steady", "low", "peak")


def test_watch_today_carries_the_day_plan(auth_client):
    r = auth_client.get("/watch/today")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["day_plan"]["call"] in ("PUSH", "MAINTAIN", "RECOVER")
    assert d["day_plan"]["label"] and d["day_plan"]["training_line"]
    assert d["day_plan"]["caffeine_cutoff"] <= "14:00"


def test_sick_vitals_recover_plan_and_one_daytime_push(monkeypatch, auth_client):
    sent = []

    class Res:
        ok = True
    monkeypatch.setattr(services, "_phone_push",
                        lambda repo, title, body, tag, level="active", **k: sent.append((title, body)) or Res())
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    repo = get_repo()
    today = datetime.now().date()
    try:
        _clear(repo)
        _sick(repo, today)
        audit = {"tonight": {"in_bed_by": "22:45", "asleep_by": "23:00", "wake": "07:00"},
                 "debt_h": 1.0}
        noon = datetime.combine(today, datetime.min.time()).replace(hour=12)
        ill = day_features.illness_view(repo, audit, noon)
        assert ill["level"] == "likely" and len(ill["signals"]) >= 2
        assert ill["tonight"]["target_bed"] == "22:00" and ill["tonight"]["comfort"] == "warmer"
        plan = day_features.day_plan_view(repo, audit, noon)
        assert plan["call"] == "RECOVER" and plan["illness"]
        assert plan["bedtime"]["target"] == "22:00" and "warmer" in plan["tonight_comfort"]
        # a vitals upload marks the check; the background tick runs it once the burst settles
        assert day_features.mark_vitals_synced(repo, "resting_heart_rate", 1)
        assert not day_features.mark_vitals_synced(repo, "steps", 5)
        # The mark carries the wall clock. Put it at 09:00 of the same `today` the vitals were
        # written for, so both ticks are at fixed times of that day: "now + 2 minutes" was
        # already tomorrow in the last two minutes before midnight, and tomorrow has no vitals.
        marked = noon.replace(hour=9)
        assert services._kv_json(repo, day_features.ILLNESS_DIRTY_KV, None)
        services._kv_put(repo, day_features.ILLNESS_DIRTY_KV, marked.isoformat())
        assert day_features.illness_tick(repo, marked + timedelta(seconds=5)) is None   # not settled
        out = day_features.illness_tick(repo, marked + timedelta(minutes=2))
        assert out is not None and out["new_episode"]
        out2 = day_features.illness_check(repo, noon, audit=audit)
        st = services._kv_json(repo, "illness_episode", None)
        assert st and st["start"] == today.isoformat()
        # exactly one push for the episode, however many checks run
        day_features.illness_check(repo, noon + timedelta(hours=1), audit=audit)
        day_features.illness_check(repo, noon + timedelta(hours=2), audit=audit)
        assert len(sent) == 1, sent
        assert sent[0][0] == "Ease off today, early night"
        assert out2["pushed"] or out["pushed"]
    finally:
        _clear(repo)
        repo.close()


def test_no_push_at_night_or_in_a_session(monkeypatch, auth_client):
    sent = []
    monkeypatch.setattr(services, "_phone_push", lambda *a, **k: sent.append(a))
    repo = get_repo()
    today = datetime.now().date()
    try:
        _clear(repo)
        _sick(repo, today)
        night = datetime.combine(today, datetime.min.time()).replace(hour=22, minute=30)
        monkeypatch.setattr(services, "_in_session", lambda repo: False)
        assert not day_features.illness_check(repo, night)["pushed"]
        monkeypatch.setattr(services, "_in_session", lambda repo: True)
        day = night.replace(hour=11)
        assert not day_features.illness_check(repo, day)["pushed"]
        assert sent == []
    finally:
        _clear(repo)
        repo.close()


def test_shortcut_upload_of_a_vital_marks_the_check(auth_client):
    repo = get_repo()
    try:
        _clear(repo)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        r = auth_client.post("/apple/shortcut", json={
            "kind": "resting_heart_rate", "start": [now.isoformat()], "value": ["56"],
            "source": ["Watch"]})
        assert r.status_code == 200, r.text
        assert services._kv_json(repo, "illness_dirty", None)
    finally:
        repo.conn.execute("DELETE FROM apple_health WHERE metric = 'resting_heart_rate' AND ts = ?",
                          (now.isoformat(),))
        _clear(repo)
        repo.close()
