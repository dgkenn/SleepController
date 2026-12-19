"""Routines: a declared habit that counts by itself (docs/HUB.md part 1).

"Coffee 95 mg at 08:00 on weekdays" is stored in ``settings_kv`` (``hub_routines``) and, each
day it applies, written into ``apple_health`` once its time has passed, with
``extra = {"source": "routine", "routine_id": ...}``. Every reader of Health data (disruptors,
drivers, the caffeine curve) then counts it with no further change. A real log of the same
metric within 3 h of the routine time wins: the routine row is not written, or is removed when
the real log lands later. A routine that is deleted or switched off takes today's row with it.

Kinds: ``caffeine`` (mg, metric ``dietary_caffeine``) and ``alcohol`` (standard drinks, metric
``alcoholic_beverages``, the name the box stores). Never raises from the entry points the
background loop calls. Private.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from sleepctl.learning import night_metrics as nm

KV = "hub_routines"
KV_DONE = "hub_routines_done"
MAX_ROUTINES = 20
WINDOW_H = 3.0
#: kind -> (apple_health metric, unit, largest amount)
KINDS: Dict[str, Tuple[str, str, float]] = {
    "caffeine": ("dietary_caffeine", "mg", 1000.0),
    "alcohol": ("alcoholic_beverages", "drinks", 20.0),
}
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


# ------------------------------------------------------------------ validation / storage
def validate(raw) -> List[dict]:
    """The clean list, or ValueError with a plain reason."""
    if not isinstance(raw, list):
        raise ValueError("routines must be a list")
    if len(raw) > MAX_ROUTINES:
        raise ValueError(f"at most {MAX_ROUTINES} routines")
    out, seen = [], set()
    for i, r in enumerate(raw):
        if not isinstance(r, dict):
            raise ValueError("each routine must be an object")
        kind = r.get("kind")
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {sorted(KINDS)}")
        amount = nm.finite(r.get("amount")) if not isinstance(r.get("amount"), bool) else None
        if amount is None or amount <= 0 or amount > KINDS[kind][2]:
            raise ValueError(f"amount must be above 0 and at most {KINDS[kind][2]:g}")
        t = str(r.get("time") or "")
        if not _TIME.match(t):
            raise ValueError("time must be HH:MM")
        days = r.get("days")
        if (not isinstance(days, list) or not days
                or any(isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6
                       for d in days)):
            raise ValueError("days must be a non-empty list of 0 (Monday) to 6")
        rid = str(r.get("id") or f"r{i + 1}")
        if not _ID.match(rid) or rid in seen:
            raise ValueError("routine ids must be unique and plain")
        seen.add(rid)
        out.append({"id": rid, "kind": kind, "label": _clean_label(r.get("label"), kind),
                    "amount": float(amount), "time": t, "days": sorted(set(days)),
                    "on": bool(r.get("on", True))})
    return out


def _clean_label(raw, kind: str) -> str:
    """Printable text only: a label is shown in the brief and in pushes, so no newlines,
    control or direction-override characters (2026-12-18)."""
    text = "".join(" " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch
                   for ch in str(raw or ""))
    text = " ".join(text.split())[:60]
    return text or kind


def load(conn) -> List[dict]:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (KV,)).fetchone()
        return validate(json.loads(row[0])) if row and row[0] else []
    except Exception:
        return []


def save(conn, routines: List[dict]) -> List[dict]:
    clean = validate(routines)
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (KV, json.dumps(clean)))
    conn.commit()
    return clean


def _done(conn) -> dict:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (KV_DONE,)).fetchone()
        v = json.loads(row[0]) if row and row[0] else {}
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _save_done(conn, done: dict, today: date) -> None:
    keep = (today - timedelta(days=14)).isoformat()
    done = {k: v for k, v in done.items() if str(v) >= keep}
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (KV_DONE, json.dumps(done)))


# ------------------------------------------------------------------ health rows
def _at(day: date, hhmm: str) -> datetime:
    h, m = hhmm.split(":")
    return datetime(day.year, day.month, day.day, int(h), int(m))


def _stamp(t: datetime) -> str:
    return t.astimezone().isoformat(timespec="seconds")     # local, with the offset


def _is_routine(extra) -> Optional[str]:
    try:
        e = json.loads(extra) if isinstance(extra, str) else extra
    except Exception:
        return None
    if isinstance(e, dict) and e.get("source") == "routine":
        return str(e.get("routine_id") or "")
    return None


def _rows(conn, metric: str, lo: datetime, hi: datetime) -> List[Tuple[str, datetime, Optional[str]]]:
    """(stored ts, local time, routine id or None) of a metric's rows between lo and hi."""
    out = []
    # stored stamps carry offsets, so widen the text bound and filter on the parsed time
    a, b = (lo - timedelta(days=1)).date().isoformat(), (hi + timedelta(days=1)).date().isoformat()
    for ts, extra in conn.execute("SELECT ts, extra FROM apple_health WHERE metric = ? "
                                  "AND ts >= ? AND ts < ?", (metric, a, b + "~")).fetchall():
        d = nm.parse_local(ts)
        if d is not None and lo <= d <= hi:
            out.append((ts, d, _is_routine(extra)))
    return out


def _real_near(conn, metric: str, t: datetime) -> bool:
    w = timedelta(hours=WINDOW_H)
    return any(rid is None for _, _, rid in _rows(conn, metric, t - w, t + w))


# ------------------------------------------------------------------ the daily work
def reconcile(conn, now: datetime, routines: Optional[List[dict]] = None) -> int:
    """Remove routine rows a real log has superseded, and today's rows of a routine that was
    deleted or switched off. Returns how many were removed."""
    routines = load(conn) if routines is None else routines
    live = {r["id"]: r for r in routines if r.get("on")}
    removed = 0
    w = timedelta(hours=WINDOW_H)
    for metric in {m for m, _, _ in KINDS.values()}:
        rows = _rows(conn, metric, now - timedelta(days=2), now + timedelta(days=1))
        reals = [d for _, d, rid in rows if rid is None]
        for ts, d, rid in rows:
            if rid is None:
                continue
            gone = rid not in live and d.date() >= now.date()
            beaten = any(abs(d - t) <= w for t in reals)
            if gone or beaten:
                conn.execute("DELETE FROM apple_health WHERE ts = ? AND metric = ?", (ts, metric))
                removed += 1
    if removed:
        conn.commit()
    return removed


def materialise(conn, now: datetime) -> int:
    """Write today's due routine rows (time passed, applies today, no real log within 3 h,
    not already handled). Returns how many were written."""
    routines = load(conn)
    reconcile(conn, now, routines)        # first: a replaced routine's row must not block
    wrote = 0
    done = _done(conn)
    today = now.date()
    changed = False
    for r in routines:
        if not r["on"] or today.weekday() not in r["days"]:
            continue
        t = _at(today, r["time"])
        key = f"{r['id']}@{today.isoformat()}"
        if t > now or key in done:
            continue
        metric = KINDS[r["kind"]][0]
        done[key] = today.isoformat()
        changed = True
        if _real_near(conn, metric, t):
            continue                      # the real log wins
        extra = json.dumps({"source": "routine", "routine_id": r["id"], "label": r["label"]})
        wrote += _insert(conn, t, metric, r["amount"], extra, now)
    if changed:
        _save_done(conn, done, today)
    reconcile(conn, now, routines)
    conn.commit()
    return wrote


def _insert(conn, t: datetime, metric: str, amount: float, extra: str, now: datetime) -> int:
    """One routine row at ``t``, or the first free second after it: apple_health is keyed on
    (ts, metric), so two routines at the same minute ("coffee" and "espresso" at 08:00) used to
    collide and the second was silently dropped (2026-12-18)."""
    for sec in range(60):
        cur = conn.execute("INSERT OR IGNORE INTO apple_health (ts, metric, value, extra, "
                           "received) VALUES (?,?,?,?,?)",
                           (_stamp(t + timedelta(seconds=sec)), metric, amount, extra,
                            now.isoformat(timespec="seconds")))
        if cur.rowcount:
            return 1
    return 0


def counted_today(conn, now: datetime) -> List[dict]:
    """What routines have counted today: [{"kind", "text", "source": "routine", ...}]."""
    out = []
    by_id = {r["id"]: r for r in load(conn)}
    for kind, (metric, unit, _) in KINDS.items():
        for _, d, rid in _rows(conn, metric, datetime.combine(now.date(), datetime.min.time()),
                               now):
            if rid and rid in by_id:
                r = by_id[rid]
                out.append({"kind": kind, "source": "routine", "routine_id": rid,
                            "text": f"{r['label']} at {d:%H:%M} (your routine)"})
    return out


__all__ = ["KINDS", "validate", "load", "save", "materialise", "reconcile", "counted_today"]
