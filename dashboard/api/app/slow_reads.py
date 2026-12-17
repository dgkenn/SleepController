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
            json.dump({"slow_s": SLOW_S, "reads": list(_reads), "notes": list(_notes)}, fh)
        os.replace(tmp, p)
    except Exception:
        pass


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_done(path: str, seconds: float, waited: float, status: Optional[int],
              parts: Optional[dict] = None) -> None:
    """One GET finished (or failed: status None); kept when it took ``SLOW_S`` or more."""
    if seconds < SLOW_S:
        return
    row = {"at": _now(), "path": path.split("?", 1)[0][:80], "s": round(seconds, 2),
           "queued_s": round(waited, 2), "status": status}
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
                "notes": list(d.get("notes") or [])[-8:]}
    except Exception:
        return {}
