"""Control bridge: the API↔daemon contract.

The daemon OWNS the device. The API never calls pyEight; it enqueues a command the daemon
applies on its next tick, and reads the daemon's ``runtime_state`` snapshot for status. This
keeps control race-free and means a UI/API crash can never disrupt the closed loop.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone

VALID_COMMANDS = {
    "start", "pause", "resume", "stop", "safe_default",
    "set_mode", "set_temp", "nudge_temp", "set_wake", "clear_wake",
    # Eight Sleep app parity
    "power_on", "power_off", "away_on", "away_off", "prime",
    # The other side of the bed's own temperature (settings_kv, applied by the daemon)
    "set_sides",
    # Preheat / pre-cool before you get in ({"dial": +-1..5}), and stop it (daemon bed_prep.py)
    "bed_prep", "bed_prep_stop",
    # On-demand onset induction + nap sessions
    "induce_sleep", "start_nap", "end_session",
    # The alarm turned off entirely while it rings; the night goes on
    "alarm_off",
    # Home/away (phone geofence): arrived home; dim the room for bed now
    "arrived_home", "wind_down_now",
    # The whole smart-wake sequence now (bed vibration, room lights, therapy lamp)
    "wake_test",
    # Autopilot on/off ({"enabled": bool})
    "autopilot",
    # On-bed self-test / thermal calibration battery
    "self_test", "self_test_cancel",
    # Interactive in-bed comfort mapping sweep
    "comfort_cal_start", "comfort_cal_rate", "comfort_cal_cancel",
    # "I'm awake" (end the session + morning light dose) and the wake light by hand
    "woke_up", "light_on", "light_off",
    # Snooze a ringing wake ({"minutes": 1-30}): bed, lights and phone quiet, then again
    "snooze",
    # "My thermometer says X" ({"thermometer_f"}): corrects the Pod's room sensor
    "room_calibrate",
    # "I'm awake right now" in the night, from the Watch ({"reason"}); the night goes on
    "declared_awake",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---- API side ----------------------------------------------------------------
def enqueue_command(conn: sqlite3.Connection, ctype: str, payload: dict | None = None) -> int:
    if ctype not in VALID_COMMANDS:
        raise ValueError(f"unknown command {ctype!r}")
    cur = conn.execute(
        "INSERT INTO commands (ts, type, payload, status) VALUES (?,?,?,'pending')",
        (_now(), ctype, json.dumps(payload or {})),
    )
    conn.commit()
    return cur.lastrowid


def read_runtime_state(conn: sqlite3.Connection, stale_seconds: int = 180) -> dict:
    row = conn.execute("SELECT * FROM runtime_state WHERE id = 1").fetchone()
    if row is None:
        return {"daemon_alive": False, "state": "UNKNOWN", "stale": True, "updated": None}
    d = dict(row)
    d["daemon_alive"] = bool(d.get("daemon_alive"))
    d["extra"] = json.loads(d["extra"]) if d.get("extra") else {}
    # freshness check
    stale = True
    if d.get("updated"):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(d["updated"])).total_seconds()
            stale = age > stale_seconds
        except Exception:
            stale = True
    d["stale"] = stale
    if stale:
        d["daemon_alive"] = False
    return d


# ---- daemon side -------------------------------------------------------------
def next_pending_command(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute(
        "SELECT * FROM commands WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["payload"] = json.loads(d["payload"]) if d["payload"] else {}
    return d


def mark_applied(conn: sqlite3.Connection, command_id: int) -> None:
    conn.execute(
        "UPDATE commands SET status='applied', applied_ts=? WHERE id=?",
        (_now(), command_id),
    )
    conn.commit()


# ---- phone/independent-sensor sample (iPhone accelerometer → BCG) ------------
def write_sensor_sample(conn: sqlite3.Connection, sample: dict) -> None:
    """Persist the latest phone/sensor-derived sample (singleton). Written by the API's
    /bcg/ingest after the BCG processor turns a raw accel batch into HR/HRV/movement; read
    by the daemon's ``BridgeWearableSource`` to fuse sub-minute movement onto the Pod frame."""
    conn.execute(
        """INSERT INTO live_sensor (id, updated, hr, hrv, movement, source)
        VALUES (1,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
         updated=excluded.updated, hr=excluded.hr, hrv=excluded.hrv,
         movement=excluded.movement, source=excluded.source""",
        (_now(), sample.get("hr"), sample.get("hrv"),
         sample.get("movement"), sample.get("source", "phone")),
    )
    conn.commit()


# Rolling retention window for sensor_samples (append-only history, see db.py). The same SQLite
# DB is already covered by the off-box encrypted backup, so this data is durably saved off-box
# automatically -- local retention here is just about keeping the live table bounded, not the
# only copy of the data.
_SENSOR_SAMPLES_RETENTION_DAYS = 60
# ONLY the bed's own high-volume derived rows are ever pruned. Wearable rows (Verity, Apple Watch,
# the phone) are the irreplaceable personal training set and are kept indefinitely: the prune
# used to delete every source, sat idle while nothing wrote here, and the first night the Pod 3's
# live feed wrote a row it deleted 193,295 Polar rows (2026-08-04..09-26). The bed's raw stream is
# kept separately in full (pod_live/*.ndjson.gz), so these rows are only a per-tick summary.
_PRUNABLE_SOURCES = ("pod_live", "pod_piezo")

# /bcg/ingest fires ~1/sec while the phone is streaming; running the retention DELETE on every
# single call was a full table scan of sensor_samples per ingest for no benefit (the window only
# meaningfully changes over hours, not seconds). Gate it to at most once/hour -- the INSERT above
# still runs every call, so accumulation is unaffected. Module-level (not per-connection) since
# it's a single-process API server; a monotonic clock avoids any wall-clock-jump weirdness.
_SENSOR_PRUNE_INTERVAL_S = 3600.0
_last_sensor_prune_monotonic = 0.0


def append_sensor_sample(conn: sqlite3.Connection, sample: dict) -> None:
    """Append one phone/sensor-derived sample (never overwrites) so overnight data ACCUMULATES
    into a time-series dataset for later model training / nightly learning, unlike the
    ``live_sensor`` singleton above which only ever holds the latest reading. Best-effort: a
    logging failure here must never break /bcg/ingest for the daemon's real-time fusion path.

    ``hr_frozen`` / ``not_worn`` / ``quality_reason`` are the Verity Sense data-quality flags from
    ``services.assess_cardiac_quality`` (see its docstring for the documented Polar behaviours
    they guard against). All three are optional so callers that don't compute quality (the phone
    BCG path, existing callers, direct test inserts) are unaffected -- they persist as NULL."""
    global _last_sensor_prune_monotonic
    try:
        hr_frozen = sample.get("hr_frozen")
        not_worn = sample.get("not_worn")
        conn.execute(
            """INSERT INTO sensor_samples
                (ts, hr, hrv, movement, source, fs, n_samples, hr_frozen, not_worn,
                 quality_reason, respiratory_rate, breath_regularity)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sample.get("ts") or _now(), sample.get("hr"), sample.get("hrv"), sample.get("movement"),
             sample.get("source", "phone"), sample.get("fs"), sample.get("n_samples"),
             None if hr_frozen is None else int(bool(hr_frozen)),
             None if not_worn is None else int(bool(not_worn)),
             sample.get("quality_reason"),
             # the column existed (migrated) but nothing ever wrote it: 0 of 22,662 rows
             sample.get("respiratory_rate"), sample.get("breath_regularity")),
        )
        now_mono = time.monotonic()
        if now_mono - _last_sensor_prune_monotonic >= _SENSOR_PRUNE_INTERVAL_S:
            cutoff = (datetime.now(timezone.utc)
                     - timedelta(days=_SENSOR_SAMPLES_RETENTION_DAYS)).isoformat()
            conn.execute("DELETE FROM sensor_samples WHERE ts < ? AND source IN (%s)"
                         % ",".join("?" * len(_PRUNABLE_SOURCES)),
                         (cutoff, *_PRUNABLE_SOURCES))
            _last_sensor_prune_monotonic = now_mono
        conn.commit()
    except Exception:
        pass  # never disrupt /bcg/ingest's real-time fusion path over a telemetry write


def recent_sensor_samples(conn: sqlite3.Connection, limit: int = 500, since: str | None = None) -> list:
    """Most-recent phone/sensor samples (ts DESC) as dicts, for export/inspection/model training.
    ``since`` (ISO timestamp), if given, restricts to rows at or after it."""
    if since:
        rows = conn.execute(
            "SELECT * FROM sensor_samples WHERE ts >= ? ORDER BY ts DESC LIMIT ?", (since, limit)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM sensor_samples ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


# Raw RR intervals are the irreplaceable input for a PERSONAL model (every HRV metric derives
# from them and they cannot be reconstructed later), so they are kept far longer than the derived
# sensor_samples window. The SQLite file is covered by the encrypted off-box backup, so this is
# durably preserved; local retention just bounds the live table.
_RR_RETENTION_DAYS = 400
_RR_PRUNE_INTERVAL_S = 3600.0
_last_rr_prune_monotonic = 0.0


def append_rr_intervals(conn: sqlite3.Connection, rr_ms: list, source: str = "verity") -> None:
    """Persist one batch of RAW beat-to-beat RR intervals (milliseconds).

    ``append_sensor_sample`` stores only a single derived HRV scalar (RMSSD) per batch; this keeps
    the underlying series so any HRV metric -- SDNN, pNN50, Poincare SD1/SD2, LF/HF -- can be
    computed later, including for training a model personalized to this user. Best-effort: a
    logging failure must never break /hr/ingest's real-time fusion path."""
    global _last_rr_prune_monotonic
    if not rr_ms:
        return
    try:
        vals = [round(float(x), 1) for x in rr_ms
                if isinstance(x, (int, float)) and 200.0 <= float(x) <= 3000.0]
        if not vals:
            return
        conn.execute(
            "INSERT INTO rr_intervals (ts, rr_ms, n, source) VALUES (?,?,?,?)",
            (_now(), json.dumps(vals), len(vals), source),
        )
        now_mono = time.monotonic()
        if now_mono - _last_rr_prune_monotonic >= _RR_PRUNE_INTERVAL_S:
            cutoff = (datetime.now(timezone.utc)
                      - timedelta(days=_RR_RETENTION_DAYS)).isoformat()
            conn.execute("DELETE FROM rr_intervals WHERE ts < ?", (cutoff,))
            _last_rr_prune_monotonic = now_mono
        conn.commit()
    except Exception:
        pass  # never disrupt the ingest path over a telemetry write


def recent_rr_intervals(conn: sqlite3.Connection, minutes: float = 45.0,
                        max_rows: int = 5000) -> list:
    """Flattened recent RR series as ``[(epoch_seconds, rr_ms), ...]`` (batch timestamp carried on
    each interval in the batch). For HRV features at inference and for personal-model training."""
    out: list = []
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=float(minutes))).isoformat()
        # ONE source at a time. Two receivers on the band both post beat intervals (PPI from the
        # PMD holder, RR from the generic service on the standby), and the same beats counted
        # twice would halve every HRV feature's timescale. The source with the most beats in the
        # window is the series (the newest-wins rule let a sparse late upload -- Apple's HRV
        # series, a 30-s wrist window -- displace a continuous strap; 2026-12-15 audit).
        latest = conn.execute(
            "SELECT source FROM rr_intervals WHERE ts >= ? GROUP BY source "
            "ORDER BY SUM(COALESCE(n, 0)) DESC, MAX(id) DESC LIMIT 1", (cutoff,)).fetchone()
        src = latest["source"] if latest is not None else None
        # NEWEST rows when the cap bites (DESC, then reversed): an ASC LIMIT would silently
        # drop the most recent beats, which are the ones every consumer is asking about.
        if src is None:
            rows = conn.execute(
                "SELECT ts, rr_ms FROM rr_intervals WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
                (cutoff, int(max_rows))).fetchall()
        else:
            rows = conn.execute(
                "SELECT ts, rr_ms FROM rr_intervals WHERE ts >= ? AND source = ? "
                "ORDER BY ts DESC LIMIT ?", (cutoff, src, int(max_rows))).fetchall()
        for r in reversed(rows):
            try:
                t = datetime.fromisoformat(r["ts"]).timestamp()
                vals = [float(v) for v in json.loads(r["rr_ms"])]
            except Exception:
                continue
            # Each beat at its own time: the batch is stamped when it was POSTED, which is
            # when its LAST beat ended, so walk the earlier ones back by their own lengths.
            # (night_export already spreads them this way; windowed features need the same.)
            back = sum(vals)
            for v in vals:
                back -= v
                out.append((t - back / 1000.0, v))
    except Exception:
        return []
    return out


def rr_runs(conn: sqlite3.Connection, start_ts: float, end_ts: float) -> list[list[tuple[float, float]]]:
    """Contiguous beat-to-beat series in [start_ts, end_ts] (unix seconds): one list of
    ``(t, rr_ms)`` per unbroken run, oldest first, ``t`` = the beat ending the interval. For the
    beat-pattern biomarkers (deceleration capacity, fragmentation, DFA a1, CPC). Implemented in
    ``sleepctl.learning.biosignals.rr_runs`` (``rr_run_records`` there adds each run's source);
    sources: the Watch's continuous 5-min runs, its 30-s windows, Apple's heartbeat series, ECGs,
    and the strap's ``rr_intervals`` rebuilt into runs. docs/BIOSIGNALS.md."""
    from sleepctl.learning import biosignals
    return biosignals.rr_runs(conn, start_ts, end_ts)


def rr_run_records(conn: sqlite3.Connection, start_ts: float, end_ts: float,
                   sources: list | None = None) -> list[dict]:
    """``rr_runs`` with each run's source, span and whether its beat times are exact."""
    from sleepctl.learning import biosignals
    return biosignals.rr_run_records(conn, start_ts, end_ts, sources)


_ACTIGRAPHY_RETENTION_DAYS = 400
_last_actigraphy_prune_monotonic = 0.0


def append_actigraphy(conn: sqlite3.Connection, counts: dict, source: str = "verity",
                      ts: str | None = None) -> None:
    """Persist one batch of actigraphy counts from the wearable's own accelerometer.

    Fields mirror ``scripts/reduce_motion_activity.py`` (pim/zcm/mad/std/pmax/n) so live counts are
    unit-comparable with the training set. Kept for the same long window as the RR intervals -- this
    is personal training data. Best-effort; never breaks the ingest path."""
    global _last_actigraphy_prune_monotonic
    if not counts:
        return
    try:
        def _num(key):
            v = counts.get(key)
            try:
                v = float(v)
            except (TypeError, ValueError):
                return None
            return v if math.isfinite(v) else None

        pim, mad, std, pmax = _num("pim"), _num("mad"), _num("std"), _num("pmax")
        if pim is None and mad is None and std is None:
            return  # nothing usable
        zcm = counts.get("zcm")
        zcm = int(zcm) if isinstance(zcm, (int, float)) and math.isfinite(float(zcm)) else None
        n = counts.get("n")
        n = int(n) if isinstance(n, (int, float)) and math.isfinite(float(n)) else None
        conn.execute(
            """INSERT INTO actigraphy (ts, pim, zcm, mad, std, pmax, n, fs, source,
                                       resp_brpm, resp_conc, gait, cadence_hz, gait_conc,
                                       marker, marker_hz, marker_kind, gx, gy, gz)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ts or _now(), pim, zcm, mad, std, pmax, n, _num("fs"), source,
             _num("resp_brpm"), _num("resp_conc"),
             1 if counts.get("gait") else None, _num("cadence_hz"), _num("gait_conc"),
             1 if counts.get("marker") else None, _num("marker_hz"),
             (str(counts.get("marker_kind"))[:16] if counts.get("marker") and counts.get("marker_kind") else None),
             _num("gx"), _num("gy"), _num("gz")),
        )
        if counts.get("marker"):
            # Ground truth: the user declared "awake right now". Record what the stager said at
            # that instant so wake detection can be measured against a declared fact.
            try:
                rt = read_runtime_state(conn)
                stage = ((rt.get("frame") or {}).get("stage") or (rt.get("decision") or {}).get("stage")
                         or rt.get("stage"))
                # events.ts is NAIVE LOCAL (Repository.log_event, the wake review, every
                # reader that bounds it by raw_samples times) -- unlike actigraphy.ts above, which
                # is UTC. A UTC stamp here landed hours outside the night's window.
                conn.execute(
                    "INSERT INTO events (ts, category, severity, code, message, data) VALUES (?,?,?,?,?,?)",
                    (datetime.now().isoformat(), "sensor", "info", "marker_vs_stage",
                     f"marker {counts.get('marker_kind') or 'gesture'} while the stager said {stage or 'unknown'}",
                     json.dumps({"stage_at_marker": stage, "runtime_stale": rt.get("stale"),
                                 "kind": counts.get("marker_kind")})))
            except Exception:
                pass
        now_mono = time.monotonic()
        if now_mono - _last_actigraphy_prune_monotonic >= _RR_PRUNE_INTERVAL_S:
            cutoff = (datetime.now(timezone.utc)
                      - timedelta(days=_ACTIGRAPHY_RETENTION_DAYS)).isoformat()
            conn.execute("DELETE FROM actigraphy WHERE ts < ?", (cutoff,))
            _last_actigraphy_prune_monotonic = now_mono
        conn.commit()
    except Exception:
        pass


def recent_actigraphy(conn: sqlite3.Connection, minutes: float = 45.0,
                      max_rows: int = 5000) -> list:
    """Recent actigraphy batches as ``[(epoch_seconds, pim), ...]`` for the stager's activity
    features. PIM is the primary movement-energy count; the other columns stay available in the
    table for later modelling."""
    out: list = []
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=float(minutes))).isoformat()
        rows = conn.execute(
            "SELECT ts, pim FROM actigraphy WHERE ts >= ? AND pim IS NOT NULL"
            " ORDER BY ts ASC LIMIT ?", (cutoff, int(max_rows)),
        ).fetchall()
        for r in rows:
            try:
                out.append((datetime.fromisoformat(r["ts"]).timestamp(), float(r["pim"])))
            except Exception:
                continue
    except Exception:
        return []
    return out


def recent_cardiac_history(conn: sqlite3.Connection, source: str, lookback_s: float,
                           max_rows: int = 500) -> list:
    """Recent (ts, hr, pim) history for THIS source, OLDEST -> NEWEST, as a list of
    ``{"ts": epoch_seconds, "hr": bpm|None, "pim": actigraphy PIM|None}`` dicts. Feeds
    ``services.assess_cardiac_quality``'s frozen-HR / not-worn checks, which need to see how long
    a value has persisted, not just the latest one.

    ``hr`` comes from ``sensor_samples``, ``pim`` from the separate ``actigraphy`` table -- the two
    are written by separate INSERTs within the same ``/hr/ingest`` call (see ``services.ingest_hr``)
    so they're joined here by NEAREST timestamp (2s tolerance) rather than assumed row-aligned,
    since a caller that omits ``acc`` on some batches would otherwise desync a naive zip.
    Best-effort: returns ``[]`` on any failure so a lookup hiccup degrades the quality check to
    'insufficient history -> no flags' rather than breaking the real-time ingest path."""
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=float(lookback_s))).isoformat()
        hr_rows = conn.execute(
            "SELECT ts, hr FROM sensor_samples WHERE source = ? AND ts >= ? ORDER BY ts ASC LIMIT ?",
            (source, cutoff, int(max_rows)),
        ).fetchall()
        acc_rows = conn.execute(
            "SELECT ts, pim FROM actigraphy WHERE source = ? AND ts >= ? ORDER BY ts ASC LIMIT ?",
            (source, cutoff, int(max_rows)),
        ).fetchall()
        acc_pts = []
        for r in acc_rows:
            try:
                acc_pts.append((datetime.fromisoformat(r["ts"]).timestamp(), r["pim"]))
            except Exception:
                continue
        out = []
        for r in hr_rows:
            try:
                t = datetime.fromisoformat(r["ts"]).timestamp()
            except Exception:
                continue
            pim = None
            best_dt = 2.0  # seconds; the paired acc row of the same ingest call is ~instantaneous
            for at, ap in acc_pts:
                dt = abs(at - t)
                if dt < best_dt:
                    best_dt = dt
                    pim = ap
            out.append({"ts": t, "hr": r["hr"], "pim": pim})
        return out
    except Exception:
        return []


def sensor_history_series(conn: sqlite3.Connection, minutes: float = 45.0,
                          max_rows: int = 4000) -> dict:
    """DENSE trailing HR + movement series for the wearable sleep-stager, as
    ``{"hr": [(epoch_seconds, bpm), ...], "activity": [(epoch_seconds, movement), ...]}``.

    The daemon's per-tick frame carries only ~1 sample/minute, but ``sensor_samples`` accumulates
    every ingest (a Polar Verity Sense writes ~1 HR sample every 2 s). Short-timescale HR
    variability is a major staging signal, so the stager scores far better on this dense series
    than on the 1/min frame buffer. Best-effort: any failure returns empty series so the caller
    silently falls back to the frame buffer.

    ``activity`` prefers the wearable's OWN actigraphy counts (Polar PMD ACC -> PIM), which are
    unit-comparable with the model's training data. It falls back to the iPhone's 0..1 movement
    index only when no wearable actigraphy is present -- that index is a different unit, so it is
    usable only via the model's scale-free (percentile / robust-z within the night) features.
    ``activity_units`` reports which one is in play so the caller can pick the right feature path.

    Samples flagged ``hr_frozen`` or ``not_worn`` (see ``services.assess_cardiac_quality``) are
    EXCLUDED from the returned ``hr`` series -- a frozen HR has near-zero variability, which is
    itself a strong SLEEP signal to the stager, so leaving it in would let movement (i.e. likely
    wakefulness) masquerade as deep sleep. ``activity`` is left untouched: actigraphy stays valid
    while the device is worn/moving even when the paired HR reading is bad. ``excluded`` reports
    how many HR samples were dropped this way, so the guard is observable rather than silent.
    """
    out = {"hr": [], "activity": [], "activity_units": None, "excluded": 0}
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=float(minutes))).isoformat()
        # the NEWEST max_rows, oldest first: ASC + LIMIT cut the newest when phone + Verity +
        # Watch overflowed the cap, and the stager then saw no heart rate near now
        rows = conn.execute(
            "SELECT ts, hr, movement, hr_frozen, not_worn FROM sensor_samples"
            " WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
            (cutoff, int(max_rows)),
        ).fetchall()[::-1]
        excluded = 0
        for r in rows:
            ts = r["ts"]
            if not ts:
                continue
            try:
                t = datetime.fromisoformat(ts).timestamp()
            except Exception:
                continue
            if r["hr"] is not None:
                if r["hr_frozen"] or r["not_worn"]:
                    excluded += 1
                else:
                    out["hr"].append((t, float(r["hr"])))
            if r["movement"] is not None:
                out["activity"].append((t, float(r["movement"])))
        out["excluded"] = excluded
        # Prefer the wearable's own actigraphy counts when present: they are in the SAME units as
        # the model's training data, whereas the phone index is unitless and only usable through
        # scale-free features.
        acti = recent_actigraphy(conn, minutes=minutes, max_rows=max_rows)
        if acti:
            out["activity"] = acti
            out["activity_units"] = "counts"
        elif out["activity"]:
            out["activity_units"] = "phone_index"
    except Exception:
        return {"hr": [], "activity": [], "activity_units": None, "excluded": 0}
    return out


def write_wake_log(conn: sqlite3.Connection, row: dict) -> None:
    """Record how the user was woken on ``row['date']`` (one row/night; last write wins). Joined
    with the morning grogginess check-in to personalize the wake tuning."""
    conn.execute(
        """INSERT INTO wake_log (date, woke_from_stage, minutes_early, window_min, forced,
            p_wake, wake_thermal_f, created, onset_warm_f, night_type,
            onset_cold_settle_f, warm_pulse_on)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(date) DO UPDATE SET
         woke_from_stage=excluded.woke_from_stage, minutes_early=excluded.minutes_early,
         window_min=excluded.window_min, forced=excluded.forced, p_wake=excluded.p_wake,
         wake_thermal_f=excluded.wake_thermal_f, created=excluded.created,
         onset_warm_f=excluded.onset_warm_f, night_type=excluded.night_type,
         onset_cold_settle_f=excluded.onset_cold_settle_f,
         warm_pulse_on=excluded.warm_pulse_on""",
        (row.get("date"), row.get("woke_from_stage"), row.get("minutes_early"),
         row.get("window_min"), 1 if row.get("forced") else 0, row.get("p_wake"),
         row.get("wake_thermal_f"), _now(), row.get("onset_warm_f"), row.get("night_type"),
         row.get("onset_cold_settle_f"),
         None if row.get("warm_pulse_on") is None else (1 if row.get("warm_pulse_on") else 0)))
    conn.commit()


def record_thermal_sample(conn: sqlite3.Connection, row: dict) -> None:
    """Append one thermal-response sample (bed actively heating/cooling toward a target). Feeds
    later fine-tuning of the controller's lead-time / pre-compensation model. Best-effort: a
    logging failure here must NEVER raise into the control loop that calls it every tick."""
    try:
        conn.execute(
            """INSERT INTO thermal_samples
                (ts, device_level, target_level, delta_level, direction,
                 bed_temp_f, room_temp_f, state, session_mode)
                VALUES (?,?,?,?,?,?,?,?,?)""",
            (row.get("ts"), row.get("device_level"), row.get("target_level"),
             row.get("delta_level"), row.get("direction"), row.get("bed_temp_f"),
             row.get("room_temp_f"), row.get("state"), row.get("session_mode")),
        )
        conn.commit()
    except Exception:
        pass  # never disrupt the control loop over a telemetry write


def recent_thermal_samples(conn: sqlite3.Connection, limit: int = 500) -> list:
    """Most-recent thermal samples (ts DESC) as dicts, for export/inspection/fine-tuning."""
    rows = conn.execute(
        "SELECT * FROM thermal_samples ORDER BY ts DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def prune_thermal_samples(conn: sqlite3.Connection, keep_days: int = 45) -> int:
    """Delete thermal_samples rows older than ``keep_days``. Mirrors ``Repository.prune_events``/
    ``prune_raw_samples`` etc, but lives here (not on ``Repository``) because ``thermal_samples``
    is a dashboard-layer table (see ``db.py``'s ``_DASHBOARD_DDL``), not part of the sleepctl
    engine schema. Called once/night at the nightly close-out seam (see
    ``LiveDashboardDaemon._maybe_close_out``), NEVER on the per-tick hot path. Defensive: returns
    0 on any error rather than raising."""
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        cur = conn.execute("DELETE FROM thermal_samples WHERE ts < ?", (cutoff,))
        deleted = cur.rowcount or 0
        conn.commit()
        return deleted
    except Exception:
        return 0


def read_wake_logs(conn: sqlite3.Connection, limit: int = 30) -> list:
    rows = conn.execute("SELECT * FROM wake_log ORDER BY date DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def read_sensor_sample(conn: sqlite3.Connection) -> dict | None:
    """Latest phone/sensor sample with a computed ``age_seconds``, or None if never written.

    Tolerates the table being ABSENT, not just empty: an engine-only database (one opened without
    the dashboard DDL layered on -- which is what the CLI preflight and any bare tooling get)
    otherwise turns "the sensor isn't streaming" into an OperationalError that surfaces to the
    user as "check crashed". Same outcome either way -- no sample -- so say that plainly.
    """
    try:
        row = conn.execute("SELECT * FROM live_sensor WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    d = dict(row)
    age = None
    if d.get("updated"):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(d["updated"])).total_seconds()
        except Exception:
            age = None
    d["age_seconds"] = age
    return d


# ---- dedicated cardiac sensor (BLE HR strap / armband, e.g. Polar Verity Sense) --------------
def write_cardiac_sample(conn: sqlite3.Connection, sample: dict) -> None:
    """Persist the latest dedicated-cardiac-sensor sample (singleton, ``live_cardiac``). Written
    by /hr/ingest after a BLE HR batch (HR + RR-interval-derived HRV). Deliberately a SEPARATE
    row from ``live_sensor`` (the phone/accelerometer channel) so the Verity's authoritative
    HR/HRV and the phone's movement can be merged per-field without either clobbering the other
    (see ``read_fused_sensor``)."""
    conn.execute(
        """INSERT INTO live_cardiac (id, updated, hr, hrv, source, respiratory_rate, respiratory_conc)
        VALUES (1,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
         updated=excluded.updated, hr=excluded.hr, hrv=excluded.hrv, source=excluded.source,
         respiratory_rate=excluded.respiratory_rate, respiratory_conc=excluded.respiratory_conc""",
        (_now(), sample.get("hr"), sample.get("hrv"), sample.get("source", "verity"),
         sample.get("respiratory_rate"), sample.get("respiratory_conc")),
    )
    conn.commit()


def write_bed_temp_sample(conn: sqlite3.Connection, sample: dict) -> None:
    """Persist a reading from an INDEPENDENT bed-temperature sensor (singleton).

    The Pod's own sensed bed temp is NULL on 100% of samples on this deployment, so the thermal
    loop has never closed and every decision has been open-loop feedforward. Any external sensor
    -- a BLE thermometer under the sheet, a phone shortcut, anything that can POST -- can supply
    the measurement here instead.
    """
    conn.execute(
        """INSERT INTO live_bed_temp (id, updated, temp_f, source) VALUES (1,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
         updated=excluded.updated, temp_f=excluded.temp_f, source=excluded.source""",
        (_now(), sample.get("temp_f"), sample.get("source", "external")),
    )
    conn.commit()


def gait_anchors(conn: sqlite3.Connection, lo_iso: str, hi_iso: str,
                 min_gap_s: float = 300.0) -> list:
    """Timestamps at which RHYTHMIC LOCOMOTION was detected -- objective known-awake instants.

    This is the anchor source the validation layer never had. ``eval/wake_anchors`` needs
    evidence the system did not produce itself, and every existing wake signal reads motion
    AMPLITUDE, so amplitude cannot serve: validating the wake detector against its own input
    measures nothing. Cadence is read by no detector, and sustained gait is near-certain
    evidence of being awake and out of bed -- you cannot walk through a sleep stage.

    Consecutive detections inside ``min_gap_s`` collapse to one anchor, so a single trip to the
    bathroom counts once rather than as thirty separate awakenings.
    """
    try:
        rows = conn.execute(
            "SELECT ts FROM actigraphy WHERE gait = 1 AND ts >= ? AND ts <= ? ORDER BY ts ASC",
            (lo_iso, hi_iso)).fetchall()
    except sqlite3.Error:
        return []
    out: list = []
    last = None
    for r in rows:
        try:
            t = datetime.fromisoformat(str(r["ts"]))
        except Exception:
            continue
        if last is None or (t - last).total_seconds() >= min_gap_s:
            out.append(t.isoformat())
            last = t
    return out


def marker_anchors(conn: sqlite3.Connection, lo_iso: str, hi_iso: str) -> list:
    """Timestamps of DELIBERATE marker gestures -- declared known-awake instants.

    The strongest anchor available, and the only one that is not an inference. Gait anchors catch
    trips out of bed; markers catch the quiet awakenings that no passive signal can see, which
    are exactly the ones this controller most needs to know about.

    Not debounced here -- the forwarder already enforces a 20 s gap, so every row is a distinct
    deliberate act and collapsing them further would discard real events.
    """
    try:
        rows = conn.execute(
            "SELECT ts FROM actigraphy WHERE marker = 1 AND ts >= ? AND ts <= ? ORDER BY ts ASC",
            (lo_iso, hi_iso)).fetchall()
    except sqlite3.Error:
        return []
    return [str(r["ts"]) for r in rows]


def read_bed_temp_sample(conn: sqlite3.Connection, max_age_s: float = 600.0) -> dict | None:
    """Latest independent bed temperature, or None when absent or STALE.

    Staleness matters more here than for any other channel: a closed thermal loop acting on a
    temperature from an hour ago would chase a state the bed has long left, which is worse than
    the open-loop feedforward it replaces. Tolerates the table being absent (engine-only DBs).
    """
    try:
        row = conn.execute("SELECT * FROM live_bed_temp WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    d = dict(row)
    if d.get("temp_f") is None or not d.get("updated"):
        return None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(d["updated"])).total_seconds()
    except Exception:
        return None
    if age > max_age_s:
        return None
    d["age_seconds"] = max(0.0, age)
    return d


#: A charging / off-arm report older than this is stale: the forwarder re-asserts a live link
#: every 2 min, so a band back on the arm and connected overwrites it within minutes, and one
#: not connected at all is simply unknown -- which must never block a night from starting.
WEARABLE_OFF_ARM_MAX_AGE_S = 20 * 60.0


def read_wearable_off_arm(conn: sqlite3.Connection, max_age_s: float = WEARABLE_OFF_ARM_MAX_AGE_S,
                          source: str | None = None) -> dict | None:
    """``{"state": "charging"|"off_arm", "age_s": ...}`` when the band's most recent link report
    says it is off the arm and that report is fresh, else None. Never raises.

    With ``source``, that sensor's OWN record (``wearable_link:<source>``) instead of the shared
    one: the Apple Watch's "off the wrist" (``services.note_watch_worn``) is kept only there, so
    it marks the Watch's samples not worn without reaching the daemon's session-ending charger
    rule, which reads the shared record."""
    try:
        key = f"wearable_link:{source}" if source else "wearable_link"
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        rec = json.loads(row[0] if not isinstance(row, sqlite3.Row) else row["value"])
        if rec.get("state") not in ("charging", "off_arm"):
            return None
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(rec.get("ts")))).total_seconds()
        if age < 0 or age > max_age_s:
            return None
        return {"state": rec["state"], "age_s": round(age, 1), "source": rec.get("source")}
    except Exception:
        return None


#: Wrist movement counts older than this are not "live" (services.WATCH_LIVE_S).
WRIST_MOVEMENT_LIVE_S = 180.0


def wrist_movement_live(conn: sqlite3.Connection, max_age_s: float = WRIST_MOVEMENT_LIVE_S) -> bool:
    """Is a WORN wrist band's movement (actigraphy counts) arriving right now? The daemon hands
    the phone's sonar movement to the stager only while this is False.

    A source whose band says it is off the arm does not count: the Watch's own "off the wrist"
    record (``read_wearable_off_arm(..., source="apple_watch")``) and the shared charger /
    off-arm record of the band it names. Fails to True -- "the wrist is measuring" -- so a
    lookup problem leaves the stager exactly as it was without the sonar."""
    try:
        cut = (datetime.now(timezone.utc) - timedelta(seconds=float(max_age_s))).isoformat()
        rows = conn.execute("SELECT DISTINCT source FROM actigraphy WHERE ts >= ? "
                            "AND pim IS NOT NULL", (cut,)).fetchall()
        if not rows:
            return False
        shared = read_wearable_off_arm(conn)
        for r in rows:
            src = str(r[0] or "")
            if read_wearable_off_arm(conn, source=src) is not None:
                continue                           # this band's own word: not on the arm
            if shared and (not shared.get("source") or str(shared.get("source")) == src):
                continue
            return True
        return False
    except Exception:
        return True


def read_cardiac_sample(conn: sqlite3.Connection) -> dict | None:
    """Latest dedicated-cardiac-sensor sample with a computed ``age_seconds``, or None.

    Tolerates the table being ABSENT, not just empty: an engine-only database (one opened without
    the dashboard DDL layered on -- which is what the CLI preflight and any bare tooling get)
    otherwise turns "the sensor isn't streaming" into an OperationalError that surfaces to the
    user as "check crashed". Same outcome either way -- no sample -- so say that plainly.
    """
    try:
        row = conn.execute("SELECT * FROM live_cardiac WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    d = dict(row)
    age = None
    if d.get("updated"):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(d["updated"])).total_seconds()
        except Exception:
            age = None
    d["age_seconds"] = age
    return d


ACC_RESP_MIN_CONC = 0.35
ACC_RESP_MAX_AGE_S = 120.0


ACC_RESP_MIN_AGREEING = 2       # confident batch estimates that must agree inside the window
ACC_RESP_AGREE_BRPM = 3.0


def read_acc_respiration(conn: sqlite3.Connection, min_conc: float = ACC_RESP_MIN_CONC,
                         max_age_s: float = ACC_RESP_MAX_AGE_S) -> dict | None:
    """Accelerometer breathing rate over the last ``max_age_s``: the median of the confident
    batch estimates, provided at least two of them agree within ``ACC_RESP_AGREE_BRPM``. One
    confident-looking batch is not a rate; a run of them that agree is."""
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max_age_s)).isoformat()
        rows = conn.execute(
            "SELECT resp_brpm, resp_conc FROM actigraphy WHERE resp_brpm IS NOT NULL "
            "AND ts >= ? ORDER BY ts DESC LIMIT 90", (cutoff,)).fetchall()
    except Exception:
        return None
    vals, concs = [], []
    for r in rows:
        try:
            conc = float(r["resp_conc"]) if r["resp_conc"] is not None else 0.0
            v = float(r["resp_brpm"])
        except Exception:
            continue
        if conc >= min_conc and 4.0 <= v <= 40.0:
            vals.append(v)
            concs.append(conc)
    if len(vals) < ACC_RESP_MIN_AGREEING:
        return None
    vals_s = sorted(vals)
    med = vals_s[len(vals_s) // 2]
    agreeing = sum(1 for v in vals if abs(v - med) <= ACC_RESP_AGREE_BRPM)
    if agreeing < ACC_RESP_MIN_AGREEING:
        return None
    concs_s = sorted(concs)
    return {"rate": med, "conc": concs_s[len(concs_s) // 2], "n": len(vals),
            "agreeing": agreeing}


def read_acc_respiration_sample(conn: sqlite3.Connection, min_conc: float = ACC_RESP_MIN_CONC,
                                max_age_s: float = ACC_RESP_MAX_AGE_S) -> float | None:
    """The accelerometer breathing rate alone (see ``read_acc_respiration``), or None."""
    d = read_acc_respiration(conn, min_conc=min_conc, max_age_s=max_age_s)
    return d["rate"] if d else None


RESP_AGREE_BRPM = 2.5   # beat-interval and accelerometer rates this close are one measurement


def fuse_respiration(rsa_rate, rsa_conc, acc: dict | None) -> tuple:
    """``(rate, confidence, source)`` from the two independent breathing estimates.

    Agreement between physically different sensors is the strongest evidence available and
    earns high confidence; disagreement keeps the more concentrated peak at LOW confidence so
    consumers that break on breathing irregularity do not act on a contested number; a single
    estimate carries its own concentration as confidence."""
    acc_rate = acc["rate"] if acc else None
    acc_conc = float(acc["conc"]) if acc else 0.0
    rsa_conc = float(rsa_conc) if rsa_conc is not None else 0.55
    if rsa_rate is not None and acc_rate is not None:
        if abs(float(rsa_rate) - float(acc_rate)) <= RESP_AGREE_BRPM:
            return ((float(rsa_rate) + float(acc_rate)) / 2.0,
                    min(0.95, 0.75 + 0.2 * max(rsa_conc, acc_conc)), "rsa+acc")
        if acc_conc > rsa_conc:
            return float(acc_rate), 0.4, "acc(disagree)"
        return float(rsa_rate), 0.4, "rsa(disagree)"
    if rsa_rate is not None:
        return float(rsa_rate), min(0.85, rsa_conc), "rsa"
    if acc_rate is not None:
        return float(acc_rate), min(0.8, acc_conc), "acc"
    return None, 0.0, None


def read_actigraphy_sample(conn: sqlite3.Connection) -> dict | None:
    """Latest actigraphy batch (the wearable's OWN accelerometer, via Polar PMD) with a computed
    ``age_seconds``, or None. Counterpart to ``read_cardiac_sample`` for the motion channel.
    Carries zcm/n/fs alongside pim so a live-status UI can show the real streaming cadence
    (samples per batch at the device's own accelerometer rate), not just the actigraphy scalar."""
    try:
        row = conn.execute(
            "SELECT ts, pim, zcm, n, fs, source FROM actigraphy WHERE pim IS NOT NULL"
            " ORDER BY ts DESC LIMIT 1").fetchone()
    except Exception:
        return None
    if row is None:
        return None
    age = None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["ts"])).total_seconds()
    except Exception:
        age = None
    return {"pim": row["pim"], "zcm": row["zcm"], "n": row["n"], "fs": row["fs"],
            "source": row["source"], "age_seconds": age}


# ---- actigraphy counts -> the controller's movement index --------------------------------
# The two motion channels are in DIFFERENT UNITS. The iPhone reports a unitless 0..1 movement
# index; the Verity's accelerometer reduces to PIM counts (same definition as the training-set
# reduction, deliberately kept in native units so live data stays unit-comparable with it). Every
# movement threshold in the controller -- onset stillness 0.15, data-quality 0.2, wake-risk 0.3,
# arousal 0.4, onset-unreliable 0.45 -- is calibrated against the 0..1 index, so PIM counts cannot
# be passed through raw. Map them onto the index using the two PIM anchors the quality guards
# already define, so a single semantic scale governs both:
#
#     PIM <= STILLNESS_PIM_FLOOR (1.0)      "essentially motionless"  -> 0.06, safely under the
#                                                                        0.15 onset-stillness line
#     PIM >= MOVEMENT_PIM_THRESHOLD (5.0)   "clearly moving"          -> 0.30, exactly the
#                                                                        wake-risk movement line
#
# and continue at that slope above the upper anchor, saturating at 1.0 (~PIM 17). That puts the
# arousal threshold (0.4) at PIM ~6.7 -- meaningfully more motion than "clearly moving" -- which
# is the ordering these thresholds assume.
STILLNESS_PIM_FLOOR = 1.0
MOVEMENT_PIM_THRESHOLD = 5.0
_STILL_INDEX = 0.06
_MOVING_INDEX = 0.30


def actigraphy_movement_index(pim: float | None) -> float | None:
    """Convert a PIM actigraphy count to the controller's unitless 0..1 movement index."""
    try:
        p = float(pim)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(p) or p < 0:
        return None
    slope = (_MOVING_INDEX - _STILL_INDEX) / (MOVEMENT_PIM_THRESHOLD - STILLNESS_PIM_FLOOR)
    if p <= STILLNESS_PIM_FLOOR:
        # Below the "motionless" anchor, ramp linearly to 0 so a dead-still sleeper reads ~0
        # rather than a constant floor.
        return round(_STILL_INDEX * (p / STILLNESS_PIM_FLOOR), 4)
    return round(min(1.0, _STILL_INDEX + slope * (p - STILLNESS_PIM_FLOOR)), 4)


def read_fused_sensor(conn: sqlite3.Connection, cardiac_max_age_s: float = 30.0,
                      movement_max_age_s: float = 30.0,
                      phone_hr_max_age_s: float = 30.0) -> dict | None:
    """MERGE the independent fast-sensor channels into one per-field snapshot for the daemon:

      * **movement** — from the iPhone accelerometer (``live_sensor``) when it is fresh; its 0..1
        index is what every movement threshold in the controller was calibrated against, so it
        keeps priority. With no phone (or a stale one) we fall back to the WEARABLE's own
        accelerometer (``actigraphy``, Polar PMD ACC), converted onto that same index by
        ``actigraphy_movement_index``. Without this fallback a Verity-only night loses the motion
        channel entirely, and motion feeds onset confirmation, arousal scoring, awakening
        detection and wake risk — i.e. exactly the machinery that protects sleep MAINTENANCE.
      * **hr / hrv** — from the dedicated cardiac sensor (``live_cardiac``, e.g. Polar Verity
        Sense) when it is fresh; that optical/ECG HR + RR-interval HRV is AUTHORITATIVE and wins
        over the phone's best-effort ballistocardiogram HR. If the cardiac sensor is absent or
        stale, we fall back to the phone's best-effort HR/HRV so a lone iPhone still contributes.

    Each field is gated by ITS OWN freshness (a disconnected Verity doesn't strand a live phone,
    and vice-versa). Returns per-field values + ages, or None if nothing fresh is available.
    ``hr_source``/``movement_source`` record which channel actually supplied each, for the UI."""
    phone = read_sensor_sample(conn)
    card = read_cardiac_sample(conn)

    def _fresh(d, key, max_age):
        if not d:
            return (None, None)
        v = d.get(key)
        a = d.get("age_seconds")
        if v is None or a is None or a > max_age:
            return (None, None)
        return (v, a)

    # movement: phone first (native 0..1 index), else the wearable's own accelerometer
    mv, mv_age = _fresh(phone, "movement", movement_max_age_s)
    mv_source = "phone" if mv is not None else None
    if mv is None:
        act = read_actigraphy_sample(conn)
        pim, pim_age = _fresh(act, "pim", movement_max_age_s)
        if pim is not None:
            idx = actigraphy_movement_index(pim)
            if idx is not None:
                mv, mv_age = idx, pim_age
                mv_source = (act.get("source") or "verity")
    # HR: dedicated cardiac sensor first (authoritative), else phone best-effort BCG
    hr, hr_age = _fresh(card, "hr", cardiac_max_age_s)
    hr_source = (card.get("source") or "verity") if card and hr is not None else None
    if hr is None:
        hr, hr_age = _fresh(phone, "hr", phone_hr_max_age_s)
        hr_source = (phone.get("source") or "phone") if phone and hr is not None else None
    # HRV: same priority
    hrv, hrv_age = _fresh(card, "hrv", cardiac_max_age_s)
    if hrv is None:
        hrv, hrv_age = _fresh(phone, "hrv", phone_hr_max_age_s)

    if hr is None and hrv is None and mv is None:
        return None
    # RSA-derived respiration rides the cardiac channel's freshness: it is computed from the
    # same RR window as HRV, so if the cardiac sample is stale the respiration is too.
    rsa, _resp_age = _fresh(card, "respiratory_rate", cardiac_max_age_s)
    rsa_conc = card.get("respiratory_conc") if (card and rsa is not None) else None
    # Two independent breathing estimates -- RSA from the beat intervals, and the arm's own
    # motion -- fused with a confidence that the consumers gate on.
    resp, resp_conf, resp_source = fuse_respiration(rsa, rsa_conc, read_acc_respiration(conn))
    return {
        "hr": hr, "hrv": hrv, "movement": mv, "respiratory_rate": resp,
        "respiratory_rate_conf": resp_conf, "respiratory_rate_source": resp_source,
        "hr_age_seconds": hr_age, "hrv_age_seconds": hrv_age, "movement_age_seconds": mv_age,
        "hr_source": hr_source, "movement_source": mv_source,
    }


def write_self_test(conn: sqlite3.Connection, report: dict | None) -> None:
    """Merge the live self-test report into ``runtime_state.extra['self_test']`` in place,
    leaving the rest of the snapshot untouched so the dashboard's sensor fields don't blank out
    while the battery runs. ``None`` clears it."""
    row = conn.execute("SELECT extra FROM runtime_state WHERE id = 1").fetchone()
    extra = {}
    if row is not None and row["extra"]:
        try:
            extra = json.loads(row["extra"])
        except Exception:
            extra = {}
    extra["self_test"] = report
    conn.execute("UPDATE runtime_state SET extra = ?, updated = ? WHERE id = 1",
                 (json.dumps(extra), _now()))
    conn.commit()


def read_self_test(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT extra FROM runtime_state WHERE id = 1").fetchone()
    if row is None or not row["extra"]:
        return None
    try:
        return json.loads(row["extra"]).get("self_test")
    except Exception:
        return None


def write_runtime_state(conn: sqlite3.Connection, snapshot: dict) -> None:
    conn.execute(
        """INSERT INTO runtime_state
        (id, updated, state, objective, mode, target_temp_f, bed_temp_f, room_temp_f,
         stage, confidence, target_level, daemon_alive, extra)
        VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
         updated=excluded.updated, state=excluded.state, objective=excluded.objective,
         mode=excluded.mode, target_temp_f=excluded.target_temp_f,
         bed_temp_f=excluded.bed_temp_f, room_temp_f=excluded.room_temp_f,
         stage=excluded.stage, confidence=excluded.confidence,
         target_level=excluded.target_level, daemon_alive=excluded.daemon_alive,
         extra=excluded.extra""",
        (
            _now(), snapshot.get("state"), snapshot.get("objective"), snapshot.get("mode", "auto"),
            snapshot.get("target_temp_f"), snapshot.get("bed_temp_f"), snapshot.get("room_temp_f"),
            snapshot.get("stage"), snapshot.get("confidence"), snapshot.get("target_level"),
            int(bool(snapshot.get("daemon_alive", True))),
            json.dumps(snapshot.get("extra", {})),
        ),
    )
    conn.commit()


# ---- diagnostics: lightweight liveness heartbeats -----------------------------
# Written to a plain file (NOT the DB) so a SQLite hiccup/lock can't itself make the daemon
# look dead, and so ``diagnostics.py`` can check freshness with a cheap stat() call. The
# ``runtime_state.updated`` DB write above is the richer signal; this is the belt-and-suspenders
# one that's independent of it.
def run_dir() -> str:
    """Resolve the ``.run`` directory next to the SQLite DB (or cwd) — same rule the API's
    ``/diag`` endpoint and ``diagnostics.py`` use, kept in one place so they can't drift."""
    db = os.environ.get("SLEEPCTL_DB", "")
    root = os.path.dirname(db) if db else os.getcwd()
    return os.path.join(root, ".run")


def write_heartbeat(name: str) -> None:
    """Touch ``.run/<name>.heartbeat`` with the current time. Best-effort: a permissions/disk
    issue here must never take down the control loop that calls it every tick."""
    try:
        run = run_dir()
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, f"{name}.heartbeat"), "w", encoding="utf-8") as fh:
            fh.write(datetime.now(timezone.utc).isoformat())
    except Exception:
        pass


# ---------------------------------------------------------------- archived sensor rows restore
#: Wearable rows the old 60-day prune deleted (2026-12-01: 193,295 Polar Verity rows from
#: 2026-08-04..09-26) were archived by the box to ``.run/archive/sensor_samples-*.db``. They are
#: merged back ONCE per archive file (a settings_kv marker), skipping any row already present
#: (same ts + source), so a re-run or a partial earlier restore never duplicates anything.
_ARCHIVE_GLOB = "sensor_samples-*.db"


def restore_archived_sensor_samples(conn: sqlite3.Connection, archive_dir: str) -> dict:
    import glob
    out: dict = {"archives": 0, "restored": 0, "already": 0, "errors": []}
    for path in sorted(glob.glob(os.path.join(archive_dir, _ARCHIVE_GLOB))):
        name = os.path.basename(path)
        key = f"sensor_archive_restored:{name}"
        out["archives"] += 1
        try:
            if conn.execute("SELECT 1 FROM settings_kv WHERE key = ?", (key,)).fetchone():
                out["already"] += 1
                continue
            live_cols = [r[1] for r in conn.execute("PRAGMA table_info(sensor_samples)")]
            conn.execute("ATTACH DATABASE ? AS arch", (path,))    # read from, never written
            try:
                arch_cols = [r[1] for r in conn.execute("PRAGMA arch.table_info(sensor_samples)")]
                cols = [c for c in live_cols if c != "id" and c in arch_cols]
                if "ts" not in cols:
                    out["errors"].append(f"{name}: no sensor_samples table")
                    continue
                collist = ", ".join(cols)
                before = conn.total_changes
                conn.execute(
                    f"INSERT INTO sensor_samples ({collist}) SELECT {collist} FROM "
                    "arch.sensor_samples s WHERE NOT EXISTS (SELECT 1 FROM sensor_samples m "
                    "WHERE m.ts = s.ts AND m.source IS s.source)")
                n = conn.total_changes - before
                conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                             "DO UPDATE SET value = excluded.value",
                             (key, json.dumps({"rows": n, "at": _now()})))
                conn.commit()
                out["restored"] += n
            finally:
                try:
                    conn.execute("DETACH DATABASE arch")
                except Exception:
                    pass
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            out["errors"].append(f"{name}: {type(exc).__name__}: {exc}")
    return out


def data_inventory(conn: sqlite3.Connection) -> dict:
    """Row counts per month (and per source where there is one): what training data exists.
    Counts only."""
    def q(sql):
        try:
            return conn.execute(sql).fetchall()
        except Exception:
            return []
    inv: dict = {"sensor_samples": {}, "rr_intervals": {}, "actigraphy": {}, "raw_samples": {},
                 "apple_health": {}, "health_sleep": {}}
    for m, src, n in q("SELECT substr(ts,1,7), COALESCE(source,'?'), COUNT(*) FROM sensor_samples "
                       "GROUP BY 1, 2 ORDER BY 1"):
        inv["sensor_samples"].setdefault(m, {})[src] = n
    for m, src, n in q("SELECT substr(ts,1,7), COALESCE(source,'?'), COUNT(*) FROM rr_intervals "
                       "GROUP BY 1, 2 ORDER BY 1"):
        inv["rr_intervals"].setdefault(m, {})[src] = n
    for table, col in (("actigraphy", "ts"), ("raw_samples", "ts"), ("apple_health", "ts"),
                       ("health_sleep", "start")):
        for m, n in q(f"SELECT substr({col},1,7), COUNT(*) FROM {table} GROUP BY 1 ORDER BY 1"):
            inv[table][m] = n
    inv["archive_restores"] = {k.split(":", 1)[1]: json.loads(v) for k, v in q(
        "SELECT key, value FROM settings_kv WHERE key LIKE 'sensor_archive_restored:%'")}
    return inv
