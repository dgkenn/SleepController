"""A source that writes only asleep / in-bed to Apple Health (AutoSleep) is reported as such."""

import sqlite3
from datetime import datetime, timezone

from sleepctl.learning.wearable_consensus import _unstaged_kinds


def test_unstaged_sources_are_named():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT, "
                 "received TEXT)")
    rows = [("2026-11-20T04:00:00+00:00", "2026-11-20T11:00:00+00:00", "asleep", "AutoSleep"),
            ("2026-11-20T03:50:00+00:00", "2026-11-20T11:10:00+00:00", "in_bed", "AutoSleep"),
            ("2026-11-20T04:00:00+00:00", "2026-11-20T05:00:00+00:00", "core", "Apple Watch"),
            ("2026-11-20T05:00:00+00:00", "2026-11-20T05:30:00+00:00", "asleep", "Apple Watch")]
    conn.executemany("INSERT INTO health_sleep VALUES (?,?,?,?,NULL)", rows)
    lo = datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc).timestamp()
    hi = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc).timestamp()
    assert _unstaged_kinds(conn, lo, hi) == {"autosleep"}     # Apple has stages; AutoSleep none
    assert _unstaged_kinds(conn, hi + 3 * 86400, hi + 4 * 86400) == set()
