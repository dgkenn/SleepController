"""The big tables' read indexes (app/db.py READ_INDEXES).

apple_health is keyed (ts, metric): without (metric, ts) a read of one metric walked every
metric in the span, and the Data tab's reads took 18-38 s on a box with months of Apple Health
data (2026-12-17)."""
import sqlite3

from app import db


def _plan(conn, sql, args=()):
    return " ".join(str(r[-1]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, args))


def test_builds_once_and_one_metric_reads_use_it(tmp_path):
    path = str(tmp_path / "box.db")
    db.connect(path).close()
    assert db.ensure_read_indexes(path) == ["idx_apple_health_metric_ts"]
    assert db.ensure_read_indexes(path) == []          # instant once it exists
    conn = sqlite3.connect(path)
    try:
        span = _plan(conn, "SELECT ts, value FROM apple_health WHERE metric = ? AND ts >= ? "
                           "AND ts < ? ORDER BY ts", ("heart_rate", "2026-12-01", "2026-12-17"))
        assert "idx_apple_health_metric_ts" in span
        whole = _plan(conn, "SELECT ts, value FROM apple_health WHERE metric = ?", ("body_mass",))
        assert "idx_apple_health_metric_ts" in whole
    finally:
        conn.close()


def test_a_box_without_the_table_is_left_alone(tmp_path):
    path = str(tmp_path / "empty.db")
    sqlite3.connect(path).close()
    assert db.ensure_read_indexes(path) == []


def test_the_api_builds_them_at_start():
    import inspect

    from app import main
    assert "ensure_read_indexes" in inspect.getsource(main)
