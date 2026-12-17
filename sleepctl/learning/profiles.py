"""Rhythms for the app's Data tab (GET /datacenter/profiles, docs/DATA_TAB_V2.md section B).

For each signal, the owner's usual level by clock hour (the median and the middle half over the
last 14, 30 or 90 nights or days), with the latest night or day laid over it and the hours that
deviate marked. One query per signal; the binning is done here. Read-only, never raises for
missing data (a signal with no readings is left out). Private (values and dates).

* a night runs from local noon to noon (the noon rule) and is shown for hours 20..23, 0..11;
* a day is the local date and is shown for hours 0..23;
* an hour's value for one night or day is the mean of its readings (steps and daylight: the sum);
* the usual leaves the latest night or day out, so it can be judged against it.
"""

from __future__ import annotations

import math
import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from sleepctl.biomarkers import sources as S

DAYS = (14, 30, 90)
NIGHT_HOURS = list(range(20, 24)) + list(range(0, 12))
DAY_HOURS = list(range(24))
#: Fewest earlier nights or days an hour needs before it can be called unusual.
MIN_N = 7
Z_FLAG = 2.0
#: A normal distribution's interquartile range in standard deviations.
IQR_SD = 1.349
#: The robust spread is never less than this share of the median ...
SD_FLOOR_FRAC = 0.02
#: ... nor than this much in the signal's own unit (so a median of 0 steps cannot divide by 0).
SD_FLOOR_ABS = {"heart_rate": 1.0, "hrv": 1.0, "respiratory_rate": 0.3, "spo2": 0.5,
                "bed_temp_f": 0.5, "room_temp_f": 0.5, "heart_rate_day": 1.0, "steps": 50.0,
                "daylight": 1.0}

# key, title, unit, span, good direction, aggregate
SIGNALS = (
    ("heart_rate", "Heart rate", "bpm", "night", "lower", "mean"),
    ("hrv", "HRV", "ms", "night", "higher", "mean"),
    ("respiratory_rate", "Breathing rate", "/min", "night", "none", "mean"),
    ("spo2", "Blood oxygen", "%", "night", "higher", "mean"),
    ("bed_temp_f", "Bed temperature", "°F", "night", "none", "mean"),
    ("room_temp_f", "Room temperature", "°F", "night", "none", "mean"),
    ("heart_rate_day", "Heart rate through the day", "bpm", "day", "none", "mean"),
    ("steps", "Steps", "steps", "day", "higher", "sum"),
    ("daylight", "Daylight", "min", "day", "higher", "sum"),
)
_RANGE = {"heart_rate": (25.0, 230.0), "hrv": (3.0, 250.0), "respiratory_rate": (4.0, 40.0),
          "spo2": (50.0, 100.0), "bed_temp_f": (40.0, 130.0), "room_temp_f": (30.0, 120.0),
          "heart_rate_day": (25.0, 230.0), "steps": (0.0, 20000.0), "daylight": (0.0, 60.0)}

Points = List[Tuple[float, float]]


# ------------------------------------------------------------------ small helpers
def _pct(sorted_vals: List[float], q: float) -> float:
    """Linear-interpolated percentile of an ascending list (q in 0..1)."""
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _clock(hour: int) -> str:
    return f"{hour % 24:02d}:00"


def _local_min(t: float) -> str:
    return datetime.fromtimestamp(t).isoformat(timespec="minutes")


# ------------------------------------------------------------------ loading (one query each)
class _Loader:
    """Readings per signal over the whole window, each fetched at most once."""

    def __init__(self, conn, lo: float, hi: float, night: str, nights_lo: str):
        self.conn, self.lo, self.hi = conn, lo, hi
        self.night, self.nights_lo = night, nights_lo
        self._apple: Dict[str, Points] = {}
        self._raw: Dict[str, Points] = {}

    def apple(self, kind: str) -> Points:
        if kind not in self._apple:
            self._apple[kind] = [(t, v) for t, v, _ in S.apple(self.conn, kind, self.lo, self.hi)]
        return self._apple[kind]

    def raw(self, col: str) -> Points:
        """The bed's own readings (``raw_samples``) of the nights in the window."""
        if col not in self._raw:
            out: Points = []
            try:
                rows = self.conn.execute(
                    f"SELECT COALESCE(sample_ts, ts), {col} FROM raw_samples WHERE "
                    f"night_date >= ? AND night_date <= ? AND {col} IS NOT NULL",
                    (self.nights_lo, self.night)).fetchall()
            except Exception:
                rows = []
            for ts, v in rows:
                t = S.iso_unix(ts)
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if t is not None and math.isfinite(fv):
                    out.append((t, fv))
            self._raw[col] = out
        return self._raw[col]

    def points(self, key: str) -> Tuple[Points, str]:
        """(readings, source) for a signal, or ([], "") with none."""
        if key in ("heart_rate", "heart_rate_day"):
            pts = self.apple("heart_rate")
            if pts:
                return pts, "apple"
            return (self.raw("heart_rate"), "ours") if key == "heart_rate" else ([], "")
        if key == "hrv":
            pts = self.raw("hrv")
            if pts:
                return pts, "ours"
            return self.apple("hrv_sdnn"), "apple"
        if key == "respiratory_rate":
            pts = self.apple("respiratory_rate")
            if pts:
                return pts, "apple"
            return self.raw("respiratory_rate"), "ours"
        if key == "spo2":
            return [(t, v * 100.0 if v <= 1.0 else v) for t, v in self.apple("spo2")], "apple"
        if key in ("bed_temp_f", "room_temp_f"):
            return self.raw(key), "ours"
        if key == "steps":
            return self.apple("steps_hourly"), "apple"
        if key == "daylight":
            return self.apple("daylight"), "apple"
        return [], ""


# ------------------------------------------------------------------ binning
def _bin(points: Points, key: str, span: str, agg: str
         ) -> Dict[str, Dict[int, float]]:
    """``{night or day (YYYY-MM-DD): {hour: value}}`` for the readings that fall inside the
    signal's span and plausible range."""
    lo_ok, hi_ok = _RANGE[key]
    hours = set(NIGHT_HOURS if span == "night" else DAY_HOURS)
    acc: Dict[Tuple[str, int], List[float]] = {}
    for t, v in points:
        if not (lo_ok <= v <= hi_ok):
            continue
        dt = datetime.fromtimestamp(t)
        if dt.hour not in hours:
            continue
        d = ((dt - timedelta(hours=12)).date() if span == "night" else dt.date()).isoformat()
        acc.setdefault((d, dt.hour), []).append(v)
    out: Dict[str, Dict[int, float]] = {}
    for (d, h), vals in acc.items():
        out.setdefault(d, {})[h] = sum(vals) if agg == "sum" else sum(vals) / len(vals)
    return out


def _sd(key: str, median: float, low: float, high: float) -> float:
    floor = max(SD_FLOOR_FRAC * abs(median), SD_FLOOR_ABS.get(key, 0.0))
    return max((high - low) / IQR_SD, floor)


# ------------------------------------------------------------------ the sentence
def _runs(flags: List[Optional[str]]) -> List[Tuple[str, int, int]]:
    """(direction, first index, last index) of each run of the same flag, in span order."""
    runs: List[Tuple[str, int, int]] = []
    for i, f in enumerate(flags):
        if f is None:
            continue
        if runs and runs[-1][0] == f and runs[-1][2] == i - 1:
            runs[-1] = (f, runs[-1][1], i)
        else:
            runs.append((f, i, i))
    return runs


def _summary(hours: List[int], flags: List[Optional[str]]) -> Optional[str]:
    runs = _runs(flags)
    if not runs:
        return None
    sentences = []
    for word, direction in (("Higher", "high"), ("Lower", "low")):
        spans = [f"from {_clock(hours[a])} to {_clock(hours[b] + 1)}"
                 for d, a, b in runs if d == direction]
        if spans:
            sentences.append(f"{word} than your usual " + " and ".join(spans) + ".")
    return " ".join(sentences)


def _tone(flags: List[Optional[str]], good: str) -> str:
    seen = {f for f in flags if f}
    if not seen:
        return "usual"
    if good == "none":
        return "info"
    favourable = "high" if good == "higher" else "low"
    return "good" if seen == {favourable} else "attention"


# ------------------------------------------------------------------ build
def _latest_night(conn, now: datetime) -> str:
    try:
        from sleepctl.learning import night_detail
        nd = night_detail.latest_night(conn, today=now.date())
    except Exception:
        nd = None
    return nd or (now.date() - timedelta(days=1)).isoformat()


def build(conn, days: int = 30, now: Optional[datetime] = None) -> dict:
    """``{days, generated, night, day, profiles: [...]}`` (docs/DATA_TAB_V2.md B). ``now`` is
    local and naive; it decides which hours of today have happened."""
    now = now or datetime.now()
    day = now.date().isoformat()
    night = _latest_night(conn, now)
    nd = date.fromisoformat(night)
    first_night = (nd - timedelta(days=days)).isoformat()
    first_day = (now.date() - timedelta(days=days)).isoformat()
    lo = min(S.night_window(first_night)[0], S.day_window(first_day)[0])
    hi = max(S.night_window(night)[1], S.day_window(day)[1])
    loader = _Loader(conn, lo, hi, night, first_night)
    out = {"days": days, "generated": now.isoformat(timespec="minutes"), "night": night,
           "day": day, "profiles": []}
    for key, title, unit, span, good, agg in SIGNALS:
        try:
            pts, source = loader.points(key)
            if not pts:
                continue
            prof = _profile(key, title, unit, span, good, agg, source, pts, night, first_night,
                            day, first_day, now)
        except Exception:
            continue
        if prof:
            out["profiles"].append(prof)
    return out


def _profile(key, title, unit, span, good, agg, source, pts, night, first_night, day,
             first_day, now) -> Optional[dict]:
    binned = _bin(pts, key, span, agg)
    latest_key, first_key = (night, first_night) if span == "night" else (day, first_day)
    hours = NIGHT_HOURS if span == "night" else DAY_HOURS
    past = {d: h for d, h in binned.items() if first_key <= d < latest_key}
    latest = binned.get(latest_key) or {}
    if not past and not latest:
        return None
    if agg == "sum":
        # no reading in an hour of a day that has readings means none were taken: zero
        for d in past:
            for h in hours:
                past[d].setdefault(h, 0.0)
        if latest:
            for h in hours:
                if span == "day" and latest_key == day and h >= now.hour:
                    break
                latest.setdefault(h, 0.0)
    cur_hour = now.hour if span == "day" and latest_key == day else None
    bins: List[dict] = []
    flags: List[Optional[str]] = []
    for h in hours:
        vals = sorted(d[h] for d in past.values() if h in d)
        n = len(vals)
        med = low = high = None
        if n:
            med = statistics.median(vals)
            low, high = _pct(vals, 0.25), _pct(vals, 0.75)
        lv = latest.get(h)
        if cur_hour is not None and (h > cur_hour or (agg == "sum" and h == cur_hour)):
            lv = None            # not happened yet (a sum for the hour in progress is partial)
        z = flag = None
        if lv is not None and n >= MIN_N:
            z = round((lv - med) / _sd(key, med, low, high), 2)
            flag = "high" if z >= Z_FLAG else "low" if z <= -Z_FLAG else None
        flags.append(flag)
        bins.append({"hour": h, "median": None if med is None else round(med, 2),
                     "low": None if low is None else round(low, 2),
                     "high": None if high is None else round(high, 2), "n": n,
                     "latest": None if lv is None else round(lv, 2), "z": z, "flag": flag})
    return {"key": key, "title": title, "unit": unit, "span": span, "good_direction": good,
            "source": source, "nights": len(past), "bins": bins,
            "summary": _summary(hours, flags), "tone": _tone(flags, good)}


__all__ = ["build", "DAYS", "NIGHT_HOURS", "DAY_HOURS", "SIGNALS"]
