"""Exercise as it really was, from what Apple Health holds. Every analysis that counts exercise
reads it here, so one bad recording cannot make a night look like an evening workout.

* A workout two apps recorded counts ONCE: overlapping for at least half of the shorter one.
* A workout left running (it reaches into your sleep, or lasts 4 h+) ends at the last minute
  your heart rate was up before an hour of calm. No such minute: it was not exercise. Without any heart rate a long one
  is believed, one that reaches into sleep is not.
* Exercise minutes while you were asleep are ignored. On a day with an implausible number
  (90+), so are minutes with a resting heart rate: a workout left running on the Watch earns one
  every minute, whatever you do.

Nothing in Apple Health or in the stored samples is changed.
"""

from __future__ import annotations

import bisect
import statistics
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from sleepctl.learning import night_metrics as nm

DUPLICATE_OVERLAP = 0.5
ASLEEP_OVERLAP_MIN = 20.0
LONG_MIN = 240.0
DAY_MIN = 1440.0               # no single recording is longer than a day (or shorter than none)
FLAG_DAY_MIN = 90.0            # exercise minutes in a day from which heart rate must agree
UP_BPM = 25.0                  # above resting: your heart rate is up (a workout)
WALK_BPM = 15.0                # above resting: at least a walk (an exercise minute)
REST_ENDS_MIN = 60.0           # calm for this long: a workout left running was over by then
NEAR_MIN = 10                  # the Watch reads about every 5 min outside a workout
RESTING_DEFAULT = 60.0
ASLEEP = ("core", "deep", "rem", "asleep")
METRICS = ("workout_minutes", "apple_exercise_time")
_FAR_LO, _FAR_HI = datetime(2000, 1, 1), datetime(2100, 1, 1)

Span = Tuple[datetime, datetime]


def _rows(conn, metric: str, lo: datetime, hi: datetime) -> List[Tuple[datetime, float]]:
    try:
        rows = conn.execute(
            "SELECT ts, value FROM apple_health WHERE metric = ? AND ts >= ? AND ts < ?",
            (metric, (lo - timedelta(days=1)).strftime("%Y-%m-%d"),
             (hi + timedelta(days=2)).strftime("%Y-%m-%d"))).fetchall()
    except Exception:
        return []
    out = []
    for ts, v in rows:
        d, f = nm.parse_local(ts), nm.finite(v)
        if d is not None and f is not None and lo <= d < hi \
                and (metric not in METRICS or 0.0 <= f <= DAY_MIN):
            out.append((d, f))
    return sorted(out)


def asleep(conn, lo: datetime, hi: datetime) -> List[Span]:
    """When you were asleep, any app's word for it, merged."""
    try:
        rows = conn.execute(
            f"SELECT start, end FROM health_sleep WHERE stage IN ({','.join('?' * len(ASLEEP))}) "
            "AND end >= ? AND end < ?",
            (*ASLEEP, (lo - timedelta(days=1)).strftime("%Y-%m-%d"),
             (hi + timedelta(days=2)).strftime("%Y-%m-%d"))).fetchall()
    except Exception:
        return []
    spans = sorted((a, b) for a, b in ((nm.parse_local(s), nm.parse_local(e)) for s, e in rows)
                   if a is not None and b is not None and b > a)
    out: List[List[datetime]] = []
    for a, b in spans:
        if out and a <= out[-1][1] + timedelta(minutes=1):
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _overlap_min(a: datetime, b: datetime, c: datetime, d: datetime) -> float:
    return max(0.0, (min(b, d) - max(a, c)).total_seconds() / 60.0)


def resting(conn, hi: datetime) -> float:
    got = [v for _, v in _rows(conn, "resting_heart_rate", hi - timedelta(days=60), hi)]
    return statistics.median(got) if got else RESTING_DEFAULT


def hr_minutes(conn, lo: datetime, hi: datetime, tens: bool = False
               ) -> List[Tuple[datetime, float]]:
    """Mean heart rate per minute, or per ten (averaged by the database: a day is thousands of
    readings)."""
    return nm.memo(("hr_minutes", id(conn), lo, hi, tens),
                   lambda: _hr_minutes(conn, lo, hi, 15 if tens else 16))


def _hr_minutes(conn, lo: datetime, hi: datetime, chars: int) -> List[Tuple[datetime, float]]:
    try:
        rows = conn.execute(
            "SELECT MIN(ts), AVG(value) FROM apple_health WHERE metric = 'heart_rate' AND ts >= ? "
            f"AND ts < ? GROUP BY substr(ts, 1, {chars}), substr(ts, -6)",
            # stamps carry their own offset, and text sorts by the clock: 15 h covers any two
            ((lo - timedelta(hours=15)).strftime("%Y-%m-%dT%H"),
             (hi + timedelta(hours=16)).strftime("%Y-%m-%dT%H"))).fetchall()
    except Exception:
        return []
    out = []
    for ts, v in rows:
        d = nm.parse_local(ts)
        if d is not None and v is not None and lo <= d < hi:
            out.append((d.replace(second=0, microsecond=0), float(v)))
    return sorted(out)


def sessions(conn, lo: Optional[datetime] = None, hi: Optional[datetime] = None) -> List[dict]:
    """``[{"start", "end", "min"}]`` (naive local), each workout once and at its real length."""
    lo, hi = lo or _FAR_LO, hi or _FAR_HI
    return nm.memo(("workouts", id(conn), lo, hi), lambda: _sessions(conn, lo, hi))


def _sessions(conn, lo: datetime, hi: datetime) -> List[dict]:
    raw = [(t, t + timedelta(minutes=v)) for t, v in _rows(conn, "workout_minutes", lo, hi)
           if v > 0]
    if not raw:
        return []
    slept = asleep(conn, raw[0][0], max(e for _, e in raw))
    rest = None
    kept: List[Span] = []
    for a, b in raw:
        long = (b - a).total_seconds() / 60.0 >= LONG_MIN
        into = [s for s, e in slept if _overlap_min(a, b, s, e) > 0]
        asleep_min = sum(_overlap_min(a, b, s, e) for s, e in slept)
        if long or asleep_min >= ASLEEP_OVERLAP_MIN:
            end = b if asleep_min < ASLEEP_OVERLAP_MIN else min(b, max(a, min(into)))
            hr = hr_minutes(conn, a, b)
            if hr:
                rest = resting(conn, b) if rest is None else rest
                up = [t for t, v in hr if t < end and v >= rest + UP_BPM]
                # an hour of calm ends it: a heart rate that is up again after that is the next
                # thing you did (a workout left running overnight swallowed the morning's)
                last = a
                for t in up:
                    if (t - last).total_seconds() > REST_ENDS_MIN * 60 and any(
                            last < u < t for u, v in hr if v < rest + UP_BPM):
                        break
                    last = t
                if not up or last == a and up[0] > a:
                    continue
                b = min(end, last + timedelta(minutes=1))
            elif asleep_min >= ASLEEP_OVERLAP_MIN:
                continue
        if b > a:
            kept.append((a, b))
    out: List[List[datetime]] = []
    for a, b in sorted(kept, key=lambda s: (s[1] - s[0]), reverse=True):      # the fullest first
        size = (b - a).total_seconds() / 60.0
        if any(_overlap_min(a, b, c, d) >= DUPLICATE_OVERLAP * size for c, d in out):
            continue
        out.append([a, b])
    return [{"start": a, "end": b, "min": round((b - a).total_seconds() / 60.0, 2)}
            for a, b in sorted(out)]


def minutes(conn, lo: Optional[datetime] = None, hi: Optional[datetime] = None
            ) -> List[Tuple[datetime, float]]:
    """Apple's exercise minutes, without the ones that were not exercise."""
    lo, hi = lo or _FAR_LO, hi or _FAR_HI
    return nm.memo(("exercise", id(conn), lo, hi), lambda: _minutes(conn, lo, hi))


def _minutes(conn, lo: datetime, hi: datetime) -> List[Tuple[datetime, float]]:
    rows = _rows(conn, "apple_exercise_time", lo, hi)
    if not rows:
        return []
    slept = asleep(conn, rows[0][0], rows[-1][0])
    starts = [s for s, _ in slept]

    def sleeping(t: datetime) -> bool:
        i = bisect.bisect_right(starts, t) - 1
        return i >= 0 and t < slept[i][1]

    rows = [(t, v) for t, v in rows if not sleeping(t)]
    total: Dict[object, float] = {}
    for t, v in rows:
        total[t.date()] = total.get(t.date(), 0.0) + v
    hr: Dict[object, tuple] = {}
    for day, m in total.items():
        if m >= FLAG_DAY_MIN:
            d0 = datetime.combine(day, datetime.min.time())
            got = hr_minutes(conn, d0, d0 + timedelta(days=1), tens=True)
            hr[day] = ([t for t, _ in got], [v for _, v in got], resting(conn, d0 + timedelta(1)))

    def real(t: datetime) -> bool:
        if t.date() not in hr:
            return True
        ts, vs, rest = hr[t.date()]
        i = bisect.bisect_right(ts, t) - 1               # its own ten minutes, if it has any
        return (i < 0 or t - ts[i] >= timedelta(minutes=NEAR_MIN)
                or vs[i] >= rest + WALK_BPM)

    return [(t, v) for t, v in rows if real(t)]


def rows(conn, metric: str, lo: Optional[datetime] = None, hi: Optional[datetime] = None
         ) -> List[Tuple[datetime, float]]:
    """``(start, minutes)`` for either exercise metric, cleaned."""
    if metric == "workout_minutes":
        return [(s["start"], s["min"]) for s in sessions(conn, lo, hi)]
    return minutes(conn, lo, hi)


def by_day(conn, metric: str, from_hour: int = 0) -> Dict[str, float]:
    """Minutes per local day, counting what started from ``from_hour`` on. A day whose every
    sample was thrown out is still a day with data: 0, not missing."""
    out: Dict[str, float] = {}
    for t, _ in _rows(conn, metric, _FAR_LO, _FAR_HI):
        if t.hour >= from_hour:
            out.setdefault(t.date().isoformat(), 0.0)
    for t, v in rows(conn, metric):
        if t.hour >= from_hour:
            k = t.date().isoformat()
            out[k] = out.get(k, 0.0) + v
    return out


__all__ = ["sessions", "minutes", "rows", "by_day", "asleep", "hr_minutes", "resting", "METRICS"]
