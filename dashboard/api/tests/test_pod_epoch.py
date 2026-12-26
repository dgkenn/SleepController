"""A Pod swap starts a fresh thermal history: old samples and calibration stop steering rates."""

import os
import sys
from datetime import datetime, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "dashboard", "daemon"))

from live_daemon import LiveDashboardDaemon  # noqa: E402
from sleepctl.controller.thermal_latency import ThermalLatencyModel, note_side, pod_epoch  # noqa: E402


class _Repo:
    def __init__(self, conn):
        self.conn = conn

    def save_thermal_calibration(self, cal):
        self.conn.execute("DELETE FROM thermal_calibration")
        self.conn.execute("INSERT INTO thermal_calibration VALUES (1,?,?,?,?)",
                          (cal["cool_levels_per_min"], cal["heat_levels_per_min"],
                           cal["cool_lag_min"], cal["heat_lag_min"]))

    def get_thermal_calibration(self):
        r = self.conn.execute("SELECT * FROM thermal_calibration WHERE id=1").fetchone()
        return dict(zip([d[0] for d in self.conn.execute("SELECT * FROM thermal_calibration").description], r)) if r else None


def _db():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE thermal_samples (ts TEXT, device_level REAL)")
    conn.execute("CREATE TABLE thermal_calibration (id INTEGER PRIMARY KEY, cool_levels_per_min REAL,"
                 " heat_levels_per_min REAL, cool_lag_min REAL, heat_lag_min REAL)")
    conn.execute("INSERT INTO thermal_calibration VALUES (1, 0.4, 0.6, 9, 9)")
    t0 = datetime(2026, 11, 20, 1, 0)
    for i in range(40):                    # the old Pod: slow, 0.5 level/min heating
        conn.execute("INSERT INTO thermal_samples VALUES (?,?)",
                     ((t0 + timedelta(minutes=2 * i)).isoformat(), -50 + i))
    return conn


def _daemon(conn):
    d = object.__new__(LiveDashboardDaemon)
    d.repo, d.logs = _Repo(conn), []
    d._log = d.logs.append
    d._skip = lambda *a, **k: d.logs.append("SKIP")
    return d


def test_first_known_model_with_history_starts_a_fresh_epoch():
    conn = _db()
    d = _daemon(conn)
    d._note_pod_model("Pod 3")
    assert pod_epoch(conn) is not None
    m = ThermalLatencyModel.from_repo(d.repo)
    assert (m.heat_rate, m.cool_rate) == (3.5, 2.0)   # the Pod 3's measured rates, not the old 0.5
    assert any("new Pod" in l for l in d.logs)
    d._pod_model_seen = None
    d._note_pod_model("Pod 3")                   # same model again: nothing changes
    assert sum("new Pod" in l for l in d.logs) == 1


def test_rates_come_only_from_the_side_read_now():
    """2026-12-26: the levels were the empty right side's for days, then the slept-on left's."""
    conn = _db()
    d = _daemon(conn)
    assert ThermalLatencyModel.from_repo(d.repo).heat_rate == 0.5
    assert note_side(conn, "left", datetime(2026, 11, 21))
    assert not note_side(conn, "left", datetime(2026, 11, 23))         # a restart is no change
    assert ThermalLatencyModel.from_repo(d.repo).heat_rate == 0.6      # the calibration's
    t0 = datetime(2026, 11, 21, 1, 0)
    for i in range(40):
        conn.execute("INSERT INTO thermal_samples VALUES (?,?)",
                     ((t0 + timedelta(minutes=2 * i)).isoformat(), -50 + 2 * i))
    assert ThermalLatencyModel.from_repo(d.repo).heat_rate == 1.0


def test_another_model_falls_back_to_the_defaults():
    conn = _db()
    d = _daemon(conn)
    d._note_pod_model("Pod 4")
    assert conn.execute("SELECT COUNT(*) FROM thermal_calibration").fetchone()[0] == 0
    assert ThermalLatencyModel.from_repo(d.repo).heat_rate == 4.0


def test_glitch_readings_are_not_rates():
    conn = _db()
    conn.execute("DELETE FROM thermal_samples")
    t0 = datetime(2026, 12, 1, 1, 0)
    lv = [0, 4, 8, -100, 12, 16, 20, 24, 28, 32, 36, 40] * 3
    for i, v in enumerate(lv):
        conn.execute("INSERT INTO thermal_samples VALUES (?,?)",
                     ((t0 + timedelta(minutes=i)).isoformat(), v))
    heat, cool = ThermalLatencyModel._rates_from_samples(_Repo(conn))
    assert heat == 4.0
