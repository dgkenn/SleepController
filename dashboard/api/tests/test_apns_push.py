"""Apple push to the iPhone app (app/apns.py) and the new alert types.

The ES256 signer is checked against RFC 6979's own P-256/SHA-256 vector and, when OpenSSL is
on the machine, against ``openssl dgst -verify`` with a freshly generated key. Delivery uses a
fake HTTP/2 transport: no network, no real key.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from datetime import datetime, timedelta

import pytest

from app import apns, services
from app.bridge import write_runtime_state
from app.db import get_repo

TOKEN = "ab" * 32


# ------------------------------------------------------------------ the signer
def test_rfc6979_vector():
    d = 0xC9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721
    r, s = apns.sign(d, b"sample")
    assert r == 0xEFD48B2AACB6A8FD1140DD9CD45E81D69D2C877B56AAF991C34D0EA84EAF3716
    assert s == 0xF7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843ACDA8
    assert apns.verify(apns.public_point(d), b"sample", r, s)
    assert not apns.verify(apns.public_point(d), b"sample!", r, s)


def _der_int(b: bytes) -> bytes:
    b = b.lstrip(b"\0") or b"\0"
    if b[0] & 0x80:
        b = b"\0" + b
    return b"\x02" + bytes([len(b)]) + b


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")
def test_jwt_verifies_with_openssl(tmp_path):
    key, pub = tmp_path / "k.p8", tmp_path / "pub.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt",
                    "ec_paramgen_curve:P-256", "-out", str(key)], check=True, capture_output=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(pub)],
                   check=True, capture_output=True)
    d = apns.load_private_key(key.read_text())
    jwt = apns.make_jwt(d, "KEYID12345", "TEAM123456", 1_800_000_000)
    head, claims, sig = jwt.split(".")
    raw = base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4))
    assert len(raw) == 64
    body = _der_int(raw[:32]) + _der_int(raw[32:])
    (tmp_path / "sig").write_bytes(b"\x30" + bytes([len(body)]) + body)
    (tmp_path / "msg").write_bytes(f"{head}.{claims}".encode())
    out = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature",
                          str(tmp_path / "sig"), str(tmp_path / "msg")], capture_output=True)
    assert out.returncode == 0, out.stdout + out.stderr


def test_bad_keys_rejected():
    with pytest.raises(ValueError):
        apns.load_private_key("not a key")
    with pytest.raises(ValueError):
        apns.load_private_key("-----BEGIN PRIVATE KEY-----\nMAA=\n-----END PRIVATE KEY-----")


# ------------------------------------------------------------------ registration + delivery
@pytest.fixture()
def repo():
    r = get_repo()
    apns._ensure_table(r.conn)
    r.conn.execute("DELETE FROM apns_devices")
    r.conn.commit()
    try:
        yield r
    finally:
        r.conn.execute("DELETE FROM apns_devices")
        r.conn.commit()
        r.close()


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    d = 0xC9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721
    # SEC1 DER: SEQ { INT 1, OCTET STRING d }
    inner = b"\x02\x01\x01\x04\x20" + d.to_bytes(32, "big")
    der = b"\x30" + bytes([len(inner)]) + inner
    pem = ("-----BEGIN EC PRIVATE KEY-----\n" + base64.b64encode(der).decode()
           + "\n-----END EC PRIVATE KEY-----\n")
    key = tmp_path / "AuthKey_TEST.p8"
    key.write_text(pem)
    monkeypatch.setenv("APNS_KEY_PATH", str(key))
    monkeypatch.setenv("APNS_KEY_ID", "KEYID12345")
    monkeypatch.setenv("APNS_TEAM_ID", "TEAM123456")
    monkeypatch.delenv("APNS_TOPIC", raising=False)
    apns._jwt_cache.clear()
    return apns.config()


def test_register_validates(repo):
    with pytest.raises(ValueError):
        apns.register(repo.conn, "not-hex")
    with pytest.raises(ValueError):
        apns.register(repo.conn, TOKEN, env="staging")
    out = apns.register(repo.conn, TOKEN.upper())
    assert out["devices"] == 1
    apns.register(repo.conn, TOKEN, env="development")  # same token: updated, not duplicated
    assert apns.devices(repo.conn) == [{"token": TOKEN, "env": "development"}]


def test_not_configured_is_a_quiet_no_op(repo, monkeypatch):
    monkeypatch.delenv("APNS_KEY_PATH", raising=False)
    apns.register(repo.conn, TOKEN)
    res = apns.send_all(repo.conn, "t", "b", transport=lambda *a: pytest.fail("sent"))
    assert (res.ok, res.reason) == (False, "apns_not_configured")


def test_send_all_headers_payload_and_dead_tokens(repo, cfg):
    good, gone, bad, flaky = "11" * 32, "22" * 32, "33" * 32, "44" * 32
    for t in (good, gone, bad):
        apns.register(repo.conn, t)
    apns.register(repo.conn, flaky, env="development")
    calls = []

    def transport(url, headers, body):
        calls.append((url, headers, body))
        tok = url.rsplit("/", 1)[1]
        return {good: (200, ""), gone: (410, "Unregistered"), bad: (400, "BadDeviceToken"),
                flaky: (500, "InternalServerError")}[tok]

    res = apns.send_all(repo.conn, "No heart-rate source tonight", "body", tag="sleepctl-x",
                        level="time-sensitive", transport=transport)
    assert (res.ok, res.sent, res.failed, res.removed) == (True, 1, 3, 2)
    left = {d["token"] for d in apns.devices(repo.conn)}
    assert left == {good, flaky}                          # dead tokens pruned, 5xx kept
    url, headers, body = next(c for c in calls if c[0].endswith(flaky))
    assert url.startswith("https://api.sandbox.push.apple.com/3/device/")
    assert headers["apns-topic"] == "com.dgkenn.homebase"
    assert headers["apns-push-type"] == "alert" and headers["apns-priority"] == "10"
    assert headers["authorization"].startswith("bearer ") and headers["authorization"].count(".") == 2
    import json
    payload = json.loads(body)
    assert payload["aps"]["interruption-level"] == "time-sensitive"
    assert payload["aps"]["alert"]["title"] == "No heart-rate source tonight"
    assert payload["aps"]["thread-id"] == "sleepctl-x"


def test_passive_is_silent_and_low_priority(repo, cfg):
    apns.register(repo.conn, TOKEN)
    seen = {}

    def transport(url, headers, body):
        seen.update(headers=headers, body=body)
        return 200, ""

    apns.send_all(repo.conn, "t", "b", level="passive", transport=transport)
    assert seen["headers"]["apns-priority"] == "5"
    assert b'"sound"' not in seen["body"]


def test_jwt_is_reused(repo, cfg):
    first = apns._bearer(cfg)
    assert apns._bearer(cfg) == first


def test_transport_exception_never_raises(repo, cfg):
    apns.register(repo.conn, TOKEN)

    def boom(*a):
        raise OSError("network down")

    res = apns.send_all(repo.conn, "t", "b", transport=boom)
    assert (res.ok, res.failed) == (False, 1)


def test_phone_push_combines_web_and_apple(repo, monkeypatch):
    monkeypatch.setattr(services.push_sender, "deliver_custom",
                        lambda **kw: services.push_sender.PushResult(ok=False,
                                                                     reason="vapid_not_configured"))
    monkeypatch.setattr(services.apns, "send_all",
                        lambda conn, title, body, tag, level: apns.SendResult(True, sent=2))
    res = services._phone_push(repo, "t", "b", tag="x")
    assert (res.ok, res.sent) == (True, 2)
    monkeypatch.setattr(services.apns, "send_all",
                        lambda conn, title, body, tag, level: apns.SendResult(False, "no_devices"))
    res = services._phone_push(repo, "t", "b", tag="x")
    assert (res.ok, res.reason) == (False, "vapid_not_configured")


def test_register_requires_auth():
    from fastapi.testclient import TestClient
    from app.main import app
    fresh = TestClient(app)          # the session client may already carry a login cookie
    assert fresh.post("/push/apns/register", json={"token": "cd" * 32}).status_code == 401


def test_register_endpoint(auth_client):
    r = auth_client.post("/push/apns/register", json={"token": "cd" * 32})
    assert r.status_code == 200 and r.json()["ok"]
    assert auth_client.post("/push/apns/register", json={"token": "zz" * 32}).status_code == 422
    st = auth_client.get("/push/apns/status").json()
    assert st["devices"] >= 1 and "configured" in st
    auth_client.post("/push/apns/unregister", json={"token": "cd" * 32})


# ------------------------------------------------------------------ the new alert types
def _runtime(state="MAINTENANCE", **extra):
    repo = get_repo()
    try:
        base = {"device": {"online": True, "has_water": True, "priming": False},
                "live": True, "dry_run": False, "bed_presence": True}
        base.update(extra)
        write_runtime_state(repo.conn, {
            "state": state, "objective": "OPTIMIZE", "mode": "auto", "target_temp_f": 80.0,
            "bed_temp_f": 80.0, "room_temp_f": 68.0, "stage": "unknown", "confidence": 0.5,
            "target_level": 0, "daemon_alive": True, "extra": base})
    finally:
        repo.close()


def _clear_kv():
    repo = get_repo()
    try:
        repo.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'night_failure_last_sent__%' "
                          "OR key LIKE 'remote_access_%' OR key LIKE 'morning_report_%'")
        repo.conn.execute("DELETE FROM events WHERE code='external_cold_refused'")
        repo.conn.commit()
    finally:
        repo.close()


@pytest.fixture()
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(services, "_phone_push",
                        lambda repo, title, body, tag, level="active", subscriptions=None:
                        sent.append({"title": title, "body": body, "tag": tag, "level": level})
                        or services.push_sender.PushResult(ok=True, sent=1))
    monkeypatch.setattr(services, "_in_night_window", lambda now: True)
    _clear_kv()
    yield sent
    _clear_kv()
    _runtime(state="IDLE", bed_presence=False, curve={"active": False})


def test_no_hr_source_once_a_night(pushes):
    _runtime(curve={"active": True})
    repo = get_repo()
    try:
        services.check_and_alert_failures(repo)
        services.check_and_alert_failures(repo)
        _runtime(curve={"active": False})           # Watch came back...
        services.check_and_alert_failures(repo)
        _runtime(curve={"active": True})            # ...and dropped again: still one push
        services.check_and_alert_failures(repo)
    finally:
        repo.close()
    hits = [p for p in pushes if p["tag"] == "sleepctl-night-no_hr_source"]
    assert len(hits) == 1
    assert hits[0]["title"] == "No heart-rate source tonight"
    assert hits[0]["level"] in ("active", "passive")


def test_external_cold_blocked_is_silent(pushes):
    _runtime(curve={"active": False})
    repo = get_repo()
    try:
        repo.log_event("device", "warn", "external_cold_refused", "refused",
                       {"observed_level": -100, "commanded_level": 20, "observed_f": 55.0})
        services.check_and_alert_failures(repo)
        services.check_and_alert_failures(repo)
    finally:
        repo.close()
    hits = [p for p in pushes if p["tag"] == "sleepctl-night-external_cold_blocked"]
    assert len(hits) == 1
    assert hits[0]["level"] == "passive"
    assert "55°F" in hits[0]["body"] and "blocked" in hits[0]["title"]


def test_old_cold_refusal_does_not_alert(pushes):
    _runtime(curve={"active": False})
    repo = get_repo()
    try:
        old = (datetime.now() - timedelta(hours=2)).isoformat()
        repo.conn.execute("INSERT INTO events (ts, category, severity, code, message, data) "
                          "VALUES (?,?,?,?,?,?)",
                          (old, "device", "warn", "external_cold_refused", "old", "{}"))
        repo.conn.commit()
        services.check_and_alert_failures(repo)
    finally:
        repo.close()
    assert not [p for p in pushes if "external_cold" in p["tag"]]


@pytest.fixture()
def no_morning_pushes(monkeypatch):
    """check_daytime_alerts also sends last night's report and the illness watch, decided from
    the nights in the shared test database. Those are seeded back from the real today, so on
    the days around a test's own (fixed) clock the newest one counts as "last night" and a
    "report_ready" joined the codes these tests compare against. A test about one alert keeps
    the other two out of it."""
    from sleepctl.learning import morning
    monkeypatch.setattr(services, "maybe_send_morning_report",
                        lambda repo, force=False: {"sent": False})
    monkeypatch.setattr(morning, "readiness", lambda *a, **k: {})


def test_remote_access_down_after_grace_once_a_day(pushes, no_morning_pushes, monkeypatch,
                                                   tmp_path):
    (tmp_path / "tailscale.state").write_text("NoState (backend not running)")
    monkeypatch.setattr(services.bridge, "run_dir", lambda: str(tmp_path))
    _runtime(state="IDLE", bed_presence=False)
    t0 = datetime(2026, 12, 14, 10, 0)
    repo = get_repo()
    try:
        assert services.check_daytime_alerts(repo, now=t0) == []          # first seen
        assert services.check_daytime_alerts(repo, now=t0 + timedelta(minutes=10)) == []
        assert services.check_daytime_alerts(
            repo, now=t0 + timedelta(minutes=31)) == ["remote_access_down"]
        assert services.check_daytime_alerts(repo, now=t0 + timedelta(hours=3)) == []
        (tmp_path / "tailscale.state").write_text("Running")
        services.check_daytime_alerts(repo, now=t0 + timedelta(hours=4))
        assert services._kv_get_json(repo, services._REMOTE_DOWN_SINCE_KEY) is None
    finally:
        repo.close()
    assert pushes[0]["title"] == "Remote access is down"


def test_remote_access_waits_for_daytime(pushes, no_morning_pushes, monkeypatch, tmp_path):
    (tmp_path / "tailscale.state").write_text("Stopped")
    monkeypatch.setattr(services.bridge, "run_dir", lambda: str(tmp_path))
    _runtime(state="IDLE", bed_presence=False)
    t0 = datetime(2026, 12, 14, 1, 0)
    repo = get_repo()
    try:
        services.check_daytime_alerts(repo, now=t0)
        assert services.check_daytime_alerts(repo, now=t0 + timedelta(hours=2)) == []
    finally:
        repo.close()
    assert not pushes


def test_report_ready_after_the_night_closes(pushes, no_morning_pushes, monkeypatch, tmp_path):
    (tmp_path / "tailscale.state").write_text("Running")
    monkeypatch.setattr(services.bridge, "run_dir", lambda: str(tmp_path))
    sent = []
    monkeypatch.setattr(services, "maybe_send_morning_report",
                        lambda repo, force=False: sent.append(1) or {"sent": True})

    class _Night:
        date = "2026-12-13"

    repo = get_repo()
    try:
        monkeypatch.setattr(repo, "recent_nights", lambda n: [_Night()])
        _runtime(state="MAINTENANCE")                                    # still in bed
        assert services.check_daytime_alerts(repo, now=datetime(2026, 12, 14, 7, 0)) == []
        _runtime(state="IDLE", bed_presence=False)
        assert services.check_daytime_alerts(
            repo, now=datetime(2026, 12, 14, 7, 5)) == ["report_ready"]
        assert services.check_daytime_alerts(repo, now=datetime(2026, 12, 14, 7, 10)) == []
    finally:
        repo.close()
    assert len(sent) == 1


# ------------------------------------------------------------------ the night Live Activity
@pytest.fixture()
def la(monkeypatch, cfg):
    r = get_repo()
    apns.clear_live_activities(r.conn)
    r.conn.execute("DELETE FROM settings_kv WHERE key='live_activity_last'")
    r.conn.commit()
    apns.register_live_activity(r.conn, "ef" * 32)
    sent = []

    def transport(url, headers, body):
        import json
        sent.append((headers, json.loads(body)))
        return 200, ""

    try:
        yield r, sent, transport
    finally:
        apns.clear_live_activities(r.conn)
        r.conn.execute("DELETE FROM settings_kv WHERE key='live_activity_last'")
        r.conn.commit()
        r.close()
        _runtime(state="IDLE", bed_presence=False)


def test_live_activity_updates_on_change_and_ends_in_the_morning(la):
    repo, sent, transport = la
    _runtime(state="MAINTENANCE", device_level=25, wake={"wake_time": "07:30"})
    t0 = datetime(2026, 12, 14, 2, 0).astimezone()
    assert services.update_live_activity(repo, now=t0, transport=transport) == "update"
    headers, payload = sent[-1]
    assert headers["apns-push-type"] == "liveactivity"
    assert headers["apns-topic"] == "com.dgkenn.homebase.push-type.liveactivity"
    assert headers["apns-priority"] == "5"
    cs = payload["aps"]["content-state"]
    assert cs["dial"] == 2.5 and cs["phase"] == "Asleep" and cs["alarm"] == "07:30"
    assert payload["aps"]["event"] == "update" and "stale-date" in payload["aps"]
    # same state 1 min later: nothing; changed state too soon: nothing; after 2 min: update
    assert services.update_live_activity(repo, now=t0 + timedelta(minutes=1), transport=transport) is None
    _runtime(state="MAINTENANCE", device_level=35, wake={"wake_time": "07:30"})
    assert services.update_live_activity(repo, now=t0 + timedelta(minutes=1), transport=transport) is None
    assert services.update_live_activity(repo, now=t0 + timedelta(minutes=3), transport=transport) == "update"
    # morning: idle -> one end, then the token is gone
    _runtime(state="IDLE", bed_presence=False)
    assert services.update_live_activity(repo, now=t0 + timedelta(hours=6), transport=transport) == "end"
    assert sent[-1][1]["aps"]["event"] == "end" and sent[-1][0]["apns-priority"] == "10"
    assert apns.live_activity_tokens(repo.conn) == []
    assert services.update_live_activity(repo, now=t0 + timedelta(hours=7), transport=transport) is None


def test_live_activity_heartbeat_keeps_it_fresh(la):
    repo, sent, transport = la
    _runtime(state="INDUCTION", device_level=30)
    t0 = datetime(2026, 12, 14, 23, 0).astimezone()
    services.update_live_activity(repo, now=t0, transport=transport)
    assert services.update_live_activity(repo, now=t0 + timedelta(minutes=14), transport=transport) is None
    assert services.update_live_activity(repo, now=t0 + timedelta(minutes=16), transport=transport) == "update"
    assert sent[-1][1]["aps"]["content-state"]["phase"] == "Falling asleep"


def test_live_activity_endpoint(auth_client):
    r = auth_client.post("/push/apns/live-activity", json={"token": "ab" * 40})
    assert r.status_code == 200
    assert auth_client.post("/push/apns/live-activity", json={"token": "nothex" * 12}).status_code == 422
    repo = get_repo()
    try:
        apns.clear_live_activities(repo.conn)
    finally:
        repo.close()
