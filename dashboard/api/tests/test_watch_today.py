from datetime import datetime, timedelta, timezone

from app import services
from app.db import get_repo


def test_watch_today_shape(auth_client):
    r = auth_client.get("/watch/today")
    assert r.status_code == 200, r.text
    d = r.json()
    for k in ("generated", "caffeine_mg", "daylight_min", "daylight_goal_min", "drinks"):
        assert k in d


def test_caffeine_cutoff_and_today_totals():
    repo = get_repo()
    now = datetime(2026, 12, 14, 15, 0)
    try:
        repo.conn.execute("DELETE FROM apple_health WHERE metric IN ('dietary_caffeine','time_in_daylight')")
        for h, mg in ((8, 95), (13, 63)):
            ts = now.replace(hour=h).astimezone().astimezone(timezone.utc).isoformat()
            repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                              "VALUES (?, 'dietary_caffeine', ?, '{}', '')", (ts, mg))
        y = (now - timedelta(days=1)).replace(hour=9).astimezone().astimezone(timezone.utc).isoformat()
        repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                          "VALUES (?, 'dietary_caffeine', 200, '{}', '')", (y,))
        repo.conn.commit()
        late = services.watch_today(repo, {"tonight": {"in_bed_by": "00:30"}}, now=now)
        early = services.watch_today(repo, {"tonight": {"in_bed_by": "21:30"}}, now=now)
        assert late["caffeine_mg"] == 158 and late["caffeine_last"] == "13:00"   # not yesterday's
        assert late["caffeine_cutoff"] == "14:00"        # never later than 2 pm
        assert early["caffeine_cutoff"] == "13:30"       # 8 h before a 21:30 bedtime
    finally:
        repo.conn.execute("DELETE FROM apple_health WHERE metric = 'dietary_caffeine'")
        repo.conn.commit()
        repo.close()


def test_alarm_off_endpoint_queues_the_command(auth_client):
    r = auth_client.post("/tonight/alarm-off")
    assert r.status_code == 200, r.text
    repo = get_repo()
    try:
        row = repo.conn.execute("SELECT type FROM commands ORDER BY id DESC LIMIT 1").fetchone()
        assert row[0] == "alarm_off"
    finally:
        repo.close()


def test_morning_endpoint(auth_client):
    r = auth_client.get("/morning")
    assert r.status_code == 200, r.text
    d = r.json()
    assert "readiness" in d
    assert d["readiness"] is None or d["readiness"]["call"] in ("Ready", "Normal day", "Easy day")


def test_calendar_morning_moves_the_plan(monkeypatch, auth_client):
    from sleepctl.adapters.calendar import IcsEvent

    class Src:
        def refresh(self, force=False):
            tomorrow = (datetime.now() + timedelta(days=1)).date()
            return [IcsEvent(start=datetime.combine(tomorrow, datetime.min.time()).replace(hour=7),
                             summary="Early flight")]
    monkeypatch.setattr(services, "_get_ics_source", lambda repo: Src())
    repo = get_repo()
    try:
        cal = services.calendar_morning(repo, now=datetime.now().replace(hour=20),
                                        usual_wake="07:30")
    finally:
        repo.close()
    assert cal["first"] == "07:00" and cal["suggested_wake"] == "05:45"
    assert cal["earlier_than_usual"] and cal["title"] == "Early flight"


def test_experiment_from_template_shows_tonights_arm(auth_client):
    from sleepctl.experiment_templates import template
    for e in auth_client.get("/experiments").json().get("experiments", []):
        if e.get("status") == "active":
            auth_client.post(f"/experiments/{e['id']}/stop")
    spec = template("caffeine_cutoff")
    spec["washout_nights"] = 0
    r = auth_client.post("/experiments", json=spec)
    assert r.status_code == 200, r.text
    eid = r.json()["id"]
    d = auth_client.get("/watch/today").json()
    assert d["experiment"]["arm"] in ("A", "B")
    assert d["caffeine_cutoff"] in ("12:00", "14:00")
    auth_client.post(f"/experiments/{eid}/stop")


def test_experiment_from_template_endpoint(auth_client):
    for e in auth_client.get("/experiments").json().get("experiments", []):
        if e.get("status") == "active":
            auth_client.post(f"/experiments/{e['id']}/stop")
    r = auth_client.post("/experiments/from-template", json={"key": "cooler_middle"})
    assert r.status_code == 200, r.text
    assert auth_client.post("/experiments/from-template",
                            json={"key": "warmer_late"}).status_code == 409
    assert auth_client.post("/experiments/from-template", json={"key": "nope"}).status_code in (409, 422)
    auth_client.post(f"/experiments/{r.json()['id']}/stop")
    assert auth_client.post("/experiments/from-template", json={"key": "nope"}).status_code == 422
