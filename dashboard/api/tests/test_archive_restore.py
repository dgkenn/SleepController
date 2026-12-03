"""Archived wearable rows (the old prune's casualties) are merged back once, without duplicates,
and the inventory counts training data per month and source."""
import sqlite3

from app import bridge


def _live(path):
    c = sqlite3.connect(path)
    c.executescript(
        "CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE sensor_samples (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,"
        " hr REAL, hrv REAL, movement REAL, source TEXT, fs REAL, n_samples INTEGER,"
        " hr_frozen INTEGER, not_worn INTEGER, quality_reason TEXT, respiratory_rate REAL,"
        " breath_regularity REAL);"
        "CREATE TABLE rr_intervals (id INTEGER PRIMARY KEY, ts TEXT, rr_ms TEXT, n INT, source TEXT);")
    return c


def test_restores_once_and_skips_rows_already_present(tmp_path):
    arch_dir = tmp_path / "archive"
    arch_dir.mkdir()
    a = sqlite3.connect(arch_dir / "sensor_samples-verity-20260804-20260926.db")
    a.execute("CREATE TABLE sensor_samples (id INTEGER PRIMARY KEY, ts TEXT, hr REAL, hrv REAL, "
              "movement REAL, source TEXT, fs REAL, n_samples INTEGER)")
    a.executemany("INSERT INTO sensor_samples (ts, hr, hrv, movement, source) VALUES (?,?,?,?,?)",
                  [(f"2026-08-{d:02d}T03:00:00", 55.0, 40.0, 0.1, "verity") for d in range(4, 14)])
    a.commit()
    a.close()
    c = _live(str(tmp_path / "live.db"))
    c.execute("INSERT INTO sensor_samples (ts, hr, source) VALUES ('2026-08-04T03:00:00', 55, 'verity')")
    c.execute("INSERT INTO rr_intervals (ts, rr_ms, n, source) VALUES ('2026-08-05T03:00', '[]', 0, 'verity')")
    c.commit()
    r = bridge.restore_archived_sensor_samples(c, str(arch_dir))
    assert r["restored"] == 9 and not r["errors"]
    assert c.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 10
    again = bridge.restore_archived_sensor_samples(c, str(arch_dir))
    assert again["restored"] == 0 and again["already"] == 1
    inv = bridge.data_inventory(c)
    assert inv["sensor_samples"]["2026-08"] == {"verity": 10}
    assert inv["rr_intervals"]["2026-08"] == {"verity": 1}
    assert inv["archive_restores"]["sensor_samples-verity-20260804-20260926.db"]["rows"] == 9


def test_no_archive_dir_is_a_no_op(tmp_path):
    c = _live(str(tmp_path / "live.db"))
    assert bridge.restore_archived_sensor_samples(c, str(tmp_path / "none"))["archives"] == 0
