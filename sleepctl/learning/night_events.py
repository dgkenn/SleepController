"""Night events from the iPhone on the nightstand (and anything else that hears the room).

The phone listens overnight with Apple's built-in sound classifier and its motion sensors and
sends only LABELS, never audio: ``snore``, ``cough``, ``speech`` (talking), ``noise_spike`` (a
sudden loud sound well above the room's level), ``noise_level`` (the minute's mean level, dBFS,
uncalibrated), and ``pickup`` (the phone lifted: someone is awake and using it).

They are used in three places:

* the controller: a phone picked up at night is an awakening, seen at once (no wearable
  needed); an awakening that a sound preceded is a NOISE awakening, and is not read as a
  cold one (``SleepController._note_cold_awakening`` would raise tonight's floor);
* the learners: every learner that judges the bed by awakenings -- Autopilot's per-phase
  scoring, the pre-cool and the steering outcome ledgers -- drops the awakenings a sound
  explains, so a car alarm does not count against the temperature that was running;
* the disruptor analysis: snoring nights and noisy nights become measured factors.

Private: per-event rows on the box only.
"""

from __future__ import annotations

import math
import sqlite3
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional, Sequence

#: What the phone may report. Sounds are the CAUSES; a pickup is a consequence of being awake.
SOUND_KINDS = ("snore", "cough", "speech", "noise_spike")
#: Derived from the new biosignals (learning.biosignals): a breathing pause (wrist motion,
#: sonar, or the snore->silence->gasp sound pattern) and a change of sleeping position.
KINDS = SOUND_KINDS + ("noise_level", "pickup", "breath_pause", "turn")
#: What explains an awakening without blaming the bed: a sound, or a breathing pause.
EXPLAIN_KINDS = SOUND_KINDS + ("breath_pause",)
#: An awakening this soon after a sound (or up to GRACE_AFTER_S before it: clocks, batching)
#: is explained by the sound.
CAUSE_LOOKBACK_S = 180.0
GRACE_AFTER_S = 30.0
#: Per-batch cap and how stale/early a timestamp may be.
MAX_EVENTS = 2000
MAX_AGE_S = 7 * 24 * 3600.0
MAX_FUTURE_S = 300.0

_DDL = """
CREATE TABLE IF NOT EXISTS night_events (
    ts TEXT NOT NULL,          -- UTC ISO-8601
    kind TEXT NOT NULL,
    value REAL,                -- dBFS for noise kinds, else optional
    conf REAL,                 -- classifier confidence 0..1
    source TEXT NOT NULL DEFAULT 'iphone',
    PRIMARY KEY (ts, kind, source)
);
CREATE INDEX IF NOT EXISTS night_events_ts ON night_events (ts);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_DDL)


def _finite(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def record(conn: sqlite3.Connection, events: Sequence[dict], source: str = "iphone",
           now: Optional[datetime] = None) -> dict:
    """Store a batch: ``[{"t": unix seconds, "kind": ..., "value": dB?, "conf": 0..1?}]``.
    Unknown kinds, unreadable or implausible times are skipped and counted."""
    ensure_schema(conn)
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    stored = skipped = 0
    src = str(source or "iphone")[:40]
    for e in list(events or [])[:MAX_EVENTS]:
        if not isinstance(e, dict):
            skipped += 1
            continue
        kind = str(e.get("kind") or "").strip().lower()
        t = _finite(e.get("t"))
        if kind not in KINDS or t is None or t > now_ts + MAX_FUTURE_S or t < now_ts - MAX_AGE_S:
            skipped += 1
            continue
        value = _finite(e.get("value"))
        if value is not None and not (-200.0 <= value <= 200.0):
            value = None
        conf = _finite(e.get("conf"))
        if conf is not None:
            conf = max(0.0, min(1.0, conf))
        ts = datetime.fromtimestamp(t, tz=timezone.utc).isoformat(timespec="seconds")
        conn.execute("INSERT INTO night_events (ts, kind, value, conf, source) VALUES (?,?,?,?,?) "
                     "ON CONFLICT(ts, kind, source) DO UPDATE SET value=excluded.value, "
                     "conf=excluded.conf", (ts, kind, value, conf, src))
        stored += 1
    conn.commit()
    return {"ok": True, "stored": stored, "skipped": skipped}


def _epoch(ts) -> Optional[float]:
    """A timestamp from any table (aware ISO, naive local ISO, datetime, unix seconds) as unix
    seconds."""
    if isinstance(ts, (int, float)):
        return float(ts) if math.isfinite(float(ts)) else None
    try:
        d = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d.astimezone().timestamp() if d.tzinfo is None else d.timestamp()
    except Exception:
        return None


def events_between(conn: sqlite3.Connection, lo, hi, kinds: Iterable[str] = SOUND_KINDS
                   ) -> List[tuple]:
    """``[(unix seconds, kind, value)]`` with ``lo <= t <= hi`` (any timestamp form)."""
    a, b = _epoch(lo), _epoch(hi)
    if a is None or b is None:
        return []
    try:
        ensure_schema(conn)
        lo_iso = datetime.fromtimestamp(a - 1, tz=timezone.utc).isoformat(timespec="seconds")
        hi_iso = datetime.fromtimestamp(b + 1, tz=timezone.utc).isoformat(timespec="seconds")
        ks = tuple(kinds)
        rows = conn.execute(
            "SELECT ts, kind, value FROM night_events WHERE ts >= ? AND ts <= ? AND kind IN (%s) "
            "ORDER BY ts" % ",".join("?" * len(ks)), (lo_iso, hi_iso, *ks)).fetchall()
    except Exception:
        return []
    out = []
    for ts, kind, value in rows:
        t = _epoch(ts)
        if t is not None and a <= t <= b:
            out.append((t, kind, value))
    return out


def explained(wake_epochs: Sequence[float], sound_epochs: Sequence[float]) -> List[bool]:
    """For each awakening, was there a sound in [t - CAUSE_LOOKBACK_S, t + GRACE_AFTER_S]?"""
    s = sorted(sound_epochs)
    return [bisect_right(s, t + GRACE_AFTER_S) - bisect_left(s, t - CAUSE_LOOKBACK_S) > 0
            for t in wake_epochs]


def drop_explained(conn: sqlite3.Connection, wake_ts: Sequence) -> list:
    """The awakenings no sound explains, in the same form and order they came in. Used by every
    learner that judges the bed by awakenings."""
    epochs = [_epoch(w) for w in wake_ts]
    known = [e for e in epochs if e is not None]
    if not known:
        return list(wake_ts)
    sounds = [t for t, _, _ in events_between(conn, min(known) - CAUSE_LOOKBACK_S,
                                              max(known) + GRACE_AFTER_S, kinds=EXPLAIN_KINDS)]
    if not sounds:
        return list(wake_ts)
    flags = explained([e if e is not None else -1e18 for e in epochs], sounds)
    return [w for w, f in zip(wake_ts, flags) if not f]


def recent(conn: sqlite3.Connection, minutes: float = 10.0,
           now: Optional[datetime] = None) -> List[dict]:
    """The last ``minutes`` of events as ``[{"ts": naive LOCAL datetime, "kind", "value"}]`` --
    the clock the daemon and the controller run on."""
    end = (now or datetime.now(timezone.utc))
    if end.tzinfo is None:
        end = end.astimezone()
    start = end - timedelta(minutes=minutes)
    out = []
    for t, kind, value in events_between(conn, start, end, kinds=KINDS):
        out.append({"ts": datetime.fromtimestamp(t), "kind": kind, "value": value})
    return out


def night_summary(conn: sqlite3.Connection) -> dict:
    """``{night_date: {"snore": n, "cough": n, "noise_spike": n, "pickup": n}}``, night_date being
    the evening the night began (noon-to-noon, local)."""
    out: dict = {}
    try:
        ensure_schema(conn)
        rows = conn.execute("SELECT ts, kind FROM night_events WHERE kind != 'noise_level'"
                            ).fetchall()
    except Exception:
        return out
    for ts, kind in rows:
        t = _epoch(ts)
        if t is None:
            continue
        local = datetime.fromtimestamp(t)
        nd = (local - timedelta(hours=12)).date().isoformat()
        d = out.setdefault(nd, {})
        d[kind] = d.get(kind, 0) + 1
    return out


__all__ = ["KINDS", "SOUND_KINDS", "drop_explained", "ensure_schema", "events_between",
           "explained", "night_summary", "record", "recent"]
