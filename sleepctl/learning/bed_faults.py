"""Nights the bed did not do what it was told, kept out of everything the bed learns.

2026-12-21 the Eight Sleep account moved to one side of the bed and the controller went on
watching the other, which was switched off. Two nights of temperatures nobody slept at, and of
repeated taps to make the bed answer, are not evidence of what the sleeper likes.

A night counts as faulty when, during a session, the bed's side read OFF for a good part of it
(``scan``), or the daemon found that the bed was not taking its temperatures (``note``).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Dict, Optional

KV_KEY = "bed_fault_nights"
KEEP = 60
#: In-session minutes with the side off, and their share of the session, that void a night.
MIN_OFF_ROWS = 30
MIN_OFF_SHARE = 0.2


def night_of(t: datetime) -> str:
    """The noon-to-noon night key every other table uses."""
    return (t - timedelta(hours=12)).date().isoformat()


def records(conn) -> Dict[str, str]:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (KV_KEY,)).fetchone()
        rec = json.loads(row[0]) if row and row[0] else {}
        return {str(k): str(v) for k, v in rec.items()} if isinstance(rec, dict) else {}
    except Exception:
        return {}


def nights(conn) -> set:
    return set(records(conn))


def note(conn, night: str, why: str) -> bool:
    """Record a faulty night. True when it was not known before. Never raises."""
    rec = records(conn)
    if night in rec:
        return False
    rec[night] = why
    try:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (KV_KEY, json.dumps(dict(sorted(rec.items())[-KEEP:]))))
        conn.commit()
        return True
    except Exception:
        return False


def scan(conn, now: Optional[datetime] = None) -> list:
    """Find faulty nights in the last week's minute-by-minute record. Returns the new ones."""
    now = now or datetime.now()
    try:
        rows = conn.execute(
            "SELECT date(ts, '-12 hours') AS night, COUNT(*), "
            "SUM(CASE WHEN json_extract(extra, '$.device.external_schedule.activity') = 'off' "
            "         THEN 1 ELSE 0 END) "
            "FROM state_history WHERE ts >= ? AND LOWER(COALESCE(state, '')) NOT IN "
            "('', 'idle', 'off') GROUP BY night",
            ((now - timedelta(days=7)).isoformat(),)).fetchall()
    except Exception:
        return []
    found = []
    for night, n, off in rows:
        off = int(off or 0)
        if night and off >= MIN_OFF_ROWS and off >= MIN_OFF_SHARE * int(n):
            if note(conn, str(night), f"the bed read switched off for {off} of {n} minutes"):
                found.append(str(night))
    return found
