"""Eight Sleep's real-time bed-sensor feed: second-by-second movement and fast bed presence.

The Eight Sleep app reads ``GET https://app-api.8slp.net/v1/devices/{id}/live`` (an
``application/x-ndjson`` stream, Bearer auth). Measured on this account's Pod 3, 2026-11-30:

* one line a second, ``{"type": "piezo", "timestamp": ..., "samples": [10 values]}`` -- the
  cover's piezo sensor as a 10 Hz activity level from 0 to 100 (it saturates at 100);
* it arrives about 3.5 s after the timestamp (5 s at worst);
* one stream for the whole bed (``?side=`` changes nothing);
* an EMPTY bed reads exactly 0 -- also with the pump cooling flat out, and with a heavy backpack
  lying on it (a still object has no heartbeat or breathing); a person lying still reads a small,
  steady 0.1-0.2; moving reads 5-100.

So this gives what Eight Sleep's processed data (``trends``, 30-40 minutes behind) cannot:
movement within seconds, and presence within seconds. It is not a heartbeat waveform (heart
rate, HRV and breathing still come from ``trends``).

:class:`LiveState` turns the samples into the controller's signals; :func:`run_live_stream` keeps
the connection open with backoff. Presence is deliberately asymmetric: any activity marks the bed
occupied at once, while "empty" needs :data:`EMPTY_AFTER_S` of exact zeros -- a sleeper must never
be declared gone because they lay very still for a minute.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from typing import Optional

_LOGGER = logging.getLogger(__name__)

LIVE_URL = "https://app-api.8slp.net/v1/devices/{device_id}/live"
#: below this a sample is "nothing" (an empty bed is exactly 0; a still sleeper ~0.1-0.2)
ZERO_EPS = 0.05
#: this long of nothing but zeros before the bed counts as empty
EMPTY_AFTER_S = 300.0
#: the stream counts as live while its newest line is at most this old
STALE_S = 30.0
#: a second whose mean activity is this level or more is "moving"; movement maps 0..MOVE_FULL -> 0..1
MOVE_FULL = 50.0


class LiveState:
    """Rolling summary of the live feed (one entry per second)."""

    def __init__(self) -> None:
        self._secs: deque = deque(maxlen=900)       # (rx_monotonic, mean, max, nonzero_frac)
        self.lines = 0
        self.last_rx: Optional[float] = None
        self.last_nonzero_rx: Optional[float] = None
        self.connected = False
        self.errors = 0
        self.last_error: Optional[str] = None

    def add_line(self, line: str, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            return False
        if not isinstance(rec, dict) or rec.get("type") != "piezo":
            return False
        vals = []
        for v in rec.get("samples") or []:
            try:
                x = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(x):
                vals.append(max(0.0, x))
        if not vals:
            return False
        nz = sum(1 for v in vals if v > ZERO_EPS) / len(vals)
        self._secs.append((now, sum(vals) / len(vals), max(vals), nz))
        self.lines += 1
        self.last_rx = now
        if nz > 0:
            self.last_nonzero_rx = now
        return True

    def fresh(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        return self.last_rx is not None and now - self.last_rx <= STALE_S

    def movement(self, window_s: float = 30.0, now: Optional[float] = None) -> Optional[float]:
        """0..1 over the last ``window_s``: the mean activity scaled so sustained moving is 1."""
        now = time.monotonic() if now is None else now
        if not self.fresh(now):
            return None
        recent = [m for t, m, _, _ in self._secs if now - t <= window_s]
        if not recent:
            return None
        return round(min(1.0, (sum(recent) / len(recent)) / MOVE_FULL), 3)

    def presence(self, now: Optional[float] = None) -> Optional[bool]:
        """True on any activity in the last :data:`EMPTY_AFTER_S`; False only after that long of
        exact zeros on a live stream; None when the stream is not live (no information)."""
        now = time.monotonic() if now is None else now
        if not self.fresh(now):
            return None
        if self.last_nonzero_rx is not None and now - self.last_nonzero_rx <= EMPTY_AFTER_S:
            return True
        covered = [t for t, *_ in self._secs if now - t <= EMPTY_AFTER_S]
        if covered and now - min(covered) >= EMPTY_AFTER_S - 5:
            return False
        return None                     # not enough zero history yet to call it empty

    def summary(self, now: Optional[float] = None) -> dict:
        now = time.monotonic() if now is None else now
        return {"connected": self.connected, "fresh": self.fresh(now), "lines": self.lines,
                "age_s": None if self.last_rx is None else round(now - self.last_rx, 1),
                "presence": self.presence(now), "errors": self.errors,
                "last_error": self.last_error}


async def run_live_stream(session, token_fn, device_id_fn, state: LiveState,
                          stop: Optional[asyncio.Event] = None) -> None:  # pragma: no cover - network
    """Keep the live feed open: reconnect with backoff (5 s doubling to 5 min) on any end."""
    backoff = 5.0
    while stop is None or not stop.is_set():
        try:
            token = await token_fn()
            url = LIVE_URL.format(device_id=device_id_fn())
            import aiohttp
            async with session.get(url, headers={"authorization": f"Bearer {token}",
                                                 "accept": "text/event-stream"},
                                   timeout=aiohttp.ClientTimeout(total=None, sock_read=90)) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                state.connected = True
                backoff = 5.0
                async for raw in r.content:
                    line = raw.decode(errors="replace").strip()
                    if line:
                        state.add_line(line)
                    if stop is not None and stop.is_set():
                        break
        except asyncio.CancelledError:
            state.connected = False
            raise
        except Exception as exc:
            state.errors += 1
            state.last_error = repr(exc)[:120]
            _LOGGER.info("Eight Sleep live feed ended (%r); reconnecting in %.0fs", exc, backoff)
        state.connected = False
        await asyncio.sleep(backoff)
        backoff = min(300.0, backoff * 2)


__all__ = ["LiveState", "run_live_stream", "EMPTY_AFTER_S"]
