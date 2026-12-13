"""Menstrual cycle phase from Apple Health's cycle tracking (only when that data exists).

Period starts = the first flow day after at least 10 days without flow. A night is "luteal" from
cycle day 15 until the next start (the second half, when core temperature runs ~0.3-0.5 °C
higher: Baker & Driver 2007), "follicular" before that. Used by the disruptor analysis (does the
luteal phase change your nights?) and shown on the morning card; it does NOT change the bed
unless ``cycle_luteal_cool_f`` is set (off by default).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Dict, List, Optional


def period_starts(conn) -> List[date]:
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = 'menstrual_flow' "
                            "AND value > 0 ORDER BY ts").fetchall()
    except Exception:
        return []
    days = sorted({datetime.fromisoformat(str(ts).replace("Z", "+00:00")).date() for ts, _ in rows})
    starts: List[date] = []
    for d in days:
        if not starts or (d - prev).days >= 10:
            starts.append(d)
        prev = d
    return starts


def phase(starts: List[date], day: date, max_cycle_days: int = 40) -> Optional[str]:
    before = [s for s in starts if s <= day]
    if not before:
        return None
    k = (day - before[-1]).days + 1
    if k > max_cycle_days:
        return None
    return "luteal" if k >= 15 else "follicular"


def phases_by_night(conn) -> Dict[str, str]:
    starts = period_starts(conn)
    if not starts:
        return {}
    out = {}
    d = starts[0]
    while d <= datetime.now().date():
        p = phase(starts, d)
        if p:
            out[d.isoformat()] = p
        d += timedelta(days=1)
    return out
