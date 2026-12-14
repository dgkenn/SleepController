"""Crashes of the iPhone / Watch app, sent by the app on its next launch (MetricKit:
ios/App/CrashReporter.swift). Kept on the box; the public health snapshot carries only a
non-personal summary (build, exception, signal, the crashing frames as "binary +offset"), so a
crash can be diagnosed from the health branch without reaching the box. docs/ios/CRASHES.md."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

DDL = """CREATE TABLE IF NOT EXISTS app_crashes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received TEXT NOT NULL, at TEXT, platform TEXT, build TEXT, os TEXT,
    exception TEXT, reason TEXT, frames TEXT)"""
_FRAME = re.compile(r"^[\w .+-]{1,80} \+\d{1,12}$")


def ensure_schema(conn) -> None:
    conn.execute(DDL)


def _clean_text(v, n: int) -> str:
    s = str(v or "")[:n]
    return "".join(ch for ch in s if ch.isprintable())


def record(conn, body: dict, now: datetime | None = None) -> dict:
    ensure_schema(conn)
    now = now or datetime.now(timezone.utc)
    try:
        at = datetime.fromtimestamp(float(body.get("time")), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        at = None
    frames = [f for f in (body.get("frames") or [])[:40] if isinstance(f, str) and _FRAME.match(f)]
    row = (now.isoformat(), at, _clean_text(body.get("platform"), 12), _clean_text(body.get("build"), 20),
           _clean_text(body.get("os"), 40), _clean_text(body.get("exception"), 200),
           _clean_text(body.get("reason"), 400), json.dumps(frames))
    dup = conn.execute("SELECT 1 FROM app_crashes WHERE at IS ? AND build = ? AND exception = ?",
                       (row[1], row[3], row[5])).fetchone()
    if not dup:
        conn.execute("INSERT INTO app_crashes (received, at, platform, build, os, exception, reason, "
                     "frames) VALUES (?,?,?,?,?,?,?,?)", row)
        conn.commit()
    return {"ok": True, "duplicate": bool(dup)}


def recent(conn, limit: int = 20) -> list[dict]:
    ensure_schema(conn)
    rows = conn.execute("SELECT at, platform, build, os, exception, reason, frames FROM app_crashes "
                        "ORDER BY COALESCE(at, received) DESC LIMIT ?", (limit,)).fetchall()
    return [{"at": r[0], "platform": r[1], "build": r[2], "os": r[3], "exception": r[4],
             "reason": r[5], "frames": json.loads(r[6] or "[]")} for r in rows]


def public_block(conn) -> dict:
    """For the public health snapshot: counts and the last few crashes' technical summary.
    The exception reason is kept short and stripped of anything address- or path-like."""
    try:
        ensure_schema(conn)
        week = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        n7 = conn.execute("SELECT COUNT(*) FROM app_crashes WHERE received >= ?", (week,)).fetchone()[0]
        last = recent(conn, 3)
        for c in last:
            r = re.sub(r"(https?://\S+|/\S+|\b\d{1,3}(\.\d{1,3}){3}\b|[\w.+-]+@[\w.-]+)", "…", c["reason"] or "")
            c["reason"] = r[:200]
            c["frames"] = c["frames"][:12]
        return {"last_7_days": n7, "recent": last}
    except Exception as exc:
        return {"error": type(exc).__name__}
