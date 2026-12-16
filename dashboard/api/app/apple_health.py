"""Apple Watch data from the iPhone: Health Auto Export's REST automation -> this box.

Apple has no cloud API for HealthKit; the data lives on the phone. Health Auto Export (iOS) runs an
automation that POSTs its JSON export to a URL on a schedule, which is the only hands-off way to
get it here. Its format (help.healthyapps.dev/en/health-auto-export/export-format/):

    {"data": {"metrics": [{"name": "heart_rate", "units": "count/min",
                           "data": [{"date": "2026-11-21 03:14:00 -0500",
                                     "Min": 52, "Avg": 55, "Max": 58, "source": "..."}]},
                          {"name": "sleep_analysis", "data": [...]}, ...],
              "workouts": [...]}}

Point fields vary: ``qty`` for single-valued metrics, ``Avg``/``Min``/``Max`` (any case) for
heart rate. Sleep comes in two shapes depending on the app's "aggregate sleep" setting:

* unaggregated -- one entry per stage segment: ``startDate``/``endDate`` + ``value`` ("Core",
  "Deep", "REM", "Awake", "In Bed", "Asleep");
* aggregated -- one entry per night with stage totals (``core``, ``deep``, ``rem``, ``awake``,
  ``asleep``, ``inBed`` in hours) and ``sleepStart``/``sleepEnd``.

Both are stored: segments in ``health_sleep`` (keyed with the writing app, so Apple's and
Bevel's stay apart), nightly totals as ``sleep_<stage>_h`` metrics in
``apple_health``. Everything is an idempotent upsert because the app re-sends overlapping windows.
Nothing here is published: the health snapshot carries counts and times only.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

#: The metrics worth keeping for sleep. Anything else in an export is counted and ignored.
KEPT = {
    "heart_rate", "resting_heart_rate", "heart_rate_variability", "respiratory_rate",
    "blood_oxygen_saturation", "apple_sleeping_wrist_temperature", "sleeping_wrist_temperature",
    "walking_heart_rate_average", "breathing_disturbances",
    # daytime inputs for the disruptor analysis (docs/NIGHT_SENSORS.md)
    "time_in_daylight", "dietary_caffeine", "alcoholic_beverages", "step_count",
    "environmental_audio_exposure",
    # the app's mood log (Health "State of Mind" valence, -1..1) and workouts (minutes)
    "state_of_mind", "workout_minutes",
    # fitness and cycle (docs/BIOSIGNALS.md): readiness and the disruptor analysis
    "vo2_max", "heart_rate_recovery", "menstrual_flow",
    # the monthly report's body trends (learning.monthly_report), when they are in Health
    "body_mass", "blood_pressure_systolic", "blood_pressure_diastolic",
    # the phone's deduplicated hourly totals (Health statistics): the daily movement target
    "steps_hourly", "active_energy_hourly",
    # mobility, activity and exposure (2026-12-16; read by sleepctl/biomarkers): the kind the
    # phone sends is the stored metric name
    "walking_speed", "walking_step_length", "walking_asymmetry", "walking_double_support",
    "walking_steadiness", "six_minute_walk_distance", "apple_exercise_time", "apple_stand_time",
    "headphone_audio_exposure", "physical_effort",
}
#: Other spellings of a kept metric (export apps and watchOS versions differ).
_METRIC_ALIASES = {
    "apple_sleeping_breathing_disturbances": "breathing_disturbances",
    "sleeping_breathing_disturbances": "breathing_disturbances",
    "oxygen_saturation": "blood_oxygen_saturation", "blood_oxygen": "blood_oxygen_saturation",
    "heart_rate_recovery_one_minute": "heart_rate_recovery",
    "walking_asymmetry_percentage": "walking_asymmetry",
    "walking_double_support_percentage": "walking_double_support",
    "apple_walking_steadiness": "walking_steadiness",
    "six_minute_walking_test_distance": "six_minute_walk_distance",
    "six-minute_walking_test_distance": "six_minute_walk_distance",
}
_STAGES = {"core": "core", "deep": "deep", "rem": "rem", "awake": "awake", "asleep": "asleep",
           "in bed": "in_bed", "inbed": "in_bed", "in_bed": "in_bed", "unspecified": "asleep"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_ts(value: Any) -> Optional[str]:
    """Health Auto Export stamps ``yyyy-MM-dd HH:mm:ss Z`` (``-0500``); accept ISO too.
    Returned as UTC ISO-8601."""
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return _utc(datetime.strptime(v, fmt))
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None   # a wall-clock time with no offset cannot be placed on the night
    return _utc(dt)


def _utc(dt: datetime) -> str:
    """Stored in UTC so the TEXT columns order and compare correctly across offsets (DST)."""
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _num(x: Any) -> Optional[float]:
    """A finite float, or None. JSON ``1e999`` parses to inf: one such value stored flowed into
    ``night_reference`` and every endpoint serialising it (``/report/doctor``) returned 500."""
    if isinstance(x, bool):
        return None
    try:
        f = float(x)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


#: Physiologically possible range per stored metric (after unit conversion: SpO2 in percent,
#: wrist temperature in degrees C). A value outside it is a sensor or export glitch, not data.
RANGES = {
    "heart_rate": (20.0, 250.0), "resting_heart_rate": (20.0, 250.0),
    "walking_heart_rate_average": (20.0, 250.0),
    "heart_rate_variability": (0.0, 500.0),
    "respiratory_rate": (2.0, 60.0),
    "blood_oxygen_saturation": (50.0, 100.0),
    "apple_sleeping_wrist_temperature": (25.0, 45.0), "sleeping_wrist_temperature": (25.0, 45.0),
    "breathing_disturbances": (0.0, 200.0),
    "time_in_daylight": (0.0, 1440.0),          # minutes
    "dietary_caffeine": (0.0, 2000.0),          # mg
    "alcoholic_beverages": (0.0, 40.0),         # standard drinks
    "step_count": (0.0, 200000.0),
    "environmental_audio_exposure": (0.0, 140.0),   # dBA
    "state_of_mind": (-1.0, 1.0),               # valence: very unpleasant .. very pleasant
    "workout_minutes": (0.0, 1440.0),           # one workout's duration, stamped at its start
    "vo2_max": (10.0, 90.0),                    # ml/kg/min (Apple's cardio fitness)
    "heart_rate_recovery": (0.0, 100.0),        # bpm drop 1 min after a workout
    "menstrual_flow": (0.0, 5.0),               # HKCategoryValueVaginalBleeding raw value
    "body_mass": (20.0, 350.0),                 # kg
    "blood_pressure_systolic": (50.0, 260.0),   # mmHg
    "blood_pressure_diastolic": (30.0, 160.0),  # mmHg
    "steps_hourly": (0.0, 50000.0),             # one hour's steps, iPhone + Watch counted once
    "active_energy_hourly": (0.0, 5000.0),      # one hour's active energy, kcal
    "walking_speed": (0.0, 5.0),                # m/s
    "walking_step_length": (0.0, 2.5),          # m
    "walking_asymmetry": (0.0, 100.0),          # % of steps
    "walking_double_support": (0.0, 100.0),     # % of the gait cycle with both feet down
    "walking_steadiness": (0.0, 100.0),         # % (Apple's walking steadiness score)
    "six_minute_walk_distance": (0.0, 1500.0),  # m (Apple's estimate)
    "apple_exercise_time": (0.0, 1440.0),       # minutes in one sample
    "apple_stand_time": (0.0, 1440.0),          # minutes in one sample
    "headphone_audio_exposure": (0.0, 140.0),   # dBA
    "physical_effort": (0.0, 30.0),             # kcal/hr/kg (~METs)
}
#: Wrist temperature sent as a deviation from baseline (Shortcuts), degrees C.
WRIST_DEVIATION_RANGE = (-5.0, 5.0)
#: Aggregated nightly sleep totals (``sleep_<stage>_h``), in hours.
SLEEP_TOTAL_RANGE_H = (0.0, 24.0)


def plausible(metric: str, value: Any) -> bool:
    """True when ``value`` is a finite number inside ``metric``'s range (unknown metric: finite)."""
    v = _num(value)
    if v is None:
        return False
    lo, hi = (SLEEP_TOTAL_RANGE_H if metric.startswith("sleep_") and metric.endswith("_h")
              else RANGES.get(metric, (-math.inf, math.inf)))
    return lo <= v <= hi


def segment_ok(start: Optional[str], end: Optional[str]) -> bool:
    """A sleep segment must end after it starts (UTC ISO strings, as stored)."""
    try:
        return datetime.fromisoformat(end) > datetime.fromisoformat(start)
    except (TypeError, ValueError):
        return False


def purge_nonfinite(conn: sqlite3.Connection) -> int:
    """Drop stored non-finite values (inf) written before ingest rejected them. SQLite keeps
    inf as a REAL that compares beyond any finite bound; NaN is already stored as NULL."""
    try:
        cur = conn.execute("DELETE FROM apple_health WHERE value > 1.7e308 OR value < -1.7e308")
        return cur.rowcount or 0
    except sqlite3.Error:
        return 0


def _get(point: dict, *names: str):
    low = {str(k).lower(): v for k, v in point.items()}
    for n in names:
        if n.lower() in low and low[n.lower()] is not None:
            return low[n.lower()]
    return None


def _stage(value: Any) -> Optional[str]:
    return _STAGES.get(str(value or "").strip().lower())


_TEMP_METRICS = {"apple_sleeping_wrist_temperature", "sleeping_wrist_temperature"}


def celsius(value: float, units) -> float:
    """Wrist temperature in degrees C whatever unit it came in. Health Auto Export sends degC; the
    full Health export sends the phone's display unit (degF here, ~95-96). Mixing them put two
    scales into the per-night baseline the recovery score's strain flag is judged against."""
    u = str(units or "").lower().replace("\u00b0", "")
    if "f" in u and "c" not in u or value > 50.0:
        return round((value - 32.0) * 5.0 / 9.0, 3)
    return value


def ingest(conn: sqlite3.Connection, payload: dict) -> dict:
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    metrics = data.get("metrics") if isinstance(data, dict) else None
    if not isinstance(metrics, list):
        return {"ok": False, "error": "no data.metrics array in the payload"}
    received = _now()
    purge_nonfinite(conn)
    stored: dict = {}
    segments = 0
    skipped = 0
    ignored: set = set()
    for m in metrics:
        if not isinstance(m, dict):
            continue
        name = str(m.get("name") or "").strip().lower().replace(" ", "_")
        name = _METRIC_ALIASES.get(name, name)
        points = m.get("data") if isinstance(m.get("data"), list) else []
        if name == "sleep_analysis":
            for p in points:
                if not isinstance(p, dict):
                    continue
                n_seg, n_tot = _ingest_sleep_point(conn, p, received)
                segments += n_seg
                if n_tot:
                    stored["sleep_totals"] = stored.get("sleep_totals", 0) + n_tot
                if not n_seg and not n_tot:
                    skipped += 1
            continue
        if name not in KEPT:
            ignored.add(name)
            continue
        units = m.get("units")
        for p in points:
            if not isinstance(p, dict):
                continue
            ts = parse_ts(_get(p, "date"))
            val = _num(_get(p, "qty", "avg"))
            if ts is None or val is None:
                skipped += 1
                continue
            if name in _TEMP_METRICS:
                val = celsius(val, units)
            if name == "blood_oxygen_saturation" and val <= 1.0:
                val *= 100.0                    # a fraction: store percent
            if not plausible(name, val):
                skipped += 1
                continue
            extra = {k: _get(p, k) for k in ("min", "max", "source")}
            extra = {k: v for k, v in extra.items() if v is not None
                     and (k == "source" or _num(v) is not None)}
            if units:
                extra["units"] = units
            conn.execute(
                "INSERT INTO apple_health (ts, metric, value, extra, received) VALUES (?,?,?,?,?) "
                "ON CONFLICT(ts, metric) DO UPDATE SET value=excluded.value, extra=excluded.extra, "
                "received=excluded.received",
                (ts, name, val, json.dumps(extra), received))
            stored[name] = stored.get(name, 0) + 1
    conn.commit()
    out = {"ok": True, "stored": stored, "sleep_segments": segments, "skipped": skipped,
           "ignored_metrics": sorted(x for x in ignored if x)}
    if segments or stored.get("sleep_totals"):
        out["consensus"] = kick_consensus()
    return out


# ------------------------------------------------- the morning comparison, after new stages
# New sleep stages -> rebuild the three-way comparison and refit the personal calibration
# (sleepctl.learning.wearable_consensus). Run off the request on its own DB connection; the
# phone re-sends overlapping windows hourly, so a run is skipped within RERUN_MIN of the last.
RERUN_MIN = 30.0
_consensus_lock = threading.Lock()
_consensus_last = 0.0


def kick_consensus(force: bool = False) -> str:
    global _consensus_last
    now = time.monotonic()
    if not force and now - _consensus_last < RERUN_MIN * 60:
        return "ran recently"
    if not _consensus_lock.acquire(blocking=False):
        return "already running"
    _consensus_last = now

    def work():
        try:
            from app.db import get_repo
            from sleepctl.learning import wearable_consensus
            repo = get_repo()
            try:
                wearable_consensus.run(repo)
                # Apple's stages just arrived: re-score the last nights for Autopilot with them.
                try:
                    from sleepctl.learning import autopilot
                    autopilot.update(repo.conn)
                except Exception as exc:
                    print(f"[apple_health] autopilot update failed: {exc!r}", flush=True)
            finally:
                try:
                    repo.close()
                except Exception:
                    pass
        except Exception as exc:   # never let the background pass take the API down
            print(f"[apple_health] consensus pass failed: {exc!r}", flush=True)
        finally:
            _consensus_lock.release()

    threading.Thread(target=work, name="wearable-consensus", daemon=True).start()
    return "started"


def _ingest_sleep_point(conn, p: dict, received: str) -> tuple[int, int]:
    start = parse_ts(_get(p, "startDate", "start"))
    end = parse_ts(_get(p, "endDate", "end"))
    stage = _stage(_get(p, "value", "stage"))
    source = _get(p, "source")
    if start and end and stage:
        if not segment_ok(start, end):
            return 0, 0                     # ends before it starts: a corrupt segment
        conn.execute(
            "INSERT INTO health_sleep (start, end, stage, source, received) VALUES (?,?,?,?,?) "
            "ON CONFLICT(start, end, stage, source) DO UPDATE SET received=excluded.received",
            (start, end, stage, str(source or "")[:80], received))
        return 1, 0
    # Aggregated: one row per night with stage totals in hours.
    night_end = parse_ts(_get(p, "sleepEnd", "inBedEnd", "date"))
    if not night_end:
        return 0, 0
    n = 0
    for key in ("core", "deep", "rem", "awake", "asleep", "inBed", "totalSleep"):
        val = _num(_get(p, key))
        if val is None:
            continue
        metric = "sleep_" + {"inBed": "in_bed", "totalSleep": "total"}.get(key, key) + "_h"
        if not plausible(metric, val):
            continue
        extra = {"sleep_start": parse_ts(_get(p, "sleepStart", "inBedStart")), "source": source}
        conn.execute(
            "INSERT INTO apple_health (ts, metric, value, extra, received) VALUES (?,?,?,?,?) "
            "ON CONFLICT(ts, metric) DO UPDATE SET value=excluded.value, extra=excluded.extra, "
            "received=excluded.received", (night_end, metric, val, json.dumps(extra), received))
        n += 1
    return 0, n


_ATTEMPTS_DDL = ("CREATE TABLE IF NOT EXISTS apple_ingest_attempts (at TEXT, path TEXT, kind TEXT, "
                 "ok INTEGER, stored INTEGER, skipped INTEGER, error TEXT)")


def record_attempt(conn: sqlite3.Connection, path: str, result: Optional[dict],
                   error: Optional[str] = None) -> None:
    """Every upload that reaches the box, kept or not, so "nothing arrived" can be told apart from
    "it arrived and was rejected". Counts and a short reason only -- never values."""
    try:
        r = result or {}
        st = r.get("stored")
        if isinstance(st, dict):
            st = sum(v for v in st.values() if isinstance(v, int)) + int(r.get("sleep_segments") or 0)
        conn.execute(_ATTEMPTS_DDL)
        conn.execute("INSERT INTO apple_ingest_attempts VALUES (?,?,?,?,?,?,?)",
                     (_now(), path, str(r.get("kind") or "")[:30], int(bool(r.get("ok"))),
                      int(st or 0), int(r.get("skipped") or 0),
                      (error or r.get("error") or "")[:120] or None))
        conn.execute("DELETE FROM apple_ingest_attempts WHERE at < ?",
                     ((datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),))
        conn.commit()
    except Exception:
        pass


def recent_attempts(conn: sqlite3.Connection, n: int = 5) -> list:
    try:
        conn.execute(_ATTEMPTS_DDL)
        rows = conn.execute("SELECT at, path, kind, ok, stored, skipped, error FROM "
                            "apple_ingest_attempts ORDER BY rowid DESC LIMIT ?", (n,)).fetchall()
    except sqlite3.Error:
        return []
    return [{"at": r[0], "path": r[1], "kind": r[2], "ok": bool(r[3]), "stored": r[4],
             "skipped": r[5], "error": r[6]} for r in rows]


def summary(conn: sqlite3.Connection, days: int = 7) -> dict:
    """Counts and times only -- safe for the public health snapshot (no values)."""
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        last = conn.execute("SELECT MAX(received) FROM ("
                            "SELECT received FROM apple_health UNION ALL "
                            "SELECT received FROM health_sleep)").fetchone()[0]
        rows = conn.execute("SELECT metric, COUNT(*) FROM apple_health WHERE received >= ? "
                            "GROUP BY metric", (since,)).fetchall()
        segs = conn.execute("SELECT COUNT(*), COUNT(DISTINCT substr(end, 1, 10)) FROM health_sleep "
                            "WHERE received >= ?", (since,)).fetchone()
        srcs = conn.execute("SELECT source, COUNT(*) FROM health_sleep WHERE received >= ? "
                            "GROUP BY source", (since,)).fetchall()
    except sqlite3.Error as exc:
        return {"error": str(exc)[:120]}
    return {"last_received": last, "points_7d": {m: n for m, n in rows},
            "sleep_segments_7d": segs[0] or 0, "sleep_nights_7d": segs[1] or 0,
            # which apps' stages are arriving, by kind only (the raw name carries a device name)
            "sleep_sources_7d": _source_kinds(srcs),
            # every upload that reached the box, including rejected ones (counts only)
            "recent_uploads": recent_attempts(conn),
            # cloud-folder drop (Google Drive / iCloud Drive mirror): found or not, never a path
            "drop_folders_found": len(drop_folders()),
            # the last full Health export import (counts and dates only)
            "export_import": _export_status(conn)}


def _export_status(conn):
    try:
        from app import apple_export
        st = apple_export.status(conn)
        if st is None:
            return None
        out = {k: st.get(k) for k in (
            "state", "finished", "nights", "first_night", "last_night", "sleep_segments",
            "stage_sources", "points")}
        # The exception TYPE only: this reaches the public health snapshot, and an OSError's
        # message carries the import file's path (a Windows user folder). Older statuses
        # stored "Type: message"; keep the part before the colon.
        err = st.get("error")
        out["error"] = None if not err else str(err).split(":", 1)[0].strip()[:60]
        return out
    except Exception:
        return None


# ------------------------------------------- Watch samples relayed by Eight Sleep's Health sync
#: Eight Sleep record type -> our metric name
SYNC_METRICS = {"heart_rate": "heart_rate", "hrv": "heart_rate_variability"}


def ingest_synced(conn: sqlite3.Connection, kind: str, records: list) -> int:
    """Store ``(time, value, source_app)`` samples that Eight Sleep synced from Apple Health.
    Only the Watch's (a Polar strap or the phone can also write heart rate). Same table and
    upsert as a Health Auto Export POST, so either route fills the night and neither
    duplicates the other."""
    metric = SYNC_METRICS.get(kind)
    if not metric:
        return 0
    received, n = _now(), 0
    for t, v, app in records or []:
        if "watch" not in str(app).lower():
            continue
        ts = parse_ts(t)
        val = _num(v)
        if ts is None or val is None or not plausible(metric, val):
            continue
        conn.execute(
            "INSERT INTO apple_health (ts, metric, value, extra, received) VALUES (?,?,?,?,?) "
            "ON CONFLICT(ts, metric) DO NOTHING",
            (ts, metric, val, json.dumps({"source": "apple_watch", "via": "eightsleep_sync"}),
             received))
        n += 1
    conn.commit()
    return n


# ------------------------------------------------------------ cloud-folder drop (no network path)
# Health Auto Export can write its automatic export to Google Drive or iCloud Drive instead of (or
# as well as) POSTing it here. With Google Drive for desktop / iCloud for Windows on this computer
# that folder is mirrored locally, so the export arrives even when the phone was away from home,
# the funnel is down, or this computer was off when the phone ran it. Same JSON, same ingest.
DROP_ENV = "APPLE_HEALTH_DIR"
_DROP_NAMES = ("health auto export", "healthautoexport", "healthexport")
_DROP_STATE_KEY = "apple_drop_state"
#: a file this recently modified may still be syncing down: leave it for the next pass
DROP_SETTLE_S = 60.0
DROP_MAX_BYTES = 200 * 1024 * 1024


def _drop_roots() -> list:
    import os
    home = os.path.expanduser("~")
    roots = [os.path.join(home, "iCloudDrive"), os.path.join(home, "Google Drive"),
             os.path.join(home, "My Drive"), os.path.join(home, "Google Drive", "My Drive"),
             os.path.join(home, "Library", "Mobile Documents"),
             os.path.join(home, "Library", "CloudStorage")]
    roots += [f"{d}:\\My Drive" for d in "GHIJK"]
    return [r for r in roots if os.path.isdir(r)]


def drop_folders() -> list:
    """Where the export lands: ``APPLE_HEALTH_DIR`` (os.pathsep-separated) when set, else any folder
    named like the app's ("Health Auto Export", "iCloud~...HealthExport") up to two levels under the
    usual Google Drive / iCloud Drive locations."""
    import os
    env = os.environ.get(DROP_ENV, "").strip()
    if env:
        return [d for d in env.split(os.pathsep) if d and os.path.isdir(d)]
    out = []
    for root in _drop_roots():
        try:
            level1 = [os.path.join(root, n) for n in os.listdir(root)]
        except OSError:
            continue
        for d in level1:
            if not os.path.isdir(d):
                continue
            if any(k in os.path.basename(d).lower().replace("~", " ") for k in _DROP_NAMES):
                out.append(d)
                continue
            try:
                for n in os.listdir(d):
                    if any(k in n.lower() for k in _DROP_NAMES) and os.path.isdir(os.path.join(d, n)):
                        out.append(os.path.join(d, n))
            except OSError:
                pass
    return sorted(set(out))


def _drop_files(folder: str) -> list:
    import os
    found = []
    for dirpath, dirnames, filenames in os.walk(folder):
        if dirpath[len(folder):].count(os.sep) >= 3:
            dirnames[:] = []
        for n in filenames:
            if n.lower().endswith((".json", ".zip")):
                found.append(os.path.join(dirpath, n))
    return found


def _load_drop(path: str):
    if path.lower().endswith(".zip"):
        import zipfile
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.lower().endswith(".json"):
                    yield json.loads(z.read(n).decode("utf-8", errors="replace"))
        return
    with open(path, "rb") as f:
        yield json.loads(f.read().decode("utf-8", errors="replace"))


def import_drop_folders(conn: sqlite3.Connection, folders: Optional[list] = None,
                        now: Optional[float] = None) -> dict:
    """Ingest every new or changed export file in the drop folders. A file is remembered by its
    modification time and size, so a re-synced copy is read again and an unchanged one is not.
    Returns counts only (the health snapshot is public)."""
    import os
    now = time.time() if now is None else now
    folders = drop_folders() if folders is None else folders
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (_DROP_STATE_KEY,)).fetchone()
        state = json.loads(row[0]) if row else {}
    except Exception:
        state = {}
    files = read = stored = errors = 0
    for folder in folders:
        for path in _drop_files(folder):
            files += 1
            try:
                st = os.stat(path)
            except OSError:
                continue
            sig = f"{int(st.st_mtime)}:{st.st_size}"
            if state.get(path) == sig or now - st.st_mtime < DROP_SETTLE_S \
                    or st.st_size > DROP_MAX_BYTES:
                continue
            try:
                from app import apple_export
                if path.lower().endswith(".zip") and apple_export.is_apple_export(path):
                    out = apple_export.import_export(conn, path)        # the full Health export
                    record_attempt(conn, "drop-folder", {"ok": True, "kind": "apple-export",
                                                         "stored": out.get("points") or {},
                                                         "sleep_segments": out.get("sleep_segments")})
                    stored += int(out.get("sleep_segments") or 0) + sum((out.get("points") or {}).values())
                    read += 1
                    state[path] = sig
                    continue
                for payload in _load_drop(path):
                    out = ingest(conn, payload)
                    record_attempt(conn, "drop-folder", out)
                    if out.get("ok"):
                        stored += sum(v for v in (out.get("stored") or {}).values()
                                      if isinstance(v, int)) + int(out.get("sleep_segments") or 0)
                read += 1
            except Exception as exc:
                errors += 1
                record_attempt(conn, "drop-folder", None, type(exc).__name__)
            state[path] = sig
    if len(state) > 500:
        state = dict(list(state.items())[-500:])
    try:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (_DROP_STATE_KEY, json.dumps(state)))
        conn.commit()
    except Exception:
        pass
    return {"folders": len(folders), "files": files, "read": read, "stored": stored,
            "errors": errors}


def _source_kinds(rows) -> dict:
    from sleepctl.learning.wearable_consensus import source_kind
    out: dict = {}
    for src, n in rows:
        k = source_kind(src) or "other"
        out[k] = out.get(k, 0) + n
    return out


def night_stages(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> list[dict]:
    """Apple's stage segments overlapping [start, end): the reference to score our stager against.
    Bounds must be UTC ISO strings, like the stored values."""
    rows = conn.execute("SELECT start, end, stage, source FROM health_sleep WHERE end > ? AND "
                        "start < ? ORDER BY start", (start_iso, end_iso)).fetchall()
    return [{"start": r[0], "end": r[1], "stage": r[2], "source": r[3]} for r in rows]


# ------------------------------------------------- free path: Apple's own Shortcuts app
# Health Auto Export's REST automation is paid. Shortcuts' "Find Health Samples" is free and can
# POST the samples itself, but it sends them the way Shortcuts can: one JSON field per property,
# each a list -- or, when a list is dropped into a text field, the items joined by newlines -- and
# dates in the phone's display format ("Nov 21, 2026 at 3:14 AM", with a narrow no-break space
# before AM on recent iOS) unless formatted as ISO 8601. This accepts all of that:
#
#   POST /api/apple/shortcut  {"kind": "sleep" | "heart_rate",
#                              "start": [...], "end": [...], "value": [...], "source": [...]}
#
# A date with no offset is taken as the box's local time, which is the phone's too.
_DISPLAY_FORMATS = (
    "%b %d, %Y at %I:%M %p", "%b %d, %Y at %I:%M:%S %p", "%B %d, %Y at %I:%M %p",
    "%B %d, %Y at %I:%M:%S %p", "%b %d, %Y, %I:%M %p", "%m/%d/%Y, %I:%M %p", "%m/%d/%y, %I:%M %p",
    "%m/%d/%Y %I:%M %p", "%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
    "%d %b %Y at %H:%M", "%d %B %Y at %H:%M", "%b %d, %Y at %H:%M",
)


def parse_any_ts(value: Any) -> Optional[str]:
    """Any date the phone may send -> UTC ISO; naive means local (box == phone)."""
    if not isinstance(value, str) or not value.strip():
        return None
    v = " ".join(value.replace(" ", " ").replace(" ", " ").split())
    got = parse_ts(v)
    if got:
        return got
    dt = None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        for fmt in _DISPLAY_FORMATS:
            try:
                dt = datetime.strptime(v, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()          # naive -> this machine's local zone
    return _utc(dt)


def _column(payload: dict, *names: str) -> list:
    for n in names:
        if n in payload and payload[n] is not None:
            v = payload[n]
            if isinstance(v, list):
                return v
            if isinstance(v, str):
                return [x for x in v.splitlines() if x.strip()] if "\n" in v else [v]
            return [v]
    return []


_NUM = __import__("re").compile(r"-?\d+(?:\.\d+)?")


#: Numeric sample kinds a shortcut may send -> the stored metric (same names as Health Auto
#: Export's, so both paths land in the same rows).
_NUMERIC_KINDS = {
    "heart_rate": "heart_rate", "heartrate": "heart_rate", "hr": "heart_rate",
    "hrv": "heart_rate_variability", "heart_rate_variability": "heart_rate_variability",
    "respiratory_rate": "respiratory_rate", "breathing_rate": "respiratory_rate",
    "resting_heart_rate": "resting_heart_rate",
    "blood_oxygen": "blood_oxygen_saturation", "oxygen_saturation": "blood_oxygen_saturation",
    "blood_oxygen_saturation": "blood_oxygen_saturation",
    "wrist_temperature": "apple_sleeping_wrist_temperature",
    "sleeping_wrist_temperature": "apple_sleeping_wrist_temperature",
    "breathing_disturbances": "breathing_disturbances",
    "daylight": "time_in_daylight", "time_in_daylight": "time_in_daylight",
    "caffeine": "dietary_caffeine", "dietary_caffeine": "dietary_caffeine",
    "alcohol": "alcoholic_beverages", "alcoholic_beverages": "alcoholic_beverages",
    "steps": "step_count", "step_count": "step_count",
    "noise": "environmental_audio_exposure",
    "environmental_audio_exposure": "environmental_audio_exposure",
    "mood": "state_of_mind", "state_of_mind": "state_of_mind",
    "workout": "workout_minutes", "workout_minutes": "workout_minutes",
    "vo2max": "vo2_max", "vo2_max": "vo2_max",
    "hr_recovery": "heart_rate_recovery", "heart_rate_recovery": "heart_rate_recovery",
    "menstrual_flow": "menstrual_flow",
    "weight": "body_mass", "body_mass": "body_mass",
    "bp_systolic": "blood_pressure_systolic", "blood_pressure_systolic": "blood_pressure_systolic",
    "bp_diastolic": "blood_pressure_diastolic",
    "blood_pressure_diastolic": "blood_pressure_diastolic",
    "steps_hourly": "steps_hourly", "active_energy_hourly": "active_energy_hourly",
    # 2026-12-16: the phone's mobility / activity / exposure kinds (ios/App/HealthSync.swift).
    # Two are older metrics under Apple's longer names: stored where they always were.
    "heart_rate_recovery_one_minute": "heart_rate_recovery",
    "sleeping_breathing_disturbances": "breathing_disturbances",
    "apple_sleeping_breathing_disturbances": "breathing_disturbances",
    "walking_heart_rate_average": "walking_heart_rate_average",
    "walking_speed": "walking_speed", "walking_step_length": "walking_step_length",
    "walking_asymmetry": "walking_asymmetry",
    "walking_asymmetry_percentage": "walking_asymmetry",
    "walking_double_support": "walking_double_support",
    "walking_double_support_percentage": "walking_double_support",
    "walking_steadiness": "walking_steadiness", "apple_walking_steadiness": "walking_steadiness",
    "six_minute_walk_distance": "six_minute_walk_distance",
    "apple_exercise_time": "apple_exercise_time", "exercise_time": "apple_exercise_time",
    "apple_stand_time": "apple_stand_time", "stand_time": "apple_stand_time",
    "headphone_audio_exposure": "headphone_audio_exposure",
    "physical_effort": "physical_effort",
}

#: HKCategoryValueSleepAnalysis raw values, should a sample's value arrive as its number.
_SLEEP_CODES = {"0": "in_bed", "1": "asleep", "2": "awake", "3": "core", "4": "deep", "5": "rem"}


def shortcut_stage(value) -> Optional[str]:
    """Shortcuts' sleep value in any of the spellings iOS versions use -- "Core", "Asleep Core",
    "Asleep (Unspecified)", "In Bed", "REM Sleep", the raw code -- mapped to a stored stage."""
    v = str(value or "").strip().lower()
    if not v:
        return None
    if v in _SLEEP_CODES:
        return _STAGES.get(_SLEEP_CODES[v].replace("_", " "), _SLEEP_CODES[v])
    direct = _stage(v)
    if direct:
        return direct
    for key, stage in (("core", "core"), ("deep", "deep"), ("rem", "rem"), ("awake", "awake"),
                       ("in bed", "in_bed"), ("inbed", "in_bed"), ("unspecified", "asleep"),
                       ("asleep", "asleep"), ("light", "core")):
        if key in v:
            return stage
    return None


def ingest_shortcut(conn: sqlite3.Connection, payload: dict) -> dict:
    kind = str(payload.get("kind") or payload.get("type") or "").strip().lower().replace(" ", "_")
    starts = _column(payload, "start", "startDate", "start_date")
    ends = _column(payload, "end", "endDate", "end_date")
    values = _column(payload, "value", "values")
    sources = _column(payload, "source", "sources")
    # The phone's history backfill (ios/App/HealthSync.swift): same rows, same upsert (a re-sent
    # batch replaces itself), only the follow-up work is batched
    backfill = bool(payload.get("backfill"))
    n = len(starts)
    note = None
    if values and len(values) != n:
        note = f"{n} start dates but {len(values)} values; paired the first {min(n, len(values))}"
        n = min(n, len(values))
    received = _now()
    stored = skipped = 0
    reasons: dict = {}
    by_source: dict = {}

    def skip(why: str, src: str) -> None:
        nonlocal skipped
        skipped += 1
        if len(reasons) < 12 or why in reasons:
            reasons[why] = reasons.get(why, 0) + 1
        by_source.setdefault(src or "?", [0, 0])[1] += 1

    for i in range(n):
        src = str(sources[i] if i < len(sources) else (sources[0] if len(sources) == 1 else ""))
        start = parse_any_ts(str(starts[i]))
        if kind in ("sleep", "sleep_analysis"):
            end = parse_any_ts(str(ends[i])) if i < len(ends) else None
            raw = values[i] if i < len(values) else None
            stage = shortcut_stage(raw)
            if not start:
                skip(f"unreadable start date {str(starts[i])[:40]!r}", src)
                continue
            if not end:
                skip(f"unreadable end date {str(ends[i])[:40] if i < len(ends) else None!r}", src)
                continue
            if not stage:
                skip(f"unknown sleep value {str(raw)[:30]!r}", src)
                continue
            if not segment_ok(start, end):
                skip("end not after start", src)
                continue
            by_source.setdefault(src or "?", [0, 0])[0] += 1
            conn.execute(
                "INSERT INTO health_sleep (start, end, stage, source, received) VALUES (?,?,?,?,?) "
                "ON CONFLICT(start, end, stage, source) DO UPDATE SET received=excluded.received",
                (start, end, stage, src[:80], received))
            stored += 1
        elif kind in _NUMERIC_KINDS:
            metric = _NUMERIC_KINDS[kind]
            m = _NUM.search(str(values[i] if i < len(values) else ""))
            if not start:
                skip(f"unreadable date {str(starts[i])[:40]!r}", src)
                continue
            if not m:
                skip(f"no number in {str(values[i] if i < len(values) else None)[:30]!r}", src)
                continue
            val = _num(m.group())
            if val is not None and metric == "blood_oxygen_saturation" and val <= 1.0:
                val *= 100.0                # Shortcuts may give 0.97 or "97%": store percent
            if val is not None and metric in _TEMP_METRICS:
                val = celsius(val, None)    # degF from the phone's display unit -> degC
            # Shortcuts can hand wrist temperature as the Health app shows it: a deviation from
            # baseline (-0.3 degC), not the absolute skin temperature the exports carry.
            deviation = (val is not None and metric in _TEMP_METRICS
                         and WRIST_DEVIATION_RANGE[0] <= val <= WRIST_DEVIATION_RANGE[1])
            if val is None or not (plausible(metric, val) or deviation):
                skip(f"{metric} out of range", src)
                continue
            by_source.setdefault(src or "?", [0, 0])[0] += 1
            conn.execute(
                "INSERT INTO apple_health (ts, metric, value, extra, received) VALUES (?,?,?,?,?) "
                "ON CONFLICT(ts, metric) DO UPDATE SET value=excluded.value, extra=excluded.extra, "
                "received=excluded.received",
                (start, metric, val, json.dumps({"source": src[:80]}), received))
            stored += 1
        else:
            return {"ok": False, "error": "kind must be one of: sleep, heart_rate, hrv, "
                    "respiratory_rate, resting_heart_rate, blood_oxygen, wrist_temperature, "
                    "breathing_disturbances, daylight, caffeine, alcohol, steps, noise, mood, workout, vo2max, hr_recovery, menstrual_flow, steps_hourly, active_energy_hourly, "
                    "walking_speed, walking_step_length, walking_asymmetry, walking_double_support, "
                    "walking_steadiness, walking_heart_rate_average, heart_rate_recovery_one_minute, "
                    "six_minute_walk_distance, apple_exercise_time, apple_stand_time, "
                    "headphone_audio_exposure, sleeping_breathing_disturbances, physical_effort",
                    "got": kind[:30]}
    if kind in ("sleep", "sleep_analysis"):
        # A sleep segment stored with NO source (an early Shortcut run, 2026-12-02: iOS sends the
        # Source property blank for sleep) is classed as Apple's by default. Once the same span
        # and stage has arrived with a real source, the blank copy is a duplicate: drop it.
        try:
            conn.execute(
                "DELETE FROM health_sleep WHERE COALESCE(source, '') = '' AND EXISTS ("
                "SELECT 1 FROM health_sleep h2 WHERE h2.start = health_sleep.start "
                "AND h2.end = health_sleep.end AND h2.stage = health_sleep.stage "
                "AND COALESCE(h2.source, '') != '')")
        except Exception:
            pass
    conn.commit()
    out: dict = {"ok": stored > 0, "kind": kind, "stored": stored, "skipped": skipped}
    if backfill:
        out["backfill"] = True
    if skipped:
        out["skipped_because"] = reasons
    # per writing app: [stored, skipped] -- shows at a glance whether Bevel's stages came through
    ranked = sorted(by_source.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))
    out["by_source"] = {k[:40]: v for k, v in ranked[:10]}   # apps that stored anything first
    if note:
        out["note"] = note
    if skipped and not stored:
        out["first_unread"] = {"start": str(starts[0])[:60] if starts else None,
                               "value": str(values[0])[:30] if values else None}
    if stored and kind in ("sleep", "sleep_analysis"):
        out["consensus"] = kick_consensus()
    elif stored and backfill:
        # the phone's one-time history backfill sends thousands of batches: the usual
        # (rate-limited) rerun, not one per batch
        out["consensus"] = kick_consensus()
    elif stored:
        # heart rate completes the picture for nights with no live feed (the replay stages them
        # from it), and it is normally sent straight after the sleep samples -- so rerun now
        # rather than wait out the sleep upload's rerun window
        out["consensus"] = kick_consensus(force=True)
    return out



# --------------------------------------------------------------------------- AutoSleep summaries
#: AutoSleep's Shortcuts actions return dictionaries of NIGHT TOTALS ("Sleep Rings": Sleep, Quality,
#: Deep, bpm, SleepRating, ...; "Readiness": HRV, bpm, BaselineHRV, BaselineWakingBPM). AutoSleep
#: writes only asleep/in-bed to Apple Health and has no per-epoch export, so these totals are all
#: of it there is: a sleep/wake + night-summary rater. Its "Deep" is its own motion+HR rule, NOT
#: N3, and is never compared with anyone's deep sleep (docs/STAGING_GROUND_TRUTH.md).
AUTOSLEEP_DDL = """
CREATE TABLE IF NOT EXISTS autosleep_nights (
    night_date TEXT PRIMARY KEY,
    data TEXT,
    received TEXT
)"""


def _plain(d) -> dict:
    """Keep scalar values only (numbers and short strings), whatever shape Shortcuts sent."""
    out = {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except Exception:
            return out
    if not isinstance(d, dict):
        return out
    for k, v in d.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[str(k)[:40]] = v
        elif isinstance(v, str) and len(v) <= 40:
            try:
                out[str(k)[:40]] = float(v.replace(",", "."))
            except ValueError:
                out[str(k)[:40]] = v
    return out


def ingest_autosleep(conn: sqlite3.Connection, payload: dict) -> dict:
    """``{"date": "YYYY-MM-DD" (the morning; default today), "rings": {...}, "readiness": {...}}``
    from a morning Shortcut. One row per night (the night before ``date``); re-sending replaces."""
    from datetime import date as _date, timedelta as _td
    conn.execute(AUTOSLEEP_DDL)
    raw = str(payload.get("date") or "").strip()[:10]
    try:
        morning = _date.fromisoformat(raw) if raw else _date.today()
    except ValueError:
        return {"ok": False, "error": f"date must be YYYY-MM-DD, got {raw!r}"}
    night = (morning - _td(days=1)).isoformat()
    data = {"rings": _plain(payload.get("rings") or payload.get("sleep_rings")),
            "readiness": _plain(payload.get("readiness"))}
    if not data["rings"] and not data["readiness"]:
        return {"ok": False, "error": "no AutoSleep values found (send the Sleep Rings and/or "
                                      "Readiness dictionary as 'rings' / 'readiness')"}
    conn.execute("INSERT INTO autosleep_nights (night_date, data, received) VALUES (?,?,?) "
                 "ON CONFLICT(night_date) DO UPDATE SET data=excluded.data, "
                 "received=excluded.received", (night, json.dumps(data), _now()))
    conn.commit()
    return {"ok": True, "night_date": night,
            "fields": sorted(list(data["rings"]) + list(data["readiness"]))}
