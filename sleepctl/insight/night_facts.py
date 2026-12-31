"""What happened on each night, one small row that is kept for good.

The records behind these facts are pruned within a week or two (``state_history`` 7 days,
``events`` 14), so "is the bed getting better at this?" could not be answered over a month. Each
row is written while the records still exist and never recomputed from pruned ones.

Read by the weekly scorecard (``insight.scorecard``), the night score (``insight.outcomes``:
hand changes are part of what a bad night is) and the evening check.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional

#: changes closer together than this are one decision (three taps on +)
BURST_MIN = 10.0
#: rows are rebuilt this many days, then left alone
FRESH_DAYS = 3
#: how far back a missing row is still worth building
BACKFILL_DAYS = 6
#: ticks of a running session that make a night (they are ~30 s apart)
MIN_TICKS = 120

DDL = """
CREATE TABLE IF NOT EXISTS night_facts (
    night TEXT PRIMARY KEY,
    hand_changes INTEGER,       -- times you changed the temperature (a burst is one)
    asked INTEGER, ok INTEGER, slow INTEGER, missed INTEGER,   -- your temperatures, judged
    auto_asked INTEGER, auto_missed INTEGER,                   -- the controller's own
    hr_share REAL,              -- share of the night with a heart rate
    hr_last TEXT,               -- local HH:MM of the last one, when it stopped early
    session_min REAL,
    version TEXT,               -- what the bed's computer ran
    at TEXT
)
"""
_COLS = ("hand_changes", "asked", "ok", "slow", "missed", "auto_asked", "auto_missed", "hr_share",
         "hr_last", "session_min", "version")
#: columns that need the bed report: a rebuild without it must not blank them
_FROM_BED = ("asked", "ok", "slow", "missed", "auto_asked", "auto_missed")


def ensure(conn) -> None:
    conn.execute(DDL)


def _parse(ts) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return t.astimezone().replace(tzinfo=None) if t.tzinfo else t


def bursts(times: List[datetime], gap_min: float = BURST_MIN) -> int:
    n, last = 0, None
    for t in sorted(times):
        if last is None or (t - last).total_seconds() > gap_min * 60:
            n += 1
        last = t
    return n


def _heart(conn, night: str) -> dict:
    """Heart-rate coverage over the ticks of a running session."""
    rows = conn.execute(
        "SELECT COALESCE(sample_ts, ts), heart_rate FROM raw_samples WHERE night_date = ? AND "
        "LOWER(COALESCE(controller_state, '')) NOT IN ('', 'idle') ORDER BY 1", (night,)).fetchall()
    if len(rows) < MIN_TICKS:
        return {}
    first, last = _parse(rows[0][0]), _parse(rows[-1][0])
    got = [r[0] for r in rows if r[1]]
    out = {"hr_share": round(len(got) / len(rows), 3), "hr_last": None,
           "session_min": round((last - first).total_seconds() / 60.0, 1) if first and last else None}
    seen = _parse(got[-1]) if got else None
    if seen and last and (last - seen).total_seconds() > 3600:
        out["hr_last"] = seen.strftime("%H:%M")
    return out


def compute(conn, night: str, bed: Optional[Callable[[str], dict]] = None,
            version: Optional[str] = None) -> Optional[dict]:
    """The night's facts, or None when no session ran. ``bed(night)`` is the bed report
    (``app.bed_report.report``; the engine does not import the dashboard)."""
    heart = _heart(conn, night)
    if not heart:
        return None
    out = dict.fromkeys(_COLS)
    out.update(heart, version=version)
    asks = None
    if bed is not None:
        try:
            asks = (bed(night) or {}).get("asks")
        except Exception:
            asks = None
    mine = [a for a in asks or [] if a.get("by") == "you"]
    if asks is not None:
        def n(who, *status):
            return sum(1 for a in who if a.get("status") in status)
        auto = [a for a in asks if a.get("by") == "auto"]
        out.update(ok=n(mine, "ok", "slow"), slow=n(mine, "slow"), missed=n(mine, "missed"),
                   asked=n(mine, "ok", "slow", "missed"),
                   auto_asked=n(auto, "ok", "slow", "missed"), auto_missed=n(auto, "missed"))
    times = [t for t in (_parse(a.get("at")) for a in mine) if t]
    from sleepctl.learning import hand_changes
    start = datetime.combine(date.fromisoformat(night), datetime.min.time()) + timedelta(hours=12)
    times += [t.astimezone().replace(tzinfo=None) if t.tzinfo else t
              for t, n_, _ in hand_changes.changes(conn, start) if n_ == night]
    out["hand_changes"] = bursts(times)
    return out


def _keep_bed_facts(conn, night: str, fresh: dict) -> None:
    """The bed report failed on a rebuild: keep what an earlier pass read from it."""
    old = load(conn, night).get(night) or {}
    if old.get("asked") is None:
        return
    fresh.update({c: old[c] for c in _FROM_BED})
    # without the report only the hand changes on record are counted: never fewer than before
    fresh["hand_changes"] = max(fresh["hand_changes"] or 0, old.get("hand_changes") or 0)


def update(conn, now: Optional[datetime] = None, bed: Optional[Callable[[str], dict]] = None,
           version: Optional[str] = None) -> List[str]:
    """Write the finished nights that are fresh, and any missing one still on record."""
    now = now or datetime.now()
    ensure(conn)
    tonight = (now - timedelta(hours=12)).date()
    have = {r[0]: r[1] for r in conn.execute("SELECT night, version FROM night_facts")}
    wrote = []
    for back in range(1, BACKFILL_DAYS + 1):
        night = (tonight - timedelta(days=back)).isoformat()
        if night in have and back > FRESH_DAYS:
            continue
        # a rebuilt row keeps the version that ran the night, not the one running now
        f = compute(conn, night, bed, have.get(night) or (version if back == 1 else None))
        if f is None:
            continue
        if night in have and f["asked"] is None:
            _keep_bed_facts(conn, night, f)
        conn.execute(f"INSERT OR REPLACE INTO night_facts (night, {', '.join(_COLS)}, at) VALUES "
                     f"({', '.join('?' * (len(_COLS) + 2))})",
                     (night, *(f[c] for c in _COLS), now.isoformat(timespec="seconds")))
        wrote.append(night)
    conn.commit()
    return wrote


def load(conn, lo: Optional[str] = None) -> Dict[str, dict]:
    """``{night: facts}`` from ``lo`` on, oldest first. Empty when nothing was ever written."""
    try:
        rows = conn.execute(f"SELECT night, {', '.join(_COLS)} FROM night_facts WHERE night >= ? "
                            "ORDER BY night", (lo or "",)).fetchall()
    except Exception:
        return {}
    return {r[0]: dict(zip(_COLS, tuple(r)[1:])) for r in rows}


__all__ = ["bursts", "compute", "ensure", "load", "update"]
