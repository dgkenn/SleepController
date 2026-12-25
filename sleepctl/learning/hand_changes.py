"""Which way the user has been turning the bed by hand, night by night.

A "cooler hand change" is an adopted hand on the Pod or the app (``user_override_adopted``; a
side switched off is not a temperature) towards cold, or a Manual setting lowered during a night.
Two things read it (docs/SELF_LEARNING.md):

* **bedtime warmth**: after a cooler change tonight or on any of the last
  :data:`CAP_NIGHTS` nights, Auto's induction may not exceed the learned neutral at all;
* **wake prevention**: a sleeper who is *running hot* (the latest change tonight was cooler, or,
  with no change yet tonight, :data:`HOT_NIGHTS_NEEDED` of the last :data:`HOT_NIGHTS` nights
  had one) is never pre-emptively warmed. A warmer change tonight ends it.

Nights run noon to noon; only 19:00-10:00 counts, as for comfort learning.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import List, Tuple

from sleepctl.learning.comfort_revealed import _in_night, _night_of, _parse

CAP_NIGHTS = 3
HOT_NIGHTS = 5
HOT_NIGHTS_NEEDED = 2
MANUAL_STEP_F = 1.0


def changes(conn, since: datetime) -> List[Tuple[datetime, str, bool]]:
    """``[(time, night, cooler)]`` since ``since``, oldest first."""
    out = []
    try:
        rows = conn.execute("SELECT ts, data FROM events WHERE code = 'user_override_adopted' "
                            "AND ts >= ?", (since.isoformat(),)).fetchall()
    except Exception:
        rows = []
    for ts, data in rows:
        t = _parse(ts)
        try:
            d = json.loads(data or "{}")
        except Exception:
            continue
        if t is None or d.get("side_off") or d.get("warmer") is None or not _in_night(t):
            continue
        out.append((t, _night_of(t), not d.get("warmer")))
    try:
        rows = conn.execute("SELECT ts, extra FROM state_history WHERE ts >= ? AND mode = "
                            "'manual' ORDER BY ts", (since.isoformat(),)).fetchall()
    except Exception:
        rows = []
    last: dict = {}                    # night -> Manual's temperature
    for ts, extra in rows:
        t = _parse(ts)
        try:
            e = json.loads(extra) if isinstance(extra, str) else (extra or {})
            if e.get("manual_by_limit"):
                continue
            f = float(e["manual_target_f"])
        except Exception:
            continue
        if t is None or not _in_night(t):
            continue
        night = _night_of(t)
        prev = last.get(night)
        if prev is not None and abs(f - prev) >= MANUAL_STEP_F:
            out.append((t, night, f < prev))
        last[night] = f
    return sorted(out)


def recent(conn, now: datetime) -> dict:
    """``{"recent_cooler": bool, "running_hot": bool, "cooler_nights": [...]}`` as of ``now``."""
    tonight = date.fromisoformat(_night_of(now))
    rows = changes(conn, now - timedelta(days=HOT_NIGHTS + 1))
    cooler = {n for _, n, c in rows if c}

    def before(k: int) -> set:
        return {(tonight - timedelta(days=i)).isoformat() for i in range(1, k + 1)}

    mine = [c for _, n, c in rows if n == tonight.isoformat()]
    hot = mine[-1] if mine else len(cooler & before(HOT_NIGHTS)) >= HOT_NIGHTS_NEEDED
    return {"recent_cooler": bool(cooler & (before(CAP_NIGHTS) | {tonight.isoformat()})),
            "running_hot": bool(hot), "cooler_nights": sorted(cooler)}
