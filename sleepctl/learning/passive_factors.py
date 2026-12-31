"""Factors that need no logging (docs/HUB.md part 1): what the phone, the calendar and the
presence log already know, as per-day values for ``learning.drivers``.

* ``late_exertion`` (yes/no): vigorous effort (``physical_effort`` >= 6) or 10+ min of
  ``apple_exercise_time`` from 19:00 local. Judged only on days the phone sent effort or
  exercise data at all; otherwise unknown (None).
* ``steps`` (dose): the day's step total.
* ``busy_day`` (dose): minutes of calendar events that day. The calendar feed is live only, so
  the box notes each day's total as it goes (``record_busy``, called by ``hub_jobs.tick``); a
  day it never saw is unknown.
* ``away`` (yes/no): the night was spent away from home. Presence is a single live state, so
  the box notes it overnight (``record_presence``); a night it never saw is unknown.

Keys are the calendar date of the day that leads into the night (like ``night_metrics``).
A factor with no source data for a day is None, never 0. Read-only apart from the two small
ledgers in ``settings_kv``. Never raises.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.learning import night_metrics as nm

LATE_HOUR = 19
VIGOROUS_EFFORT = 6.0
EXERCISE_MIN = 10.0
KV_BUSY = "hub_busy_days"
KV_AWAY = "hub_away_nights"
KEEP_DAYS = 400
FACTOR_KEYS = ("late_exertion", "steps", "busy_day", "away")


# ------------------------------------------------------------------ small ledgers
def _kv_load(conn, key: str) -> dict:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
        v = json.loads(row[0]) if row and row[0] else {}
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _kv_save(conn, key: str, value: dict) -> None:
    if len(value) > KEEP_DAYS:
        value = dict(sorted(value.items())[-KEEP_DAYS:])
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
    conn.commit()


def busy_minutes(events, day: date) -> Optional[float]:
    """Minutes of timed calendar events on ``day`` (overlaps merged); None for no feed."""
    from sleepctl.learning import movement_breaks as mb
    if events is None:
        return None
    blocks = mb.busy_today(events, datetime.combine(day, datetime.min.time()))
    return round(sum((e - s).total_seconds() for s, e in blocks) / 60.0, 1)


def record_busy(conn, day: date, minutes: Optional[float]) -> bool:
    """Note a day's calendar minutes (the largest seen that day wins: events may be moved
    earlier, never un-lived). True when the ledger changed."""
    try:
        m = nm.finite(minutes)
        if m is None:
            return False
        led = _kv_load(conn, KV_BUSY)
        k = day.isoformat()
        if k in led and led[k] >= m:
            return False
        led[k] = m
        _kv_save(conn, KV_BUSY, led)
        return True
    except Exception:
        return False


def record_presence(conn, now: datetime, at_home: Optional[bool]) -> bool:
    """Note, between 22:00 and 04:00, whether the night is spent at home. Away sticks once
    seen (a short trip home in the small hours does not undo it). True when changed."""
    try:
        if at_home is None or not (now.hour >= 22 or now.hour < 4):
            return False
        night = nm.night_of(now)
        led = _kv_load(conn, KV_AWAY)
        want = 0 if at_home else 1
        if night in led and led[night] >= want:
            return False
        led[night] = want
        _kv_save(conn, KV_AWAY, led)
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ per-day derivations
def late_exertion(conn) -> Dict[str, int]:
    """0/1 per day that has any effort or exercise-time data; vigorous effort or 10+ exercise
    minutes from 19:00 is 1."""
    seen: set = set()
    late_effort: Dict[str, float] = {}
    late_ex: Dict[str, float] = {}
    from sleepctl.learning import workouts
    seen.update(workouts.by_day(conn, "apple_exercise_time"))    # thrown out is 0, not missing
    for metric in ("physical_effort", "apple_exercise_time"):
        if metric == "apple_exercise_time":
            rows = workouts.minutes(conn)
        else:
            try:
                rows = [(nm.parse_local(ts), nm.finite(v)) for ts, v in conn.execute(
                    "SELECT ts, value FROM apple_health WHERE metric = ?", (metric,)).fetchall()]
            except Exception:
                rows = []
        for d, f in rows:
            if d is None or f is None:
                continue
            k = d.date().isoformat()
            seen.add(k)
            if d.hour < LATE_HOUR:
                continue
            if metric == "physical_effort":
                late_effort[k] = max(late_effort.get(k, 0.0), f)
            else:
                late_ex[k] = late_ex.get(k, 0.0) + f
    return {k: int(late_effort.get(k, 0.0) >= VIGOROUS_EFFORT
                   or late_ex.get(k, 0.0) >= EXERCISE_MIN) for k in seen}


def steps(conn) -> Dict[str, float]:
    return {k: v for k, v in nm.steps_daily(conn).items() if v and v > 0}


def busy_days(conn) -> Dict[str, float]:
    return {k: float(v) for k, v in _kv_load(conn, KV_BUSY).items() if nm.finite(v) is not None}


def away_nights(conn) -> Dict[str, int]:
    return {k: int(v) for k, v in _kv_load(conn, KV_AWAY).items() if v in (0, 1)}


def by_day(conn) -> Dict[str, Dict[str, Optional[float]]]:
    """``{date: {late_exertion, steps, busy_day, away}}``; a missing value is None."""
    parts = {"late_exertion": late_exertion(conn), "steps": steps(conn),
             "busy_day": busy_days(conn), "away": away_nights(conn)}
    days = set()
    for p in parts.values():
        days |= set(p)
    return {d: {k: parts[k].get(d) for k in FACTOR_KEYS} for d in days}


def add_to_rows(conn, rows: List[dict]) -> None:
    """Set the four factor keys on each ``drivers.frame`` row (None where unknown)."""
    tab = by_day(conn)
    for r in rows:
        x = tab.get(r["date"]) or {}
        for k in FACTOR_KEYS:
            r[k] = x.get(k)


__all__ = ["by_day", "add_to_rows", "record_busy", "record_presence", "busy_minutes",
           "late_exertion", "steps", "busy_days", "away_nights", "FACTOR_KEYS"]
