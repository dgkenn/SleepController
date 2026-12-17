"""Apple Health kinds added 2026-12-16 (mobility, activity, exposure) and the phone's one-time
history backfill over POST /apple/shortcut: large batches, re-sent batches stored once."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import apple_health


def _rows(metric):
    from app.db import get_repo
    repo = get_repo()
    try:
        return repo.conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? ORDER BY ts",
                                 (metric,)).fetchall()
    finally:
        repo.close()


NEW = [  # (kind the phone sends, stored metric, a plausible value, an impossible one)
    ("walking_speed", "walking_speed", 1.31, 9.0),
    ("walking_step_length", "walking_step_length", 0.74, 4.0),
    ("walking_asymmetry", "walking_asymmetry", 2.5, 140.0),
    ("walking_double_support", "walking_double_support", 27.0, -1.0),
    ("walking_steadiness", "walking_steadiness", 92.0, 101.0),
    ("walking_heart_rate_average", "walking_heart_rate_average", 98.0, 400.0),
    ("heart_rate_recovery_one_minute", "heart_rate_recovery", 31.0, 180.0),
    ("six_minute_walk_distance", "six_minute_walk_distance", 540.0, 5000.0),
    ("apple_exercise_time", "apple_exercise_time", 1.0, 2000.0),
    ("apple_stand_time", "apple_stand_time", 1.0, 2000.0),
    ("headphone_audio_exposure", "headphone_audio_exposure", 71.4, 190.0),
    ("sleeping_breathing_disturbances", "breathing_disturbances", 3.2, 900.0),
    ("physical_effort", "physical_effort", 3.4, 80.0),
]


@pytest.mark.parametrize("kind,metric,good,bad", NEW)
def test_new_apple_kinds_are_stored_and_range_checked(auth_client, monkeypatch, kind, metric,
                                                      good, bad):
    monkeypatch.setattr(apple_health, "kick_consensus", lambda force=False: "ok")
    before = len(_rows(metric))
    body = {"kind": kind, "start": ["2026-11-20T10:00:00Z", "2026-11-20T10:05:00Z"],
            "value": [f"{good:.3f}", f"{bad:.3f}"], "source": ["Apple Watch", "Apple Watch"]}
    out = auth_client.post("/apple/shortcut", json=body).json()
    assert out["ok"] and out["stored"] == 1 and out["skipped"] == 1, out
    rows = _rows(metric)
    assert len(rows) == before + 1
    assert any(abs(v - good) < 1e-6 for _, v in rows)


def test_new_metrics_are_kept_from_health_auto_export_too(client):
    from app.db import get_repo
    repo = get_repo()
    try:
        out = apple_health.ingest(repo.conn, {"data": {"metrics": [
            {"name": "walking_asymmetry_percentage", "units": "%",
             "data": [{"date": "2026-11-20 10:00:00 -0500", "qty": 1.8}]},
            {"name": "apple_walking_steadiness", "units": "%",
             "data": [{"date": "2026-11-20 10:00:00 -0500", "qty": 88}]},
            {"name": "headphone_audio_exposure", "units": "dBASPL",
             "data": [{"date": "2026-11-20 10:00:00 -0500", "qty": 70}]},
        ]}})
    finally:
        repo.close()
    assert out["stored"] == {"walking_asymmetry": 1, "walking_steadiness": 1,
                             "headphone_audio_exposure": 1}


def test_backfill_batches_are_large_and_stored_once(auth_client, monkeypatch):
    """The first sync after the update sends years of history in big batches, and resumes by
    re-sending the batch it was on: every row once, and the consensus is not forced per batch."""
    forced = []
    monkeypatch.setattr(apple_health, "kick_consensus",
                        lambda force=False: forced.append(force) or "ok")
    t0 = datetime(2024, 1, 1, tzinfo=timezone.utc)
    n = 3000
    starts = [(t0 + timedelta(minutes=7 * i)).isoformat().replace("+00:00", "Z") for i in range(n)]
    body = {"kind": "heart_rate", "start": starts,
            "value": [f"{55 + (i % 30)}.000" for i in range(n)],
            "source": ["Apple Watch"] * n, "backfill": True}
    lo, hi = "2024-01-01", "2024-02-01"

    def count():
        from app.db import get_repo
        repo = get_repo()
        try:
            return repo.conn.execute("SELECT COUNT(*) FROM apple_health WHERE metric = "
                                     "'heart_rate' AND ts >= ? AND ts < ?", (lo, hi)).fetchone()[0]
        finally:
            repo.close()

    before = count()
    for _ in range(2):          # the same batch twice: an interrupted backfill resuming
        r = auth_client.post("/apple/shortcut", json=body)
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["ok"] and out["stored"] == n and out.get("backfill") is True
    assert count() - before == n
    assert forced and not any(forced)        # never forced during a backfill


def test_backfill_sleep_is_stored_once(auth_client, monkeypatch):
    monkeypatch.setattr(apple_health, "kick_consensus", lambda force=False: "ok")
    body = {"kind": "sleep", "start": ["2024-03-01T23:00:00Z", "2024-03-01T23:30:00Z"],
            "end": ["2024-03-01T23:30:00Z", "2024-03-02T00:10:00Z"], "value": ["3", "4"],
            "source": ["Apple Watch", "Apple Watch"], "backfill": True}
    for _ in range(3):
        assert auth_client.post("/apple/shortcut", json=body).json()["stored"] == 2
    from app.db import get_repo
    repo = get_repo()
    try:
        n = repo.conn.execute("SELECT COUNT(*) FROM health_sleep WHERE start LIKE '2024-03-01%'"
                              ).fetchone()[0]
    finally:
        repo.close()
    assert n == 2
