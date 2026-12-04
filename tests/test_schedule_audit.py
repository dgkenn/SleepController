"""Sleep debt, regularity and tonight's bedtime from the Watch's measured sleep."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone

import pytest

from sleepctl.learning import schedule_audit as sa
from sleepctl.storage.repository import Repository


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    has_tzset = hasattr(time, "tzset")
    if has_tzset:
        monkeypatch.setenv("TZ", "America/New_York")
        time.tzset()
    r = Repository(str(tmp_path / "r.db"))
    r.conn.executescript(
        "CREATE TABLE IF NOT EXISTS health_sleep (start TEXT NOT NULL, end TEXT NOT NULL,"
        " stage TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', received TEXT NOT NULL,"
        " PRIMARY KEY (start, end, stage, source));"
        "CREATE TABLE IF NOT EXISTS apple_health (ts TEXT NOT NULL, metric TEXT NOT NULL,"
        " value REAL, extra TEXT, received TEXT NOT NULL, PRIMARY KEY (ts, metric));")
    yield r
    monkeypatch.undo()
    if has_tzset:
        time.tzset()


def _u(local):
    return local.astimezone(timezone.utc).isoformat()


def _night(repo, date, onset_h=23.0, hours=7.0, latency=20):
    t = datetime.fromisoformat(date) + timedelta(hours=onset_h)
    repo.conn.executemany("INSERT INTO health_sleep VALUES (?,?,?,?,?)", [
        (_u(t - timedelta(minutes=latency)), _u(t + timedelta(hours=hours)), "in_bed",
         "Apple Watch", "x"),
        (_u(t), _u(t + timedelta(hours=hours)), "core", "Apple Watch", "x")])
    repo.conn.executemany("INSERT INTO raw_samples (ts, night_date) VALUES (?,?)",
                          [((t - timedelta(hours=1)).isoformat(), date),
                           ((t + timedelta(hours=hours + 1)).isoformat(), date)])
    repo.conn.commit()


def test_a_regular_but_short_schedule(repo):
    for i in range(10):
        _night(repo, f"2026-11-{i + 1:02d}", onset_h=23.0, hours=7.0)
    a = sa.audit(repo.conn, wake_time="06:30", today=date(2026, 11, 11))
    assert a["nights"] == 10 and a["avg_sleep_h"] == 7.0
    assert a["debt_h"] == 7.3            # an hour short, ten nights, recent ones weighted most
    assert a["sri"] == 100.0 and a["onset_sd_min"] == 0
    assert a["onset_mean"] == "23:00" and a["wake_mean"] == "06:00"
    assert a["latency_min"] == 20
    t = a["tonight"]
    # 06:30 - 8 h - 60 min (debt repaid at most an hour a night) - 20 min to fall asleep
    assert t["asleep_by"] == "21:30" and t["in_bed_by"] == "21:10" and t["extra_for_debt_min"] == 60
    assert any("sleep debt" in f for f in a["findings"])


def test_an_irregular_schedule_scores_low_and_says_so(repo):
    for i in range(10):
        _night(repo, f"2026-11-{i + 1:02d}", onset_h=22.0 if i % 2 else 26.0, hours=8.0)
    a = sa.audit(repo.conn, today=date(2026, 11, 11))
    assert a["sri"] < 50 and a["onset_sd_min"] == 120
    assert any("Regularity" in f for f in a["findings"])
    assert "tonight" not in a


def test_weekend_drift_is_social_jet_lag(repo):
    for i in range(14):
        d = datetime(2026, 11, 2) + timedelta(days=i)          # Monday onward
        late = d.weekday() in (4, 5)
        _night(repo, d.date().isoformat(), onset_h=25.0 if late else 23.0, hours=8.0)
    assert sa.audit(repo.conn, today=date(2026, 11, 16))["social_jetlag_min"] == 120


def _asleep_only(repo, night, onset_h=23.75, hours=3.25):
    t = datetime.fromisoformat(night) + timedelta(hours=onset_h)
    repo.conn.execute("INSERT INTO health_sleep VALUES (?,?,?,?,?)",
                      (_u(t), _u(t + timedelta(hours=hours)), "asleep", "Apple Watch", "x"))
    repo.conn.executemany("INSERT INTO raw_samples (ts, night_date) VALUES (?,?)",
                          [((t - timedelta(hours=1)).isoformat(), night),
                           ((t + timedelta(hours=8)).isoformat(), night)])
    repo.conn.commit()


def test_audit_uses_only_the_last_14_days_and_staged_nights(repo):
    """Regression: the card took the last 14 STORED nights however old (August, over a gap)
    and counted an unstaged "asleep"-only partial sync as a short night, so its debt and
    bedtime disagreed with the plan (recovery.watch_measured_nights)."""
    for i in range(11):                                        # short nights, months ago
        _night(repo, (date(2026, 8, 1) + timedelta(days=i)).isoformat(), hours=5.0)
    for d in ("2026-11-30", "2026-12-01", "2026-12-02"):       # good recent nights
        _night(repo, d, hours=8.0)
    _asleep_only(repo, "2026-12-03")                           # partial, unstaged
    a = sa.audit(repo.conn, wake_time="06:30", today=date(2026, 12, 4))
    assert a["nights"] == 3
    assert a["avg_sleep_h"] == 8.0 and a["debt_h"] == 0.0 and a["short_nights"] == 0
    # nothing recent at all: no nights, not August's
    assert sa.audit(repo.conn, today=date(2027, 3, 1))["nights"] == 0
