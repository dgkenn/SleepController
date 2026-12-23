"""Nights the bed was not following are not evidence of anything."""
import json
from datetime import datetime, timedelta

from sleepctl.learning import autopilot, bed_faults, thermal_strategy
from sleepctl.storage.repository import Repository


def _repo(tmp_path):
    repo = Repository(str(tmp_path / "x.db"))
    repo.conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    return repo


def _night(repo, start, off_from, minutes=200, state="maintenance"):
    for i in range(minutes):
        act = "off" if i >= off_from else "temperatureControl"
        repo.conn.execute(
            "INSERT INTO state_history (ts, state, mode, extra) VALUES (?,?,?,?)",
            ((start + timedelta(minutes=i)).isoformat(), state, "auto",
             json.dumps({"device": {"external_schedule": {"activity": act}}})))
    repo.conn.commit()


def test_a_night_with_the_side_off_is_found_and_left_out(tmp_path):
    repo = _repo(tmp_path)
    base = (datetime.now() - timedelta(days=3)).replace(hour=23, minute=0, second=0)
    _night(repo, base, off_from=80)
    _night(repo, base + timedelta(days=1), off_from=195)            # five minutes: normal
    _night(repo, base + timedelta(days=2, hours=-9), 0, state="idle")   # off by day: normal
    bad = base.date().isoformat()
    assert bed_faults.scan(repo.conn) == [bad]
    assert bed_faults.scan(repo.conn) == []                         # said once
    assert thermal_strategy.excluded_nights(repo.conn) == {bad}
    from sleepctl.learning.thermal_strategy import KV_FEVER, _kv_set
    _kv_set(repo.conn, KV_FEVER, {"2026-01-01": {}})
    assert thermal_strategy.excluded_nights(repo.conn) == {bad, "2026-01-01"}


def test_autopilot_drops_a_faulty_night(tmp_path):
    repo = _repo(tmp_path)
    autopilot.ensure_schema(repo.conn)
    cols = [r[1] for r in repo.conn.execute("PRAGMA table_info(autopilot_nights)")]
    assert "night_date" in cols
    bed_faults.note(repo.conn, "2026-10-01", "x")
    need = [r[1] for r in repo.conn.execute("PRAGMA table_info(autopilot_nights)")
            if r[3] and r[4] is None and r[1] not in ("night_date",)]
    repo.conn.execute(f"INSERT INTO autopilot_nights (night_date{''.join(',' + c for c in need)}) "
                      f"VALUES ('2026-10-01'{',1' * len(need)})")
    repo.conn.commit()
    autopilot.update(repo.conn)
    assert repo.conn.execute("SELECT COUNT(*) FROM autopilot_nights").fetchone()[0] == 0


def test_a_mornings_verdict_on_a_faulty_night_moves_nothing(tmp_path):
    from sleepctl.learning.comfort_feedback import _night_votes
    repo = _repo(tmp_path)
    repo.conn.execute("CREATE TABLE IF NOT EXISTS wake_review "
                      "(night_date TEXT PRIMARY KEY, temperature TEXT)")
    repo.conn.execute("INSERT INTO wake_review (night_date, temperature) VALUES "
                      "('2026-12-01','too_cold')")
    repo.conn.commit()
    now = datetime(2026, 12, 3, 12)
    before = _night_votes(repo, now)
    bed_faults.note(repo.conn, "2026-12-01", "x")
    assert before == [("2026-12-01", "review", 1.0)] and _night_votes(repo, now) == []
