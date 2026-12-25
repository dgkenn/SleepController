"""The armband as an automatic backup (app/armband_backup.py): settings `verity_backup`
off/auto (default off); in auto its samples are used only while the Watch has no fresh heart
rate, handed back when the Watch returns, with hysteresis, never fused, history keeps source."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest


def _repo():
    from app.db import get_repo
    return get_repo()


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


NOW = datetime(2026, 12, 23, 3, 0, 0, tzinfo=timezone.utc)


def _watch_rows(repo, seconds_ago, n=1, worn=True):
    """n Watch heart-rate rows, the newest `seconds_ago` before NOW."""
    from app import bridge
    for i in range(n):
        bridge.append_sensor_sample(repo.conn, {
            "hr": 58.0, "source": "apple_watch", "not_worn": not worn,
            "ts": _iso(NOW - timedelta(seconds=seconds_ago + 2 * i))})


@pytest.fixture
def env(auth_client, tmp_path, monkeypatch):
    from app import armband_backup as ab, bridge
    repo = _repo()
    monkeypatch.setattr(bridge, "run_dir", lambda: str(tmp_path))
    for k in ("verity_backup", "verity_backup_state"):
        repo.conn.execute("DELETE FROM settings_kv WHERE key=?", (k,))
    repo.conn.execute("DELETE FROM sensor_samples")
    repo.conn.commit()
    try:
        yield ab, repo, tmp_path
    finally:
        repo.close()


# ------------------------------------------------------------------ the setting
def test_never_chosen_means_the_armband_is_the_backup(env):
    # 2026-12-25: the owner asked for this; the default was "off" before.
    ab, repo, run = env
    assert ab.get_mode(repo) == "auto"
    ab.sync_file(repo)                       # what the API does at start: the watchdog launches it
    assert (run / "verity.auto").exists()


def test_an_explicit_off_stays_off(env):
    ab, repo, run = env
    ab.set_mode(repo, "off")
    ab.sync_file(repo)
    assert ab.get_mode(repo) == "off" and not (run / "verity.auto").exists()
    g = ab.gate(repo, "verity", NOW)
    assert g["use"] is True and g["state"] == "off"           # legacy behaviour untouched


def test_a_generic_heart_rate_broadcaster_never_fights_the_watch(env):
    ab, repo, _ = env
    _watch_rows(repo, seconds_ago=10)
    assert ab.gate(repo, "ble_hr", NOW)["use"] is False


def test_the_switch_writes_the_run_file_the_watchdog_reads(env):
    ab, repo, run = env
    assert ab.set_mode(repo, "auto") == "auto"
    assert (run / "verity.auto").exists()
    assert ab.set_mode(repo, "off") == "off"
    assert not (run / "verity.auto").exists()
    with pytest.raises(ValueError):
        ab.set_mode(repo, "always")


def test_sync_file_repairs_a_missing_or_stale_file(env):
    ab, repo, run = env
    ab.set_mode(repo, "auto")
    (run / "verity.auto").unlink()
    ab.sync_file(repo)
    assert (run / "verity.auto").exists()
    ab.set_mode(repo, "off")
    (run / "verity.auto").write_text("x")
    ab.sync_file(repo)
    assert not (run / "verity.auto").exists()


# ------------------------------------------------------------------ the gate
def test_the_watch_has_fresh_heart_rate_so_the_armband_waits(env):
    ab, repo, _ = env
    ab.set_mode(repo, "auto")
    _watch_rows(repo, seconds_ago=20)
    g = ab.gate(repo, "verity", NOW)
    assert g["use"] is False and g["state"] == "standby"


def test_no_fresh_watch_heart_rate_the_armband_takes_over(env):
    ab, repo, _ = env
    ab.set_mode(repo, "auto")
    _watch_rows(repo, seconds_ago=200)                        # > 150 s old
    g = ab.gate(repo, "verity", NOW)
    assert g["use"] is True and g["state"] == "backup"


def test_a_watch_off_the_wrist_is_not_fresh_heart_rate(env):
    ab, repo, _ = env
    ab.set_mode(repo, "auto")
    _watch_rows(repo, seconds_ago=10, worn=False)
    assert ab.gate(repo, "verity", NOW)["use"] is True


def test_only_the_armband_is_gated(env):
    ab, repo, _ = env
    ab.set_mode(repo, "auto")
    _watch_rows(repo, seconds_ago=10)
    assert ab.gate(repo, "apple_watch", NOW)["use"] is True
    assert ab.gate(repo, "phone", NOW)["use"] is True


def test_the_watch_returning_hands_back_and_the_armband_does_not_flap(env):
    ab, repo, _ = env
    ab.set_mode(repo, "auto")
    assert ab.gate(repo, "verity", NOW)["state"] == "backup"                  # no Watch at all
    # one stray Watch sample is not "the Watch is back": stay on the armband
    _watch_rows(repo, seconds_ago=5, n=1)
    assert ab.gate(repo, "verity", NOW + timedelta(seconds=1))["state"] == "backup"
    # a real batch (3+ worn samples inside two minutes): hand back
    _watch_rows(repo, seconds_ago=5, n=4)
    g = ab.gate(repo, "verity", NOW + timedelta(seconds=2))
    assert g["use"] is False and g["state"] == "standby"
    # the Watch goes quiet again: not taken over until the hold-off since the hand-back is over
    later = NOW + timedelta(seconds=200)
    assert ab.gate(repo, "verity", later)["state"] == "standby"
    much_later = NOW + timedelta(seconds=ab.HOLDOFF_S + 60)
    assert ab.gate(repo, "verity", much_later)["state"] == "backup"


def test_a_watch_that_stays_fresh_never_loses_the_bed_to_the_armband(env):
    ab, repo, _ = env
    ab.set_mode(repo, "auto")
    _watch_rows(repo, seconds_ago=1, n=5)
    for s in range(0, 600, 30):
        t = NOW + timedelta(seconds=s)
        _watch_rows(repo, seconds_ago=-s + 1, n=2)            # Watch keeps sending
        assert ab.gate(repo, "verity", t)["use"] is False


# ------------------------------------------------------------------ the ingest path
def _ingest(repo, source, hr, t=None):
    from app import services
    p = {"source": source, "hr": hr}
    if t is not None:
        p["t"] = t
    return services.ingest_hr(repo, p)


def test_off_mode_the_armband_ingests_as_ever(env):
    ab, repo, _ = env
    from app import bridge
    ab.set_mode(repo, "off")
    out = _ingest(repo, "verity", 61.0)
    assert out["ok"] and not out.get("standby")
    assert bridge.read_cardiac_sample(repo.conn)["source"] == "verity"


def test_auto_with_a_live_watch_the_armband_sample_is_not_used_or_stored(env):
    ab, repo, _ = env
    from app import bridge
    ab.set_mode(repo, "auto")
    now = datetime.now(timezone.utc).timestamp()
    for i in range(4):
        _ingest(repo, "apple_watch", 57.0, t=now - 2 * i)
    out = _ingest(repo, "verity", 99.0)
    assert out["ok"] and out["standby"] is True
    card = bridge.read_cardiac_sample(repo.conn)
    assert card["source"] == "apple_watch" and card["hr"] == 57.0           # not overwritten
    n = repo.conn.execute("SELECT COUNT(*) FROM sensor_samples WHERE source='verity'").fetchone()[0]
    assert n == 0


def test_auto_without_a_watch_the_armband_drives_and_history_keeps_its_source(env):
    ab, repo, _ = env
    from app import bridge
    ab.set_mode(repo, "auto")
    out = _ingest(repo, "verity", 63.0)
    assert out["ok"] and not out.get("standby")
    assert bridge.read_cardiac_sample(repo.conn)["source"] == "verity"
    row = repo.conn.execute(
        "SELECT hr, source FROM sensor_samples ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == 63.0 and row[1] == "verity"
    st = ab.state(repo, datetime.now(timezone.utc))
    assert st["mode"] == "auto" and st["state"] == "backup" and st["last_seen"]


def test_the_endpoint_reads_and_sets_the_mode(auth_client, tmp_path, monkeypatch):
    from app import bridge
    monkeypatch.setattr(bridge, "run_dir", lambda: str(tmp_path))
    # 2026-12-25: never chosen is "auto" now (the owner's choice), so clear any earlier choice
    repo = _repo()
    repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('verity_backup','verity_backup_state')")
    repo.conn.commit()
    repo.close()
    assert auth_client.get("/armband/backup").json()["mode"] == "auto"
    r = auth_client.put("/armband/backup", json={"mode": "auto"})
    assert r.status_code == 200 and r.json()["mode"] == "auto" and r.json()["state"] in (
        "standby", "backup")
    assert (tmp_path / "verity.auto").exists()
    assert auth_client.put("/armband/backup", json={"mode": "sometimes"}).status_code == 422
    assert auth_client.put("/armband/backup", json={"mode": "off"}).json()["state"] == "off"
    assert not (tmp_path / "verity.auto").exists()


# ------------------------------------------------------------------ a band nobody is wearing
def test_a_backup_band_not_worn_is_never_a_red_check(env, monkeypatch):
    ab, repo, run = env
    from app import diagnostics, services
    monkeypatch.delenv("SLEEPCTL_VERITY", raising=False)
    ab.sync_file(repo)
    repo.conn.execute("DELETE FROM live_cardiac")
    repo.conn.commit()
    services._kv_set_json(repo, "wearable_battery", {
        "pct": 3, "ts": _iso(datetime.now(timezone.utc)), "source": "verity"})
    for check in (diagnostics._check_wearable_reachable(repo, str(run)),
                  diagnostics._check_wearable_battery(repo)):
        assert check["status"] == "info" and check["remedy"] is None, check
    assert "backup" in diagnostics._check_wearable_reachable(repo, str(run))["detail"]


def test_a_backup_band_on_standby_sends_no_notifications(env, monkeypatch):
    ab, repo, _ = env
    from app import services
    monkeypatch.delenv("SLEEPCTL_VERITY", raising=False)
    ab.sync_file(repo)
    sent = []
    monkeypatch.setattr(services, "_push_wearable_link", lambda *a: sent.append(a))
    for state in ("connected", "lost"):
        services.ingest_hr(repo, {"source": "verity", "link": state, "streams": []})
    assert sent == []
