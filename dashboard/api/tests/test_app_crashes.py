"""The app's crash reports (ios/App/CrashReporter.swift -> POST /app/crash -> health snapshot)."""
from __future__ import annotations

import time


def test_crash_is_stored_once_and_summarised_without_personal_bits(auth_client):
    body = {"platform": "iphone", "build": "350", "os": "iPhone OS 26.1", "time": time.time() - 60,
            "exception": "NSInvalidArgumentException (NSException)",
            "reason": "Invalid number value (NaN) in JSON write at /var/mobile/x for me@example.com",
            "frames": ["SleepCtl +12345", "Foundation +999", "bad frame; rm -rf"]}
    r = auth_client.post("/app/crash", json=body)
    assert r.status_code == 200 and r.json()["duplicate"] is False
    assert auth_client.post("/app/crash", json=body).json()["duplicate"] is True
    got = auth_client.get("/app/crashes").json()["crashes"][0]
    assert got["build"] == "350" and got["frames"] == ["SleepCtl +12345", "Foundation +999"]
    from app import app_crashes
    from app.db import get_repo
    repo = get_repo()
    try:
        pub = app_crashes.public_block(repo.conn)
        assert pub["last_7_days"] >= 1
        reason = pub["recent"][0]["reason"]
        assert "NaN" in reason and "example.com" not in reason and "/var/mobile" not in reason
        repo.conn.execute("DELETE FROM app_crashes WHERE build = '350'")
        repo.conn.commit()
    finally:
        repo.close()


def test_crash_body_is_bounded(auth_client):
    assert auth_client.post("/app/crash", json={"frames": ["x +1"] * 61}).status_code == 422
    assert auth_client.post("/app/crash", json={"time": "soon"}).status_code == 422
