"""Full-night coverage of the signals that feed live staging (fix #5, 2026-12-15: the Watch
streamed only 01:37-06:28 of a 23:00-07:21 night):

* the Watch's own "off the wrist" (``worn: false`` per window) keeps a Watch lying on the
  nightstand from reading as a sleeper lying deeply still -- without ending the night;
* the nightstand phone's sonar takes over whenever the Watch isn't covering the night;
* the night export and the morning say how many minutes each covered, and where the gaps were.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

_STILL = {"pim": 0.2, "zcm": 0, "mad": 0.002, "std": 0.003, "pmax": 0.01, "n": 100, "fs": 50}


def _reset_watch(repo):
    for sql in ("DELETE FROM settings_kv WHERE key LIKE 'wearable_link%'",
                "DELETE FROM sensor_samples WHERE source = 'apple_watch'",
                "DELETE FROM actigraphy WHERE source = 'apple_watch'",
                "DELETE FROM signal_chunks"):
        try:
            repo.conn.execute(sql)
        except Exception:
            pass
    repo.conn.commit()


def _set_state(state):
    from app import bridge
    from app.db import get_repo
    repo = get_repo()
    try:
        bridge.write_runtime_state(repo.conn, {"state": state})
    finally:
        repo.close()


def test_a_watch_off_the_wrist_is_not_worn_and_its_stillness_is_not_stored(auth_client):
    from app import bridge
    from app.db import get_repo
    repo = get_repo()
    _reset_watch(repo)
    repo.close()
    t = time.time()
    r = auth_client.post("/watch/ingest", json={"samples": [
        {"acc": _STILL, "t": t - 4, "worn": False},
        {"hr": 61, "acc": _STILL, "t": t - 2, "worn": False},     # a stale HR: not the sleeper's
    ]})
    assert r.status_code == 200, r.text
    assert r.json()["ingested"] == 2
    repo = get_repo()
    try:
        n_acc = repo.conn.execute("SELECT COUNT(*) FROM actigraphy WHERE source = 'apple_watch'"
                                  ).fetchone()[0]
        rows = repo.conn.execute("SELECT hr, not_worn FROM sensor_samples WHERE source = "
                                 "'apple_watch'").fetchall()
        mine = bridge.read_wearable_off_arm(repo.conn, source="apple_watch")
        shared = bridge.read_wearable_off_arm(repo.conn)
    finally:
        repo.close()
    assert n_acc == 0                              # no flat "stillness" for the stager
    assert rows and all(x["not_worn"] == 1 and x["hr"] is None for x in rows)
    assert mine and mine["state"] == "off_arm"
    # the shared record the daemon ends a session on is untouched: a Watch on its charger at
    # bedtime (the phone relaunches the app) must not end the night
    assert shared is None
    ws = auth_client.get("/status").json()["watch_stream"]
    assert ws["worn"] is False and ws["live"] is False


def test_the_watch_back_on_the_wrist_is_live_again(auth_client):
    from app import bridge
    from app.db import get_repo
    repo = get_repo()
    _reset_watch(repo)
    repo.close()
    auth_client.post("/watch/ingest", json={"samples": [{"acc": _STILL, "worn": False}]})
    r = auth_client.post("/watch/ingest", json={"samples": [
        {"hr": 54, "acc": {**_STILL, "pim": 1.2}, "t": time.time(), "worn": True}]})
    assert r.status_code == 200, r.text
    repo = get_repo()
    try:
        row = repo.conn.execute("SELECT hr, not_worn FROM sensor_samples WHERE source = "
                                "'apple_watch' ORDER BY id DESC LIMIT 1").fetchone()
        n_acc = repo.conn.execute("SELECT COUNT(*) FROM actigraphy WHERE source = 'apple_watch'"
                                  ).fetchone()[0]
        mine = bridge.read_wearable_off_arm(repo.conn, source="apple_watch")
    finally:
        repo.close()
    assert row["hr"] == 54 and not row["not_worn"]
    assert n_acc == 1 and mine is None
    ws = auth_client.get("/status").json()["watch_stream"]
    assert ws["live"] is True and ws["worn"] is True


def test_older_watch_builds_without_the_flag_are_unchanged(auth_client):
    from app.db import get_repo
    repo = get_repo()
    _reset_watch(repo)
    repo.close()
    r = auth_client.post("/watch/ingest", json={"samples": [{"hr": 50, "acc": _STILL}]})
    assert r.json()["ingested"] == 1
    ws = auth_client.get("/status").json()["watch_stream"]
    assert ws["live"] is True and ws["worn"] is True
    # a window with nothing but the flag is not data
    assert auth_client.post("/watch/ingest",
                            json={"samples": [{"worn": True}]}).json()["skipped"] == 1


def test_the_phone_sonar_covers_a_night_the_watch_does_not(auth_client):
    from app.db import get_repo
    repo = get_repo()
    _reset_watch(repo)
    repo.close()
    try:
        _set_state("maintenance")
        # no Watch at all tonight: the phone's sonar runs
        assert auth_client.post("/nightstand/ingest", json={"events": []}).json()["sonar"] is True
        # the Watch on the wrist, its wrist motion arriving: the sonar stands down
        now = time.time()
        auth_client.post("/watch/ingest", json={"samples": [
            {"hr": 55, "acc": _STILL, "t": now, "worn": True}]})
        lf = {"kind": "wrist_acc_lf", "t0": now - 60, "rate_hz": 5, "channels": 3,
              "values": [0.1, -0.2, -0.97] * 300, "source": "watch"}
        assert auth_client.post("/signals/ingest", json={"chunks": [lf]}).json()["stored"] == 1
        assert auth_client.post("/nightstand/ingest", json={"events": []}).json()["sonar"] is False
        # taken off: the phone takes over again at once
        auth_client.post("/watch/ingest", json={"samples": [{"acc": _STILL, "worn": False}]})
        assert auth_client.post("/nightstand/ingest", json={"events": []}).json()["sonar"] is True
        # the phone's sonar chunks land where the live breathing reads them
        sonar = {"kind": "sonar", "t0": now - 30, "rate_hz": 10, "channels": 2,
                 "values": [0.3, 0.2] * 300, "source": "iphone"}
        assert auth_client.post("/signals/ingest", json={"chunks": [sonar]}).json()["stored"] == 1
        from sleepctl.learning import biosignals
        repo = get_repo()
        try:
            assert biosignals.chunks(repo.conn, "sonar", now - 60, now)
        finally:
            repo.close()
    finally:
        _set_state("IDLE")
        repo = get_repo()
        _reset_watch(repo)
        repo.close()


def test_coverage_counts_watch_phone_and_neither_minutes(tmp_path):
    import sqlite3
    from app import db as app_db
    from app import night_coverage as nc
    from sleepctl.learning import biosignals, night_events
    from sleepctl.storage.repository import Repository

    r = Repository(str(tmp_path / "cov.db"), check_same_thread=False)
    r.conn.row_factory = sqlite3.Row
    r.conn.executescript(app_db._DASHBOARD_DDL)
    app_db._apply_migrations(r.conn)
    biosignals.ensure_schema(r.conn)
    night_events.ensure_schema(r.conn)
    c = r.conn
    lo = datetime(2026, 12, 14, 23, 0)                    # naive local, like raw_samples.ts
    hi = lo + timedelta(hours=2)
    for k in range(0, 121, 5):
        c.execute("INSERT INTO raw_samples (ts, night_date, controller_state) VALUES (?,?,?)",
                  ((lo + timedelta(minutes=k)).isoformat(), "2026-12-14", "maintenance"))

    def utc(m):          # minute m of the night as a UTC ISO stamp
        return (lo + timedelta(minutes=m, seconds=20)).astimezone(timezone.utc).isoformat()

    # Watch worn for the second hour (minutes 60..119), off the wrist 50..59
    for m in range(60, 120):
        c.execute("INSERT INTO actigraphy (ts, pim, source) VALUES (?,?,?)", (utc(m), 1.0,
                                                                            "apple_watch"))
    for m in range(50, 60):
        c.execute("INSERT INTO sensor_samples (ts, source, not_worn) VALUES (?,?,1)",
                  (utc(m), "apple_watch"))
    # the phone's sonar for minutes 0..39 (one 40-min chunk at 10 Hz, I/Q)
    t0 = lo.timestamp()
    c.execute("INSERT INTO signal_chunks (t0, kind, source, rate_hz, channels, n, data) "
              "VALUES (?,?,?,?,?,?,?)", (t0, "sonar", "iphone", 10.0, 2, 2 * 10 * 60 * 40, "[]"))
    c.commit()
    cov = nc.for_night(c, "2026-12-14")
    r.close()
    assert cov["total_min"] == 121
    assert cov["watch_min"] == 60
    assert cov["sonar_min"] == 41 and cov["phone_only_min"] == 41
    assert cov["watch_off_wrist_min"] == 10
    assert cov["neither_min"] == 121 - 60 - 41
    assert cov["gaps"][0]["from"] == "23:00" and cov["gaps"][0]["to"] == "00:00"
    line = nc.sentence(cov)
    assert line and "Watch measured 1.0 h of the 2.0 h night" in line and "off the wrist" in line


def test_night_export_and_morning_carry_the_coverage(auth_client, tmp_path):
    import sqlite3
    from app import db as app_db
    from app import night_export
    from sleepctl.storage.repository import Repository

    r = Repository(str(tmp_path / "exp.db"), check_same_thread=False)
    r.conn.row_factory = sqlite3.Row
    r.conn.executescript(app_db._DASHBOARD_DDL)
    app_db._apply_migrations(r.conn)
    lo = datetime(2026, 12, 14, 23, 0)
    for k in range(0, 61, 5):
        r.conn.execute("INSERT INTO raw_samples (ts, night_date, controller_state) VALUES (?,?,?)",
                       ((lo + timedelta(minutes=k)).isoformat(), "2026-12-14", "maintenance"))
    r.conn.commit()
    out = night_export.build_night_export(r, "2026-12-14")
    r.close()
    cov = out.get("signal_coverage")
    assert cov and cov["total_min"] == 61 and cov["neither_min"] == 61, out.get(
        "signal_coverage_error")
    m = auth_client.get("/morning")
    assert m.status_code == 200 and "coverage" in m.json()
