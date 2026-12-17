"""What the box's API was slow at, for the public health snapshot.

The Data tab timed out on the real box while every read took under 2 s on a simulated box with
the same Apple Health volume (2026-12-17): something there is bigger than any test has. This
keeps the last slow GETs (path without its query, seconds waited in the read queue, seconds in
all, status) and short notes from the API's own background work (index builds), in
``<run>/api-reads.json``, which ``health_snapshot`` publishes. Timings and names only: no
values, no query strings, no client addresses.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from typing import Optional

SLOW_S = 2.0
_reads: deque = deque(maxlen=25)
_notes: deque = deque(maxlen=12)
#: every Data-tab read, slow or not, with the way it came in: to tell a slow box from a slow
#: road to it (the app waited 20 s while no read took 2 s, 2026-12-17)
_recent: deque = deque(maxlen=30)
WATCHED = ("/datacenter/", "/biomarkers", "/nights", "/insights/feed")
_lock = threading.Lock()
FILE = "api-reads.json"


def _path() -> Optional[str]:
    try:
        from app.diagnostics import _default_run_dir
        d = _default_run_dir()
    except Exception:
        return None
    return os.path.join(d, FILE) if d else None


def _write() -> None:
    p = _path()
    if not p:
        return
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"slow_s": SLOW_S, "reads": list(_reads), "notes": list(_notes),
                       "recent": list(_recent)}, fh)
        os.replace(tmp, p)
    except Exception:
        pass


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def via(host: str, forwarded: bool) -> str:
    """How a request came in, without the address: "lan" (a private address), "local" (this
    machine, e.g. the web server's proxy), or "remote" (any other name: the funnel). "+proxy"
    when it passed a proxy (an X-Forwarded-For header)."""
    h = (host or "").split(":", 1)[0].lower()
    if h in ("localhost", "127.0.0.1", "::1", "[::1]"):
        kind = "local"
    elif h.startswith(("192.168.", "10.")) or (h.startswith("172.") and h.count(".") == 3):
        kind = "lan"
    else:
        kind = "remote"
    return kind + ("+proxy" if forwarded else "")


def read_done(path: str, seconds: float, waited: float, status: Optional[int],
              parts: Optional[dict] = None, came: Optional[str] = None) -> None:
    """One GET finished (or failed: status None); kept when it took ``SLOW_S`` or more, and
    in ``recent`` when it is a Data-tab read."""
    p = path.split("?", 1)[0][:80]
    if p.startswith(WATCHED):
        with _lock:
            _recent.append({"at": _now(), "path": p, "s": round(seconds, 2),
                            "queued_s": round(waited, 2), "status": status, "via": came})
            if seconds < SLOW_S:
                _write()
    if seconds < SLOW_S:
        return
    row = {"at": _now(), "path": p, "s": round(seconds, 2),
           "queued_s": round(waited, 2), "status": status, "via": came}
    if parts:
        row["parts"] = {str(k)[:40]: round(float(v), 2) for k, v in list(parts.items())[:30]}
    with _lock:
        _reads.append(row)
        _write()


def note(text: str) -> None:
    with _lock:
        _notes.append({"at": _now(), "note": str(text)[:200]})
        _write()


def load(run_dir: Optional[str]) -> dict:
    """The file as published (health_snapshot): {} when there is none."""
    if not run_dir:
        return {}
    try:
        with open(os.path.join(run_dir, FILE), "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return {"slow_s": d.get("slow_s"), "reads": list(d.get("reads") or [])[-15:],
                "notes": list(d.get("notes") or [])[-8:],
                "recent": list(d.get("recent") or [])[-30:]}
    except Exception:
        return {}
