"""The nightly replay of the motion wake override (learning.motion_wake_tuning): adopt another
setting only on a clear held-out win, never at the cost of a marked awakening. Synthetic nights."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from sleepctl.learning import motion_wake_tuning as mt
from sleepctl.ml import personal_stager as ps
from sleepctl.storage.repository import Repository

T0 = datetime(2026, 11, 3, 23, 0, 0)


@pytest.fixture()
def repo(tmp_path):
    r = Repository(str(tmp_path / "t.db"))
    ps.ensure_schema(r.conn)
    r.conn.execute("CREATE TABLE IF NOT EXISTS actigraphy (ts TEXT, pim REAL)")
    r.conn.commit()
    return r


def _night(repo, n, *, false_bursts=True, epochs=480):
    """One night: a real awakening (hard movement, reference awake) every hour and, when
    ``false_bursts``, small turns in bed (PIM 7) that the reference scores asleep."""
    labels = {}
    base = T0 + timedelta(days=n)
    nd = base.date().isoformat()
    for i in range(epochs):
        t = base + timedelta(seconds=30 * i)
        real = i % 120 < 8
        turn = false_bursts and not real and i % 20 == 10
        pim = 60.0 if real else (7.0 if turn else 0.5)
        fired = pim >= 5.0
        ps.log_epoch(repo.conn, night_date=nd, now_unix=t.timestamp(), ts_local=t.isoformat(),
                     feats={}, sources={"openvitals": "awake" if real else "light"},
                     final_stage="awake" if fired else "light",
                     final_source="actigraphy_wake" if fired else "openvitals",
                     final_conf=0.5, estimator_ran=not fired)
        repo.conn.execute("INSERT INTO actigraphy (ts, pim) VALUES (?, ?)",
                          ((t + timedelta(seconds=25)).astimezone(timezone.utc).isoformat(), pim))
        labels[(t.timestamp() // 30) * 30] = "awake" if real else "light"
    repo.conn.commit()
    return labels


def _nights(repo, count, **kw):
    labels = {}
    for n in range(count):
        labels.update(_night(repo, n, **kw))
    return labels


def test_a_clear_held_out_win_is_adopted(repo):
    rep = mt.run(repo.conn, labels=_nights(repo, 7))
    assert rep["adopted"] is not None, rep["reason"]
    assert rep["adopted"]["enabled"] is False or rep["adopted"]["pim"] > 5.0
    assert mt.setting(repo.conn) == rep["adopted"]


def test_too_few_nights_keep_todays_behaviour(repo):
    assert mt.run(repo.conn, labels=_nights(repo, 4))["adopted"] is None
    assert mt.setting(repo.conn) == mt.DEFAULT


def test_nothing_to_gain_keeps_todays_behaviour(repo):
    assert mt.run(repo.conn, labels=_nights(repo, 7, false_bursts=False))["adopted"] is None


def test_losing_a_marked_awakening_is_never_adopted(repo):
    labels = _nights(repo, 7)
    for n in range(7):
        t = T0 + timedelta(days=n, seconds=30 * 50)        # a turn in bed the user marked
        repo.conn.execute(
            "INSERT INTO events (ts, category, severity, code, message, data) VALUES (?,?,?,?,?,?)",
            (t.isoformat(), "sensor", "info", "marker_vs_stage", "m",
             json.dumps({"stage_at_marker": "light", "kind": "watch_awake"})))
    repo.conn.commit()
    rep = mt.run(repo.conn, labels=labels)
    assert rep["adopted"] is None
    assert rep["candidates"]["motion>=5"]["marked_caught"] == 7


def test_the_published_report_is_aggregate_only(repo):
    mt.run(repo.conn, labels=_nights(repo, 6))
    snap = dict(mt.snapshot(repo.conn))
    snap.pop("computed")
    assert "2026-11" not in json.dumps(snap)


def test_the_adopted_setting_changes_only_the_label():
    from sleepctl.config import AppConfig
    from sleepctl.controller import state_estimator as se
    from sleepctl.models import SensorFrame

    cfg = AppConfig()
    f = SensorFrame(timestamp=T0, heart_rate=60.0)
    f.activity_units, f.activity_history = "counts", [(T0.timestamp(), 8.0)]
    assert se.estimate_sleep_stage(f, None, [], cfg)[2] == "actigraphy_wake"
    mt.apply(cfg.tunables, {"enabled": True, "pim": 10.0})
    got = se.estimate_sleep_stage(f, None, [], cfg)
    assert got is None or got[2] != "actigraphy_wake"
    assert se._actigraphy_wake(f, cfg) is True          # the wake detector's witness is untouched
