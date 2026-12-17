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

(The first cut let each WAITING read give up after 4 s instead. On a slow machine that released
the whole queue at once, which is the stampede this is here to prevent.)
"""

from __future__ import annotations

import asyncio
import os
import time

from app import slow_reads
from sleepctl.timing import PARTS


def _turn_s() -> float:
    try:
        return max(0.0, float(os.environ.get("SLEEPCTL_READ_TURN_S", "3")))
    except ValueError:
        return 3.0


class OneReadAtATime:
    def __init__(self, app, turn_s: float | None = None) -> None:
        self.app = app
        self.turn_s = _turn_s() if turn_s is None else max(0.0, float(turn_s))
        self._lock: asyncio.Lock | None = None
        self._loop = None
        #: for tests: how many reads took a turn, and how many outstayed theirs
        self.queued = 0
        self.outstayed = 0

    def _lock_here(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock, self._loop = asyncio.Lock(), loop
        return self._lock

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "GET" or self.turn_s <= 0:
            await self.app(scope, receive, send)
            return
        lock = self._lock_here()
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
