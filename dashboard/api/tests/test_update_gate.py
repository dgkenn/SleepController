"""The replay gate (sleepctl/eval/update_gate.py): new bed software is run against recorded
nights before it goes live, and held back if it would overheat the bed or ignore a change by
hand. The two incidents it must catch are rebuilt here with made-up numbers."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from sleepctl.controller.calibration import fahrenheit_to_level
from sleepctl.controller.controller import SleepController
from sleepctl.eval import update_gate as gate
from sleepctl.storage.repository import Repository
from test_live_daemon import LiveDashboardDaemon     # puts dashboard/daemon on the path

from app import db


def _database(tmp_path, nights=3, limit=None, changes=()) -> str:
    """A recorded database: ``nights`` made-up nights, the last with ``changes`` by hand as
    (minute, via, level the bed was at, level chosen)."""
    path = str(tmp_path / "box.db")
    db.init_schema(path)
    repo = Repository(path, ensure_schema=False)
    conn = repo.conn
    first = (datetime.now() - timedelta(days=nights + 1)).replace(hour=23, minute=0, second=0,
                                                                  microsecond=0)
    for n in range(nights):
        start = first + timedelta(days=n)
        for k, row in enumerate(gate._frames(start, 330)):
            conn.execute(
                "INSERT INTO raw_samples (ts, night_date, stage, stage_confidence, heart_rate, "
                "hrv, respiratory_rate, movement, presence, commanded_level, controller_state) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row["at"].isoformat(), start.date().isoformat(), row["stage"], 0.7,
                 row["heart_rate"], 45.0, 14.0, row["movement"], 1, -35,
                 "induction" if k < 30 else "maintenance"))
    for minute, via, prior, level in changes:
        at = first + timedelta(days=nights - 1, minutes=minute)
        conn.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES "
                     "(?, 'device', 'info', 'user_override_adopted', 'x', ?)",
                     (at.isoformat(), json.dumps({"observed_level": level,
                                                  "commanded_level": prior})))
        if via == "app":
            conn.execute(
                "INSERT INTO commands (ts, type, payload, status) VALUES (?,?,?,'applied')",
                (at.astimezone(timezone.utc).isoformat(), "set_temp",
                 json.dumps({"target_f": gate_f(level), "source": "ios"})))
    if limit is not None:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES ('auto_max_f', ?)",
                     (json.dumps(limit),))
    conn.commit()
    repo.close()
    return path


def gate_f(level):
    from sleepctl.controller.calibration import level_to_fahrenheit
    return float(level_to_fahrenheit(level))


def _overheating_at_bedtime(monkeypatch, limit_f=None):
    """Software that asks for +30 (90.3 F) as you fall asleep; ``limit_f`` is the fix."""
    real = LiveDashboardDaemon._set_level

    async def write(self, level, retry=False):
        by_hand = self._app_hold_active() or self._user_override_active(self.client.now())
        if not by_hand and self.cycle.controller.sm.state.value == "induction":
            level = 30
        if not by_hand and limit_f:
            level = min(level, int(fahrenheit_to_level(limit_f)))
        await real(self, level, retry=retry)
    monkeypatch.setattr(LiveDashboardDaemon, "_set_level", write)


def test_an_empty_database_replays_the_built_in_nights(tmp_path):
    report = gate.run_gate(str(tmp_path / "nothing.db"))
    assert report["verdict"] == "WARN" and report["rules"] == ["few_usable_nights"]
    c = report["counts"]
    assert c["synthetic_nights"] == 3 and c["recorded_nights"] == 0 and c["fail"] == 0
    assert c["hand_changes"] >= 5 and c["auto_commands"] >= 3


def test_recorded_nights_replay_clean_and_the_database_is_left_alone(tmp_path):
    path = _database(tmp_path, changes=[(100, "app", -35, -55), (240, "bed", -40, -50)])
    before = open(path, "rb").read()
    env = os.environ["SLEEPCTL_DB"]
    report = gate.run_gate(path)
    assert report["verdict"] == "PASS", report["details"]
    assert report["counts"]["recorded_nights"] == 3
    assert open(path, "rb").read() == before and os.environ["SLEEPCTL_DB"] == env
    import live_daemon
    assert live_daemon.datetime is datetime


def test_the_published_summary_has_no_temperatures_or_times(tmp_path, capsys):
    out = tmp_path / "result.json"
    assert gate.main(["--db", _database(tmp_path), "--result", str(out)]) == 0
    saved = json.loads(out.read_text())
    assert set(saved) == {"verdict", "rules", "counts"}
    assert all(isinstance(v, int) for v in saved["counts"].values())
    assert "F" not in capsys.readouterr().out.split("seconds")[0].split("PASS")[1]


# ----------------------------------------------------- incident 1: +30 at bedtime
def test_overheating_at_bedtime_fails_with_the_limit_and_passes_once_it_is_kept(tmp_path,
                                                                                monkeypatch):
    path = _database(tmp_path, limit=78.0)
    _overheating_at_bedtime(monkeypatch)
    report = gate.run_gate(path)
    assert report["verdict"] == "FAIL" and "auto_above_limit" in report["rules"]
    monkeypatch.undo()
    _overheating_at_bedtime(monkeypatch, limit_f=78.0)
    report = gate.run_gate(path)
    assert "auto_above_limit" not in report["rules"] and report["verdict"] != "FAIL"


def test_without_the_setting_it_only_warns_and_zero_is_off(tmp_path, monkeypatch):
    _overheating_at_bedtime(monkeypatch)
    off = gate.run_gate(_database(tmp_path, limit=0))
    assert "auto_above_limit" not in off["rules"]
    conn = sqlite3.connect(tmp_path / "box.db")
    conn.execute("DELETE FROM settings_kv WHERE key='auto_max_f'")
    conn.commit()
    if gate._warm_limit(conn, 80.0)[1]:
        pytest.skip("this code has the auto_max_f setting: its default applies")
    report = gate.run_gate(str(tmp_path / "box.db"))
    assert "auto_well_above_neutral" in report["rules"] and report["verdict"] == "WARN"


# ----------------------------------------------- incident 2: back above what was fled
def _climbs_back_after_your_hour(monkeypatch, ceiling_kept):
    """Software that goes back to 80 F once a change by hand is over; ``ceiling_kept`` is the fix."""
    real = LiveDashboardDaemon._set_level

    async def write(self, level, retry=False):
        ctl = self.cycle.controller
        by_hand = self._app_hold_active() or self._user_override_active(self.client.now())
        if not by_hand and any(not o["warmer"] for o in getattr(ctl, "user_overrides", [])):
            level = 0
            if ceiling_kept:
                level = min(level, ctl.thermal.to_level(ctl.session_ceiling_f))
        await real(self, level, retry=retry)
    monkeypatch.setattr(LiveDashboardDaemon, "_set_level", write)


def test_climbing_back_above_what_was_fled_fails_and_the_ceiling_stops_it(tmp_path, monkeypatch):
    # the bed was at 71 F; turned down twice by hand; the hour ends
    path = _database(tmp_path, changes=[(100, "app", -45, -60), (102, "app", -60, -68)])
    _climbs_back_after_your_hour(monkeypatch, ceiling_kept=False)
    report = gate.run_gate(path)
    assert report["verdict"] == "FAIL" and "warmer_than_fled" in report["rules"]
    monkeypatch.undo()
    _climbs_back_after_your_hour(monkeypatch, ceiling_kept=True)
    report = gate.run_gate(path)
    assert report["verdict"] != "FAIL", report["details"]


def test_a_change_by_hand_that_never_reaches_the_bed_fails(tmp_path, monkeypatch):
    async def deaf(self, h, now):
        h["sent_at"], h["tries"] = now, h["tries"] + 1
    monkeypatch.setattr(LiveDashboardDaemon, "_send_app_hold", deaf)
    report = gate.run_gate(_database(tmp_path))
    assert report["verdict"] == "FAIL" and "hand_not_commanded" in report["rules"]


def test_a_change_by_hand_that_is_dropped_early_fails(tmp_path, monkeypatch):
    from app_hold import AppHoldMixin
    real = AppHoldMixin._start_app_hold

    def short(self, level, target_f, now, minutes):
        real(self, level, target_f, now, 10)
        self._user_override = None
    monkeypatch.setattr(AppHoldMixin, "_start_app_hold", short)
    report = gate.run_gate(_database(tmp_path))
    assert report["verdict"] == "FAIL" and "hand_not_held" in report["rules"]


def test_an_exception_in_the_control_loop_fails(tmp_path, monkeypatch):
    def boom(self, *a, **k):
        raise ZeroDivisionError("x")
    monkeypatch.setattr(SleepController, "decide", boom)
    report = gate.run_gate(str(tmp_path / "nothing.db"))
    assert report["verdict"] == "FAIL" and "control_loop_error" in report["rules"]


# ------------------------------------------------------------- the gate itself
def test_a_crash_of_the_gate_is_not_a_fail(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("bug in the gate")
    monkeypatch.setattr(gate, "run_gate", broken)
    assert gate.main(["--db", "x", "--result", str(tmp_path / "r.json")]) == 3
    assert not (tmp_path / "r.json").exists()
    assert gate.main(["--no-such-option"]) == 3


def test_out_of_time_is_a_warning(tmp_path):
    report = gate.run_gate(str(tmp_path / "nothing.db"), budget_s=0.0)
    assert report["verdict"] == "WARN" and "out_of_time" in report["rules"]


def test_no_network_during_a_replay():
    with gate.no_network():
        with pytest.raises(ConnectionError):
            socket.create_connection(("192.0.2.1", 80), timeout=1)


def test_the_health_snapshot_carries_verdict_counts_and_rule_names_only(tmp_path):
    from app.health_snapshot import _replay_gate_block
    (tmp_path / "replay-gate.result").write_text(json.dumps({
        "verdict": "FAIL", "rules": ["warmer_than_fled", "69.0F at 03:17"],
        "counts": {"fail": 1, "recorded_nights": 7, "note": "90.3F"},
        "details": [{"at": "2026-01-01T03:17:00"}]}), encoding="utf-8-sig")
    assert _replay_gate_block(str(tmp_path)) == {
        "verdict": "FAIL", "rules": ["warmer_than_fled"],
        "counts": {"fail": 1, "recorded_nights": 7}}
    assert _replay_gate_block(str(tmp_path / "none")) is None
