"""Import Apple Health's full export ("Export All Health Data": export.zip / export.xml).

Every night the Watch ever staged is in there -- Apple's own stages and those of any app that
writes to Health (AutoSleep, Bevel, ...), each under its source name -- together with the heart
rate, HRV, breathing rate, blood oxygen and wrist temperature recorded around them. Imported into
the same tables as a Health Auto Export upload (``health_sleep`` for stages, ``apple_health`` for
the rest), so the morning comparison and the personal calibration learn from all of it at once.

The file can be hundreds of MB: it is streamed (``iterparse``), never loaded whole. Quantity
samples are kept only around sleep (each night's stage span +/- :data:`PAD_MIN`) -- a year of
daytime heart rate is not sleep data -- except resting heart rate, which is one value a day.
Nothing here is published: the health snapshot carries counts only.
"""

from __future__ import annotations

import bisect
import json
import os
import time
import zipfile
from datetime import datetime, timezone
from typing import Iterator, Optional

from app.apple_health import _num, kick_consensus, parse_ts, plausible, segment_ok

PAD_MIN = 60
STAGES = {
    "HKCategoryValueSleepAnalysisInBed": "in_bed",
    "HKCategoryValueSleepAnalysisAsleep": "asleep",
    "HKCategoryValueSleepAnalysisAsleepUnspecified": "asleep",
    "HKCategoryValueSleepAnalysisAsleepCore": "core",
    "HKCategoryValueSleepAnalysisAsleepDeep": "deep",
    "HKCategoryValueSleepAnalysisAsleepREM": "rem",
    "HKCategoryValueSleepAnalysisAwake": "awake",
}
QUANTITIES = {
    "HKQuantityTypeIdentifierHeartRate": "heart_rate",
    "HKQuantityTypeIdentifierHeartRateVariabilitySDNN": "heart_rate_variability",
    "HKQuantityTypeIdentifierRespiratoryRate": "respiratory_rate",
    "HKQuantityTypeIdentifierOxygenSaturation": "blood_oxygen_saturation",
    "HKQuantityTypeIdentifierAppleSleepingWristTemperature": "apple_sleeping_wrist_temperature",
    "HKQuantityTypeIdentifierRestingHeartRate": "resting_heart_rate",
    "HKQuantityTypeIdentifierAppleSleepingBreathingDisturbances": "breathing_disturbances",
}
DAILY = {"resting_heart_rate", "breathing_disturbances"}
SLEEP_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
STATUS_KEY = "apple_export_status"


def _open_xml(path: str):
    """A binary stream of export.xml from export.zip (or the .xml itself)."""
    if zipfile.is_zipfile(path):
        z = zipfile.ZipFile(path)
        names = [n for n in z.namelist() if n.lower().endswith("export.xml")
                 and "cda" not in n.lower()]
        if not names:
            raise ValueError("no export.xml in this zip -- is it Apple Health's export?")
        return z.open(sorted(names, key=len)[0])
    return open(path, "rb")


def is_apple_export(path: str) -> bool:
    try:
        if zipfile.is_zipfile(path):
            return any(n.lower().endswith("export.xml") for n in zipfile.ZipFile(path).namelist())
        return path.lower().endswith("export.xml")
    except Exception:
        return False


def _records(path: str) -> Iterator[dict]:
    from xml.etree.ElementTree import iterparse
    with _open_xml(path) as fh:
        for _ev, el in iterparse(fh, events=("end",)):
            if el.tag == "Record":
                yield el.attrib
            if el.tag in ("Record", "Workout", "ActivitySummary", "ClinicalRecord", "Correlation"):
                el.clear()


def _windows(spans: list) -> tuple:
    """Merge (start, end) epoch spans padded by PAD_MIN into sorted disjoint windows."""
    pad = PAD_MIN * 60
    out = []
    for s, e in sorted(spans):
        s, e = s - pad, e + pad
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [w[0] for w in out], [w[1] for w in out]


def _epoch(iso: Optional[str]) -> Optional[float]:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else None
    except Exception:
        return None


def _set_status(conn, status: dict) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (STATUS_KEY, json.dumps(status)))
    conn.commit()


def status(conn) -> Optional[dict]:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (STATUS_KEY,)).fetchone()
        return json.loads(row[0]) if row else None
    except Exception:
        return None


def import_export(conn, path: str, consensus: bool = True) -> dict:
    """Two streamed passes: sleep stages first (they define the nights), then the quantities that
    fall inside those nights. Idempotent (same upserts as a Health Auto Export POST)."""
    from sleepctl.learning.wearable_consensus import source_kind
    t0 = time.time()
    received = datetime.now(timezone.utc).isoformat()
    st = {"state": "importing", "started": received, "file_mb": round(os.path.getsize(path) / 1e6, 1)}
    _set_status(conn, st)
    spans, segs, nights, by_source = [], 0, set(), {}
    for r in _records(path):
        if r.get("type") != SLEEP_TYPE:
            continue
        stage = STAGES.get(r.get("value", ""))
        start, end = parse_ts(r.get("startDate")), parse_ts(r.get("endDate"))
        if not (stage and start and end) or not segment_ok(start, end):
            continue
        src = (r.get("sourceName") or "")[:80]
        conn.execute("INSERT INTO health_sleep (start, end, stage, source, received) VALUES (?,?,?,?,?) "
                     "ON CONFLICT(start, end, stage, source) DO UPDATE SET received=excluded.received",
                     (start, end, stage, src, received))
        segs += 1
        nights.add(end[:10])
        k = source_kind(src) or "other"
        by_source[k] = by_source.get(k, 0) + 1
        s, e = _epoch(start), _epoch(end)
        if s and e and stage != "in_bed":
            spans.append((s, e))
        if segs % 5000 == 0:
            conn.commit()
    conn.commit()
    lo, hi = _windows(spans)
    points = {}
    for r in _records(path):
        metric = QUANTITIES.get(r.get("type", ""))
        if not metric:
            continue
        ts = parse_ts(r.get("startDate"))
        e = _epoch(ts)
        if ts is None or e is None:
            continue
        if metric not in DAILY:
            i = bisect.bisect_right(lo, e) - 1
            if i < 0 or e > hi[i]:
                continue
        val = _num(r.get("value"))            # finite only: "inf"/"nan" never stored
        if val is None:
            continue
        if metric == "blood_oxygen_saturation" and val <= 1.0:
            val *= 100.0                       # Health stores SpO2 as a fraction
        units = r.get("unit")
        if metric == "apple_sleeping_wrist_temperature":
            from app.apple_health import celsius
            val, units = celsius(val, units), "degC"
        if not plausible(metric, val):
            continue
        extra = {"source": (r.get("sourceName") or "")[:80], "units": units,
                 "via": "apple_export"}
        # Upsert: a re-import corrects values an older importer stored differently (units).
        conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) VALUES (?,?,?,?,?) "
                     "ON CONFLICT(ts, metric) DO UPDATE SET value=excluded.value, extra=excluded.extra",
                     (ts, metric, val, json.dumps(extra), received))
        points[metric] = points.get(metric, 0) + 1
        if sum(points.values()) % 20000 == 0:
            conn.commit()
    conn.commit()
    st.update(state="done", finished=datetime.now(timezone.utc).isoformat(),
              seconds=round(time.time() - t0), sleep_segments=segs, nights=len(nights),
              first_night=min(nights) if nights else None, last_night=max(nights) if nights else None,
              stage_sources=by_source, points=points)
    _set_status(conn, st)
    if consensus and segs:
        try:
            st["consensus"] = kick_consensus(force=True)
        except Exception as exc:
            st["consensus"] = f"skipped: {type(exc).__name__}"
        _set_status(conn, st)
    return st


def import_in_background(get_conn, path: str) -> None:
    import threading

    def run():
        conn = get_conn()
        try:
            import_export(conn, path)
        except Exception as exc:
            # "error" is the exception type only (it reaches the public health snapshot via
            # apple_health.summary); the message, which can carry a file path, stays in
            # "detail" for the token-gated /apple/export/status.
            _set_status(conn, {"state": "error", "error": type(exc).__name__,
                               "detail": str(exc)[:160],
                               "finished": datetime.now(timezone.utc).isoformat()})
        finally:
            try:
                os.remove(path)               # the raw export is not kept once imported
            except OSError:
                pass

    threading.Thread(target=run, name="apple-export-import", daemon=True).start()
