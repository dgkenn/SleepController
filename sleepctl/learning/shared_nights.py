"""Nights with a second person in the bed: left out of what the sleep stager learns from.

The bed reports one signal for the whole mattress, so on those nights its breathing and movement
are two people's. A night counts as shared when you said so (the switch on the night's page,
any night, any time later) or when the other side's own profile was on for an hour of it.

Not guessed from the recording: two breathing rhythms in the raw signal were tried on simulated
sleepers (2026-12-31) and, set so that one sleeper was never called two, missed most real pairs.
The marked nights are what a better detector could one day be checked against.

Kept in the private database and never published, not even as a count.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Dict, Optional, Set

KV_KEY = "shared_nights"
SIDE_ON_MIN = 60.0
KEEP = 800


def _load(conn) -> Dict[str, dict]:
    try:
        r = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        got = json.loads(r[0]) if r and r[0] else {}
    except Exception:
        return {}
    return {k: v for k, v in got.items() if isinstance(v, dict)} if isinstance(got, dict) else {}


def _update(conn, night: str, **what) -> None:
    rec = _load(conn)
    rec[night] = {k: v for k, v in {**rec.get(night, {}), **what}.items() if v is not None}
    rec = {k: rec[k] for k in sorted(rec)[-KEEP:] if rec[k]}
    conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                 "SET value = excluded.value", (KV_KEY, json.dumps(rec)))
    conn.commit()


def mark(conn, night: str, shared: bool) -> dict:
    """What you say about a night always wins over what the other side's profile suggests."""
    _update(conn, date.fromisoformat(night).isoformat(), you=bool(shared))
    return view(conn, night)


def note_side(conn, night: str, minutes: float) -> None:
    """The other side's own profile has been on for another ``minutes`` of this night."""
    had = float(_load(conn).get(night, {}).get("side_min") or 0.0)
    _update(conn, night, side_min=round(had + float(minutes), 1))


def _why(rec: Optional[dict]) -> Optional[str]:
    if not rec:
        return None
    if rec.get("you") is not None:
        return "you" if rec["you"] else None
    return "side" if float(rec.get("side_min") or 0.0) >= SIDE_ON_MIN else None


def view(conn, night: str) -> dict:
    why = _why(_load(conn).get(night))
    return {"date": night, "shared": why is not None, "why": why}


def nights(conn) -> Set[str]:
    """The evening dates of nights with a second person in the bed."""
    return {k for k, v in _load(conn).items() if _why(v)}


__all__ = ["mark", "nights", "note_side", "view"]
