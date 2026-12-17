"""New biosignals from the Watch and the iPhone, stored and turned into what the bed uses.

Streams (``signal_chunks``, one row per uploaded chunk; docs/BIOSIGNALS.md):

  kind            from                          rate     channels  becomes
  wrist_acc_lf    Watch accelerometer, averaged 5 Hz     3 (g)     breathing rate/regularity
                                                                     and pauses, wrist angle
                                                                     (turns, sleeping position)
  wrist_bcg       Watch accelerometer at 800 Hz  100 Hz  3 (g)     heartbeats (ballisto-
                  (CMBatchedSensorManager), 30 s                   cardiography) -> beat
                  windows while still, averaged                    intervals
  sonar           iPhone 19 kHz tone + mic,      10 Hz   2 (I, Q)  breathing without the
                  demodulated chest-motion phase                    Watch, pauses, and body
                                                                     movement for the live
                                                                     stage while no wrist
                                                                     counts arrive
                                                                     (recent_sonar_movement)
  audio_level     iPhone mic loudness (dBFS)     1 Hz    1         snore -> silence -> gasp
                                                                     pauses (airway report)
  camera_ppg      iPhone camera + torch, the     ~30 Hz  1         morning HRV + the stand
                  fingertip's pulse (red mean)                      test
  ecg             Apple Watch ECG app recording  512 Hz  1 (uV)    exact R-peaks: HRV
  beats           Apple's own beat-to-beat       0       1         beat intervals
                  series (HKHeartbeatSeriesSample),                   (Apple's overnight HRV
                  beat times from t0                                  readings)

  wrist_bcg_run   the Watch's CONTINUOUS 5-min    100 Hz   3 (g)     an unbroken beat-to-beat
                  heartbeat runs (twice an hour                     series (``rr_runs``) for
                  asleep), uploaded in 60-s parts                   the beat-pattern
                  sharing ``meta.run_t0``                           biomarkers

Every heartbeat source lands in ``rr_intervals`` with its own ``source``, so the autonomic
rescorer, SleepECG and the morning consensus read them like the Verity's beats. The signal
processing itself is in ``sleepctl.signals`` (pure, tested on synthetic signals).

Contiguous beat runs (``rr_runs`` table, read with :func:`rr_runs`): every beat-producing chunk
also files its beats with their exact times as unbroken runs, split wherever an interval is not
a plausible single beat (outside 250-2500 ms). ``rr_runs(conn, start_ts, end_ts)`` returns them
as ``[[(t, rr_ms), ...], ...]`` (``t`` = the unix time of the beat that ENDS the interval), plus
runs rebuilt from ``rr_intervals`` for sources with no exact runs in the window (the Verity /
H10 strap, history from before 2026-12-16). Re-exported as ``app.bridge.rr_runs``.
"""

from __future__ import annotations

import json
import statistics
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

KINDS: Dict[str, dict] = {
    "wrist_acc_lf": {"rate": (2.0, 10.0), "channels": 3, "max_n": 3 * 10 * 600},
    "wrist_bcg": {"rate": (50.0, 200.0), "channels": 3, "max_n": 3 * 200 * 60},
    "sonar": {"rate": (5.0, 25.0), "channels": 2, "max_n": 2 * 25 * 600},    # I, Q
    "audio_level": {"rate": (0.5, 2.0), "channels": 1, "max_n": 2 * 3600},
    "camera_ppg": {"rate": (15.0, 120.0), "channels": 1, "max_n": 120 * 180},
    # ECGs and Apple's beat series reach back years: the phone's one-time history backfill
    "ecg": {"rate": (128.0, 1024.0), "channels": 1, "max_n": 1024 * 60, "max_age_d": 1200},
    "beats": {"rate": (0.0, 0.0), "channels": 1, "max_n": 20000, "max_age_d": 1200},
    # one continuous run: up to 5.5 min at 200 Hz in one record, or 60-s parts of one run
    "wrist_bcg_run": {"rate": (50.0, 200.0), "channels": 3, "max_n": 3 * 200 * 330},
}
#: Chunks older than this many days are refused unless the kind says otherwise (``max_age_d``).
MAX_AGE_D = 14
#: rr_intervals.source for each beat-producing kind
BEAT_SOURCE = {"wrist_bcg": "watch_bcg", "ecg": "apple_ecg", "camera_ppg": "camera_ppg",
               "beats": "apple_hrv", "wrist_bcg_run": "watch_bcg"}
#: rr_runs.source for each beat-producing kind (the continuous Watch runs kept apart from the
#: 30-s windows, so a reader can ask for the long runs alone)
RUN_SOURCE = {"wrist_bcg": "watch_bcg", "ecg": "apple_ecg", "camera_ppg": "camera_ppg",
              "beats": "apple_hrv", "wrist_bcg_run": "watch_bcg_run"}
#: rr_runs.source -> the rr_intervals.source the same beats were filed under
RUN_TO_RR_SOURCE = {"watch_bcg_run": "watch_bcg"}
#: a beat interval outside this (seconds) is not one beat: the run is split there
RUN_IBI_S = (0.25, 2.5)
#: rr_intervals keeps 400 days (app.bridge); older beats (a history backfill) go to rr_runs only
RR_INTERVALS_MAX_AGE_D = 395
#: the continuous runs' raw 100 Hz data is large (~2.5 MB a night); its beats are kept for good
#: in rr_runs, the raw samples this long (for re-processing with a better detector)
RUN_RAW_KEEP_D = 60
#: the continuous runs are cut into 30-s windows (5 s overlap) for the BCG detector
RUN_SEG_S, RUN_STEP_S = 30.0, 25.0
MIN_QUALITY = 0.5
CHECKS_KV = "hrv_checks"

DDL = """CREATE TABLE IF NOT EXISTS signal_chunks (
    t0 REAL NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL,
    rate_hz REAL, channels INTEGER, n INTEGER, data TEXT NOT NULL, meta TEXT,
    received TEXT, PRIMARY KEY (t0, kind, source))"""


RUNS_DDL = """CREATE TABLE IF NOT EXISTS rr_runs (
    t0 REAL NOT NULL, t1 REAL NOT NULL, source TEXT NOT NULL, n INTEGER,
    beats TEXT NOT NULL, received TEXT, PRIMARY KEY (t0, source))"""


def ensure_schema(conn) -> None:
    conn.execute(DDL)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_signal_chunks_kind_t0 ON signal_chunks(kind, t0)")
    conn.execute(RUNS_DDL)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rr_runs_t1 ON rr_runs(t1)")


def _finite(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def _channels(values: List[float], channels: int) -> List[List[float]]:
    return [values[c::channels] for c in range(channels)]


def _insert_beats(conn, beat_times: List[float], source: str) -> int:
    """File beat intervals in rr_intervals, one row per <=120 beats, stamped at the row's last
    beat (UTC ISO) so time-windowed readers place them right."""
    bt = sorted(float(t) for t in beat_times)
    if len(bt) < 3 or bt[-1] < time.time() - RR_INTERVALS_MAX_AGE_D * 86400:
        return 0
    n = 0
    for k in range(1, len(bt), 120):
        seg = bt[k - 1:k + 120]
        rr = [round((b - a) * 1000.0, 1) for a, b in zip(seg, seg[1:]) if 0.25 <= b - a <= 2.5]
        if len(rr) < 2:
            continue
        at = datetime.fromtimestamp(seg[-1], timezone.utc)
        # the same beats filed before (a re-sent Apple series, the history backfill): once
        if conn.execute("SELECT 1 FROM rr_intervals WHERE source = ? AND n = ? AND ts >= ? AND "
                        "ts <= ? LIMIT 1",
                        (source, len(rr), (at - timedelta(milliseconds=10)).isoformat(),
                         (at + timedelta(milliseconds=10)).isoformat())).fetchone():
            continue
        conn.execute("INSERT INTO rr_intervals (ts, rr_ms, n, source) VALUES (?,?,?,?)",
                     (at.isoformat(), json.dumps(rr), len(rr), source))
        n += len(rr)
    return n


def _rmssd(beats: List[float]) -> Optional[float]:
    ibis = [(b - a) * 1000.0 for a, b in zip(beats, beats[1:])]
    d = [y - x for x, y in zip(ibis, ibis[1:])]
    if len(d) < 5:
        return None
    return round((sum(v * v for v in d) / len(d)) ** 0.5, 1)


def _kv_get(conn, key, default=None):
    try:
        r = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        return json.loads(r[0]) if r and r[0] else default
    except Exception:
        return default


def _kv_set(conn, key, value) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))


def _note_check(conn, rec: dict) -> None:
    checks = _kv_get(conn, CHECKS_KV, []) or []
    checks.append(rec)
    _kv_set(conn, CHECKS_KV, checks[-120:])


def _process(conn, kind: str, t0: float, rate: float, values: List[float], channels: int,
             meta: dict) -> dict:
    out: dict = {"kind": kind}
    try:
        if kind == "beats":
            beats = [t0 + float(v) for v in values]
            out.update(beats=len(beats), stored=_insert_beats(conn, beats, BEAT_SOURCE[kind]),
                       runs=_store_runs(conn, beats, RUN_SOURCE[kind]))
            return out
        if kind == "wrist_bcg_run":
            out.update(_process_run(conn, t0, meta))
            return out
        if kind == "wrist_bcg":
            from sleepctl.signals import bcg
            x, y, z = _channels(values, 3)
            r = bcg.beats(t0, rate, x, y, z, hr_hint_bpm=_finite(meta.get("hr_bpm")))
        elif kind == "ecg":
            from sleepctl.signals import ecg
            r = ecg.r_peaks(t0, rate, values)
        elif kind == "camera_ppg":
            from sleepctl.signals import ppg
            r = ppg.beats(t0, rate, values)
        else:
            return out                      # stored; processed when read
        q = float(r.get("quality") or 0.0)
        beats = list(r.get("beats") or [])
        out.update(beats=len(beats), quality=round(q, 2), hr_bpm=r.get("hr_bpm"))
        if q >= MIN_QUALITY and len(beats) >= 5:
            out["stored"] = _insert_beats(conn, beats, BEAT_SOURCE[kind])
            out["runs"] = _store_runs(conn, beats, RUN_SOURCE[kind])
        if kind in ("ecg", "camera_ppg") and q >= MIN_QUALITY:
            rec = {"t": t0, "source": kind, "hr_bpm": r.get("hr_bpm"),
                   "rmssd_ms": _rmssd([b for b in beats
                                       if meta.get("t_stand") is None or b < float(meta["t_stand"])])}
            t_stand = _finite(meta.get("t_stand"))
            if t_stand is not None:
                from sleepctl.signals import orthostatic
                st = orthostatic.stand_test(beats, t_stand)
                if st:
                    rec["stand"] = st
            _note_check(conn, rec)
            out["check"] = rec
    except Exception as exc:                # a bad chunk is stored, not fatal
        out["error"] = type(exc).__name__
    return out


def record_chunks(conn, chunks: List[dict], source: str = "app",
                  now: Optional[datetime] = None) -> dict:
    ensure_schema(conn)
    now = now or datetime.now(timezone.utc)
    stored, skipped, results = 0, 0, []
    duplicates = 0
    for c in list(chunks or [])[:50]:
        kind = str((c or {}).get("kind") or "")
        spec = KINDS.get(kind)
        t0 = _finite((c or {}).get("t0"))
        rate = _finite((c or {}).get("rate_hz")) or 0.0
        vals = [v for v in ((c or {}).get("values") or []) if _finite(v) is not None]
        ch = int((c or {}).get("channels") or spec["channels"] if spec else 1)
        max_age_d = (spec or {}).get("max_age_d", MAX_AGE_D)
        if (spec is None or t0 is None or not vals or len(vals) > spec["max_n"]
                or ch != spec["channels"] or len(vals) % ch
                or not (spec["rate"][0] <= rate <= spec["rate"][1])
                or t0 > now.timestamp() + 300 or t0 < now.timestamp() - max_age_d * 86400):
            skipped += 1
            continue
        meta = c.get("meta") if isinstance(c.get("meta"), dict) else {}
        src = str(c.get("source") or source)[:20]
        # The same chunk again (a retried upload, the phone's history backfill resuming): kept
        # once, and its beats are not filed a second time.
        prev = conn.execute("SELECT n FROM signal_chunks WHERE t0 = ? AND kind = ? AND source = ?",
                            (t0, kind, src)).fetchone()
        if prev is not None and prev[0] == len(vals):
            duplicates += 1
            continue
        conn.execute("INSERT OR REPLACE INTO signal_chunks (t0, kind, source, rate_hz, channels, n, "
                     "data, meta, received) VALUES (?,?,?,?,?,?,?,?,?)",
                     (t0, kind, src, rate, ch, len(vals),
                      json.dumps([round(float(v), 5) for v in vals]), json.dumps(meta),
                      now.isoformat()))
        stored += 1
        results.append(_process(conn, kind, t0, rate, [float(v) for v in vals], ch, meta))
    conn.commit()
    out = {"stored": stored, "skipped": skipped, "results": results}
    if duplicates:
        out["duplicates"] = duplicates
    return out


# --------------------------------------------------------------- contiguous beat runs (rr_runs)
def _split_runs(beat_times: List[float]) -> List[List[float]]:
    """Sorted, de-duplicated beat times cut wherever an interval is not one plausible beat."""
    bt = sorted(float(t) for t in beat_times if _finite(t) is not None)
    runs: List[List[float]] = []
    cur: List[float] = []
    for b in bt:
        if cur and b - cur[-1] < 1e-3:
            continue                                     # the same beat twice
        if cur and not (RUN_IBI_S[0] <= b - cur[-1] <= RUN_IBI_S[1]):
            runs.append(cur)
            cur = []
        cur.append(b)
    if cur:
        runs.append(cur)
    return [r for r in runs if len(r) >= 3]


def _store_runs(conn, beat_times: List[float], source: str) -> int:
    """File beat times as contiguous runs (exact times, offsets from the run's first beat).
    Idempotent: a run with the same first beat and source replaces itself."""
    n = 0
    received = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for run in _split_runs(beat_times):
        t0 = round(run[0], 3)
        conn.execute("INSERT OR REPLACE INTO rr_runs (t0, t1, source, n, beats, received) "
                     "VALUES (?,?,?,?,?,?)",
                     (t0, round(run[-1], 3), source, len(run) - 1,
                      json.dumps([round(b - t0, 3) for b in run]), received))
        n += 1
    return n


def _run_beats(t0: float, rate: float, chans: List[List[float]],
               hr_hint: Optional[float] = None) -> List[float]:
    """Beat times of one continuous wrist run: the BCG detector over 30-s windows that overlap
    by 5 s, each window owning the beats up to the middle of its overlaps (no beat twice, none
    from a window's filter edge). A window the detector rejects (you moved) leaves a hole, and
    the runs split there."""
    from sleepctl.signals import bcg
    n = min(len(c) for c in chans) if chans else 0
    seg, step = int(RUN_SEG_S * rate), int(RUN_STEP_S * rate)
    if n < int(bcg.MIN_DURATION_S * rate):
        return []
    starts = list(range(0, max(1, n - seg + 1), step))
    if starts[-1] + seg < n:
        starts.append(max(0, n - seg))                   # the tail
    half = (seg - step) / 2.0 / rate
    out: List[float] = []
    for i, a in enumerate(starts):
        b = min(n, a + seg)
        ta = t0 + a / rate
        r = bcg.beats(ta, rate, chans[0][a:b], chans[1][a:b], chans[2][a:b], hr_hint_bpm=hr_hint)
        if float(r.get("quality") or 0.0) < MIN_QUALITY:
            continue
        lo = ta + (half if i > 0 else -1.0)
        hi = (t0 + starts[i + 1] / rate + half) if i + 1 < len(starts) else t0 + n / rate + 1.0
        out.extend(float(x) for x in (r.get("beats") or []) if lo <= float(x) < hi)
    return sorted(out)


def _process_run(conn, t0: float, meta: dict) -> dict:
    """One part of a continuous Watch run arrived: stitch the parts there are (same
    ``meta.run_t0``, ordered by time), find the beats, and (re)file the run's beats in rr_runs.
    The beats go to rr_intervals once, when the last missing part arrives."""
    run_t0 = _finite(meta.get("run_t0"))
    run_t0 = t0 if run_t0 is None else run_t0
    parts = int(_finite(meta.get("parts")) or 1)
    rows = conn.execute("SELECT t0, rate_hz, data, meta FROM signal_chunks WHERE kind = "
                        "'wrist_bcg_run' AND t0 >= ? AND t0 <= ? ORDER BY t0",
                        (run_t0 - 1.0, run_t0 + 3600.0)).fetchall()
    have = []
    for rt0, rate, data, rmeta in rows:
        try:
            m = json.loads(rmeta) if rmeta else {}
            rr0 = _finite(m.get("run_t0"))
            if abs((rt0 if rr0 is None else rr0) - run_t0) < 1e-3:
                have.append((rt0, float(rate), json.loads(data)))
        except Exception:
            continue
    if not have:
        return {}
    rate = have[0][1]
    beats: List[float] = []
    # parts must butt up: a lost part leaves a hole, and the detector never runs across one
    seg_t0, chans = None, [[], [], []]
    for rt0, r, vals in have + [(None, rate, [])]:
        if rt0 is not None and seg_t0 is not None and \
                abs(rt0 - (seg_t0 + len(chans[0]) / rate)) <= 2.0 / rate and r == rate:
            for c, v in enumerate(_channels(vals, 3)):
                chans[c].extend(v)
            continue
        if seg_t0 is not None:
            beats.extend(_run_beats(seg_t0, rate, chans, _finite(meta.get("hr_bpm"))))
        if rt0 is None:
            break
        seg_t0, rate, chans = rt0, r, _channels(vals, 3)
    span_hi = have[-1][0] + len(have[-1][2]) / 3.0 / rate + 5.0
    conn.execute("DELETE FROM rr_runs WHERE source = ? AND t0 >= ? AND t0 <= ?",
                 (RUN_SOURCE["wrist_bcg_run"], run_t0 - 1.0, span_hi))
    out: dict = {"run_t0": run_t0, "parts": len(have), "of": parts, "beats": len(beats),
                 "runs": _store_runs(conn, beats, RUN_SOURCE["wrist_bcg_run"])}
    if len(have) >= parts:
        out["stored"] = _insert_beats(conn, beats, BEAT_SOURCE["wrist_bcg_run"])
    # the raw 100 Hz samples are large; the beats above are what is kept for good
    conn.execute("DELETE FROM signal_chunks WHERE kind = 'wrist_bcg_run' AND t0 < ?",
                 (time.time() - RUN_RAW_KEEP_D * 86400,))
    return out


def _iso_epoch(ts: str) -> Optional[float]:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


#: rebuilding runs from rr_intervals: a batch whose first beat lands within this many seconds of
#: where the run had got to continues it (the strap's batches are stamped when posted)
RR_CHAIN_TOL_S = 2.0


def _runs_from_rr_intervals(conn, lo: float, hi: float, skip_sources: set,
                            only: Optional[set]) -> List[dict]:
    """Contiguous runs rebuilt from ``rr_intervals`` (one row per batch, stamped at its last
    beat or when it was posted). Consecutive batches of one source chain while each batch's first
    beat falls within RR_CHAIN_TOL_S of the run's end; beat times then advance by the intervals
    themselves, so the RR sequence is exact and the clock is the batch stamps'."""
    lo_iso = datetime.fromtimestamp(lo - 5.0, timezone.utc).isoformat()
    hi_iso = datetime.fromtimestamp(hi + 600.0, timezone.utc).isoformat()
    try:
        rows = conn.execute("SELECT ts, rr_ms, source FROM rr_intervals WHERE ts >= ? AND ts <= ? "
                            "ORDER BY source, ts, id", (lo_iso, hi_iso)).fetchall()
    except Exception:
        return []
    out: List[dict] = []
    cur: Optional[dict] = None
    for ts, rr_json, src in rows:
        src = str(src or "")
        if src in skip_sources or (only is not None and src not in only):
            continue
        t_last = _iso_epoch(ts)
        try:
            rr = [float(v) for v in json.loads(rr_json) if _finite(v) is not None]
        except Exception:
            continue
        if t_last is None or not rr:
            continue
        first = t_last - sum(rr) / 1000.0
        if cur is None or cur["source"] != src or abs(first - cur["end"]) > RR_CHAIN_TOL_S:
            if cur is not None:
                out.append(cur)
            cur = {"source": src, "end": first, "beats": [], "exact": False}
        t = cur["end"]
        for v in rr:
            t += v / 1000.0
            cur["beats"].append((round(t, 3), round(v, 1)))
        cur["end"] = t
    if cur is not None:
        out.append(cur)
    return out


def rr_run_records(conn, start_ts: float, end_ts: float,
                   sources: Optional[List[str]] = None) -> List[dict]:
    """Every contiguous beat run in [start_ts, end_ts], clipped to it, oldest first:
    ``{"source", "t0", "t1", "n", "exact", "rr": [(t, rr_ms), ...]}``. ``exact`` runs come from
    ``rr_runs`` (beat times as measured); the others are rebuilt from ``rr_intervals`` (sources
    with no exact run in the window: the Verity / H10 strap, history from before rr_runs).
    ``t`` is the unix time of the beat that ends the interval. Runs are raw: artefacts inside a
    run (a missed or extra beat within 250-2500 ms) are the reader's to edit. ``sources`` limits
    to those names (rr_runs names: watch_bcg_run, watch_bcg, apple_hrv, apple_ecg, camera_ppg;
    rr_intervals names: verity, ...)."""
    ensure_schema(conn)
    lo, hi = float(start_ts), float(end_ts)
    only = set(sources) if sources else None
    runs: List[dict] = []
    covered: set = set()
    for t0, src, data in conn.execute(
            "SELECT t0, source, beats FROM rr_runs WHERE t1 >= ? AND t0 <= ? ORDER BY t0",
            (lo, hi)).fetchall():
        covered.add(RUN_TO_RR_SOURCE.get(src, src))
        if only is not None and src not in only:
            continue
        try:
            bt = [float(t0) + float(x) for x in json.loads(data)]
        except Exception:
            continue
        runs.append({"source": src, "exact": True,
                     "beats": [(round(b, 3), round((b - a) * 1000.0, 1))
                               for a, b in zip(bt, bt[1:])]})
    runs += _runs_from_rr_intervals(conn, lo, hi, covered, only)
    out = []
    for r in runs:
        rr = [(t, v) for t, v in r["beats"] if lo <= t <= hi]
        if len(rr) < 2:
            continue
        out.append({"source": r["source"], "t0": round(rr[0][0] - rr[0][1] / 1000.0, 3),
                    "t1": rr[-1][0], "n": len(rr), "exact": r["exact"], "rr": rr})
    out.sort(key=lambda r: (r["t0"], r["source"]))
    return out


def rr_runs(conn, start_ts: float, end_ts: float) -> List[List[tuple]]:
    """Contiguous RR series in [start_ts, end_ts]: ``[[(t, rr_ms), ...], ...]``, one list per
    unbroken run, oldest first (``t`` = unix time of the beat ending the interval). Runs of
    different sources may overlap in time (a strap and the Watch the same night):
    :func:`rr_run_records` says which is which. Re-exported as ``app.bridge.rr_runs``."""
    return [r["rr"] for r in rr_run_records(conn, start_ts, end_ts)]


def chunks(conn, kind: str, lo: float, hi: float) -> List[dict]:
    ensure_schema(conn)
    rows = conn.execute("SELECT t0, rate_hz, channels, data, meta, source FROM signal_chunks "
                        "WHERE kind = ? AND t0 >= ? AND t0 <= ? ORDER BY t0",
                        (kind, lo - 600, hi)).fetchall()
    out = []
    for t0, rate, ch, data, meta, src in rows:
        try:
            vals = json.loads(data)
        except Exception:
            continue
        out.append({"t0": t0, "rate_hz": rate, "channels": ch, "values": vals,
                    "meta": json.loads(meta) if meta else {}, "source": src})
    return out


def _stitch(rows: List[dict], lo: float, hi: float):
    """Contiguous-enough chunks of one kind/rate as (t0, rate, per-channel lists)."""
    if not rows:
        return None
    rate = rows[0]["rate_hz"]
    ch = rows[0]["channels"]
    t_start = rows[0]["t0"]
    chans: List[List[float]] = [[] for _ in range(ch)]
    for r in rows:
        if r["rate_hz"] != rate or r["channels"] != ch:
            continue
        expect = t_start + len(chans[0]) / rate
        gap = r["t0"] - expect
        if gap > 5.0:                                    # a hole: restart after it
            t_start, chans = r["t0"], [[] for _ in range(ch)]
        elif gap < -1.0:                                 # overlap: skip duplicate
            continue
        for c, vals in enumerate(_channels(r["values"], ch)):
            chans[c].extend(vals)
    return t_start, rate, chans


def _sonar_trace(i: List[float], q: List[float]) -> List[float]:
    """The sonar echo's in-phase/quadrature pair as one breathing trace: chest motion moves the
    echo around a fixed point (the room's static reflections), so the pair's main direction of
    motion, with that point removed, follows the breath."""
    import numpy as np
    a = np.column_stack([np.asarray(i, float), np.asarray(q, float)])
    if a.shape[0] < 3:
        return list(a[:, 0]) if a.size else []
    a = a - a.mean(axis=0)
    _, _, vt = np.linalg.svd(a, full_matrices=False)
    return list(a @ vt[0])


def _breath_input(conn, lo: float, hi: float, kinds=("wrist_acc_lf", "sonar")):
    """(t0, rate, channels for sleepctl.signals.respiration, kind): wrist motion (3 axes) if
    there is any in [lo, hi], else the phone's sonar as one trace; or None. ``kinds`` limits
    (and orders) the inputs tried."""
    for kind in kinds:
        st = _stitch(chunks(conn, kind, lo, hi), lo, hi)
        if not (st and st[2] and st[2][0]):
            continue
        if kind == "sonar":
            t0, rate, ch = st
            return t0, rate, [_sonar_trace(ch[0], ch[1])], "sonar"
        return st[0], st[1], st[2], kind
    return None


def recent_breathing(conn, now: Optional[float] = None, minutes: float = 3.0) -> Optional[dict]:
    """The latest breathing window from the wrist (else the sonar): ``{"t", "rate_bpm", "cv",
    "quality", "source"}`` or None. For the controller's live respiration input.

    The wrist is tried first; when it gives no clean window (a Watch off the wrist or on its
    charger sends a flat trace, an old build kept sending it) the phone's sonar still can --
    the nights the Watch misses are the nights the sonar runs (services.sonar_directive)."""
    now = now or datetime.now(timezone.utc).timestamp()
    for kind in ("wrist_acc_lf", "sonar"):
        rb = _recent_breathing_of(conn, now, minutes, kind)
        if rb:
            return rb
    return None


def _recent_breathing_of(conn, now: float, minutes: float, kind: str) -> Optional[dict]:
    """``recent_breathing`` from one input (``wrist_acc_lf`` or ``sonar``), or None."""
    from sleepctl.signals import respiration
    bi = _breath_input(conn, now - minutes * 60, now, kinds=(kind,))
    if not bi:
        return None
    t0, rate, ch, kind = bi
    if len(ch[0]) < rate * 60:
        return None
    wins = respiration.breathing_windows(t0, rate, *ch)
    good = [w for w in wins if w.get("rate_bpm") and (w.get("quality") or 0) >= MIN_QUALITY]
    if good and now - good[-1]["t"] <= 180:
        w = good[-1]
        return {"t": w["t"], "rate_bpm": w["rate_bpm"], "cv": w.get("cv"),
                "quality": w.get("quality"), "source": kind}
    return None


def _sonar_runs(conn, lo: float, hi: float) -> List[tuple]:
    """The phone's sonar in [lo, hi] as contiguous runs ``[(t0, rate, I, Q), ...]``. Unlike
    ``_stitch`` every run is kept: movement needs the whole window for its baseline, and a
    filter must never run across a hole. A chunk that does not parse is skipped."""
    runs: List[list] = []
    for r in chunks(conn, "sonar", lo, hi):
        try:
            rate = float(r["rate_hz"])
            vals = r["values"]
            if int(r["channels"]) != 2 or not rate > 0 or len(vals) < 4 or len(vals) % 2:
                continue
            t0 = float(r["t0"])
            i, q = [float(v) for v in vals[0::2]], [float(v) for v in vals[1::2]]
        except Exception:
            continue
        cur = runs[-1] if runs else None
        gap = None if cur is None else t0 - (cur[0] + len(cur[2]) / cur[1])
        if cur is not None and cur[1] == rate and -1.0 <= gap <= 1.0:
            cur[2].extend(i)
            cur[3].extend(q)
        elif cur is not None and gap < -1.0:
            continue                                     # overlap: a duplicate upload
        else:
            runs.append([t0, rate, i, q])
    return [tuple(r) for r in runs]


#: Minutes of sonar the movement reading takes its baseline from.
SONAR_MOVEMENT_WINDOW_MIN = 30.0


def recent_sonar_movement(conn, now: Optional[float] = None,
                          minutes: float = SONAR_MOVEMENT_WINDOW_MIN,
                          breathing: Optional[dict] = None) -> Optional[dict]:
    """Body movement from the phone's sonar echo over the last ``minutes``, for the live stage
    on a night the wrist is not measuring it (``sleepctl.signals.sonar_motion``: the echo's
    energy above the breathing band against the window's own still level)::

        {"t", "index" 0..1, "moving_frac", "last_move_age_s", "still_s", "body_seen",
         "quality", "n_blocks", "source": "phone_sonar", "confidence": 0.5}

    None when there is no fresh sonar, too little of it, no tone in it, or anything fails.
    ``body_seen`` says the same echo shows breathing right now (``breathing``, a
    ``recent_breathing`` result, is used when it came from the sonar; else it is looked for
    here): only then is its stillness the sleeper's and not an empty room's."""
    try:
        from sleepctl.signals import sonar_motion
        now = float(now) if now is not None else datetime.now(timezone.utc).timestamp()
        lo = now - float(minutes) * 60.0
        blocks: list = []
        for t0, rate, i, q in _sonar_runs(conn, lo, now + 5.0):
            blocks.extend(b for b in sonar_motion.blocks(t0, rate, i, q)
                          if b[1] > lo and b[1] <= now + 5.0)
        if not blocks or now - max(b[1] for b in blocks) > sonar_motion.MAX_AGE_S:
            return None
        seen = False
        try:
            br = breathing if (breathing or {}).get("source") == "sonar" else \
                _recent_breathing_of(conn, now, 3.0, "sonar")
            seen = bool(br and br.get("rate_bpm") and abs(now - float(br.get("t"))) <= 180.0
                        and float(br.get("quality") or 0.0) >= MIN_QUALITY)
        except Exception:
            seen = False
        return sonar_motion.summarize(blocks, body_seen=seen)
    except Exception:
        return None


def night_summary(conn, lo: float, hi: float, snore_times: Optional[List[float]] = None) -> dict:
    """The night's breathing, pauses, turns and sleeping positions (with where the snoring was),
    and the phone's snore->silence->gasp pauses. Any part missing is left out."""
    from sleepctl.signals import audio_apnea, posture, respiration
    out: dict = {}
    bi = _breath_input(conn, lo, hi)
    if bi:
        t0, rate, ch, _kind = bi
        wins = [w for w in respiration.breathing_windows(t0, rate, *ch)
                if w.get("rate_bpm") and (w.get("quality") or 0) >= MIN_QUALITY]
        if wins:
            out["breathing_rate_bpm"] = round(statistics.median(w["rate_bpm"] for w in wins), 1)
            cvs = [w["cv"] for w in wins if w.get("cv") is not None]
            out["breathing_cv"] = round(statistics.median(cvs), 3) if cvs else None
        br = respiration.breath_times(t0, rate, *ch)
        ps = respiration.pauses(br, respiration.still_spans(t0, rate, *ch))
        out["breathing_pauses"] = len(ps)
        out["breathing_pauses_per_h"] = round(len(ps) / max(0.5, (hi - lo) / 3600.0), 1)
        if len(ch) == 3:
            ang = posture.wrist_angles(t0, rate, *ch)
            if ang:
                out["turns"] = len(posture.turns(ang))
                labels = posture.clusters(ang)
                if labels:
                    snores = sorted(snore_times or [])
                    pos: Dict[int, dict] = {}
                    for a, lab in zip(ang, labels):
                        e = pos.setdefault(lab, {"minutes": 0, "snores": 0, "vec": []})
                        e["minutes"] += 1
                        e["snores"] += sum(1 for s in snores if a["t"] - 30 <= s < a["t"] + 30)
                    out["positions"] = [{"cluster": k, "minutes": v["minutes"],
                                         "snores": v["snores"]}
                                        for k, v in sorted(pos.items())]
    lv = chunks(conn, "audio_level", lo, hi)
    st2 = _stitch(lv, lo, hi)
    if st2:
        t0, rate, ch = st2
        out["audio_pauses"] = len(audio_apnea.pauses_from_audio(t0, rate, ch[0], snore_times or []))
    return out


def derived_events(conn, lo: float, hi: float, emit_after: Optional[float] = None,
                   snore_times: Optional[List[float]] = None) -> List[dict]:
    """Night events derived from the new signals in [lo, hi] (only those after ``emit_after``,
    so overlapping 15-min looks don't log one pause twice): ``breath_pause`` (wrist motion or
    sonar breathing gaps while still, and the snore->silence->gasp sound pattern) and ``turn``
    (a held change of wrist orientation). For night_events.record(source="derived")."""
    from sleepctl.signals import audio_apnea, posture, respiration
    after = lo if emit_after is None else emit_after
    out: List[dict] = []
    bi = _breath_input(conn, lo, hi)
    if bi:
        t0, rate, ch, _kind = bi
        for p in respiration.pauses(respiration.breath_times(t0, rate, *ch),
                                    respiration.still_spans(t0, rate, *ch)):
            if after < p["t"] <= hi:
                out.append({"t": p["t"], "kind": "breath_pause", "value": p.get("duration_s")})
        if len(ch) == 3:
            for t in posture.turns(posture.wrist_angles(t0, rate, *ch)):
                t = t["t"] if isinstance(t, dict) else t
                if after < t <= hi:
                    out.append({"t": t, "kind": "turn"})
    st2 = _stitch(chunks(conn, "audio_level", lo, hi), lo, hi)
    if st2:
        if snore_times is None:
            from sleepctl.learning import night_events
            snore_times = [t for t, _, _ in night_events.events_between(conn, lo - 120, hi,
                                                                         kinds=("snore",))]
        t0, rate, ch = st2
        for p in audio_apnea.pauses_from_audio(t0, rate, ch[0], snore_times):
            if after < p["t"] <= hi:
                out.append({"t": p["t"], "kind": "breath_pause", "value": p.get("duration_s")})
    return out


# ------------------------------------------------------------------ the automatic stand test
#: Movement counts (PIM per 2-s window, the Watch's actigraphy) for "still" and "walking".
STILL_PIM = 3.0
WALK_PIM = 25.0


def find_stand(acc: List[tuple], lo: float, hi: float) -> Optional[float]:
    """The moment you got up: the first sustained walking (3+ windows over WALK_PIM) in
    [lo, hi] that follows at least 60 s of lying still. ``acc`` = [(unix, pim)]."""
    acc = sorted((t, v) for t, v in acc if lo - 300 <= t <= hi)
    for i in range(len(acc)):
        t, v = acc[i]
        if t < lo or v < WALK_PIM:
            continue
        run = [x for x in acc[i:i + 3] if x[1] >= WALK_PIM]
        before = [x for x in acc if t - 90 <= x[0] < t - 5]
        if len(run) == 3 and run[-1][0] - t <= 10 and len(before) >= 15 \
                and statistics.median(v2 for _, v2 in before) <= STILL_PIM:
            return t
    return None


def stand_from_hr(hr: List[tuple], t_stand: float) -> Optional[dict]:
    """The stand test from the Watch's heart-rate samples (a reading every few seconds):
    lying = median of the 2 min before, peak = highest 5-s value 0-20 s after, 30 s = mean 25-35 s."""
    lying = [v for t, v in hr if t_stand - 120 <= t < t_stand - 5]
    early = [v for t, v in hr if t_stand <= t <= t_stand + 20]
    late = [v for t, v in hr if t_stand + 25 <= t <= t_stand + 35]
    if len(lying) < 5 or len(early) < 2:
        return None
    hl = statistics.median(lying)
    peak = max(early)
    out = {"hr_lying": round(hl, 1), "hr_peak": round(peak, 1),
           "hr_30s": round(statistics.fmean(late), 1) if late else None,
           "rise_bpm": round(peak - hl, 1), "auto": True}
    return out if 0 <= out["rise_bpm"] <= 70 else None


def auto_stand_test(conn, around: float, window_s: float = 900.0) -> Optional[dict]:
    """Run the stand test on the morning's getting-up, found in the Watch's stream near
    ``around`` (the session's end). Records it as a morning check; returns it or None."""
    from sleepctl.learning.eeg_calibration import _dense_series
    hr, acc = _dense_series(conn, around - window_s, around + window_s)
    t = find_stand(acc, around - window_s, around + window_s)
    if t is None:
        return None
    st = stand_from_hr(hr, t)
    if st is None:
        return None
    rec = {"t": t, "source": "auto_stand", "hr_bpm": st["hr_lying"], "rmssd_ms": None, "stand": st}
    checks = _kv_get(conn, CHECKS_KV, []) or []
    if any(abs(float(c.get("t") or 0) - t) < 600 for c in checks):
        return None                                  # already recorded this getting-up
    _note_check(conn, rec)
    conn.commit()
    return rec


def latest_check(conn, within_h: float = 18.0) -> Optional[dict]:
    checks = _kv_get(conn, CHECKS_KV, []) or []
    if not checks:
        return None
    c = checks[-1]
    if datetime.now(timezone.utc).timestamp() - float(c.get("t") or 0) > within_h * 3600:
        return None
    base = [x.get("rmssd_ms") for x in checks[:-1] if x.get("rmssd_ms")]
    out = dict(c)
    if len(base) >= 5 and c.get("rmssd_ms"):
        med = statistics.median(base)
        out["rmssd_vs_usual"] = round(c["rmssd_ms"] / med, 2) if med else None
    rises = [x["stand"]["rise_bpm"] for x in checks[:-1] if (x.get("stand") or {}).get("rise_bpm")]
    if len(rises) >= 5 and (c.get("stand") or {}).get("rise_bpm") is not None:
        out["stand_rise_vs_usual"] = round(c["stand"]["rise_bpm"] - statistics.median(rises), 1)
    return out


__all__ = ["record_chunks", "chunks", "recent_breathing", "recent_sonar_movement",
           "night_summary", "latest_check",
           "KINDS", "BEAT_SOURCE"]
