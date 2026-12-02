"""Remote command channel over GitHub: the box obeys a small JSON file on the ``control`` branch.

Why: the operator (a Claude session in the cloud) can read the box through the public health
snapshot but had no way to ACT on it short of pushing code (a full redeploy and restart). The
Tailscale funnel cannot reach the API (its /api path belongs to another project) and the /diag
surface needs a token the operator does not hold. GitHub needs neither: whoever can push to this
repository can already change the box's code, so a whitelisted command file there adds no new
authority.

Protocol: ``requests.json`` at the tip of ``origin/control`` holds a list of
``{"id": str, "cmd": str, "payload": {...}, "issued": ISO-8601 UTC}``. Every
:data:`POLL_S` seconds the API fetches that branch (no checkout, nothing touches the deploy tree)
and runs each request it has not run before, at most once, if it is recent
(:data:`MAX_AGE_MIN`) and whitelisted:

* any dashboard command (``bridge.VALID_COMMANDS``: set_wake, clear_wake, set_temp, light_on,
  light_off, induce_sleep, end_session, power_on/off, ...) -- queued exactly as the dashboard
  queues it, so the daemon applies it on its next tick;
* ``ping`` (reply only), ``restart`` (``{"target": "daemon"|"api"|"web"|"all"}``) and ``update``
  (redeploy now) through the watchdog's own flag files.

Replies (id, command, ok, time, short detail -- never values or secrets) go into
``settings_kv.control_replies`` and out in the next health snapshot's ``control`` block (every
3 min). Commands are never echoed with their payload into the public snapshot beyond its keys.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

BRANCH = os.environ.get("SLEEPCTL_CONTROL_BRANCH", "control")
POLL_S = 30.0
MAX_AGE_MIN = 30.0
META = {"ping", "restart", "update"}
RESTART_TARGETS = {"daemon", "api", "web", "all"}
_KV_DONE, _KV_REPLIES, _KV_STATE = "control_done", "control_replies", "control_state"
_thread = None


def _kv_get(conn, key, default):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default
    except Exception:
        return default


def _kv_set(conn, key, value) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
    conn.commit()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def run_request(conn, req: dict, run_dir: Optional[str], now: Optional[datetime] = None) -> dict:
    """Execute one request. Returns the reply (always; ``ok`` False with a reason when refused)."""
    from app import bridge
    now = now or _now()
    rid, cmd = str(req.get("id") or "")[:40], str(req.get("cmd") or "")
    payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
    reply = {"id": rid, "cmd": cmd, "at": now.isoformat(timespec="seconds"), "ok": False}
    try:
        issued = datetime.fromisoformat(str(req.get("issued")).replace("Z", "+00:00"))
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=timezone.utc)
    except Exception:
        reply["detail"] = "no valid 'issued' time"
        return reply
    if now - issued > timedelta(minutes=MAX_AGE_MIN) or issued - now > timedelta(minutes=5):
        reply["detail"] = "expired (or issued in the future)"
        return reply
    if cmd in bridge.VALID_COMMANDS:
        cid = bridge.enqueue_command(conn, cmd, payload)
        reply.update(ok=True, detail=f"queued for the daemon (command {cid})",
                     payload_keys=sorted(payload)[:10])
        return reply
    if cmd not in META:
        reply["detail"] = "not an allowed command"
        return reply
    if cmd == "ping":
        reply.update(ok=True, detail="pong")
        return reply
    if not run_dir:
        reply["detail"] = "no .run directory"
        return reply
    if cmd == "restart":
        target = str(payload.get("target") or "daemon").lower()
        if target not in RESTART_TARGETS:
            reply["detail"] = f"restart target must be one of {sorted(RESTART_TARGETS)}"
            return reply
        with open(os.path.join(run_dir, "restart.request"), "w") as fh:
            fh.write(target)
        reply.update(ok=True, detail=f"restart {target} requested")
        return reply
    if cmd == "update":
        branch = os.environ.get("DEPLOY_BRANCH") or "claude/confident-gates-rg7af0"
        with open(os.path.join(run_dir, "update.request"), "w") as fh:
            fh.write(branch)
        reply.update(ok=True, detail="self-update requested")
        return reply
    return reply


def handle_requests(conn, requests, run_dir: Optional[str], now: Optional[datetime] = None) -> int:
    """Run every request not run before. Returns how many were run (or refused)."""
    done = list(_kv_get(conn, _KV_DONE, []))
    replies = list(_kv_get(conn, _KV_REPLIES, []))
    n = 0
    for req in requests if isinstance(requests, list) else []:
        if not isinstance(req, dict):
            continue
        rid = str(req.get("id") or "")
        if not rid or rid in done:
            continue
        reply = run_request(conn, req, run_dir, now)
        done.append(rid)
        replies.append(reply)
        n += 1
    if n:
        _kv_set(conn, _KV_DONE, done[-300:])
        _kv_set(conn, _KV_REPLIES, replies[-20:])
    return n


def _git(root: str, *args, timeout: float = 30.0) -> subprocess.CompletedProcess:
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000        # CREATE_NO_WINDOW
    return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True,
                          timeout=timeout, **kw)


def poll_once(conn, root: str, run_dir: Optional[str]) -> dict:
    """Fetch ``origin/<BRANCH>`` and run its new requests. Never raises."""
    state = {"at": _now().isoformat(timespec="seconds"), "branch": BRANCH}
    try:
        f = _git(root, "fetch", "-q", "origin", f"refs/heads/{BRANCH}")
        if f.returncode != 0:
            state["branch_found"] = False
            state["error"] = (f.stderr or "").strip()[-120:] or "fetch failed"
            return state
        state["branch_found"] = True
        show = _git(root, "show", "FETCH_HEAD:requests.json")
        if show.returncode != 0:
            state["error"] = "no requests.json on the branch"
            return state
        state["ran"] = handle_requests(conn, json.loads(show.stdout or "[]"), run_dir)
    except Exception as exc:
        state["error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
    finally:
        try:
            _kv_set(conn, _KV_STATE, state)
        except Exception:
            pass
    return state


def public_block(conn) -> dict:
    """For the health snapshot: when the channel last polled, and the last replies."""
    return {"state": _kv_get(conn, _KV_STATE, None), "replies": _kv_get(conn, _KV_REPLIES, [])[-10:]}


def start(get_conn, root: Optional[str] = None, run_dir: Optional[str] = None) -> bool:
    """Poll in a daemon thread from the API process. Off under pytest or SLEEPCTL_CONTROL=0."""
    global _thread
    if _thread is not None or os.environ.get("PYTEST_CURRENT_TEST") \
            or os.environ.get("SLEEPCTL_CONTROL", "1").strip() in ("0", "false", "off"):
        return False
    here = os.path.dirname(os.path.abspath(__file__))
    root = root or os.path.abspath(os.path.join(here, "..", "..", ".."))
    run_dir = run_dir or os.path.join(root, ".run")

    def loop():
        while True:
            try:
                poll_once(get_conn(), root, run_dir if os.path.isdir(run_dir) else None)
            except Exception:
                pass
            time.sleep(POLL_S)

    _thread = threading.Thread(target=loop, name="control-channel", daemon=True)
    _thread.start()
    print(f"control channel: polling origin/{BRANCH} every {POLL_S:.0f}s", flush=True)
    return True
