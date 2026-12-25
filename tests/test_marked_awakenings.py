"""Declared awakenings as wake truth: how they are scored, what the live label does at one, what
the personal stager learns from them, and the note / check-in times. All data is synthetic."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from sleepctl.learning import declared_awakenings as da
from sleepctl.learning import wake_truth as wt
from sleepctl.ml import personal_stager as ps
from sleepctl.storage.repository import Repository

T0 = datetime(2026, 11, 3, 23, 0, 0)


@pytest.fixture()
def repo(tmp_path):
    r = Repository(str(tmp_path / "m.db"))
    ps.ensure_schema(r.conn)
    return r


def _row(repo, t, stage, source="openvitals", feats=None):
    ps.log_epoch(repo.conn, night_date="2026-11-03", now_unix=t.timestamp(),
                 ts_local=t.isoformat(), feats=feats or {}, sources={}, final_stage=stage,
                 final_source=source, final_conf=0.6, estimator_ran=True)


def _marker(repo, t, stage, kind="shake", **extra):
    repo.conn.execute(
        "INSERT INTO events (ts, category, severity, code, message, data) VALUES (?,?,?,?,?,?)",
        (t.isoformat(), "sensor", "info", "marker_vs_stage", "m",
         json.dumps({"stage_at_marker": stage, "kind": kind, **extra})))
    repo.conn.commit()


def test_a_marker_is_scored_over_its_window_not_one_instant(repo):
    """The label at the instant of the tap is from before the box could react. An awake label a
    minute or two either side of the tap is a caught awakening."""
    for i in range(12):
        t = T0 + timedelta(minutes=30 * i)
        _row(repo, t - timedelta(seconds=30), "light")
        _row(repo, t + timedelta(seconds=90), "awake")
        _marker(repo, t, "light")
    p = wt.wake_truth_profile(repo)
    assert p["agreement"] == 1.0
    assert p["agreement_at_instant"] == 0.0
    assert p["by_kind"] == {"shake": 12}


def test_a_label_the_marker_itself_forced_is_not_credit(repo):
    for i in range(12):
        t = T0 + timedelta(minutes=30 * i)
        _row(repo, t - timedelta(seconds=30), "light")
        _row(repo, t + timedelta(seconds=30), "awake", "openvitals+marker")
        _marker(repo, t, "light")
    p = wt.wake_truth_profile(repo)
    assert p["agreement"] == 0.0 and p["bias"] == 1.6


def test_an_old_utc_stamped_marker_lands_in_local_time():
    assert wt.local_naive(T0.astimezone(timezone.utc).isoformat()) == T0


def test_the_latest_marker_is_found_for_the_live_label(repo):
    _marker(repo, T0, "light")
    _marker(repo, T0 + timedelta(minutes=1), "light", kind="review", declared_awake=False)
    assert wt.latest_awake_marker(repo.conn, T0 + timedelta(seconds=90)) == T0
    assert wt.latest_awake_marker(repo.conn, T0 + timedelta(minutes=30)) is None


def test_a_review_note_tag_does_not_swallow_the_time():
    got = da.declared_intervals("2026-12-03", ["[wake review 2026-12-03] woke 3:10"])
    assert [i["start"] for i in got] == ["2026-12-04T03:10:00"]


def test_marker_epochs_train_the_personal_stager_as_awake(repo):
    """A tap is wake truth: those epochs are labelled awake even where the reference said light
    or had nothing, and the forced live label is not used as the chain's answer."""
    labels = {}
    feats = {n: 1.0 for n in ps.FEATURE_NAMES}
    for i in range(200):
        t = T0 + timedelta(seconds=30 * i)
        forced = 100 <= i < 103
        _row(repo, t, "awake" if forced else "light",
             "openvitals+marker" if forced else "openvitals", feats)
        if not forced:
            labels[t.timestamp()] = "light"
    _marker(repo, T0 + timedelta(seconds=30 * 101), "light")
    [night] = ps.training_nights(repo.conn, labels)
    assert int((night["y"] == ps.CLASSES.index("awake")).sum()) >= 3
    assert night["live"].count(None) == 3


def test_a_checkin_count_is_weak_wake_truth_on_nights_with_no_tap(repo):
    """"How many times were you awake" places nothing in time: it is compared with the number of
    awake bouts the label had that night, at a quarter of a tap's weight."""
    from sleepctl.learning import felt
    repo.conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    for i in range(400):
        _row(repo, T0 + timedelta(seconds=30 * i), "awake" if 200 <= i < 204 else "light")
    felt.remember_extra(repo.conn, "2026-11-03", awakenings_felt=3)
    p = wt.wake_truth_profile(repo, min_markers=1)
    assert p["n_felt"] == 3 and p["agreement"] == pytest.approx(0.33, abs=0.01)
    _marker(repo, T0 + timedelta(seconds=30 * 201), "light")     # a tap speaks for that night
    assert wt.wake_truth_profile(repo, min_markers=1)["n_felt"] == 0
