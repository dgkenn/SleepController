"""Night sensors over the API (docs/NIGHT_SENSORS.md): the Watch's heart rate + motion batches,
the nightstand phone's events, the extra Health kinds, and the sensed disruptor factors."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

_ACC = {"pim": 7.5, "zcm": 12, "mad": 0.075, "std": 0.09, "pmax": 0.4, "n": 100, "fs": 50}


def test_watch_batch_feeds_heart_rate_and_actigraphy(auth_client):
    from app.db import get_repo
    repo = get_repo()
    repo.conn.execute("DELETE FROM actigraphy")
    repo.conn.commit()
    repo.close()
    body = {"samples": [{"hr": 58, "acc": _ACC}, {"hr": 57, "acc": {**_ACC, "pim": 0.4}},
                        {"acc": _ACC}, {"hr": "x"}],
            "battery_pct": 71}
    r = auth_client.post("/watch/ingest", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["ingested"] == 3 and out["skipped"] == 1
    repo = get_repo()
    rows = repo.conn.execute("SELECT pim, source FROM actigraphy ORDER BY rowid").fetchall()
    repo.close()
    assert [round(x["pim"], 2) for x in rows] == [7.5, 0.4, 7.5]
    assert {x["source"] for x in rows} == {"apple_watch"}


def test_watch_batch_is_bounded_and_strict(auth_client):
    assert auth_client.post("/watch/ingest", json={"samples": [{"hr": 60}] * 500}).status_code == 422
    assert auth_client.post("/watch/ingest", json={"samples": ["junk"]}).status_code == 422


def test_nightstand_events_are_stored(auth_client):
    from app.db import get_repo
    now = time.time()
    r = auth_client.post("/nightstand/ingest", json={"events": [
        {"t": now - 120, "kind": "snore", "conf": 0.8},
        {"t": now - 60, "kind": "noise_spike", "value": -14.0},
        {"t": now - 5, "kind": "pickup"},
        {"t": now, "kind": "recording"}]})
    assert r.status_code == 200, r.text
    assert r.json()["stored"] == 3 and r.json()["skipped"] == 1
    repo = get_repo()
    kinds = {k for (k,) in repo.conn.execute("SELECT kind FROM night_events WHERE ts >= ?", (
        datetime.fromtimestamp(now - 200, tz=timezone.utc).isoformat(),))}
    repo.close()
    assert {"snore", "noise_spike", "pickup"} <= kinds


def test_new_health_kinds_are_accepted(auth_client):
    day = datetime.now(timezone.utc).replace(microsecond=0)
    for kind, value in (("daylight", "42"), ("caffeine", "95"), ("alcohol", "2"),
                        ("steps", "8123"), ("noise", "48")):
        r = auth_client.post("/apple/shortcut", json={
            "kind": kind, "start": [day.isoformat()], "value": [value], "source": ["test"]})
        assert r.status_code == 200 and r.json().get("ok") is not False, (kind, r.text)


def test_sensed_factors_reach_the_disruptor_analysis():
    import sqlite3
    from sleepctl.learning import disruptors, night_events
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")
    night = datetime(2026, 12, 10, 23, 30).astimezone()
    night_events.record(c, [{"t": (night + timedelta(minutes=i)).timestamp(), "kind": "snore"}
                            for i in range(25)]
                        + [{"t": (night + timedelta(hours=2, minutes=i)).timestamp(),
                            "kind": "noise_spike"} for i in range(4)],
                        now=night + timedelta(hours=8))
    caff = datetime(2026, 12, 10, 16, 0).astimezone().astimezone(timezone.utc)
    c.execute("INSERT INTO apple_health VALUES (?, 'dietary_caffeine', 95, '{}', '')",
              (caff.isoformat(),))
    rows = [{"date": "2026-12-10", "caffeine": None, "alcohol": None},
            {"date": "2026-12-09", "caffeine": 1, "alcohol": None}]
    disruptors._sensed(c, rows)
    assert rows[0]["snoring"] == 1 and rows[0]["noisy"] == 1
    assert rows[0]["caffeine"] == 1                 # from Health, the chip was blank
    assert rows[1]["snoring"] is None               # the phone heard nothing that night
    assert rows[1]["caffeine"] == 1                 # a tapped chip wins


def test_mood_and_evening_workouts_reach_the_disruptor_analysis():
    import sqlite3
    from sleepctl.learning import disruptors
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")

    def put(dt, metric, v):
        c.execute("INSERT INTO apple_health VALUES (?, ?, ?, '{}', '')",
                  (dt.astimezone().astimezone(timezone.utc).isoformat(), metric, v))
    put(datetime(2026, 12, 10, 20, 0), "workout_minutes", 45)      # evening run
    put(datetime(2026, 12, 9, 7, 0), "workout_minutes", 30)        # morning: not late
    put(datetime(2026, 12, 10, 9, 0), "state_of_mind", -0.6)
    put(datetime(2026, 12, 10, 18, 0), "state_of_mind", -0.2)
    put(datetime(2026, 12, 9, 12, 0), "state_of_mind", 0.5)
    rows = [{"date": "2026-12-10"}, {"date": "2026-12-09"}, {"date": "2026-12-08"}]
    disruptors._sensed(c, rows)
    assert [r["late_workout"] for r in rows] == [1, 0, 0]
    assert [r["low_mood"] for r in rows] == [1, 0, None]


def test_mood_and_workout_kinds_are_accepted(auth_client):
    r = auth_client.post("/apple/shortcut", json={
        "kind": "mood", "starts": ["2026-12-10T09:00:00-05:00"], "values": ["-0.4"]})
    assert r.status_code == 200, r.text
    r = auth_client.post("/apple/shortcut", json={
        "kind": "workout", "starts": ["2026-12-10T19:30:00-05:00"], "values": ["50"]})
    assert r.status_code == 200, r.text


# ------------------------------------------- 2026-12-14: the Watch's "Why are you awake?"
def test_awake_from_the_watch_is_a_declared_marker_and_a_daemon_command(auth_client):
    import json as _json
    from app.db import get_repo
    r = auth_client.post("/night/awake", json={"reason": "bathroom"})
    assert r.status_code == 200, r.text
    repo = get_repo()
    ev = repo.conn.execute("SELECT data FROM events WHERE code='marker_vs_stage' "
                           "ORDER BY id DESC LIMIT 1").fetchone()
    cmd = repo.conn.execute("SELECT type, payload FROM commands ORDER BY id DESC LIMIT 1").fetchone()
    repo.close()
    data = _json.loads(ev["data"])
    assert data["declared_awake"] is True and data["reason"] == "bathroom" and data["kind"] == "watch_awake"
    assert cmd["type"] == "declared_awake" and _json.loads(cmd["payload"])["reason"] == "bathroom"


def test_an_unknown_reason_is_recorded_as_unexplained(auth_client):
    import json as _json
    from app.db import get_repo
    auth_client.post("/night/awake", json={"reason": "dragons"})
    repo = get_repo()
    cmd = repo.conn.execute("SELECT payload FROM commands ORDER BY id DESC LIMIT 1").fetchone()
    repo.close()
    assert _json.loads(cmd["payload"])["reason"] == "unexplained"


def test_the_watch_batch_reply_carries_the_alarm(auth_client):
    out = auth_client.post("/watch/ingest", json={"samples": [{"hr": 60}]}).json()
    assert "alarm" in out           # None when no daemon has published; the dict otherwise


def test_status_says_whether_the_watch_stream_is_live(auth_client):
    """The phone and the Watch start the Watch's stream when a night runs without it."""
    r = auth_client.post("/watch/ingest", json={"samples": [{"hr": 58, "acc": _ACC}]})
    assert r.status_code == 200, r.text
    ws = auth_client.get("/status").json().get("watch_stream")
    assert ws and ws["live"] is True and ws["age_s"] is not None and ws["age_s"] < 60


def test_a_still_sleeping_watch_wearer_is_not_called_not_worn(auth_client):
    """The Watch carries no beat intervals: 'no RR + still' must not blank its heart rate."""
    from app import services
    from app.db import get_repo
    repo = get_repo()
    try:
        assert services._ppi_expected(repo, "apple_watch") is False
    finally:
        repo.close()


def test_a_verity_on_its_charger_does_not_mark_the_watch_off(auth_client):
    from app import bridge, services
    from app.db import get_repo
    repo = get_repo()
    try:
        services._record_wearable_link(repo, "charging", [], source="verity")
        off = bridge.read_wearable_off_arm(repo.conn)
        assert off and off["source"] == "verity"
    finally:
        repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'wearable_link%'")
        repo.conn.commit()
        repo.close()
    still = {**_ACC, "pim": 0.2}
    r = auth_client.post("/watch/ingest", json={"samples": [{"hr": 52, "acc": still}]})
    assert r.status_code == 200, r.text
    repo = get_repo()
    try:
        row = repo.conn.execute("SELECT hr, not_worn FROM sensor_samples WHERE source = 'apple_watch' "
                                "ORDER BY ts DESC LIMIT 1").fetchone()
    finally:
        repo.close()
    assert row["hr"] == 52 and not row["not_worn"]


def test_watch_windows_keep_the_time_they_were_measured(auth_client):
    from app.db import get_repo
    t = time.time() - 600
    r = auth_client.post("/watch/ingest", json={"samples": [{"hr": 51, "acc": _ACC, "t": t}]})
    assert r.status_code == 200, r.text
    repo = get_repo()
    try:
        ts = repo.conn.execute("SELECT ts FROM sensor_samples WHERE source = 'apple_watch' AND hr = 51 "
                               "ORDER BY id DESC LIMIT 1").fetchone()[0]
    finally:
        repo.close()
    assert abs(datetime.fromisoformat(ts).timestamp() - t) < 2


def test_a_tap_on_the_phone_is_recorded_as_the_phone(auth_client):
    import json
    from app.db import get_repo
    assert auth_client.post("/night/awake", json={"reason": "unexplained",
                                                  "source": "phone"}).status_code == 200
    repo = get_repo()
    try:
        row = repo.conn.execute("SELECT message, data FROM events WHERE code='marker_vs_stage' "
                                "ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        repo.close()
    assert "phone" in row[0] and json.loads(row[1])["kind"] == "phone_awake"
    assert auth_client.post("/night/awake", json={"source": "toaster"}).status_code == 422
