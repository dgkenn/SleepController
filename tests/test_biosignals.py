"""The new biosignals end to end on the box (sleepctl/learning/biosignals.py): chunks in,
breathing / pauses / turns / beats / the automatic stand test out. docs/BIOSIGNALS.md."""
import json
import math
import sqlite3
from datetime import datetime, timezone

import numpy as np

from sleepctl.learning import biosignals as bs
from sleepctl.learning import night_events as ne

NOW = datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc)
T_NOW = NOW.timestamp()


def _conn():
    c = sqlite3.connect(":memory:")
    c.executescript("""
        CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE rr_intervals (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
                                   rr_ms TEXT NOT NULL, n INTEGER, source TEXT);
        CREATE TABLE sensor_samples (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
                                     hr REAL, hrv REAL, movement REAL, source TEXT, fs REAL,
                                     n_samples INTEGER, hr_frozen INTEGER, not_worn INTEGER);
        CREATE TABLE actigraphy (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
                                 pim REAL, zcm INTEGER, mad REAL, std REAL, pmax REAL, n INTEGER,
                                 fs REAL);
    """)
    bs.ensure_schema(c)
    ne.ensure_schema(c)
    return c


def _wrist(t0, seconds, bpm=15.0, pause=None, rate=5.0):
    """Still wrist, breathing at ``bpm`` (a small rocking on two axes); ``pause`` = (start s,
    length s) with no breathing."""
    n = int(seconds * rate)
    t = np.arange(n) / rate
    b = 0.004 * np.sin(2 * math.pi * bpm / 60.0 * (t0 + t))      # continuous across chunks
    if pause:
        b[(t >= pause[0]) & (t < pause[0] + pause[1])] = 0.0
    rng = np.random.default_rng(1)
    x = 0.1 + b + rng.normal(0, 0.0003, n)
    y = -0.2 + 0.5 * b + rng.normal(0, 0.0003, n)
    z = -0.97 + rng.normal(0, 0.0003, n)
    vals = np.column_stack([x, y, z]).ravel().tolist()
    return {"kind": "wrist_acc_lf", "t0": t0, "rate_hz": rate, "channels": 3, "values": vals}


def test_chunks_are_validated_and_stored():
    c = _conn()
    good = _wrist(T_NOW - 120, 60)
    bad_rate = dict(good, rate_hz=400)
    bad_kind = dict(good, kind="eeg")
    odd = dict(good, values=good["values"][:-1])
    r = bs.record_chunks(c, [good, bad_rate, bad_kind, odd], now=NOW)
    assert r["stored"] == 1 and r["skipped"] == 3
    got = bs.chunks(c, "wrist_acc_lf", T_NOW - 200, T_NOW)
    assert len(got) == 1 and len(got[0]["values"]) == len(good["values"])


def test_wrist_breathing_rate_reaches_the_live_frame_input():
    c = _conn()
    chunks = [_wrist(T_NOW - 300 + 30 * i, 30) for i in range(10)]
    bs.record_chunks(c, chunks, now=NOW)
    rb = bs.recent_breathing(c, now=T_NOW, minutes=5)
    assert rb is not None and rb["source"] == "wrist_acc_lf"
    assert abs(rb["rate_bpm"] - 15.0) < 1.5


def test_sonar_echo_gives_breathing_when_there_is_no_watch():
    c = _conn()
    rate = 10.0
    n = int(300 * rate)
    t = np.arange(n) / rate
    phi = 0.6 * np.sin(2 * math.pi * 12.0 / 60.0 * t)            # 12 breaths/min
    i = 0.30 + 0.02 * np.cos(phi + 0.4)
    q = 0.20 + 0.02 * np.sin(phi + 0.4)
    vals = np.column_stack([i, q]).ravel().tolist()
    bs.record_chunks(c, [{"kind": "sonar", "t0": T_NOW - 300, "rate_hz": rate, "channels": 2,
                          "values": vals}], now=NOW)
    rb = bs.recent_breathing(c, now=T_NOW, minutes=5)
    assert rb is not None and rb["source"] == "sonar"
    assert abs(rb["rate_bpm"] - 12.0) < 1.5


def test_sonar_still_gives_breathing_when_the_wrist_trace_is_flat():
    """A Watch off the wrist (or on its charger) still sends a flat wrist trace: the sonar the
    phone runs on those nights must not be shadowed by it (fix #5, full-night coverage)."""
    c = _conn()
    rate = 5.0
    n = int(300 * rate)
    rng = np.random.default_rng(2)
    flat = np.column_stack([0.1 + rng.normal(0, 0.00002, n), -0.2 + rng.normal(0, 0.00002, n),
                            -0.97 + rng.normal(0, 0.00002, n)]).ravel().tolist()
    srate = 10.0
    sn = int(300 * srate)
    t = np.arange(sn) / srate
    phi = 0.6 * np.sin(2 * math.pi * 12.0 / 60.0 * t)
    vals = np.column_stack([0.30 + 0.02 * np.cos(phi + 0.4),
                            0.20 + 0.02 * np.sin(phi + 0.4)]).ravel().tolist()
    bs.record_chunks(c, [{"kind": "wrist_acc_lf", "t0": T_NOW - 300, "rate_hz": rate,
                          "channels": 3, "values": flat},
                         {"kind": "sonar", "t0": T_NOW - 300, "rate_hz": srate, "channels": 2,
                          "values": vals}], now=NOW)
    rb = bs.recent_breathing(c, now=T_NOW, minutes=5)
    assert rb is not None and rb["source"] == "sonar"
    assert abs(rb["rate_bpm"] - 12.0) < 1.5


def test_breathing_pause_becomes_a_night_event_once():
    c = _conn()
    lo = T_NOW - 900
    chunks = [_wrist(lo + 60 * k, 60, pause=(30, 20) if k == 7 else None) for k in range(15)]
    bs.record_chunks(c, chunks, now=NOW)
    evs = bs.derived_events(c, lo, T_NOW, emit_after=lo)
    pauses = [e for e in evs if e["kind"] == "breath_pause"]
    assert pauses, evs
    assert any(abs(e["t"] - (lo + 7 * 60 + 30)) < 10 for e in pauses)
    # a later look past the same span does not log it again
    assert not [e for e in bs.derived_events(c, lo, T_NOW, emit_after=T_NOW - 5)
                if e["kind"] == "breath_pause"]
    ne.record(c, evs, source="derived", now=NOW)
    got = ne.events_between(c, lo, T_NOW, kinds=("breath_pause",))
    assert len(got) == len(pauses)


def test_apple_beats_go_into_the_beat_history():
    c = _conn()
    offsets = list(np.cumsum(np.full(60, 0.9)))
    r = bs.record_chunks(c, [{"kind": "beats", "t0": T_NOW - 120, "rate_hz": 0, "channels": 1,
                              "values": offsets}], now=NOW)
    assert r["results"][0]["stored"] >= 1
    rows = c.execute("SELECT rr_ms, source FROM rr_intervals").fetchall()
    assert rows and all(s == "apple_hrv" for _, s in rows)
    rr = [v for row, _ in rows for v in json.loads(row)]
    assert all(abs(v - 900) < 2 for v in rr)


def test_a_bad_chunk_never_breaks_the_batch():
    c = _conn()
    junk = {"kind": "wrist_bcg", "t0": T_NOW - 60, "rate_hz": 100, "channels": 3,
            "values": [0.0] * 300}
    r = bs.record_chunks(c, [junk, _wrist(T_NOW - 120, 60)], now=NOW)
    assert r["stored"] == 2
    assert r["results"][0].get("stored") in (None, 0)


def _iso(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat()


def test_stand_test_finds_getting_up_on_its_own():
    c = _conn()
    t_up = T_NOW - 600
    for k in range(-300, 300, 2):
        t = t_up + k
        moving = 0 <= k < 120
        c.execute("INSERT INTO actigraphy (ts, pim) VALUES (?, ?)", (_iso(t), 60.0 if moving else 1.0))
        hr = 56.0 if k < 0 else (82.0 if k < 20 else 70.0)
        c.execute("INSERT INTO sensor_samples (ts, hr, source) VALUES (?, ?, 'apple_watch')",
                  (_iso(t), hr))
    c.commit()
    rec = bs.auto_stand_test(c, around=t_up + 60)
    assert rec is not None and rec["source"] == "auto_stand"
    assert abs(rec["t"] - t_up) <= 4
    st = rec["stand"]
    assert abs(st["hr_lying"] - 56) < 1 and st["rise_bpm"] > 20
    # once per getting-up
    assert bs.auto_stand_test(c, around=t_up + 60) is None


def test_no_stand_test_without_a_still_spell_first():
    c = _conn()
    t_up = T_NOW - 600
    for k in range(-300, 300, 2):
        c.execute("INSERT INTO actigraphy (ts, pim) VALUES (?, ?)", (_iso(t_up + k), 60.0))
        c.execute("INSERT INTO sensor_samples (ts, hr) VALUES (?, ?)", (_iso(t_up + k), 70.0))
    c.commit()
    assert bs.auto_stand_test(c, around=t_up) is None
