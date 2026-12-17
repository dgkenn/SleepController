"""morning._health_rows reads only the days around its window, and misses nothing in it."""

import sqlite3
from datetime import datetime, timedelta, timezone

from sleepctl.learning import morning


def _conn(rows):
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT NOT NULL, metric TEXT NOT NULL, value REAL, "
              "extra TEXT, received TEXT NOT NULL, PRIMARY KEY (ts, metric))")
    c.executemany("INSERT INTO apple_health VALUES (?, 'heart_rate', ?, NULL, 'x')", rows)
    return c


def _local(d: datetime) -> datetime:
    return d.astimezone().replace(tzinfo=None)


def test_every_stamp_shape_inside_the_window_is_found():
    lo = datetime(2026, 12, 10, 10, 0)
    hi = datetime(2026, 12, 10, 20, 0)
    mid = (lo + timedelta(hours=5)).astimezone()            # an aware time inside the window
    stamps = [
        mid.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        (mid + timedelta(minutes=1)).astimezone(timezone(timedelta(hours=14))).isoformat(),
        (mid + timedelta(minutes=2)).astimezone(timezone(timedelta(hours=-12))).isoformat(),
        (mid + timedelta(minutes=3)).replace(tzinfo=None).isoformat(),          # naive local
        (mid + timedelta(minutes=4)).replace(tzinfo=None).isoformat(sep=" "),   # with a space
    ]
    c = _conn([(s, 60.0 + i) for i, s in enumerate(stamps)])
    got = morning._health_rows(c, "heart_rate", lo, hi)
    assert sorted(v for _, v in got) == [60.0, 61.0, 62.0, 63.0, 64.0]
    assert all(lo <= t < hi for t, _ in got)


def test_rows_outside_the_window_are_left_out():
    lo = datetime(2026, 12, 10, 10, 0)
    hi = datetime(2026, 12, 10, 20, 0)
    rows = [("2026-06-01T12:00:00Z", 50.0), ("2026-12-09T12:00:00Z", 51.0),
            ("2026-12-12T12:00:00Z", 52.0), ("2027-03-01T12:00:00Z", 53.0)]
    inside = (lo + timedelta(hours=1)).astimezone().astimezone(timezone.utc)
    rows.append((inside.strftime("%Y-%m-%dT%H:%M:%SZ"), 70.0))
    got = morning._health_rows(_conn(rows), "heart_rate", lo, hi)
    assert [v for _, v in got] == [70.0]


def test_only_the_days_around_the_window_are_read():
    lo = datetime(2026, 12, 10, 10, 0)
    hi = datetime(2026, 12, 10, 20, 0)
    c = _conn([(f"2026-{m:02d}-{d:02d}T12:00:00Z", 55.0) for m in range(1, 12) for d in range(1, 28)])
    seen = []
    c.set_trace_callback(seen.append)
    assert morning._health_rows(c, "heart_rate", lo, hi) == []
    assert any("ts >=" in q and "ts <" in q for q in seen)


def test_a_missing_table_reads_as_nothing():
    assert morning._health_rows(sqlite3.connect(":memory:"), "heart_rate",
                                datetime(2026, 1, 1), datetime(2026, 1, 2)) == []
