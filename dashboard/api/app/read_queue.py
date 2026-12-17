"""One read at a time.

The app opens a tab by asking for a dozen things at once. Each sync endpoint runs in its own
thread, and each row SQLite returns hands Python's interpreter lock to another thread: measured
2026-12-17, the same query took 0.02 s alone, 0.23 s with two threads, 3.7 s with four and 14 s
with eight. Seventeen reads that take 1.8 s one after another took 13 s together, past the app's
8 s timeout: the Data tab's Summary showed an error on a freshly started box.

This ASGI middleware lets one GET compute at a time and queues the rest. The turn ends when the
response starts, so a stream (SSE, a download) holds it only until its first byte. A request
never waits longer than ``SLEEPCTL_READ_QUEUE_S`` seconds (default 4): after that it runs
alongside the others, as before, so one stuck read cannot hold everything. 0 turns the queue off.
Writes (POST, PUT, DELETE) are not queued.
"""

from __future__ import annotations

import asyncio
import os


def _max_wait() -> float:
    try:
        return max(0.0, float(os.environ.get("SLEEPCTL_READ_QUEUE_S", "4")))
    except ValueError:
        return 4.0


class OneReadAtATime:
    def __init__(self, app, max_wait_s: float | None = None) -> None:
        self.app = app
        self.max_wait_s = _max_wait() if max_wait_s is None else max(0.0, float(max_wait_s))
        self._lock: asyncio.Lock | None = None
        self._loop = None
        #: for tests and /diagnostics: how many reads ran in turn, and how many gave up waiting
        self.queued = 0
        self.gave_up = 0

    def _lock_here(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock, self._loop = asyncio.Lock(), loop
        return self._lock

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "GET" or self.max_wait_s <= 0:
            await self.app(scope, receive, send)
            return
        lock = self._lock_here()
        try:
            await asyncio.wait_for(lock.acquire(), timeout=self.max_wait_s)
        except asyncio.TimeoutError:
            self.gave_up += 1
            await self.app(scope, receive, send)
            return
        self.queued += 1
        held = True

        def release() -> None:
            nonlocal held
            if held:
                held = False
                lock.release()

        async def send_and_release(message) -> None:
            if message.get("type") == "http.response.start":
                release()
            await send(message)

        try:
            await self.app(scope, receive, send_and_release)
        finally:
            release()
