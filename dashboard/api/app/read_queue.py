"""One read at a time.

The app opens a tab by asking for a dozen things at once. Each sync endpoint runs in its own
thread, and each row SQLite returns hands Python's interpreter lock to another thread: measured
2026-12-17, the same query took 0.02 s alone, 0.23 s with two threads, 3.7 s with four and 14 s
with eight. Seventeen reads that take 1.8 s one after another took 13 s together, past the app's
8 s timeout: the Data tab's Summary showed an error on a freshly started box.

This ASGI middleware lets one GET compute at a time and queues the rest. The turn ends when the
response starts, so a stream (SSE, a download) holds it only until its first byte. A read that
is still computing after ``SLEEPCTL_READ_TURN_S`` seconds (default 3) keeps going but gives its
turn to the next one, so one slow or stuck read cannot hold the others. 0 turns the queue off.
Writes (POST, PUT, DELETE) are not queued. Each read's time (queued and in all, with the steps
code under it timed through ``sleepctl.timing``) goes to ``app/slow_reads.py`` when it is slow.

Two lanes (2026-12-23): the control reads (``CONTROL_PATHS``: /status, /health, the check-in
status, the Watch's today, /tonight*) queue only behind each other, never behind the Data tab's
heavy reads: /status waited 9.3 s of its 16 s behind a Data read. Heavy reads keep the single
turn (the anti-stampede protection above). While a GET is served ``drivers.READER`` is set, so
the analyses answer from what is stored and refresh behind the reader.

(The first cut let each WAITING read give up after 4 s instead. On a slow machine that released
the whole queue at once, which is the stampede this is here to prevent.)
"""

from __future__ import annotations

import asyncio
import os
import time

from app import slow_reads
from sleepctl.learning.drivers import READER
from sleepctl.timing import PARTS


#: Exact paths, and prefixes, of the reads that must answer quickly whatever the Data tab is doing.
CONTROL_PATHS = ("/status", "/health", "/checkin/status", "/watch/today")
CONTROL_PREFIXES = ("/tonight",)


#: Reads answered from a stored copy (app/stored_reads.py, app/data_replies.py): they take no
#: turn, so a slow live read never holds them; what one must build is serialised inside
#: ``ready_reply``.
STORED_PATHS = ("/brief", "/day/caffeine", "/day/light", "/day/meals", "/day/energy",
                "/day/movement", "/day/nap-coach", "/day/shower", "/insights/feed",
                "/insights/now", "/review/weekly", "/outcomes/disruptors", "/reports/monthly",
                "/datacenter/summary", "/datacenter/last-night", "/datacenter/today",
                "/datacenter/records", "/datacenter/profiles", "/datacenter/trends", "/datacenter/deviations",
                "/datacenter/nights-stacked", "/datacenter/weeks",
                "/datacenter/night-timeline")

#: Writes that are sensors and the phone reporting, not the owner changing something.
FEED_PREFIXES = ("/apple/", "/watch/ingest", "/signals/", "/nightstand/", "/bcg/", "/hr/",
                 "/hds", "/pod/", "/bedtemp/", "/room/", "/presence", "/push/", "/app/crash",
                 "/auth/")


#: longest a reply waits for the note of the owner's change
OWNER_NOTE_S = 0.5


def _owner_wrote() -> None:
    from app import ready_reply
    from app.db import get_repo
    repo = get_repo()
    try:
        ready_reply.owner_changed(repo)
    finally:
        repo.close()


def lane_of(path: str) -> str:
    p = (path or "").rstrip("/") or "/"
    if p in STORED_PATHS:
        return "stored"
    if p in CONTROL_PATHS or p.startswith(CONTROL_PREFIXES):
        return "control"
    return "heavy"


def _turn_s() -> float:
    try:
        return max(0.0, float(os.environ.get("SLEEPCTL_READ_TURN_S", "3")))
    except ValueError:
        return 3.0


class OneReadAtATime:
    def __init__(self, app, turn_s: float | None = None) -> None:
        self.app = app
        self.turn_s = _turn_s() if turn_s is None else max(0.0, float(turn_s))
        self._locks: dict = {}
        self._loop = None
        #: for tests: how many reads took a turn, and how many outstayed theirs
        self.queued = 0
        self.outstayed = 0

    def _lock_here(self, lane: str = "heavy") -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._locks, self._loop = {}, loop
        if lane not in self._locks:
            self._locks[lane] = asyncio.Lock()
        return self._locks[lane]

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "GET":
            await self.app(scope, receive, self._noting_writes(scope, send))
            return
        reader = READER.set(True)
        try:
            if self.turn_s <= 0:
                await self.app(scope, receive, send)
            else:
                await self._turn(scope, receive, send)
        finally:
            READER.reset(reader)

    def _noting_writes(self, scope, send):
        """A change the owner made is noted BEFORE it is answered, so the read the app makes
        next already shows it."""
        if (scope.get("type") != "http" or scope.get("method") not in ("POST", "PUT", "DELETE")
                or (scope.get("path") or "").startswith(FEED_PREFIXES)):
            return send

        async def noting(message) -> None:
            if message.get("type") == "http.response.start" and message.get("status", 500) < 300:
                try:
                    # never holds a change of yours back: a busy database gets a moment
                    await asyncio.wait_for(asyncio.to_thread(_owner_wrote), OWNER_NOTE_S)
                except (Exception, asyncio.TimeoutError):
                    pass
            await send(message)
        return noting

    async def _turn(self, scope, receive, send) -> None:
        lane = lane_of(scope.get("path") or "")
        lock = asyncio.Lock() if lane == "stored" else self._lock_here(lane)
        t0 = time.monotonic()
        await lock.acquire()
        waited = time.monotonic() - t0
        self.queued += 1
        held = True
        status: list = [None]
        parts_token = PARTS.set({})

        def release() -> None:
            nonlocal held
            if held:
                held = False
                lock.release()

        def outstay() -> None:
            if held:
                self.outstayed += 1
                release()

        timer = asyncio.get_running_loop().call_later(self.turn_s, outstay)

        async def send_and_release(message) -> None:
            if message.get("type") == "http.response.start":
                status[0] = message.get("status")
                release()
            await send(message)

        try:
            await self.app(scope, receive, send_and_release)
        finally:
            timer.cancel()
            release()
            parts = PARTS.get()
            PARTS.reset(parts_token)
            try:
                hdrs = dict(scope.get("headers") or [])
                # behind the web server's proxy the phone's road is in X-Forwarded-Host
                host = hdrs.get(b"x-forwarded-host") or hdrs.get(b"host") or b""
                came = slow_reads.via(host.decode("latin-1"), b"x-forwarded-for" in hdrs)
                slow_reads.read_done(scope.get("path") or "", time.monotonic() - t0, waited,
                                     status[0], parts, came)
            except Exception:
                pass
