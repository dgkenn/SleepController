"""The new biosignals over the API (docs/BIOSIGNALS.md): chunks in, the Watch's capture
directive, the phone's sonar directive, meals, the morning check."""
from __future__ import annotations

import time


def _cleanup():
    from app.db import get_repo
    repo = get_repo()
    for sql in ("DELETE FROM signal_chunks", "DELETE FROM rr_intervals WHERE source = 'apple_hrv'"):
        try:
            repo.conn.execute(sql)
        except Exception:
            pass
    repo.conn.commit()
    repo.close()


def test_signal_chunks_are_stored_and_beats_reach_the_beat_history(auth_client):
    _cleanup()
    now = time.time()
    beats = [round(0.95 * i, 3) for i in range(40)]
    r = auth_client.post("/signals/ingest", json={"chunks": [
        {"kind": "beats", "t0": now - 60, "rate_hz": 0, "channels": 1, "values": beats,
         "source": "apple_hrv"},
        {"kind": "audio_level", "t0": now - 60, "rate_hz": 1, "channels": 1,
         "values": [-55.0] * 60},
        {"kind": "nonsense", "t0": now, "rate_hz": 1, "channels": 1, "values": [1]},
    ]})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["stored"] == 2 and out["skipped"] == 1
    from app.db import get_repo
    repo = get_repo()
    n = repo.conn.execute("SELECT COUNT(*) FROM rr_intervals WHERE source = 'apple_hrv'").fetchone()[0]
    repo.close()
    assert n >= 1
    _cleanup()


def test_signal_batches_are_bounded(auth_client):
    one = {"kind": "audio_level", "t0": time.time(), "rate_hz": 1, "channels": 1, "values": [-50]}
    assert auth_client.post("/signals/ingest", json={"chunks": [one] * 51}).status_code == 422


def test_watch_reply_carries_the_capture_directive(auth_client):
    r = auth_client.post("/watch/ingest", json={"samples": [{"hr": 60}]})
    assert r.status_code == 200, r.text
    cap = r.json().get("capture")
    assert isinstance(cap, dict) and cap["bcg_every_s"] >= 0 and cap.get("reason")


def test_nightstand_reply_says_whether_to_run_the_sonar(auth_client):
    r = auth_client.post("/nightstand/ingest", json={"events": []})
    assert r.status_code == 200, r.text
    assert isinstance(r.json().get("sonar"), bool)


def test_meal_and_morning_check(auth_client):
    r = auth_client.post("/meal", json={"kind": "snack"})
    assert r.status_code == 200, r.text
    r = auth_client.get("/signals/check")
    assert r.status_code == 200, r.text
