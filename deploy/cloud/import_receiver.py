#!/usr/bin/env python3
"""Receive the PC's database and settings, once, and install them on this server.

Started by ``sudo sleepctl import``, which mints a one-time token and maps the server's
``/import`` HTTPS path (Tailscale Funnel) to this listener on 127.0.0.1:8099. The PC sends one
gzip'd tar (scripts/move-to-cloud.ps1) straight here: nothing passes through GitHub or a chat.

Accepted archive members (anything else is ignored, never extracted):
    sleepctl.db                    consistent SQLite copy (sqlite3 backup API on the PC)
    deploy.env                     the PC's deploy\\.env (merged under this server's keys)
    run/staging_weights/**, run/models/**    learned model files from the PC's .run
    pod_live/**                    the raw Eight Sleep live-stream archive (training data)
    apns/AuthKey.p8                the push key, if the PC had one

Safety: bearer token compared in constant time, 3 wrong tokens and the listener exits, a size
cap, the SHA-256 the PC computed is checked, the database must pass ``PRAGMA quick_check`` and
contain the core tables before anything is replaced, and the server's previous database is kept
in backups/. The listener exits after one successful import."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading

ROOT = os.environ.get("SLEEPCTL_ROOT", "/home/sleepctl/SleepController")
SVC = os.environ.get("SLEEPCTL_USER", "sleepctl")
RUN = os.path.join(ROOT, ".run")
ENVF = os.path.join(ROOT, "deploy", ".env")
MAX_BYTES = 20 * 1024 ** 3

#: This server's own keys: they win over the PC's on every import.
SERVER_KEYS = ("SLEEPCTL_DB", "SLEEPCTL_HOST", "SLEEPCTL_LIVE", "SLEEPCTL_DRY_RUN",
               "SLEEPCTL_NO_LOGIN", "SLEEPCTL_LAN_NO_LOGIN", "SLEEPCTL_VERITY", "BCG_INGEST_OPEN",
               "DEPLOY_BRANCH", "HEALTH_BRANCH", "BACKUP_BRANCH", "TZ")
#: The PC's machine-specific keys: never carried over.
DROP_KEYS = ("SLEEPCTL_VERITY_ADDRESS", "APNS_KEY_PATH", "PYTHONPATH", "SLEEPCTL_FREESLEEP_URL",
             "SLEEPCTL_EIGHT_LIVE_DIR", "SLEEPCTL_OSS_PYTHON")
CORE_TABLES = ("events", "raw_samples")
ALLOWED_DIRS = ("run/staging_weights/", "run/models/", "pod_live/")


def parse_env(text: str) -> list:
    """[(key, value)] in file order; comments and blanks dropped."""
    out = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out.append((k.strip(), v.strip()))
    return out


def merge_env(pc_text: str, server_text: str, apns_path: str | None) -> str:
    """The PC's settings, minus its machine-specific keys, under this server's own keys."""
    server = dict(parse_env(server_text))
    merged = {}
    for k, v in parse_env(pc_text):
        if k in DROP_KEYS or k in SERVER_KEYS:
            continue
        merged[k] = v
    lines = ["# Merged by deploy/cloud/import_receiver.py on "
             f"{dt.datetime.now():%Y-%m-%d %H:%M}: the PC's settings, then this server's keys.", ""]
    lines += [f"{k}={v}" for k, v in merged.items()]
    if apns_path:
        lines.append(f"APNS_KEY_PATH={apns_path}")
    lines += ["", "# --- this server (kept on every import) ---"]
    for k in SERVER_KEYS:
        if k in server:
            lines.append(f"{k}={server[k]}")
    # anything else the server had that the PC did not (e.g. a key added by 'sleepctl')
    for k, v in server.items():
        if k not in SERVER_KEYS and k not in merged:
            lines.append(f"{k}={v}")
    return "\n".join(lines) + "\n"


def safe_members(tf: tarfile.TarFile):
    for m in tf.getmembers():
        name = m.name.lstrip("./")
        if not name or name.startswith("/") or ".." in name.split("/") or m.issym() or m.islnk():
            continue
        if not (m.isfile() or m.isdir()):
            continue
        if name in ("sleepctl.db", "deploy.env", "apns/AuthKey.p8") or \
                any(name.startswith(p) for p in ALLOWED_DIRS):
            m.name = name
            yield m


def check_db(path: str) -> dict:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ok = con.execute("PRAGMA quick_check").fetchone()[0]
        if ok != "ok":
            raise ValueError(f"database check failed: {ok}")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [t for t in CORE_TABLES if t not in tables]
        if missing:
            raise ValueError(f"not a SleepController database (missing {', '.join(missing)})")
        info = {"tables": len(tables)}
        try:
            info["nights"] = con.execute("SELECT COUNT(DISTINCT night_date) FROM raw_samples").fetchone()[0]
            info["last_night"] = con.execute("SELECT MAX(night_date) FROM raw_samples").fetchone()[0]
        except sqlite3.Error:
            pass
        return info
    finally:
        con.close()


def systemctl(*args) -> None:
    subprocess.run(["systemctl", *args], timeout=120, capture_output=True)


def chown_tree(path: str) -> None:
    subprocess.run(["chown", "-R", f"{SVC}:{SVC}", path], capture_output=True)


def apply(archive: str) -> dict:
    work = os.path.join(RUN, "incoming", "x")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    with tarfile.open(archive, "r:gz") as tf:
        tf.extractall(work, members=list(safe_members(tf)))
    db_new = os.path.join(work, "sleepctl.db")
    if not os.path.exists(db_new):
        raise ValueError("the archive has no sleepctl.db")
    info = check_db(db_new)

    server_env = open(ENVF, encoding="utf-8").read() if os.path.exists(ENVF) else ""
    db_path = dict(parse_env(server_env)).get("SLEEPCTL_DB") or os.path.join(ROOT, "sleepctl.db")

    systemctl("stop", "sleepctl-daemon.service")
    systemctl("stop", "sleepctl-api.service")
    try:
        if os.path.exists(db_path):
            keep = os.path.join(ROOT, "backups", f"pre-import-{dt.datetime.now():%Y%m%d-%H%M%S}.db")
            os.makedirs(os.path.dirname(keep), exist_ok=True)
            shutil.move(db_path, keep)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(db_path + suffix):
                os.remove(db_path + suffix)
        shutil.move(db_new, db_path)
        os.chmod(db_path, 0o600)          # health data: the service account only
        chown_tree(db_path)

        apns_path = None
        key = os.path.join(work, "apns", "AuthKey.p8")
        if os.path.exists(key):
            dest_dir = os.path.join(ROOT, "deploy", "apns")
            os.makedirs(dest_dir, exist_ok=True)
            apns_path = os.path.join(dest_dir, "AuthKey.p8")
            shutil.move(key, apns_path)
            os.chmod(apns_path, 0o600)
            chown_tree(dest_dir)
        pc_env = os.path.join(work, "deploy.env")
        if os.path.exists(pc_env):
            text = merge_env(open(pc_env, encoding="utf-8-sig").read(), server_env, apns_path)
            with open(ENVF, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(ENVF, 0o600)
            chown_tree(ENVF)
        for sub in ("staging_weights", "models"):
            src = os.path.join(work, "run", sub)
            if os.path.isdir(src):
                dest = os.path.join(RUN, sub)
                shutil.rmtree(dest, ignore_errors=True)
                shutil.move(src, dest)
                chown_tree(dest)
        src = os.path.join(work, "pod_live")
        if os.path.isdir(src):
            dest = os.path.join(os.path.dirname(db_path), "pod_live")
            os.makedirs(dest, exist_ok=True)
            for name in os.listdir(src):
                shutil.move(os.path.join(src, name), os.path.join(dest, name))
            chown_tree(dest)
        info["imported_at"] = dt.datetime.now().isoformat(timespec="seconds")
        info["db_mb"] = round(os.path.getsize(db_path) / 1e6, 1)
        with open(os.path.join(RUN, "imported"), "w", encoding="utf-8") as fh:
            json.dump(info, fh)
        chown_tree(RUN)
    finally:
        systemctl("start", "sleepctl-api.service")
        systemctl("start", "sleepctl-daemon.service")
        shutil.rmtree(os.path.join(RUN, "incoming"), ignore_errors=True)
    return info


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "sleepctl-import"
    token = ""
    bad = 0
    done = threading.Event()
    result: dict = {}

    def log_message(self, fmt, *args):      # no request lines (they carry nothing useful)
        pass

    def _reply(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._reply(200, {"ready": True, "send": "POST the archive with Authorization: Bearer <token>"})

    def do_POST(self):
        auth = self.headers.get("Authorization", "")
        given = auth[7:] if auth.startswith("Bearer ") else ""
        if not hmac.compare_digest(given.encode(), self.token.encode()):
            Handler.bad += 1
            self._reply(401, {"ok": False, "error": "wrong token"})
            if Handler.bad >= 3:
                print("three wrong tokens: closing the import listener", flush=True)
                Handler.result = {"ok": False, "error": "three wrong tokens"}
                Handler.done.set()
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BYTES:
            self._reply(411 if length <= 0 else 413, {"ok": False, "error": "missing or oversized body"})
            return
        os.makedirs(os.path.join(RUN, "incoming"), exist_ok=True)
        path = os.path.join(RUN, "incoming", "upload.tgz")
        h = hashlib.sha256()
        left = length
        with open(path, "wb") as fh:
            while left > 0:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                fh.write(chunk)
                h.update(chunk)
                left -= len(chunk)
        if left:
            self._reply(400, {"ok": False, "error": "upload cut short"})
            return
        want = (self.headers.get("X-Content-SHA256") or "").lower()
        if want and want != h.hexdigest():
            self._reply(400, {"ok": False, "error": "checksum mismatch: send it again"})
            return
        print(f"received {length / 1e6:.0f} MB; installing...", flush=True)
        try:
            info = apply(path)
            body = {"ok": True, **info}
            self._reply(200, body)
            Handler.result = body
            Handler.done.set()
        except Exception as exc:
            self._reply(422, {"ok": False, "error": str(exc)[:300]})
            print(f"import refused: {exc}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--port", type=int, default=8099)
    args = ap.parse_args()
    with open(args.token_file, encoding="utf-8") as fh:
        Handler.token = fh.read().strip()
    if len(Handler.token) < 32:
        print("token too short", file=sys.stderr)
        return 2
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    print(f"waiting for the PC's upload on 127.0.0.1:{args.port} (Ctrl+C to stop)...", flush=True)
    try:
        Handler.done.wait()
    except KeyboardInterrupt:
        pass
    srv.shutdown()
    print(json.dumps(Handler.result, indent=1), flush=True)
    return 0 if Handler.result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
