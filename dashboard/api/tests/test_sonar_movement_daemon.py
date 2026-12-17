"""The daemon side of the phone's sonar as a movement input for staging: handed to the
controller only while no worn wrist band sends movement counts, never written to the frame,
and nothing at all on missing data or a failure. Synthetic echoes only."""
from __future__ import annotations

import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "dashboard", "daemon"))

from sleepctl.config import AppConfig  # noqa: E402
from sleepctl.learning import biosignals as bs  # noqa: E402
from sleepctl.loop.live import SimulatedLiveClient  # noqa: E402

from app import bridge, services  # noqa: E402
from app.db import get_repo  # noqa: E402
from live_daemon import LiveDashboardDaemon  # noqa: E402

RATE = 10.0


def _clear(repo):
    for sql in ("DELETE FROM actigraphy", "DELETE FROM signal_chunks",
                "DELETE FROM settings_kv WHERE key LIKE 'wearable_link%'"):
        try:
            repo.conn.execute(sql)
        except Exception:
            pass
    repo.conn.commit()


@pytest.fixture()
def repo():
    r = get_repo()
    _clear(r)
    try:
        yield r
    finally:
        _clear(r)
        r.close()


def _daemon(repo):
    client = SimulatedLiveClient(scenario="normal", seed=7)
    return LiveDashboardDaemon(AppConfig.default(), client, repo, verbose=False)


def _store_sonar(repo, seconds=1800, move_at=None):
    """Half an hour of a still, breathing sleeper's echo ending now (a turn at ``move_at`` s)."""
    now = datetime.now(timezone.utc)
    rng = np.random.default_rng(1)
    n = int(seconds * RATE)
    t = np.arange(n) / RATE
    ph = 0.6 * np.sin(2 * math.pi * 12.0 / 60.0 * t) + 0.4
    if move_at is not None:
        a, b = int(move_at * RATE), int((move_at + 6) * RATE)
        spin = np.cumsum(rng.normal(0, 2.0, b - a))
        ph[a:b] += spin
        ph[b:] += spin[-1]
    i = 0.30 + 0.02 * np.cos(ph) + rng.normal(0, 2e-4, n)
    q = 0.20 + 0.02 * np.sin(ph) + rng.normal(0, 2e-4, n)
    t0 = now.timestamp() - seconds
    per = int(60 * RATE)
    chunks = [{"kind": "sonar", "t0": t0 + k / RATE, "rate_hz": RATE, "channels": 2,
               "values": np.column_stack([i[k:k + per], q[k:k + per]]).ravel().tolist(),
               "source": "iphone"} for k in range(0, n, per)]
    bs.record_chunks(repo.conn, chunks, now=now)


def _watch_counts(repo, age_s=5.0, source="apple_watch"):
    ts = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()
    bridge.append_actigraphy(repo.conn, {"pim": 0.4, "zcm": 0, "mad": 0.001, "std": 0.001,
                                         "pmax": 0.01, "n": 100}, source, ts=ts)
    repo.conn.commit()


# ------------------------------------------------------------------ is the wrist measuring?
def test_wrist_movement_is_live_only_from_a_worn_band_sending_now(repo):
    assert bridge.wrist_movement_live(repo.conn) is False          # nothing at all
    _watch_counts(repo, age_s=600)
    assert bridge.wrist_movement_live(repo.conn) is False          # the Watch stopped 10 min ago
    _watch_counts(repo, age_s=5)
    assert bridge.wrist_movement_live(repo.conn) is True
    services.note_watch_worn(repo, False)                          # the Watch: off the wrist
    assert bridge.wrist_movement_live(repo.conn) is False
    _watch_counts(repo, age_s=5, source="verity")                  # another band is on the arm
    assert bridge.wrist_movement_live(repo.conn) is True
    services.note_watch_worn(repo, True)
    assert bridge.wrist_movement_live(repo.conn) is True


def test_a_lookup_failure_reads_as_the_wrist_measuring():
    """So a broken lookup leaves the stager exactly as it is without the sonar."""
    import sqlite3
    assert bridge.wrist_movement_live(sqlite3.connect(":memory:")) is True   # no table
    assert bridge.wrist_movement_live(None) is True


# ------------------------------------------------------------------ the daemon's tick
def test_sonar_movement_reaches_the_stager_only_without_the_wrist(repo):
    d = _daemon(repo)
    ctl = d.cycle.controller
    _store_sonar(repo, move_at=1760)
    d._sonar_movement_tick(time.monotonic())
    mv = ctl._sonar_movement
    assert mv and mv["source"] == "phone_sonar" and mv["confidence"] == 0.5
    assert mv["last_move_age_s"] is not None and mv["index"] > 0.02
    assert d._sonar_movement == mv

    _watch_counts(repo)                                            # the Watch is streaming
    d._sonar_movement_tick(time.monotonic())
    assert ctl._sonar_movement is None and d._sonar_movement is None

    services.note_watch_worn(repo, False)                          # ...but says it is not worn
    d._sonar_movement_tick(time.monotonic())
    assert ctl._sonar_movement and ctl._sonar_movement["source"] == "phone_sonar"


def test_the_stage_feature_context_carries_it_only_without_the_wrist(repo):
    d = _daemon(repo)
    _store_sonar(repo)
    frame = d._read_frame()
    frame.presence = True
    now = d.client.now()
    d._sonar_movement_tick(time.monotonic())
    d._stage_log_before(frame, now)
    assert (frame.stage_ctx.get("sonar_movement") or {}).get("source") == "phone_sonar"
    _watch_counts(repo)
    d._sonar_movement_tick(time.monotonic())
    d._stage_log_before(frame, now)
    assert frame.stage_ctx.get("sonar_movement") is None


def test_no_sonar_garbage_or_a_failure_is_nothing_and_never_raises(repo, monkeypatch):
    d = _daemon(repo)
    ctl = d.cycle.controller
    d._sonar_movement_tick(time.monotonic())                       # no sonar stored
    assert ctl._sonar_movement is None
    bs.ensure_schema(repo.conn)
    now = datetime.now(timezone.utc).timestamp()
    repo.conn.executemany(
        "INSERT INTO signal_chunks (t0, kind, source, rate_hz, channels, n, data, meta) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(now - 120, "sonar", "a", RATE, 2, 4, "not json", "{}"),
         (now - 60, "sonar", "b", RATE, 2, 3, "[1, 2, 3]", "{}"),
         (now - 30, "sonar", "c", 0.0, 2, 4, '["x", null, {}, 4]', None)])
    repo.conn.commit()
    d._sonar_mv_cache = None
    d._sonar_movement_tick(time.monotonic())
    assert ctl._sonar_movement is None

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(bs, "recent_sonar_movement", boom)
    d._sonar_mv_cache = None
    d._sonar_movement_tick(time.monotonic())
    assert ctl._sonar_movement is None and d._sonar_movement is None
    monkeypatch.setattr(bridge, "wrist_movement_live", boom)
    d._sonar_movement_tick(time.monotonic())
    assert ctl._sonar_movement is None


def test_the_frame_is_never_written_from_the_sonar(repo):
    """Wake detection, bed-exit and every rule on ``frame.movement`` / the actigraphy history
    read exactly what they read before: the echo goes to the stager beside the frame."""
    d = _daemon(repo)
    _store_sonar(repo, move_at=1770)
    frame = d._read_frame()
    before = (frame.movement, getattr(frame, "activity_history", None),
              getattr(frame, "activity_units", None), frame.presence,
              getattr(frame, "wearable_off_arm", None))
    d._biosignal_tick(frame, d.client.now())
    assert d.cycle.controller._sonar_movement is not None
    after = (frame.movement, getattr(frame, "activity_history", None),
             getattr(frame, "activity_units", None), frame.presence,
             getattr(frame, "wearable_off_arm", None))
    assert after == before
