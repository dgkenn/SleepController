"""Step timings for one request, for the box's slow-read report (dashboard/api/app/slow_reads.py).

The API's read middleware puts a fresh dict in ``PARTS`` for each GET; code under it wraps its
steps in ``timed("name")``, and a slow read is published with where its time went. Outside a
request ``PARTS`` is None and ``timed`` only runs the block."""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional

PARTS: ContextVar[Optional[dict]] = ContextVar("sleepctl_parts", default=None)


@contextmanager
def timed(name: str):
    t0 = time.monotonic()
    try:
        yield
    finally:
        d = PARTS.get()
        if d is not None:
            d[name] = d.get(name, 0.0) + (time.monotonic() - t0)
