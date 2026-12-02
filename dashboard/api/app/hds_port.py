"""HDS's own port: accept the Health Data Server watch app on 3476, its default.

The watch app sends each reading as ``PUT /`` with ``{"data": "heartRate:72"}`` to the address in
its settings, on port 3476 unless one is given (Rexios80/hds_desktop is the reference server).
The dashboard on :3000 already takes the same PUT; this listener means the bare IP works too, so
the watch setting cannot be "wrong" either way. LAN only: the watchdog opens 3476 for the Private
network, never the internet. Started from the API's startup hook in a daemon thread; a port that
is already taken is logged and skipped.
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = 3476
_server = None
#: what has reached the port (no reading values): last request per (ip, method, path, outcome)
_seen: dict = {}
_LOG_EVERY_S = 300.0
#: where the summary of what reached the port is written for the health snapshot (set by start)
seen_file: str | None = None


def _note(ip: str, method: str, path: str, outcome: str) -> None:
    """Log the first request of each kind, and again at most every 5 min, so "is the watch even
    reaching us, and what is it sending" can be answered from the API log. Never a value."""
    key = (ip, method, path, outcome)
    now = time.monotonic()
    first = key not in _seen
    if first or now - _seen[key] >= _LOG_EVERY_S:
        print(f"HDS port: {'first ' if first else ''}{method} {path} from {ip} -> {outcome}",
              flush=True)
        _seen[key] = now
        if seen_file:
            try:
                rows = [{"ip": k[0], "method": k[1], "path": k[2], "outcome": k[3],
                         "last_logged": time.strftime("%Y-%m-%dT%H:%M:%S")} for k in _seen][-20:]
                with open(seen_file, "w") as fh:
                    json.dump(rows, fh)
            except Exception:
                pass


def seen_summary() -> list:
    return [{"ip": k[0], "method": k[1], "path": k[2], "outcome": k[3]} for k in _seen]


def _handler(ingest):
    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):  # noqa: N802 (http.server naming)
            ip = self.client_address[0] if self.client_address else "?"
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
                raw = self.rfile.read(n).decode("utf-8", errors="replace")
                try:
                    body = json.loads(raw or "{}")
                    data = body.get("data") if isinstance(body, dict) else None
                except ValueError:
                    data = raw.strip() or None   # a bare "heartRate:72" body is accepted too
                out = ingest(data)
                code, payload = 200, out
                kind = str(data).split(":", 1)[0] if isinstance(data, str) else "?"
                _note(ip, self.command, self.path, f"ok ({kind})")
            except Exception as exc:     # a bad reading must never take the listener down
                code = getattr(exc, "status_code", 400)
                payload = {"ok": False, "error": str(getattr(exc, "detail", exc))[:120]}
                _note(ip, self.command, self.path, f"rejected {code}: {payload['error']}")
            data = json.dumps(payload, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_PUT                  # noqa: N815 -- accept either verb, any path

        def do_GET(self):  # noqa: N802 -- hds_desktop's overlay websocket; not served here
            _note(self.client_address[0] if self.client_address else "?", "GET", self.path,
                  "404 (only PUT/POST carry readings)")
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):     # quiet: one line a second otherwise
            pass

    return Handler


def start(ingest, port: int | None = None) -> int | None:
    """Serve HDS on ``port`` (env ``SLEEPCTL_HDS_PORT``, default 3476; 0 disables). Returns the
    bound port, or None when disabled, under test, or the port is taken."""
    global _server
    if _server is not None:
        return _server.server_address[1]
    if port is None:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return None
        port = int(os.environ.get("SLEEPCTL_HDS_PORT", DEFAULT_PORT) or 0)
        if port <= 0:
            return None
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", port), _handler(ingest))
    except OSError as exc:
        print(f"HDS port {port} unavailable: {exc}", flush=True)
        return None
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="hds-port", daemon=True).start()
    _server = srv
    print(f"HDS (Apple Watch heart rate) listening on port {srv.server_address[1]}", flush=True)
    return srv.server_address[1]


def stop() -> None:
    global _server
    if _server is not None:
        _server.shutdown()
        _server.server_close()
        _server = None
