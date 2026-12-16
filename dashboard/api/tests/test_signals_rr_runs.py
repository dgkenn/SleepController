"""Contiguous beat runs (docs/BIOSIGNALS.md): the Watch's continuous 5-min heartbeat runs,
Apple's heartbeat series (incl. the history backfill) and the strap's rr_intervals, read back as
``app.bridge.rr_runs(conn, start_ts, end_ts) -> [[(t, rr_ms), ...], ...]``."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import numpy as np

from app import bridge


def _conn():
    from app.db import get_repo
    return get_repo()


def _synth_bcg(t_len=300.0, bpm=62.0, fs=100.0, seed=0, noise=0.0005, amp=0.004):
    """Wrist accelerometer with a heartbeat jolt at each beat (as tests/test_signals.py)."""
    rng = np.random.default_rng(seed)
    n = int(t_len * fs)
    t = np.arange(n) / fs
    truth, c = [], 0.5
    while c < t_len - 0.5:
        truth.append(c)
        c += 60.0 / bpm * (1 + rng.uniform(-0.05, 0.05))
    burst = np.zeros(n)
    for b in truth:
        i = int(b * fs)
        tt = t[i:i + int(0.5 * fs)] - b
        burst[i:i + tt.size] += np.exp(-tt / 0.06) * np.sin(2 * np.pi * 8.0 * tt)
    d = np.array([0.3, 0.8, 0.5])
    d /= np.linalg.norm(d)
    g = np.array([0.1, -0.2, -0.97])
    X = [g[i] + amp * d[i] * burst + rng.normal(0, noise, n) for i in range(3)]
    return np.asarray(truth), np.column_stack(X)


def _run_parts(t0, xyz, fs=100.0, part_s=60.0):
    per = int(part_s * fs)
    parts = []
    k = (len(xyz) + per - 1) // per
    for p in range(k):
        seg = xyz[p * per:(p + 1) * per]
        parts.append({"kind": "wrist_bcg_run", "t0": t0 + p * per / fs, "rate_hz": fs,
                      "channels": 3, "values": [round(float(v), 5) for v in seg.ravel()],
                      "source": "watch",
                      "meta": {"run_t0": t0, "part": p, "parts": k, "hr_bpm": 62}})
    return parts


def test_continuous_watch_run_is_one_contiguous_rr_series(auth_client):
    t0 = float(int(time.time()) - 3600)
    truth, xyz = _synth_bcg()
    parts = _run_parts(t0, xyz)
    assert len(parts) == 5
    # out of order, one part at a time (as the Watch's upload queue may), then all again
    for p in [parts[0], parts[2], parts[1], parts[4], parts[3]]:
        r = auth_client.post("/signals/ingest", json={"chunks": [p]})
        assert r.status_code == 200, r.text
        assert r.json()["stored"] == 1
    again = auth_client.post("/signals/ingest", json={"chunks": parts}).json()
    assert again["stored"] == 0 and again["duplicates"] == 5

    repo = _conn()
    try:
        runs = bridge.rr_runs(repo.conn, t0 - 10, t0 + 400)
        recs = bridge.rr_run_records(repo.conn, t0 - 10, t0 + 400, sources=["watch_bcg_run"])
        n_rr = repo.conn.execute("SELECT COALESCE(SUM(n), 0) FROM rr_intervals WHERE "
                                 "source = 'watch_bcg' AND ts >= ?",
                                 (datetime.fromtimestamp(t0 - 10, timezone.utc).isoformat(),)
                                 ).fetchone()[0]
    finally:
        repo.close()
    assert runs and all(isinstance(r, list) and isinstance(r[0], tuple) for r in runs)
    longest = max(recs, key=lambda r: r["n"])
    assert longest["exact"] and longest["t1"] - longest["t0"] >= 270      # >= 4.5 min unbroken
    rr = np.array([v for _, v in longest["rr"]])
    true_rr = np.diff(truth) * 1000.0
    assert abs(np.median(rr) - np.median(true_rr)) < 15
    # times advance by the intervals: t[i] - t[i-1] == rr[i] / 1000
    ts = np.array([t for t, _ in longest["rr"]])
    assert np.allclose(np.diff(ts) * 1000.0, rr[1:], atol=1.0)
    # filed in the beat history once (not once per part, not again on the re-send)
    assert 0 < n_rr <= len(truth) + 5


def test_apple_heartbeat_series_runs_and_old_history(auth_client):
    """Apple's beat series from the history backfill (a year back) is accepted, stored once
    however often it is re-sent, and comes back as an exact run."""
    t_old = time.time() - 300 * 86400
    beats = [round(0.9 * i + (0.02 if i % 2 else 0.0), 3) for i in range(80)]
    chunk = {"kind": "beats", "t0": t_old, "rate_hz": 0, "channels": 1, "values": beats,
             "source": "apple_hrv"}
    too_old = dict(chunk, t0=time.time() - 1300 * 86400)
    r = auth_client.post("/signals/ingest", json={"chunks": [chunk, too_old]}).json()
    assert r["stored"] == 1 and r["skipped"] == 1
    r2 = auth_client.post("/signals/ingest", json={"chunks": [chunk]}).json()
    assert r2["stored"] == 0 and r2["duplicates"] == 1
    repo = _conn()
    try:
        recs = bridge.rr_run_records(repo.conn, t_old - 5, t_old + 120)
        n_rr = repo.conn.execute("SELECT COUNT(*) FROM rr_intervals WHERE source = 'apple_hrv' "
                                 "AND ts >= ? AND ts <= ?",
                                 (datetime.fromtimestamp(t_old - 5, timezone.utc).isoformat(),
                                  datetime.fromtimestamp(t_old + 120, timezone.utc).isoformat())
                                 ).fetchone()[0]
    finally:
        repo.close()
    assert len(recs) == 1 and recs[0]["source"] == "apple_hrv" and recs[0]["exact"]
    assert recs[0]["n"] == 79
    assert n_rr == 1          # 79 intervals = one rr_intervals row, not two


def test_runs_split_where_a_beat_is_missing(client):
    from sleepctl.learning import biosignals as bs
    beats = [100.0 + 1.0 * i for i in range(30)] + [100.0 + 33.0 + 1.0 * i for i in range(30)]
    runs = bs._split_runs(beats)
    assert [len(r) for r in runs] == [30, 30]


def test_strap_rr_intervals_are_rebuilt_into_runs(client):
    """The Verity's batches (stamped when posted) chain into one run while each batch starts
    where the last ended; a 20-s dropout starts a new run."""
    repo = _conn()
    try:
        t = float(int(time.time()) - 7200)
        start = t
        rows = []
        for k in range(60):                        # 60 batches of 2 beats at 1000 ms
            if k == 30:
                t += 20.0                          # the strap lost contact
            t += 2.0
            stamp = t + (0.4 if k % 3 == 0 else 0.0)   # posting jitter
            rows.append((datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                         json.dumps([1000.0, 1000.0]), 2, "verity"))
        repo.conn.executemany("INSERT INTO rr_intervals (ts, rr_ms, n, source) VALUES (?,?,?,?)",
                              rows)
        repo.conn.commit()
        recs = bridge.rr_run_records(repo.conn, start - 1, t + 5, sources=["verity"])
        runs = bridge.rr_runs(repo.conn, start - 1, t + 5)
    finally:
        repo.close()
    assert [r["n"] for r in recs] == [60, 60]
    assert all(not r["exact"] for r in recs)
    assert all(v == 1000.0 for r in recs for _, v in r["rr"])
    assert len([r for r in runs if len(r) == 60]) >= 2


def test_watch_reply_carries_the_run_directive(auth_client):
    r = auth_client.post("/watch/ingest", json={"samples": [{"hr": 60}]})
    assert r.status_code == 200, r.text
    cap = r.json()["capture"]
    assert cap["bcg_run_every_s"] >= 0 and cap.get("run_reason")
