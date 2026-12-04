"""The public health snapshot (the public `health` branch) carries no sleep times or physiology.

Regression for bug 5: the latest decision's onset block was copied whole (``awake_hr_ref`` is a
heart rate; ``run_start`` / ``last_break`` are times), and the daemon-log tail published the
onset time, the night's stage minutes ("deep 42 / REM 61 / light 120 min"), the moment a quad tap
meant "I'm awake" and the smart-wake time. Markers below are the tester's snapshot.py ones."""

from __future__ import annotations

import json

import pytest

from app import health_snapshot

#: Daemon-log lines in the formats live_daemon prints (each carries personal sleep data).
PERSONAL_LINES = [
    "23:41:12 sleep onset confirmed at 2026-12-03T23:41:00 (confidence=0.91, signals=['hr_drop'])",
    "02:10:00 resumed MAINTENANCE after daemon restart: onset 23:41, deep 42 / REM 61 / light 120 min",
    "07:02:00 night summary: onset 23:41, deep 42 / REM 61 / light 120 min",
    "03:12:05 quad tap during the night: treating it as 'I'm awake'",
    "03:12:01 path light on (out of bed): 2 bulb(s)",
    "06:31:00 smart wake: Pod vibration set for 06:31 (light sleep; 9 min before the alarm)",
    "06:33:00 light dose started (woke_up) for 30 min",
    "05:58:00 asleep since 23:41 by the stager",
    "06:40:00 user awake at 06:40",
]
#: Operational lines that must still be published.
OPERATIONAL_LINES = [
    "01:00:00 command set_temp applied: level 12",
    "01:05:00 pod guard: re-asserted level after an external write",
    "01:06:00 Eight Sleep cloud request failed: RequestError() (retrying in 30 s)",
    "01:07:00 remote control command 'prime' accepted",
]
MARKERS = ("23:41", "deep 42", "REM 61", "light 120", "03:12", "06:31", "06:40", "48.6",
           "I'm awake")


@pytest.fixture()
def repo(tmp_path):
    from sleepctl.storage.repository import Repository
    from app import db as app_db

    r = Repository(str(tmp_path / "snap_privacy.db"), check_same_thread=False)
    r.conn.executescript(app_db._DASHBOARD_DDL)
    app_db._apply_migrations(r.conn)
    r.conn.commit()
    yield r
    r.close()


def _run_dir(tmp_path):
    run = tmp_path / ".run"
    run.mkdir()
    (run / "daemon.log").write_text("\n".join(PERSONAL_LINES + OPERATIONAL_LINES) + "\n",
                                    encoding="utf-8")
    return str(run)


def test_daemon_log_tail_drops_sleep_lines_and_keeps_operational_ones(tmp_path):
    tails = health_snapshot._log_tails(_run_dir(tmp_path))
    published = tails.get("daemon", [])
    for line in PERSONAL_LINES:
        assert line not in published
    for line in OPERATIONAL_LINES:
        assert line in published
    text = "\n".join(published)
    for m in MARKERS:
        assert m not in text, m


def test_stage_minutes_are_scrubbed_from_any_kept_line(tmp_path):
    run = tmp_path / ".run"
    run.mkdir()
    (run / "watchdog.log").write_text("check: core 88 min recorded\n", encoding="utf-8")
    assert health_snapshot._log_tails(str(run))["watchdog"] == ["check: core (withheld) recorded"]


def test_the_onset_block_keeps_no_heart_rate_or_times(repo, tmp_path):
    onset = {"confirmed": True, "run_len": 6, "signals": ["hr_drop", "stillness"],
             "awake_hr_ref": 48.6, "run_start": "2026-12-03T23:41:00",
             "last_break": "2026-12-04T03:12:05", "transition_hits": 5, "entry_ref_n": 6}
    repo.conn.execute("INSERT INTO decisions (ts, log_payload) VALUES (?, ?)",
                      ("2026-12-04T01:00:00", json.dumps({"onset": onset})))
    repo.conn.commit()
    snap = health_snapshot.build_health_snapshot(repo, run_dir=_run_dir(tmp_path))
    got = snap["controller"]["in_force"]["onset"]
    assert got == {"confirmed": True, "run_len": 6, "signals": ["hr_drop", "stillness"]}
    text = json.dumps(snap, default=str)
    for m in MARKERS:
        assert m not in text, m
