"""The airway screen and the doctor report: blood oxygen, breathing, snoring, heart-rate jumps,
per night from Apple's sleep, and a summary that says what stands out and what is unmeasured."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from sleepctl.learning import airway
from sleepctl.learning import wearable_consensus as wc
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
    wc.ensure_schema(r.conn)
    yield r
    monkeypatch.undo()
    if has_tzset:
        time.tzset()


def _u(local: datetime) -> str:
    return local.astimezone(timezone.utc).isoformat()


def _night(repo, date, *, spo2=(96, 95, 97), surges=(), snore_s=0, bd=None):
    t = datetime.fromisoformat(date).replace(hour=23)
    end = t + timedelta(hours=7)
    repo.conn.executemany("INSERT INTO health_sleep VALUES (?,?,?,?,?)", [
        (_u(t), _u(t + timedelta(hours=3)), "core", "Apple Watch", "x"),
        (_u(t + timedelta(hours=3)), _u(t + timedelta(hours=3, minutes=4)), "awake",
         "Apple Watch", "x"),
        (_u(t + timedelta(hours=3, minutes=4)), _u(end), "core", "Apple Watch", "x")])
    rows = [(_u(t + timedelta(minutes=40 + 120 * i)), "blood_oxygen_saturation", v, "{}", "x")
            for i, v in enumerate(spo2)]
    rows += [(_u(t + timedelta(minutes=m)), "respiratory_rate", 14.0, "{}", "x")
             for m in range(30, 400, 30)]
    if bd is not None:
        rows.append((_u(end), "breathing_disturbances", bd, "{}", "x"))
    repo.conn.executemany("INSERT INTO apple_health VALUES (?,?,?,?,?)", rows)
    # the controller's heart rate every 30 s: 55 bpm, with a 15 bpm surge at each given minute
    hr = []
    for k in range(0, 7 * 120):
        m = k / 2.0
        v = 55.0 + (15.0 if any(s <= m < s + 1.5 for s in surges) else 0.0)
        ts = (t + timedelta(minutes=m)).isoformat()
        hr.append((ts, date, "light", v, ts))
    repo.conn.executemany("INSERT INTO raw_samples (ts, night_date, stage, heart_rate, sample_ts)"
                          " VALUES (?,?,?,?,?)", hr)
    day = {"day": (t + timedelta(days=1)).date().isoformat(), "sleepStart": _u(t),
           "sleepEnd": _u(end), "snoreDuration": snore_s, "heavySnoreDuration": 0, "tnt": 12,
           "sessions": [{"timeseries": {"shortAwakes": [[_u(t), 1], [_u(end), 1]]}}]}
    repo.conn.execute("INSERT INTO eight_nights (day, fetched, n_sessions, data) VALUES (?,?,?,?)",
                      (day["day"], "x", 1, json.dumps(day)))
    repo.conn.commit()


def test_a_night_reports_oxygen_breathing_snoring_and_heart_rate_jumps(repo):
    _night(repo, "2026-11-01", spo2=(96, 88, 89, 95), surges=(60, 120, 240, 241), snore_s=2700,
           bd=6.2)
    nd, lo, hi = wc.recent_nights(repo.conn)[0]
    r = airway.night_airway(repo.conn, lo, hi)
    assert r["spo2_n"] == 4 and r["spo2_min"] == 88 and r["spo2_below_90"] == 2
    assert r["spo2_pct_below_92"] == 50
    assert r["resp_mean"] == 14.0 and r["breathing_disturbances"] == 6.2
    assert r["hr_jumps"] == 3                    # 240 and 241 are one surge (refractory)
    assert r["snore_min"] == 45 and r["eight_short_awakes"] == 2 and r["eight_toss_turns"] == 12
    assert r["awakenings"] == 1


def test_a_fraction_spo2_is_read_as_percent(repo):
    _night(repo, "2026-11-01", spo2=(0.97, 0.95))
    nd, lo, hi = wc.recent_nights(repo.conn)[0]
    assert airway.night_airway(repo.conn, lo, hi)["spo2_min"] == 95


def test_the_report_says_what_stands_out_and_what_is_not_measured(repo):
    for i, low in enumerate((True, True, False)):
        _night(repo, f"2026-11-0{i + 1}", spo2=(96, 88) if low else (96, 95))
    rep = airway.report(repo.conn, nights=14)
    assert rep["summary"]["nights"] == 3
    assert rep["summary"]["spo2_nights_below_90"] == 2
    assert any("below 90%" in n for n in rep["stands_out"])
    # every night's snoring reads exactly 0: the Pod 3 does not measure it
    assert rep["summary"]["snoring_measured"] is False and rep["summary"]["snore_min"] is None
    assert any("snoring" in m for m in rep["not_measured"])
    assert any("breathing disturbances" in m for m in rep["not_measured"])
    assert rep["nights"][0]["night"] == "2026-11-03"
    assert rep["summary"]["bedtime_mean"] == "23:00" and rep["summary"]["bedtime_sd_min"] == 0


def test_breathing_disturbances_and_spo2_fractions_are_ingested():
    import sqlite3
    import sys
    sys.path.insert(0, "dashboard/api")
    from app import apple_health
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")
    c.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT, "
              "received TEXT, PRIMARY KEY (start, end, stage, source))")
    out = apple_health.ingest(c, {"data": {"metrics": [
        {"name": "Breathing Disturbances", "units": "count/hr",
         "data": [{"date": "2026-12-03 06:30:00 -0500", "qty": 3.1}]},
        {"name": "blood_oxygen_saturation", "units": "%",
         "data": [{"date": "2026-12-03 03:00:00 -0500", "qty": 0.94}]}]}})
    assert out["stored"] == {"breathing_disturbances": 1, "blood_oxygen_saturation": 1}
    vals = dict(c.execute("SELECT metric, value FROM apple_health").fetchall())
    assert vals["blood_oxygen_saturation"] == 94.0


def test_a_night_stored_twice_is_counted_once(repo):
    _night(repo, "2026-11-01")
    t = datetime.fromisoformat("2026-11-01").replace(hour=23)
    # the same night again under another source name, a second off
    repo.conn.execute("INSERT INTO health_sleep VALUES (?,?,?,?,?)",
                      (_u(t + timedelta(seconds=1)), _u(t + timedelta(hours=7)), "core",
                       "Dean's Apple Watch", "x"))
    repo.conn.execute("INSERT INTO health_sleep VALUES (?,?,?,?,?)",
                      (_u(t + timedelta(hours=1)), _u(t + timedelta(hours=2)), "deep",
                       "Apple Watch", "x"))
    repo.conn.commit()
    nd, lo, hi = wc.recent_nights(repo.conn)[0]
    r = airway.night_airway(repo.conn, lo, hi)
    assert abs(r["total_sleep_min"] - 416) < 1.0         # 7 h minus the 4 min awake
    assert r["deep_min"] == 60.0


def test_sleep_debt_counts_only_the_last_14_days():
    from types import SimpleNamespace as N
    from sleepctl.benchmarks import chronic_shortfall, sleep_debt_min
    old = [N(date=f"2026-08-{d:02d}", total_sleep_min=90) for d in range(1, 12)]
    old.append(N(date="2026-08-29", total_sleep_min=None))
    recent = [N(date="2026-12-01", total_sleep_min=480), N(date="2026-12-02", total_sleep_min=480)]
    assert sleep_debt_min(old + recent) == 0.0
    assert chronic_shortfall(old + recent)["n_nights"] == 2
    # undated summaries (older callers, tests) are all kept
    assert sleep_debt_min([N(total_sleep_min=420)] * 3) > 0


def test_wake_times_near_noon_average_sensibly():
    assert airway._clock_mean(["2026-11-01T11:50", "2026-11-02T12:10", "2026-11-03T11:55"]) == "11:58"
    assert airway._clock_sd_min(["2026-11-01T11:50", "2026-11-02T12:10", "2026-11-03T11:55"]) < 15
    assert airway._clock_mean(["2026-11-01T23:30", "2026-11-02T00:30"]) == "00:00"


def test_debt_uses_the_watchs_measured_sleep(repo):
    from datetime import date as _d
    from sleepctl.learning import recovery
    from sleepctl.models import NightSummary
    d0 = (_d.today() - timedelta(days=3)).isoformat()
    d1 = (_d.today() - timedelta(days=2)).isoformat()
    _night(repo, d0)                                 # Apple: 7 h minus 4 min awake
    recovery.build(repo.conn)
    ours = NightSummary(date=d0, total_sleep_min=560.0)
    other = NightSummary(date=d1, total_sleep_min=400.0)
    out = recovery.watch_measured_nights(repo.conn, [ours, other], add_missing=False)
    assert abs(out[0].total_sleep_min - 416.0) < 1.0 and out[1].total_sleep_min == 400.0
    assert ours.total_sleep_min == 560.0             # the stored summary is not changed


def test_nights_only_the_watch_measured_also_count(repo):
    from datetime import date, timedelta
    from sleepctl.learning import recovery
    from sleepctl.models import NightSummary
    recovery.ensure_schema(repo.conn)
    d1 = (date.today() - timedelta(days=3)).isoformat()
    d2 = (date.today() - timedelta(days=40)).isoformat()
    repo.conn.executemany("INSERT INTO night_reference (date, total_sleep_min, light_min) "
                          "VALUES (?, ?, ?)", [(d1, 400.0, 250.0), (d2, 300.0, 200.0)])
    ours = NightSummary(date=(date.today() - timedelta(days=1)).isoformat(), total_sleep_min=470.0)
    out = recovery.watch_measured_nights(repo.conn, [ours])
    assert [n.date for n in out] == [d1, ours.date]           # in date order; old night left out


def test_sparse_heart_rate_is_not_read_as_no_jumps():
    pts = [(i * 1800.0, 60.0) for i in range(40)]      # one reading every 30 min
    jumps, _ = airway.heart_rate_jumps(pts, [(0.0, 40 * 1800.0)])
    assert jumps is None


def test_onset_latency_comes_from_the_watch_too(repo):
    from datetime import date as _d
    from sleepctl.learning import recovery
    from sleepctl.models import NightSummary
    d0 = (_d.today() - timedelta(days=3)).isoformat()
    _night(repo, d0)
    t = datetime.fromisoformat(d0).replace(hour=22, minute=40)
    repo.conn.execute("INSERT INTO health_sleep VALUES (?,?,?,?,?)",
                      (_u(t), _u(t + timedelta(hours=8)), "in_bed", "Apple Watch", "x"))
    repo.conn.commit()
    recovery.build(repo.conn)
    out = recovery.watch_measured_nights(
        repo.conn, [NightSummary(date=d0, total_sleep_min=560.0,
                                 sleep_onset_latency_min=82.0)], add_missing=False)
    assert out[0].sleep_onset_latency_min == 20.0     # in bed 22:40, asleep 23:00


def _recent(days_ago: int) -> str:
    """A night date inside the 14 days ``watch_measured_nights`` reads, counted back from today.
    These tests used the literal dates of the nights they were written about (2026-12-01/02),
    which fell out of that window two weeks later and left nothing to assert on."""
    from datetime import date as _d
    return (_d.today() - timedelta(days=days_ago)).isoformat()


def _at(night: str, hour: int, minute: int = 0, *, next_day: bool = False) -> datetime:
    d = datetime.fromisoformat(night) + timedelta(days=1 if next_day else 0)
    return d.replace(hour=hour, minute=minute)


def test_a_session_far_longer_than_a_night_has_no_onset_latency(repo):
    from sleepctl.learning import recovery
    from sleepctl.models import NightSummary
    d0, d1 = _recent(3), _recent(2)
    long = NightSummary(date=d0, total_sleep_min=564.0, sleep_onset_latency_min=82.0,
                        bedtime=_at(d0, 20, 30), wake_time=_at(d0, 8, 54, next_day=True))
    ok = NightSummary(date=d1, total_sleep_min=554.0, sleep_onset_latency_min=8.1,
                      bedtime=_at(d1, 22, 44), wake_time=_at(d1, 8, 24, next_day=True))
    out = recovery.watch_measured_nights(repo.conn, [long, ok], add_missing=False)
    assert [n.date for n in out] == [d0, d1]
    assert out[0].sleep_onset_latency_min is None and out[1].sleep_onset_latency_min == 8.1


def test_stored_session_times_as_text_are_read_too(repo):
    from sleepctl.learning import recovery
    from sleepctl.models import NightSummary
    d0 = _recent(3)
    n = NightSummary(date=d0, total_sleep_min=564.0, sleep_onset_latency_min=77.8,
                     bedtime=_at(d0, 20, 28).replace(second=41).isoformat(),
                     wake_time=_at(d0, 7, 45, next_day=True).replace(second=41).isoformat())
    out = recovery.watch_measured_nights(repo.conn, [n], add_missing=False)
    assert len(out) == 1 and out[0].sleep_onset_latency_min is None


def test_a_long_session_stays_without_latency_even_with_apple_in_bed(repo):
    from sleepctl.learning import recovery
    from sleepctl.models import NightSummary
    d0 = _recent(3)
    _night(repo, d0)
    t = _at(d0, 20, 28)
    repo.conn.execute("INSERT INTO health_sleep VALUES (?,?,?,?,?)",
                      (_u(t), _u(t + timedelta(hours=11)), "in_bed", "Apple Watch", "x"))
    repo.conn.commit()
    recovery.build(repo.conn)
    n = NightSummary(date=d0, total_sleep_min=564.0, sleep_onset_latency_min=77.8,
                     bedtime=_at(d0, 20, 28), wake_time=_at(d0, 7, 45, next_day=True))
    out = recovery.watch_measured_nights(repo.conn, [n], add_missing=False)
    assert len(out) == 1 and out[0].sleep_onset_latency_min is None
    assert abs(out[0].total_sleep_min - 416.0) < 1.0      # ...while Apple's total still applies


def test_months_old_nights_drop_out_of_the_recent_list(repo):
    from sleepctl.learning import recovery
    from sleepctl.models import NightSummary
    old = NightSummary(date=_recent(92), total_sleep_min=300.0, sleep_onset_latency_min=60.0)
    new = NightSummary(date=_recent(2), total_sleep_min=480.0, sleep_onset_latency_min=8.1)
    out = recovery.watch_measured_nights(repo.conn, [old, new], add_missing=False)
    assert [n.date for n in out] == [new.date]


def test_a_partial_unstaged_apple_night_does_not_replace_ours(repo):
    from sleepctl.learning import recovery
    from sleepctl.models import NightSummary
    d0 = _recent(2)
    recovery.ensure_schema(repo.conn)
    repo.conn.execute("INSERT INTO night_reference (date, total_sleep_min, deep_min, rem_min) "
                      "VALUES (?, 479.0, 0, 0)", (d0,))
    repo.conn.execute("UPDATE night_reference SET light_min = 0 WHERE date = ?", (d0,))
    n = NightSummary(date=d0, total_sleep_min=554.0, sleep_onset_latency_min=8.1)
    out = recovery.watch_measured_nights(repo.conn, [n], add_missing=False)
    assert out[0].total_sleep_min == 554.0 and out[0].sleep_onset_latency_min == 8.1


def test_an_afternoon_nap_is_not_added_to_the_night(repo):
    _night(repo, "2026-11-01")                        # 23:00-06:00 with a 4-min awakening
    nap = datetime.fromisoformat("2026-11-02").replace(hour=13)
    repo.conn.execute("INSERT INTO health_sleep VALUES (?,?,?,?,?)",
                      (_u(nap), _u(nap + timedelta(minutes=90)), "core", "Apple Watch", "x"))
    repo.conn.execute("INSERT INTO raw_samples (ts, night_date) VALUES (?, '2026-11-01')",
                      ((nap + timedelta(hours=1)).isoformat(),))
    repo.conn.commit()
    nd, lo, hi = wc.recent_nights(repo.conn)[0]
    r = airway.night_airway(repo.conn, lo, hi)
    assert abs(r["total_sleep_min"] - 416) < 1.0 and r["sleep_efficiency"] > 0.9
