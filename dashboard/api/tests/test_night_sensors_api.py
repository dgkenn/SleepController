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
