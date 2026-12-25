"""A rater that echoes Apple is not a second opinion; without the Watch it is only a marked,
weaker fallback; AutoSleep's totals are a sanity check, never stage truth."""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

import pytest

from sleepctl.learning import wearable_consensus as wc
from sleepctl.ml import personal_stager
from sleepctl.storage.repository import Repository

N = 480                                   # four hours of 30 s epochs


@pytest.fixture()
def repo(tmp_path):
    r = Repository(str(tmp_path / "e.db"))
    r.conn.executescript(
        "CREATE TABLE IF NOT EXISTS sensor_samples (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " ts TEXT NOT NULL, hr REAL, hrv REAL, movement REAL, source TEXT);"
        "CREATE TABLE IF NOT EXISTS health_sleep (start TEXT NOT NULL, end TEXT NOT NULL,"
        " stage TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', received TEXT NOT NULL,"
        " PRIMARY KEY (start, end, stage, source));")
    return r


def truth(i: int) -> str:
    m = (i // 2) % 90
    if i < 20:
        return "awake"
    return "light" if m < 30 else "deep" if m < 50 else "light" if m < 65 else "rem"


def _start(k: int) -> datetime:
    return datetime(2026, 11, 1 + k, 23, 0, 0)


def _write(repo, k, labels, health_name):
    names = {"light": "core", "deep": "deep", "rem": "rem", "awake": "awake"}
    rows, i = [], 0
    while i < len(labels):
        j = i
        while j < len(labels) and labels[j] == labels[i]:
            j += 1
        a, b = (_start(k) + timedelta(seconds=30 * x) for x in (i, j))
        rows.append((a.astimezone(timezone.utc).isoformat(),
                     b.astimezone(timezone.utc).isoformat(), names[labels[i]], health_name, "now"))
        i = j
    repo.conn.executemany("INSERT INTO health_sleep VALUES (?,?,?,?,?)", rows)
    repo.conn.commit()


def _night(repo, k, *, apple=True, eight_error=0.07):
    night = _start(k).date().isoformat()
    t = [truth(i) for i in range(N)]
    rnd = random.Random(100 + k)
    if apple:
        _write(repo, k, t, "Apple Watch")
    _write(repo, k, [rnd.choice(wc.CLASSES) if rnd.random() < eight_error else s for s in t],
           "Eight Sleep")
    repo.conn.executemany(
        "INSERT INTO raw_samples (ts, night_date, stage, heart_rate, controller_state, sample_ts)"
        " VALUES (?,?,?,?,?,?)",
        [((_start(k) + timedelta(seconds=30 * i + 15)).isoformat(), night, s, 58.0, "maintenance",
          (_start(k) + timedelta(seconds=30 * i + 15)).isoformat()) for i, s in enumerate(t)])
    repo.conn.commit()
    return night


def _build(repo):
    return wc.build(repo.conn, replay=None, openvitals=None, sleepecg=None)


def _conf(repo, night):
    return [r for r in repo.conn.execute(
        "SELECT stage, confidence, apple, eightsleep, fallback FROM consensus_hypnogram "
        "WHERE night_date = ?", (night,))]


def test_a_near_copy_of_apple_does_not_vote_where_apple_staged(repo):
    nights = [_night(repo, k) for k in range(3)]
    rep = _build(repo)
    gate = rep["gates"]["eightsleep"]
    assert gate["echoes_apple"] is True and gate["votes"] is False
    assert wc.ECHO_LEAVE < wc.ECHO_ENTER <= gate["kappa_vs_apple"] < 0.95   # voted before
    for stage, conf, apple, eight, fallback in _conf(repo, nights[0]):
        assert stage == apple and not fallback      # no dispute from a copy, nothing dropped
    agreed = [r[1] for r in _conf(repo, nights[0]) if r[2] == r[3] == "rem"]
    alone = [r[1] for r in _conf(repo, nights[0]) if r[2] == "rem" and r[3] != "rem"]
    assert agreed and alone and max(agreed) == pytest.approx(min(alone))   # agreeing adds nothing


def test_an_independent_rater_still_votes(repo):
    for k in range(3):
        _night(repo, k, eight_error=0.35)
    gate = _build(repo)["gates"]["eightsleep"]
    assert gate["echoes_apple"] is False and gate["votes"] is True


def test_the_echo_verdict_has_hysteresis(repo):
    rnd = random.Random(1)
    a = [rnd.choice(wc.CLASSES) for _ in range(2000)]
    b = [s if rnd.random() > 0.20 else rnd.choice(wc.CLASSES) for s in a]     # kappa about 0.75-0.8
    nights = [{"labels": {"apple": a, "eightsleep": b}}]
    k = wc._earned_gate(nights, "eightsleep")["kappa_vs_apple"]
    assert wc.ECHO_LEAVE < k < wc.ECHO_ENTER
    assert wc._earned_gate(nights, "eightsleep", was_echo=False)["echoes_apple"] is False
    assert wc._earned_gate(nights, "eightsleep", was_echo=True)["echoes_apple"] is True
    # no overlap to judge by: the earlier verdict stands
    assert wc._earned_gate([], "eightsleep", was_echo=True)["echoes_apple"] is True


def test_without_the_watch_the_pod_is_a_marked_weaker_fallback(repo):
    for k in range(3):
        _night(repo, k)
    night = _night(repo, 3, apple=False)
    rep = _build(repo)
    rows = _conf(repo, night)
    labelled = [r for r in rows if r[0] != "unknown"]
    assert len(labelled) >= 0.9 * N
    assert all(r[4] == 1 and r[1] <= wc.FALLBACK_CONF and r[0] == r[3] for r in labelled)
    entry = [e for e in rep["nights"] if e["night_date"] == night][0]
    assert entry["fallback"] is True and rep["n_fallback_nights"] == 1
    # never training truth, never a night towards the personal stager's gate or the calibration
    assert night not in wc.consensus_nights(repo.conn)
    assert wc.consensus_epochs(repo.conn, night) == []
    first = _start(3).timestamp()
    assert not [t for t in personal_stager.reference_labels(repo.conn) if t >= first - 3600]


def test_a_pod_only_night_counts_half_towards_trust(repo):
    wc.ensure_schema(repo.conn)
    def save(flags):
        wc._save_report(repo.conn, {"fitted_ts": "x", "nights": [
            {"night_date": f"2026-11-{i + 1:02d}", "fallback": f, "kappa": {"ours~consensus": 0.6}}
            for i, f in enumerate(flags)]})
    save([True, True, True])
    assert wc.staging_trust(repo.conn)["trusted"] is False
    save([False, False, True, True])
    assert wc.staging_trust(repo.conn)["trusted"] is True


def test_autosleep_totals_are_only_a_sanity_check(repo):
    a, b = _night(repo, 0), _night(repo, 1)
    before = _build(repo)
    assert before["autosleep_check"] == {"nights_checked": 0, "within_an_hour": 0}
    repo.conn.execute("CREATE TABLE autosleep_nights (night_date TEXT PRIMARY KEY, data TEXT,"
                      " received TEXT)")
    repo.conn.executemany("INSERT INTO autosleep_nights VALUES (?,?,'now')", [
        (a, json.dumps({"rings": {"Sleep": 3.8}})), (b, json.dumps({"rings": {"Sleep": 7.5}}))])
    repo.conn.commit()
    labels = [r[:2] for r in _conf(repo, a)]
    rep = _build(repo)
    assert rep["autosleep_check"] == {"nights_checked": 2, "within_an_hour": 1}
    assert [r[:2] for r in _conf(repo, a)] == labels          # no label moved
    assert wc.snapshot(repo.conn)["autosleep_check"] == rep["autosleep_check"]
