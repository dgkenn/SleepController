"""One row of numbers per night (and per day), from every store the box keeps.

The data center (``dashboard/api/app/datacenter.py``: trends, drivers, records) needs the same
handful of numbers for every night, wherever they were measured:

* ``night_reference``   Apple-staged outcomes and the morning readiness (learning.recovery);
* ``nightly_summaries`` the controller's own rollup of the night;
* ``raw_samples``       bed / room temperature and the lowest heart rate, per night;
* ``eight_nights``      Eight Sleep's own record of the night (stages, 5-min heart rate / HRV /
                        breathing / bed and room temperature, toss-and-turns), kept by the daemon
                        and filled for the whole account history by ``learning.eight_backfill``;
* ``apple_health``      the day around the night: steps, daylight, caffeine, drinks, mood.

Each value keeps the first source that has it, in that order of trust (Apple's staging is
PSG-validated, ours is live, Eight Sleep's is the Pod's), and ``src`` says which one did.
Nights are keyed by the EVENING date (the controller's ``night_date``); the day metrics are
keyed by the same calendar date, i.e. the day that led into that night.

Read-only. Never raises: a missing table just leaves its columns empty. Private (login-gated
endpoints only; the health snapshot carries counts, never values).
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import json
import math
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

#: night metric -> (label, unit, +1 if higher is better / -1 lower / 0 neither)
NIGHT_METRICS = {
    "sleep_min": ("Sleep duration", "min", +1),
    "efficiency": ("Sleep efficiency", "%", +1),
    "deep_min": ("Deep sleep", "min", +1),
    "rem_min": ("REM sleep", "min", +1),
    "awakenings_per_h": ("Awakenings per hour", "/h", -1),
    "hr_nadir": ("Lowest heart rate", "bpm", -1),
    "hrv": ("HRV", "ms", +1),
    "resp_rate": ("Breathing rate", "/min", 0),
    "bed_temp_f": ("Bed temperature", "°F", 0),
    "room_temp_f": ("Room temperature", "°F", 0),
    "readiness": ("Readiness", "", +1),
}
#: day metric -> (label, unit, better)
DAY_METRICS = {
    "steps": ("Steps", "", +1),
    "daylight_min": ("Daylight", "min", +1),
    "caffeine_mg": ("Caffeine", "mg", 0),
    "alcohol_drinks": ("Alcohol", "drinks", -1),
    "mood": ("Mood", "", +1),
}
_STAGES = {"awake": "awake", "light": "light", "deep": "deep", "rem": "rem"}
_C_TO_F = lambda c: c * 9.0 / 5.0 + 32.0   # noqa: E731


# ------------------------------------------------------------------ small helpers
def finite(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def parse_local(ts) -> Optional[datetime]:
    """Any stored stamp as a NAIVE LOCAL datetime (an aware stamp is converted)."""
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None
    return d.astimezone().replace(tzinfo=None) if d.tzinfo is not None else d


def to_unix(ts) -> Optional[float]:
    """Stored stamp -> unix seconds; a naive stamp is LOCAL (storage/schema.py convention)."""
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None
    return d.timestamp()


def night_of(d: datetime) -> str:
    """The evening date a moment belongs to (noon-to-noon)."""
    return (d - timedelta(hours=12)).date().isoformat()


def _set(row: dict, key: str, value, src: str) -> None:
    v = finite(value)
    if v is None or row.get(key) is not None:
        return
    row[key] = v
    row.setdefault("src", {})[key] = src


# ------------------------------------------------------------------ Eight Sleep's own nights
def eight_sessions(conn, lo_day: Optional[str] = None) -> List[dict]:
    """Every session kept in ``eight_nights`` (one per stored day record), as dicts with
    ``night_date`` (evening date of its start), ``start``/``end`` unix and the raw session."""
    try:
        if lo_day:
            rows = conn.execute("SELECT day, data FROM eight_nights WHERE day >= ? ORDER BY day",
                                (lo_day,)).fetchall()
        else:
            rows = conn.execute("SELECT day, data FROM eight_nights ORDER BY day").fetchall()
    except Exception:
        return []
    # The same session can sit in two day records (an early read and the final one): one per
    # start time, the longest read kept.
    by_start: Dict[float, dict] = {}
    for _day, blob in rows:
        try:
            d = json.loads(blob) if blob else {}
        except Exception:
            continue
        for sess in (d or {}).get("sessions") or []:
            t0 = to_unix((sess or {}).get("ts"))
            if t0 is None:
                continue
            dur = 0.0
            for run in sess.get("stages") or []:
                dur += finite((run or {}).get("duration")) or 0.0
            prev = by_start.get(t0)
            if prev is not None and prev["end"] - prev["start"] >= dur:
                continue
            by_start[t0] = {"night_date": night_of(datetime.fromtimestamp(t0)), "start": t0,
                            "end": t0 + dur, "session": sess}
    return [by_start[k] for k in sorted(by_start)]


def _series(sess: dict, key: str) -> List[Tuple[float, float]]:
    from sleepctl.adapters.eightsleep_direct import clean_series
    pts = []
    for t, v in clean_series(((sess or {}).get("timeseries") or {}).get(key), key):
        u = to_unix(t)
        if u is not None:
            pts.append((u, v))
    return pts


def eight_series(sessions: Iterable[dict], key: str) -> List[Tuple[float, float]]:
    """A timeseries (``heartRate``, ``rmssd``, ``hrv``, ``respiratoryRate``, ``tempBedC``,
    ``tempRoomC``, ``tnt``) across sessions, as (unix, value), cleaned."""
    out: List[Tuple[float, float]] = []
    for s in sessions:
        if key == "tnt":
            for pt in ((s["session"].get("timeseries") or {}).get("tnt") or []):
                try:
                    u, v = to_unix(pt[0]), finite(pt[1])
                except (TypeError, IndexError):
                    continue
                if u is not None and v is not None:
                    out.append((u, v))
        else:
            out += _series(s["session"], key)
    out.sort()
    return out


def eight_segments(sessions: Iterable[dict]) -> List[Tuple[float, float, str]]:
    """The Pod's hypnogram of these sessions: (start, end, stage) unix; ``out`` dropped."""
    segs = []
    for s in sessions:
        t = s["start"]
        for run in s["session"].get("stages") or []:
            dur = finite((run or {}).get("duration")) or 0.0
            if dur <= 0:
                continue
            st = _STAGES.get(str((run or {}).get("stage") or "").lower())
            if st:
                segs.append((t, t + dur, st))
            t += dur
    return segs


def eight_night_summary(sessions: List[dict]) -> dict:
    """Minutes per stage, awakenings, heart rate / HRV / breathing / temperatures of one night
    from Eight Sleep's sessions alone."""
    segs = eight_segments(sessions)
    if not segs:
        return {}
    mins = {k: 0.0 for k in ("awake", "light", "deep", "rem")}
    for a, b, st in segs:
        mins[st] += (b - a) / 60.0
    asleep = [(a, b) for a, b, st in segs if st != "awake"]
    out: dict = {}
    if asleep:
        first, last = asleep[0][0], max(b for _, b in asleep)
        wakes = [(a, b) for a, b, st in segs if st == "awake" and a >= first and b <= last
                 and b - a >= 60]
        sleep_min = mins["light"] + mins["deep"] + mins["rem"]
        in_bed = (segs[-1][1] - segs[0][0]) / 60.0
        out.update({"sleep_min": sleep_min, "deep_min": mins["deep"], "rem_min": mins["rem"],
                    "light_min": mins["light"], "awakenings": float(len(wakes)),
                    "waso_min": sum(b - a for a, b in wakes) / 60.0,
                    "onset_latency_min": max(0.0, (first - segs[0][0]) / 60.0),
                    "efficiency": (100.0 * sleep_min / in_bed) if in_bed > 0 else None,
                    "in_bed_min": in_bed})
    hr = [v for _, v in eight_series(sessions, "heartRate")]
    if hr:
        out["hr_nadir"] = min(hr)
    hrv = [v for _, v in eight_series(sessions, "rmssd")] or \
        [v for _, v in eight_series(sessions, "hrv")]
    if hrv:
        out["hrv"] = statistics.median(hrv)
    rr = [v for _, v in eight_series(sessions, "respiratoryRate")]
    if rr:
        out["resp_rate"] = statistics.median(rr)
    bed = [v for _, v in eight_series(sessions, "tempBedC")]
    if bed:
        out["bed_temp_f"] = _C_TO_F(statistics.fmean(bed))
    room = [v for _, v in eight_series(sessions, "tempRoomC")]
    if room:
        out["room_temp_f"] = _C_TO_F(statistics.fmean(room))
    tnt = [v for _, v in eight_series(sessions, "tnt")]
    if tnt:
        out["toss_turns"] = sum(tnt)
    return out


def eight_by_night(conn, lo_day: Optional[str] = None) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    for s in eight_sessions(conn, lo_day):
        out.setdefault(s["night_date"], []).append(s)
    return out


# ------------------------------------------------------------------ Apple Health per day
def health_daily(conn, metric: str, agg: str = "sum", lo: Optional[str] = None
                 ) -> Dict[str, float]:
    """One value per local calendar day of a Health metric (sum or mean)."""
    from sleepctl.learning import disruptors
    vals = (disruptors._health_by_day(conn, metric) if agg == "sum"
            else disruptors._health_mean_by_day(conn, metric))
    return {k: v for k, v in vals.items() if lo is None or k >= lo}


def steps_daily(conn, lo: Optional[str] = None) -> Dict[str, float]:
    """Steps per day: the phone's deduplicated hourly totals when present, else step samples."""
    s = health_daily(conn, "steps_hourly", lo=lo)
    if s:
        return s
    return health_daily(conn, "step_count", lo=lo)


# ------------------------------------------------------------------ the table
_SHARED: contextvars.ContextVar = contextvars.ContextVar("night_metrics_shared", default=None)


@contextlib.contextmanager
def shared():
    """Inside this block the same big read (``table``, a Health metric's days, the drivers'
    frame) is done once and shared: the brief, last night, the trends and the summary each
    asked for the same 0.4 s table two or three times. Nothing outlives the block, so nothing
    can be stale; each caller gets its own copy."""
    if _SHARED.get() is not None:
        yield
        return
    tok = _SHARED.set({})
    try:
        yield
    finally:
        _SHARED.reset(tok)


def memo(key: tuple, fn):
    """``fn()`` once per ``key`` while a ``shared()`` block is open (a copy each time)."""
    box = _SHARED.get()
    if box is None:
        return fn()
    if key not in box:
        box[key] = fn()
    return copy.deepcopy(box[key])


def table(conn, days: Optional[int] = None, today: Optional[date] = None) -> Dict[str, dict]:
    today = today or datetime.now().date()
    return memo(("table", id(conn), days, today), lambda: _table(conn, days, today))


def _table(conn, days: Optional[int] = None, today: Optional[date] = None) -> Dict[str, dict]:
    """``{night_date: {metric: value, ..., "src": {metric: source}}}`` for the last ``days``
    nights (all when None), oldest first. Night metrics: ``NIGHT_METRICS`` plus
    ``light_min``, ``awakenings``, ``waso_min``, ``onset_latency_min``, ``bedtime_min``
    (sleep onset as minutes after 18:00), ``spo2``; day metrics: ``DAY_METRICS`` plus
    ``workout_min``."""
    today = today or datetime.now().date()
    lo = (today - timedelta(days=days)).isoformat() if days else None
    hi = today.isoformat()
    rows: Dict[str, dict] = {}

    def row(d) -> Optional[dict]:
        d = str(d)[:10]
        if (lo and d < lo) or d >= hi:
            return None
        return rows.setdefault(d, {"date": d})

    # 1. Apple-staged reference + readiness
    try:
        from sleepctl.learning import recovery
        recovery.ensure_schema(conn)
        for r in conn.execute(
                "SELECT date, total_sleep_min, sleep_efficiency, deep_min, rem_min, light_min, "
                "wake_events, waso_min, hr_min, hrv_mean, resp_mean, spo2_mean, recovery_score "
                "FROM night_reference").fetchall():
            x = row(r[0])
            if x is None:
                continue
            eff = finite(r[2])
            if eff is not None and eff <= 1.0:
                eff *= 100.0
            for k, v in (("sleep_min", r[1]), ("efficiency", eff), ("deep_min", r[3]),
                         ("rem_min", r[4]), ("light_min", r[5]), ("awakenings", r[6]),
                         ("waso_min", r[7]), ("hr_nadir", r[8]), ("hrv", r[9]),
                         ("resp_rate", r[10]), ("spo2", r[11]), ("readiness", r[12])):
                _set(x, k, v, "apple")
    except Exception:
        pass
    # 2. the controller's own rollup
    try:
        for r in conn.execute(
                "SELECT date, total_sleep_min, sleep_efficiency, deep_min, rem_min, light_min, "
                "wake_events, waso_min, avg_hrv, avg_respiratory_rate, sleep_onset_latency_min, "
                "bedtime, avg_hr FROM nightly_summaries").fetchall():
            x = row(r[0])
            if x is None:
                continue
            eff = finite(r[2])
            if eff is not None and eff <= 1.0:
                eff *= 100.0
            for k, v in (("sleep_min", r[1]), ("efficiency", eff), ("deep_min", r[3]),
                         ("rem_min", r[4]), ("light_min", r[5]), ("awakenings", r[6]),
                         ("waso_min", r[7]), ("hrv", r[8]), ("resp_rate", r[9]),
                         ("onset_latency_min", r[10])):
                _set(x, k, v, "ours")
            bt = parse_local(r[11]) if r[11] else None
            if bt is not None:
                _set(x, "bedtime_min", ((bt.hour * 60 + bt.minute) - 18 * 60) % 1440, "ours")
    except Exception:
        pass
    # 3. per-night sensor aggregates
    try:
        args: tuple = ()
        where = "night_date IS NOT NULL"
        if lo:
            where += " AND night_date >= ?"
            args = (lo,)
        for nd, bed, room, onset in conn.execute(
                "SELECT night_date, AVG(bed_temp_f), AVG(room_temp_f), "
                "MIN(CASE WHEN stage IN ('light','deep','rem','core') "
                "THEN COALESCE(sample_ts, ts) END) FROM raw_samples WHERE " + where +
                " GROUP BY night_date", args).fetchall():
            x = row(nd)
            if x is None:
                continue
            _set(x, "bed_temp_f", bed, "ours")
            _set(x, "room_temp_f", room, "ours")
            o = parse_local(onset) if onset else None
            if o is not None:
                _set(x, "bedtime_min", ((o.hour * 60 + o.minute) - 18 * 60) % 1440, "ours")
        # lowest heart rate where Apple has none: 5th percentile of the night's sleeping HR
        need = [d for d, x in rows.items() if x.get("hr_nadir") is None]
        if need:
            per: Dict[str, List[float]] = {}
            for i in range(0, len(need), 400):          # under SQLite's bound-parameter limit
                part = need[i:i + 400]
                q = ("SELECT night_date, heart_rate FROM raw_samples WHERE heart_rate IS NOT NULL "
                     "AND stage IN ('light','deep','rem','core') AND night_date IN (%s)"
                     % ",".join("?" * len(part)))
                for nd, hr in conn.execute(q, part).fetchall():
                    v = finite(hr)
                    if v is not None and 30 <= v <= 150:
                        per.setdefault(str(nd), []).append(v)
            for nd, vs in per.items():
                if len(vs) >= 10:
                    vs.sort()
                    _set(rows[nd], "hr_nadir", vs[int(0.05 * (len(vs) - 1))], "ours")
    except Exception:
        pass
    # 4. Eight Sleep's own record (the whole account history once backfilled)
    try:
        for nd, sessions in eight_by_night(conn, lo).items():
            x = row(nd)
            if x is None:
                continue
            for k, v in eight_night_summary(sessions).items():
                if k == "in_bed_min":
                    continue
                _set(x, k, v, "eightsleep")
    except Exception:
        pass
    # derived night metric
    for x in rows.values():
        s, a = x.get("sleep_min"), x.get("awakenings")
        if s and a is not None and s >= 60:
            x["awakenings_per_h"] = round(a / (s / 60.0), 2)
            x.setdefault("src", {})["awakenings_per_h"] = x["src"].get("awakenings")
    # 5. the day around the night
    day_series = {
        "steps": steps_daily(conn, lo),
        "daylight_min": health_daily(conn, "time_in_daylight", lo=lo),
        "caffeine_mg": health_daily(conn, "dietary_caffeine", lo=lo),
        "mood": health_daily(conn, "state_of_mind", agg="mean", lo=lo),
        "workout_min": health_daily(conn, "workout_minutes", lo=lo),
    }
    try:
        from sleepctl.learning.alcohol_impact import drinks_by_night
        day_series["alcohol_drinks"] = drinks_by_night(conn)
    except Exception:
        day_series["alcohol_drinks"] = {}
    for key, series in day_series.items():
        for d, v in series.items():
            x = row(d)
            if x is not None:
                _set(x, key, v, "health")
    return dict(sorted(rows.items()))


# ------------------------------------------------------------------ robust statistics
def robust_band(values: List[float]) -> Optional[dict]:
    """Personal baseline: median ± robust spread (1.4826·MAD; the SD a normal would have)."""
    vals = [v for v in (finite(x) for x in values) if v is not None]
    if not vals:
        return None
    med = statistics.median(vals)
    mad = statistics.median([abs(v - med) for v in vals]) * 1.4826
    if mad <= 1e-9 and len(vals) >= 2:
        mad = statistics.pstdev(vals)
    return {"median": med, "spread": mad, "low": med - mad, "high": med + mad, "n": len(vals)}


def theil_sen(points: List[Tuple[float, float]]) -> Optional[float]:
    """Median of pairwise slopes (robust to an odd night). None below 4 points."""
    pts = [(x, y) for x, y in points if finite(x) is not None and finite(y) is not None]
    if len(pts) < 4:
        return None
    if len(pts) > 120:                    # O(n^2): thin evenly for long series
        step = len(pts) / 120.0
        pts = [pts[int(i * step)] for i in range(120)]
    slopes = []
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            dx = pts[j][0] - pts[i][0]
            if dx != 0:
                slopes.append((pts[j][1] - pts[i][1]) / dx)
    return statistics.median(slopes) if slopes else None


def utc_iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


__all__ = ["NIGHT_METRICS", "DAY_METRICS", "table", "robust_band", "theil_sen",
           "eight_by_night", "eight_sessions", "eight_series", "eight_segments",
           "eight_night_summary", "health_daily", "steps_daily", "parse_local", "to_unix",
           "night_of", "finite"]
