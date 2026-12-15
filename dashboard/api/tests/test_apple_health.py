"""Apple Watch data pushed by Health Auto Export: parsed, stored idempotently, never published."""
import json

from app import apple_health, health_snapshot


def _payload():
    return {"data": {"metrics": [
        {"name": "heart_rate", "units": "count/min", "data": [
            {"date": "2026-11-21 03:14:00 -0500", "Min": 52, "Avg": 55, "Max": 58,
             "source": "Watch"},
            {"date": "2026-11-21 03:19:00 -0500", "qty": 54}]},
        {"name": "heart_rate_variability", "units": "ms", "data": [
            {"date": "2026-11-21 03:20:00 -0500", "qty": 61.5}]},
        {"name": "active_energy", "data": [{"date": "2026-11-21 03:20:00 -0500", "qty": 3}]},
        {"name": "sleep_analysis", "data": [
            {"startDate": "2026-11-21 00:10:00 -0500", "endDate": "2026-11-21 00:40:00 -0500",
             "value": "Core", "source": "Watch"},
            {"startDate": "2026-11-21 00:40:00 -0500", "endDate": "2026-11-21 01:20:00 -0500",
             "value": "Deep"},
            {"date": "2026-11-21 07:00:00 -0500", "sleepStart": "2026-11-21 00:10:00 -0500",
             "sleepEnd": "2026-11-21 07:00:00 -0500", "core": 3.9, "deep": 1.1, "rem": 1.5,
             "awake": 0.3, "totalSleep": 6.5}]}]}}


def test_metrics_and_sleep_are_stored(auth_client):
    client = auth_client
    r = client.post("/apple/health", json=_payload())
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["stored"]["heart_rate"] == 2 and out["stored"]["heart_rate_variability"] == 1
    assert out["sleep_segments"] == 2 and out["stored"]["sleep_totals"] == 5
    assert "active_energy" in out["ignored_metrics"]   # steps are kept since 2026-12-13


def test_a_resent_window_does_not_duplicate(auth_client):
    client = auth_client
    from app.db import get_repo
    client.post("/apple/health", json=_payload())
    client.post("/apple/health", json=_payload())
    conn = get_repo().conn
    assert conn.execute("SELECT COUNT(*) FROM apple_health WHERE metric='heart_rate'").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM health_sleep").fetchone()[0] == 2


def test_times_are_stored_in_utc():
    assert apple_health.parse_ts("2026-11-21 03:14:00 -0500") == "2026-11-21T08:14:00+00:00"
    assert apple_health.parse_ts("2026-11-21T03:14:00") is None   # no offset: unplaceable


def test_night_stages_returns_the_reference_hypnogram(auth_client):
    client = auth_client
    from app.db import get_repo
    client.post("/apple/health", json=_payload())
    segs = apple_health.night_stages(get_repo().conn, "2026-11-21T05:00:00+00:00",
                                     "2026-11-21T12:00:00+00:00")
    assert [s["stage"] for s in segs] == ["core", "deep"]


def test_a_payload_without_metrics_is_refused_cleanly(auth_client):
    client = auth_client
    assert client.post("/apple/health", json={"hello": 1}).json()["ok"] is False


def test_the_health_snapshot_carries_counts_but_no_values(auth_client):
    from app.db import get_repo
    client, repo = auth_client, get_repo()
    client.post("/apple/health", json=_payload())
    block = health_snapshot._apple_health_block(repo)
    assert block["sleep_nights_7d"] >= 1 and block["points_7d"]["heart_rate"] >= 2
    # counts and times only: no reading's value anywhere (61.5 is the HRV reading; the heart
    # rate 55 is not checked as a substring, since a timestamp can contain it)
    assert "61.5" not in json.dumps(block)
    assert set(block) == {"last_received", "points_7d", "sleep_segments_7d", "sleep_nights_7d",
                          "sleep_sources_7d", "recent_uploads", "drop_folders_found", "export_import"}
    assert all(isinstance(v, int) for v in block["points_7d"].values())


def test_it_needs_no_login_on_the_box_by_default(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.delenv("SLEEPCTL_NO_LOGIN", raising=False)
    assert TestClient(app).post("/apple/health", json=_payload()).status_code == 200


def test_new_sleep_stages_start_the_morning_comparison(auth_client, monkeypatch):
    calls = []
    monkeypatch.setattr(apple_health, "kick_consensus", lambda force=False: calls.append(1) or "started")
    out = auth_client.post("/apple/health", json=_payload()).json()
    assert out["consensus"] == "started" and calls


def test_heart_rate_alone_does_not(auth_client, monkeypatch):
    calls = []
    monkeypatch.setattr(apple_health, "kick_consensus", lambda force=False: calls.append(1) or "started")
    p = {"data": {"metrics": [_payload()["data"]["metrics"][0]]}}
    assert "consensus" not in auth_client.post("/apple/health", json=p).json() and not calls


def test_the_comparison_endpoints(auth_client):
    import time
    r = auth_client.post("/staging/consensus/run")
    assert r.status_code == 200, r.text
    assert r.json()["status"] in ("started", "already running")
    deadline = time.monotonic() + 60          # it runs in the background: let it finish
    while apple_health._consensus_lock.locked() and time.monotonic() < deadline:
        time.sleep(0.05)
    got = auth_client.get("/staging/consensus").json()
    assert "report" in got and "calibration" in got


def test_the_personal_stager_endpoint(auth_client):
    r = auth_client.get("/staging/personal")
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"]["enabled"] in (False, True) and "reason" in got["status"]
    assert got["features"] > 100 and any(s["signal"] == "Apple's sleep stages" for s in got["signals"])


def test_bevel_and_apple_segments_are_kept_apart(auth_client):
    from app.db import get_repo
    seg = {"startDate": "2026-11-22 01:00:00 -0500", "endDate": "2026-11-22 01:30:00 -0500",
           "value": "REM"}
    p = {"data": {"metrics": [{"name": "sleep_analysis", "data": [
        dict(seg, source="Apple Watch"), dict(seg, source="Bevel")]}]}}
    auth_client.post("/apple/health", json=p)
    n = get_repo().conn.execute("SELECT COUNT(*) FROM health_sleep WHERE start = ?",
                                ("2026-11-22T06:00:00+00:00",)).fetchone()[0]
    assert n == 2


def test_stages_uploaded_before_the_upgrade_are_carried_over(tmp_path):
    import sqlite3
    from app import db
    path = str(tmp_path / "old.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE apple_sleep (start TEXT NOT NULL, end TEXT NOT NULL, stage TEXT NOT"
              " NULL, source TEXT, received TEXT NOT NULL, PRIMARY KEY (start, end, stage))")
    c.execute("INSERT INTO apple_sleep VALUES ('2026-11-21T05:00:00+00:00',"
              " '2026-11-21T05:30:00+00:00', 'deep', 'Apple Watch', 'x')")
    c.commit()
    c.close()
    conn = db.connect(path)
    assert [tuple(r) for r in conn.execute("SELECT source FROM health_sleep")] == [("Apple Watch",)]
    db.connect(path)    # idempotent
    assert conn.execute("SELECT COUNT(*) FROM health_sleep").fetchone()[0] == 1


# ------------------------------------------- Health Auto Export -> Google Drive / iCloud Drive folder
def test_a_dropped_export_is_read_once_and_again_when_it_changes(auth_client, tmp_path, monkeypatch):
    import os
    import time
    import zipfile
    from app.db import get_repo
    monkeypatch.setattr(apple_health, "kick_consensus", lambda force=False: "skipped")
    repo = get_repo()
    folder = tmp_path / "Health Auto Export" / "Sleep automation"
    folder.mkdir(parents=True)
    f = folder / "HealthAutoExport-2026-11-21.json"
    f.write_text(json.dumps(_payload()))
    old = time.time() - 3600
    os.utime(f, (old, old))
    out = apple_health.import_drop_folders(repo.conn, [str(tmp_path)])
    assert out["read"] == 1 and out["stored"] >= 3 and out["errors"] == 0
    assert apple_health.import_drop_folders(repo.conn, [str(tmp_path)])["read"] == 0   # unchanged
    f.write_text(json.dumps(_payload()) + " ")                                          # re-synced
    os.utime(f, (old + 10, old + 10))
    assert apple_health.import_drop_folders(repo.conn, [str(tmp_path)])["read"] == 1
    # a file still syncing down (modified seconds ago) waits; a zip of JSON is read too
    z = folder / "export.zip"
    with zipfile.ZipFile(z, "w") as zz:
        zz.writestr("HealthAutoExport.json", json.dumps(_payload()))
    assert apple_health.import_drop_folders(repo.conn, [str(tmp_path)])["read"] == 0
    os.utime(z, (old, old))
    assert apple_health.import_drop_folders(repo.conn, [str(tmp_path)])["read"] == 1
    # a broken file is counted as an error and not retried until it changes
    bad = folder / "broken.json"
    bad.write_text("{not json")
    os.utime(bad, (old, old))
    r = apple_health.import_drop_folders(repo.conn, [str(tmp_path)])
    assert r["errors"] == 1 and apple_health.import_drop_folders(repo.conn, [str(tmp_path)])["errors"] == 0
    assert any(a["path"] == "drop-folder" for a in apple_health.recent_attempts(repo.conn, 10))


def test_the_drop_folder_is_found_under_a_synced_drive(tmp_path, monkeypatch):
    drive = tmp_path / "Google Drive" / "My Drive"
    (drive / "Health Auto Export").mkdir(parents=True)
    (tmp_path / "iCloudDrive" / "iCloud~com~ifunography~HealthExport").mkdir(parents=True)
    (tmp_path / "iCloudDrive" / "Photos").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv(apple_health.DROP_ENV, raising=False)
    found = [os.path.relpath(p, tmp_path) for p in apple_health.drop_folders()]
    assert sorted(found) == sorted([os.path.join("Google Drive", "My Drive", "Health Auto Export"),
                                    os.path.join("iCloudDrive", "iCloud~com~ifunography~HealthExport")])
    monkeypatch.setenv(apple_health.DROP_ENV, str(drive))
    assert apple_health.drop_folders() == [str(drive)]


import os  # noqa: E402  (used by the drop-folder tests above)


def test_watch_samples_synced_by_eight_sleep_are_stored_once(auth_client):
    from app.db import get_repo
    conn = get_repo().conn
    recs = [("2026-12-01T05:00:00Z", 61.0, "Someone's Apple Watch"),
            ("2026-12-01T05:10:00Z", 59.5, "Polar Flow"),            # not the Watch: skipped
            ("2026-12-01T05:05:00", 60.0, "Someone's Apple Watch")]  # no offset: unplaceable
    assert apple_health.ingest_synced(conn, "heart_rate", recs) == 1
    assert apple_health.ingest_synced(conn, "heart_rate", recs) == 1   # re-sync: upsert
    n = conn.execute("SELECT COUNT(*) FROM apple_health WHERE metric='heart_rate' AND "
                     "extra LIKE '%eightsleep_sync%'").fetchone()[0]
    assert n == 1
    assert apple_health.ingest_synced(conn, "steps", recs) == 0
