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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = 3476
_server = None


def _handler(ingest):
    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):  # noqa: N802 (http.server naming)
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
                body = json.loads(self.rfile.read(n).decode("utf-8", errors="replace") or "{}")
                out = ingest(body.get("data") if isinstance(body, dict) else None)
                code, payload = 200, out
            except Exception as exc:     # a bad reading must never take the listener down
                code = getattr(exc, "status_code", 400)
                payload = {"ok": False, "error": str(getattr(exc, "detail", exc))[:120]}
            data = json.dumps(payload, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802 -- hds_desktop's overlay websocket; not served here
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
