"""Ready replies: the Data tab's heavy reads answered from a stored copy (2026-12-23).

``GET /datacenter/summary`` took 39 s on a night (the analysis behind it 21 s, the rest queued
behind it) and the app had nothing to show for all of it. A *ready reply* is the finished JSON of
one such read, stored (settings_kv, so a restart serves it at once) with the time it was made.

A request never computes one:

* a stored reply is returned AT ONCE, with ``computed_at``; if its inputs changed, the day
  rolled over or it is old, a background thread rebuilds it (one at a time, ``HEAVY``) and the
  next read gets the new one;
* a spec with ``inline_when_changed`` (the brief: things the owner just did must show) rebuilds on
  the request thread when its ``fresh_fp`` changed, because that build is cheap once the
  analysis it reads is stored;
* with nothing stored ever, the request waits at most ``FIRST_WAIT_S`` for the first build and
  then answers the spec's "collecting" shape while the build carries on.

``hub_jobs.tick`` refreshes the specs each minute when their inputs changed, no more often than
``min_gap_s`` (longer while a night runs), so they are ready before the app asks. Never two heavy
jobs at once (``sleepctl.learning.heavy.HEAVY``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, Optional

from sleepctl.learning.heavy import HEAVY

log = logging.getLogger("sleepctl.ready_reply")

FIRST_WAIT_S = float(os.environ.get("SLEEPCTL_FIRST_WAIT_S", "2.5"))
KV_PREFIX = "ready_reply:"


@dataclass
class Spec:
    name: str
    build: Callable                         # (repo) -> dict, the real thing (slow)
    fingerprint: Callable                   # (conn) -> str, cheap: what the reply is made from
    empty: Callable                         # (repo) -> dict, the "collecting" shape
    max_age_s: float = 1800.0               # rebuilt in the background when older than this
    min_gap_s: float = 300.0                # never rebuilt more often than this ...
    night_gap_s: float = 900.0              # ... or this while a night is running
    stamp: Optional[str] = "computed_at"    # the reply key that carries the time it was made
    inline_when_changed: bool = False       # rebuild on the request when fresh_fp changed
    fresh_fingerprint: Optional[Callable] = None   # (conn) -> str, what must never look stale


_mem: dict = {}
_running: dict = {}
_last_start: dict = {}
_lock = threading.Lock()
_state = {"night": False}
_gen: dict = {}


def set_night(running: bool) -> None:
    _state["night"] = bool(running)


def clear() -> None:
    """Forget what is held in memory (tests; a restart does the same)."""
    with _lock:
        _mem.clear()
        _running.clear()
        _last_start.clear()


def digest(*parts) -> str:
    return hashlib.sha1(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()[:16]


def _path(repo) -> str:
    return getattr(repo, "path", "") or ""


def _key(repo, spec: Spec, variant: str) -> tuple:
    return (_path(repo), spec.name, variant)


def _kv_key(spec: Spec, variant: str) -> str:
    return f"{KV_PREFIX}{spec.name}:{variant}"


def _load(repo, spec: Spec, variant: str) -> Optional[dict]:
    k = _key(repo, spec, variant)
    with _lock:
        got = _mem.get(k)
    if got:
        return got
    try:
        row = repo.conn.execute("SELECT value FROM settings_kv WHERE key = ?",
                                (_kv_key(spec, variant),)).fetchone()
        if row and row[0]:
            e = json.loads(row[0])
            if isinstance(e, dict) and isinstance(e.get("body"), dict):
                with _lock:
                    _mem.setdefault(k, e)
                    return _mem[k]
    except Exception:
        pass
    return None


def _save(repo, spec: Spec, variant: str, entry: dict) -> None:
    with _lock:
        _mem[_key(repo, spec, variant)] = entry
    try:
        repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                          "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                          (_kv_key(spec, variant), json.dumps(entry, default=str)))
        repo.conn.commit()
    except Exception:
        pass


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _age_s(entry: dict) -> float:
    try:
        return max(0.0, (datetime.now() - datetime.fromisoformat(entry["computed_at"])
                         ).total_seconds())
    except Exception:
        return 1e9


def _compute(repo, spec: Spec, variant: str) -> dict:
    """Build and store one reply on THIS thread, with ``repo``."""
    t0 = time.monotonic()
    k = _key(repo, spec, variant)
    gen = _gen.get(k, 0)
    fp = spec.fingerprint(repo.conn)          # read BEFORE building: a change during it shows
    body = spec.build(repo)
    # the build itself may write (the brief offers an action): its own writes are not "news"
    fresh = spec.fresh_fingerprint(repo.conn) if spec.fresh_fingerprint else None
    if _gen.get(k, 0) != gen:                 # marked dirty while it was being built
        fp = fresh = None
    at = _now_iso()
    if spec.stamp and isinstance(body, dict):
        body[spec.stamp] = at
    entry = {"body": body, "computed_at": at, "fp": fp, "fresh_fp": fresh,
             "day": date.today().isoformat(), "took_s": round(time.monotonic() - t0, 2)}
    _save(repo, spec, variant, entry)
    return entry


def build_background(spec: Spec, variant: str, path: str, force: bool = False
                     ) -> Optional[threading.Thread]:
    """Rebuild in a background thread with its own connection. None when one is already running
    for this reply or one started within the gap (unless ``force``)."""
    k = (path, spec.name, variant)
    gap = spec.night_gap_s if _state["night"] else spec.min_gap_s
    with _lock:
        if k in _running:
            return _running[k]
        if not force and time.monotonic() - _last_start.get(k, -1e9) < gap:
            return None
        _last_start[k] = time.monotonic()

        def run() -> None:
            try:
                from app.db import get_repo
                with HEAVY:
                    repo = get_repo()
                    try:
                        _compute(repo, spec, variant)
                    finally:
                        repo.close()
            except Exception as exc:
                log.warning("ready reply %s failed: %s", spec.name, type(exc).__name__)
            finally:
                with _lock:
                    _running.pop(k, None)
        th = threading.Thread(target=run, name=f"ready-{spec.name}", daemon=True)
        _running[k] = th
    th.start()
    return th


def due(repo, spec: Spec, variant: str = "") -> str:
    """Why the stored reply needs rebuilding: 'missing', 'day', 'changed', 'old', or ''."""
    e = _load(repo, spec, variant)
    if e is None:
        return "missing"
    if e.get("day") != date.today().isoformat():
        return "day"
    try:
        if spec.fingerprint(repo.conn) != e.get("fp"):
            return "changed"
    except Exception:
        pass
    if _age_s(e) > spec.max_age_s:
        return "old"
    return ""


def serve(repo, spec: Spec, variant: str = "") -> dict:
    """The reply for a request: stored, at once. See the module docstring."""
    e = _load(repo, spec, variant)
    if e is not None:
        if spec.inline_when_changed and spec.fresh_fingerprint is not None:
            try:
                if (spec.fresh_fingerprint(repo.conn) != e.get("fresh_fp")
                        or e.get("day") != date.today().isoformat()):
                    return _compute(repo, spec, variant)["body"]
            except Exception:
                pass
        why = due(repo, spec, variant)
        if why:
            build_background(spec, variant, _path(repo), force=(why == "day"))
        return e["body"]
    th = build_background(spec, variant, _path(repo), force=True)
    if th is not None:
        th.join(FIRST_WAIT_S)
        e = _load(repo, spec, variant)
        if e is not None:
            return e["body"]
    return spec.empty(repo)


def refresh_if_due(repo, spec: Spec, variant: str = "") -> bool:
    """For the minute loop: start a background rebuild when due and not too soon."""
    if not due(repo, spec, variant):
        return False
    return build_background(spec, variant, _path(repo)) is not None


def invalidate(repo, spec_name: str, variant: str = "") -> None:
    """Forget a stored reply (memory and store): the next read rebuilds it."""
    with _lock:
        _mem.pop((_path(repo), spec_name, variant), None)
    try:
        repo.conn.execute("DELETE FROM settings_kv WHERE key = ?",
                          (f"{KV_PREFIX}{spec_name}:{variant}",))
        repo.conn.commit()
    except Exception:
        pass


def mark_dirty(repo, spec_name: str, variant: str = "") -> None:
    """Something the reply shows just changed: keep the stored copy (a fallback) but make its
    fingerprints stale, so the next read rebuilds it (a spec with ``inline_when_changed`` on the
    request, the others behind it)."""
    e = None
    with _lock:
        k = (_path(repo), spec_name, variant)
        _gen[k] = _gen.get(k, 0) + 1
        e = _mem.get(k)
    if e is None:
        try:
            row = repo.conn.execute("SELECT value FROM settings_kv WHERE key = ?",
                                    (f"{KV_PREFIX}{spec_name}:{variant}",)).fetchone()
            e = json.loads(row[0]) if row and row[0] else None
        except Exception:
            e = None
    if not isinstance(e, dict):
        return
    e = dict(e, fp=None, fresh_fp=None)
    with _lock:
        _mem[(_path(repo), spec_name, variant)] = e
    try:
        repo.conn.execute("UPDATE settings_kv SET value = ? WHERE key = ?",
                          (json.dumps(e, default=str), f"{KV_PREFIX}{spec_name}:{variant}"))
        repo.conn.commit()
    except Exception:
        pass
