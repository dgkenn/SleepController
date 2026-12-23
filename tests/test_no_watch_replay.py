"""The no-Watch replay report: the box's own recorded live-feed nights, run with the Watch hidden,
against Apple's/the Watch's stages -- onset error (minutes) against the assumed-onset baseline,
awakenings found / missed / false. Live ACTING is gated on it (docs/NO_WATCH.md)."""
import gzip
import json
import math
import sqlite3
from datetime import datetime, timedelta

import pytest

from sleepctl.eval import no_watch_replay as nwr

BASE_DAY = datetime(2026, 11, 1)


def _line(vals):
    return json.dumps({"type": "piezo", "timestamp": "x", "samples": vals})


def _still(t):                       # a sleeper breathing at ~14/min: 10 Hz, never below 0.15
    return [0.3 + 0.15 * math.sin(2 * math.pi * ((t + k / 10.0) / 4.3)) for k in range(10)]


MOVE = [40.0, 60.0, 80.0, 100.0, 50.0, 40.0, 60.0, 80.0, 100.0, 50.0]


def _night(tmp_path, conn, k, latency_min, burst_after_min=25, hidden=False, noise=False):
    """One synthetic night: entry 23:00; restless (a minute in three) until ``latency_min``, then
    still; a 5-minute burst ``burst_after_min`` after onset; 45 min after onset in all."""
    entry = (BASE_DAY + timedelta(days=k)).replace(hour=23)
    night_date = entry.date().isoformat()
    onset = entry + timedelta(minutes=latency_min)
    end = onset + timedelta(minutes=45)
    t0 = entry.timestamp()
    total = int((end - entry).total_seconds())
    path = tmp_path / f"pod-live-{night_date}.ndjson.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for s in range(total):
            mins = s / 60.0
            if noise:
                vals = MOVE if (s // 7) % 2 == 0 else [0.0] * 10
            elif mins < latency_min:
                vals = MOVE if (int(mins) % 3 == 0 and s % 60 < 20) else [0.2] * 10
            elif latency_min + burst_after_min <= mins < latency_min + burst_after_min + 5:
                vals = MOVE
            else:
                vals = _still(s)
            fh.write(json.dumps({"rx": round(t0 + s + 3.5, 2), "line": _line(vals)}) + "\n")
    conn.execute("INSERT INTO raw_samples (ts, night_date, controller_state) VALUES (?,?,?)",
                 (entry.isoformat(), night_date, "induction"))
    t = onset
    while t < end - timedelta(minutes=5):
        conn.execute("INSERT INTO health_sleep VALUES (?,?,?, 'Apple Watch')",
                     (t.isoformat(), (t + timedelta(minutes=5)).isoformat(), "core"))
        t += timedelta(minutes=5)
    if not hidden:
        a = onset + timedelta(minutes=burst_after_min)
        conn.execute("INSERT INTO health_sleep VALUES (?,?, 'awake', 'Apple Watch')",
                     (a.isoformat(), (a + timedelta(minutes=5)).isoformat()))
    conn.commit()
    return entry, onset


@pytest.fixture
def box(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE raw_samples (id INTEGER PRIMARY KEY, ts TEXT, night_date TEXT, "
                 "controller_state TEXT)")
    conn.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT)")
    conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, severity TEXT, "
                 "code TEXT, message TEXT, data TEXT)")
    return tmp_path, conn


def _nights(box, n, latencies=(6, 22), **kw):
    tmp, conn = box
    for k in range(n):
        _night(tmp, conn, k, latencies[k % len(latencies)], **kw)
    return tmp, conn


def _report(box, now_day=20):
    tmp, conn = box
    return nwr.evaluate(conn, str(tmp), days=400,
                        now=BASE_DAY + timedelta(days=now_day))


def test_epochs_from_a_recording_see_breathing_and_stillness(box):
    tmp, conn = box
    entry, onset = _night(tmp, conn, 0, 6)
    lines = nwr.read_recording(str(tmp / f"pod-live-{entry.date().isoformat()}.ndjson.gz"))
    eps = nwr.epochs_from_lines(lines, entry.timestamp(), (entry + timedelta(minutes=50)).timestamp())
    assert len(eps) >= 45
    late = eps[30]
    assert late.moving_s == 0 and late.present is True
    assert late.breath_rate is not None and 12.0 <= late.breath_rate <= 16.0


def test_the_report_beats_the_assumed_onset_on_a_variable_sleeper(box):
    _nights(box, 12)
    rep = _report(box)
    assert rep["n_nights"] == 12
    on = rep["onset"]
    assert on["passed"] is True, on["why"]
    assert on["median_abs_err_det_min"] < on["median_abs_err_base_min"] - nwr.ONSET_MIN_IMPROVEMENT_MIN
    assert on["max_regression_min"] <= nwr.ONSET_MAX_REGRESSION_MIN
    row = rep["nights"][0]
    assert {"night", "ref_onset", "assumed", "detected", "err_base_min", "err_det_min"} <= set(row)


def test_awakenings_found_missed_and_false_are_counted_against_apple(box):
    _nights(box, 12)
    aw = _report(box)["awake"]
    assert aw["ref_bouts"] == 12 and aw["found"] >= 10 and aw["false"] <= 2
    assert aw["passed"] is True, aw["why"]
    _, conn = box
    conn.execute("DELETE FROM health_sleep WHERE stage='awake'")        # Apple saw none
    rep = nwr.evaluate(conn, str(box[0]), days=400, now=BASE_DAY + timedelta(days=20))
    assert rep["awake"]["ref_bouts"] == 0 and rep["awake"]["false"] >= 10
    assert rep["awake"]["passed"] is False


def test_fewer_than_ten_nights_never_promote(box):
    _nights(box, 9)
    rep = _report(box)
    assert rep["onset"]["passed"] is False and "10" in rep["onset"]["why"]
    assert rep["awake"]["passed"] is False


def test_a_noisy_feed_that_finds_nothing_does_not_beat_the_baseline(box):
    _nights(box, 12, noise=True)
    rep = _report(box)
    assert rep["onset"]["passed"] is False
    assert rep["awake"]["passed"] is False


def test_the_gate_is_stored_with_its_reason_and_acting_follows_it(box):
    from sleepctl.controller import no_watch as nw
    _nights(box, 12)
    _, conn = box
    rep = _report(box)
    gate = nwr.store_gate(conn, rep, now=BASE_DAY + timedelta(days=20))
    assert gate["onset"]["passed"] and gate["onset"]["why"]
    loaded = nwr.load_gate(conn)
    assert loaded["onset"]["passed"] is True and loaded["history"][-1]["onset"] is True
    assert nw.acting("auto", loaded)["onset"] is True
    ev = conn.execute("SELECT code FROM events").fetchall()
    assert ("no_watch_promoted",) in ev


def test_a_later_failing_report_takes_acting_back(box):
    _nights(box, 12)
    _, conn = box
    nwr.store_gate(conn, _report(box), now=BASE_DAY + timedelta(days=20))
    conn.execute("DELETE FROM raw_samples")                              # the box lost its nights
    g = nwr.store_gate(conn, nwr.evaluate(conn, str(box[0]), days=400,
                                          now=BASE_DAY + timedelta(days=21)),
                       now=BASE_DAY + timedelta(days=21))
    assert g["onset"]["passed"] is False
    assert nwr.load_gate(conn)["history"][-1]["onset"] is False
    assert ("no_watch_demoted",) in conn.execute("SELECT code FROM events").fetchall()


def test_refresh_runs_once_a_day_and_never_in_a_session(box, monkeypatch):
    _nights(box, 12)
    tmp, conn = box

    class Repo:
        pass
    repo = Repo()
    repo.conn = conn
    now = BASE_DAY + timedelta(days=20)
    assert nwr.refresh_gate(repo, str(tmp), now=now, in_session=True) is None
    assert nwr.refresh_gate(repo, str(tmp), now=now, days=400) is not None
    assert nwr.refresh_gate(repo, str(tmp), now=now + timedelta(hours=3), days=400) is None
    assert nwr.refresh_gate(repo, str(tmp), now=now + timedelta(hours=25), days=400) is not None


def test_the_report_prints_and_the_cli_runs(box, capsys):
    _nights(box, 11)
    tmp, conn = box
    text = nwr.format_report(_report(box))
    assert "onset" in text.lower() and "awaken" in text.lower() and "median" in text.lower()
    path = tmp / "t.db"
    disk = sqlite3.connect(path)
    conn.backup(disk)
    disk.close()
    rc = nwr.main(["--db", str(path), "--recordings", str(tmp), "--days", "400",
                   "--json", "--now", (BASE_DAY + timedelta(days=20)).isoformat()])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["n_nights"] == 11 and "onset" in out
