"""The personal stager and its train/serve parity log (sleepctl.ml.personal_stager).

All nights here are synthetic: no personal data, no real per-night numbers."""
from __future__ import annotations

import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")

from sleepctl.config import AppConfig
from sleepctl.controller import state_estimator as se
from sleepctl.learning import wearable_consensus as wc
from sleepctl.ml import personal_stager as ps
from sleepctl.models import SensorFrame, SleepStage
from sleepctl.storage.repository import Repository

T0 = datetime(2026, 11, 3, 23, 0, 0)          # naive local


@pytest.fixture()
def eastern(monkeypatch):
    if not hasattr(time, "tzset"):
        yield
        return
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture()
def repo(tmp_path, eastern):
    r = Repository(str(tmp_path / "p.db"))
    wc.ensure_schema(r.conn)
    r.conn.executescript(
        "CREATE TABLE IF NOT EXISTS health_sleep (start TEXT NOT NULL, end TEXT NOT NULL,"
        " stage TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', received TEXT NOT NULL,"
        " PRIMARY KEY (start, end, stage, source));")
    yield r
    ps.set_live_model(None)


@pytest.fixture(autouse=True)
def _no_live_model():
    ps.set_live_model(None)
    yield
    ps.set_live_model(None)


# ------------------------------------------------------------------ synthetic data
HR = {"awake": 70.0, "light": 60.0, "deep": 54.0, "rem": 64.0}
PIM = {"awake": 25.0, "light": 1.0, "deep": 0.3, "rem": 0.8}
RMSSD = {"awake": 25.0, "light": 45.0, "deep": 65.0, "rem": 30.0}


def _stage_seq(n, rnd):
    out, cur = [], "awake"
    while len(out) < n:
        out.extend([cur] * rnd.randint(8, 30))
        cur = rnd.choice([c for c in ps.CLASSES if c != cur])
    return out[:n]


def _write_night(conn, nd, start, n, rnd, *, separable=True, live_acc=0.55):
    """``n`` logged epochs + their consensus labels. ``separable``: the features carry the
    stage; else pure noise. The live chain's stage is right ``live_acc`` of the time."""
    truth = _stage_seq(n, rnd)
    cons = []
    for i, s in enumerate(truth):
        t = start + 30.0 * i
        if separable:
            f = {"hr_mean_5m": HR[s] + rnd.gauss(0, 2.0), "pim_sum_5m": PIM[s] + abs(rnd.gauss(0, 1.0)),
                 "rmssd_5m": RMSSD[s] + rnd.gauss(0, 5.0), "mins_since_start": 30.0 + i / 2.0}
        else:
            f = {"hr_mean_5m": 60 + rnd.gauss(0, 5), "pim_sum_5m": abs(rnd.gauss(0, 3)),
                 "rmssd_5m": 40 + rnd.gauss(0, 10), "mins_since_start": 30.0 + i / 2.0}
        feats = {k: ps._r(f.get(k)) for k in ps.FEATURE_NAMES}
        live = s if rnd.random() < live_acc else rnd.choice(ps.CLASSES)
        ps.log_epoch(conn, night_date=nd, now_unix=t + 12.0, ts_local="x", feats=feats,
                     sources={}, final_stage=live, final_source="openvitals", final_conf=0.6,
                     estimator_ran=True)
        cons.append((nd, t, "x", 30.0, s, 0.9))
    conn.executemany("INSERT INTO consensus_hypnogram (night_date, epoch_unix, epoch_ts, epoch_s, "
                     "stage, confidence) VALUES (?,?,?,?,?,?)", cons)
    conn.commit()
    return truth


def _nights(conn, k, *, separable=True, n=160, live_acc=0.55, seed=7):
    rnd = random.Random(seed)
    base = datetime(2026, 10, 1, 23, 0, tzinfo=timezone.utc).timestamp()
    for j in range(k):
        _write_night(conn, f"2026-10-{j + 1:02d}", base + j * 86400.0, n, rnd,
                     separable=separable, live_acc=live_acc)


def _frame(now: datetime, hr=56.0, rnd=None):
    rnd = rnd or random.Random(1)
    f = SensorFrame(timestamp=now, stage=SleepStage.UNKNOWN, heart_rate=hr, movement=0.01,
                    presence=None)
    t = now.timestamp()
    f.hr_history = [(t - 2 * k, hr + rnd.gauss(0, 1.0)) for k in range(900, -1, -1)]
    f.rr_history = [(t - 0.95 * k, 1000.0 + 40 * np.sin(k / 4.0) + rnd.gauss(0, 15))
                    for k in range(400, -1, -1)]
    f.stage_ctx = {"now_unix": t, "breathing": {"rate_bpm": 14.0, "cv": 0.08, "t": t - 20,
                                                "quality": 0.9, "source": "wrist_acc_lf"},
                   "events": [{"ts": now - timedelta(seconds=40), "kind": "snore", "value": None}],
                   "acti": [(t - 2 * k, 0.4, 3, 0.01, 0.01, 0.05, 0, 0) for k in range(300)],
                   "context": {"caffeine": False, "alcohol": True},
                   "circadian": {"cbtmin_clock": "04:30", "dlmo_clock": "21:00"}}
    return f


def _toy_model():
    """A model fitted on 'hr_mean_5m decides the stage' (synthetic)."""
    rnd = random.Random(3)
    X, y = [], []
    for _ in range(800):
        s = rnd.choice(ps.CLASSES)
        row = [np.nan] * len(ps.FEATURE_NAMES)
        row[ps.FEATURE_NAMES.index("hr_mean_5m")] = HR[s] + rnd.gauss(0, 1.5)
        X.append(row)
        y.append(ps.CLASSES.index(s))
    return ps.fit_model(np.array(X, dtype=float), np.array(y), ps.FEATURE_NAMES)


# ------------------------------------------------------------------ the log
def test_the_feature_log_round_trips_exactly(repo):
    now = T0 + timedelta(hours=2)
    f = _frame(now)
    feats, sources = ps.compute_epoch(f, 60.0, [], AppConfig.default(), minutes_since_start=120,
                                      minutes_since_onset=100, planned_night_min=480)
    assert list(feats) == ps.FEATURE_NAMES
    # the signals that were supplied are present, the absent ones are None (not crashes)
    for k in ("hr_mean_5m", "rmssd_5m", "lf_hf_log_5m", "pim_sum_5m", "br_cv", "snore_2m",
              "ev_snore", "ev_breath_regular", "alcohol", "circ_h_from_cbtmin", "hour_sin"):
        assert feats[k] is not None, k
    assert feats["pod_hr"] is None and feats["ah_spo2"] is None
    assert f.stage_features is feats
    ps.log_epoch(repo.conn, night_date="2026-11-03", now_unix=now.timestamp(), ts_local="x",
                 feats=feats, sources=sources, final_stage="light", final_source="openvitals",
                 final_conf=0.6, estimator_ran=True)
    rows = ps.logged_epochs(repo.conn, night_date="2026-11-03")
    assert len(rows) == 1
    (t, row), = rows.items()
    assert t == (now.timestamp() // 30) * 30
    assert row["features"] == feats            # bit-identical, None included
    assert row["final_stage"] == "light" and row["estimator_ran"]


def test_a_tick_in_the_same_epoch_replaces_its_row(repo):
    feats = {k: None for k in ps.FEATURE_NAMES}
    for s in (3.0, 15.0):
        ps.log_epoch(repo.conn, night_date="n", now_unix=1_800_000_010.0 + s, ts_local="x",
                     feats=feats, sources={}, final_stage="deep", final_source="x",
                     final_conf=None, estimator_ran=False)
    assert repo.conn.execute("SELECT COUNT(*) FROM stage_features").fetchone()[0] == 1


def test_replaying_logged_features_reproduces_the_live_stage_exactly(repo):
    model = _toy_model()
    model["enabled"] = True
    ps.set_live_model(model)
    cfg = AppConfig.default()
    lg = ps.EpochLogger()
    lg._cache["model"] = (time.monotonic(), True)        # keep the injected model
    live = []
    for k, hr in enumerate((71.0, 59.5, 53.5, 64.5, 60.0)):
        now = T0 + timedelta(hours=1, minutes=k)
        f = _frame(now, hr=hr, rnd=random.Random(k))
        est = se.estimate_sleep_stage(f, 60.0, [], cfg, minutes_since_start=60 + k,
                                      minutes_since_onset=40 + k)
        assert est is not None and est[2] == "personal"
        assert est[1] <= cfg.tunables.est_model_conf_cap
        # what the controller does with it, then the daemon's log
        f.stage, f.stage_confidence, f.stage_source = est
        lg.after_decide(repo.conn, f, now, night_date="2026-11-03", cfg=cfg)
        live.append((now, est, f.personal_est[2]))
    rows = ps.logged_epochs(repo.conn, night_date="2026-11-03")
    assert len(rows) == len(live)
    for now, est, probs in live:
        row = rows[(now.timestamp() // 30) * 30]
        again = ps.predict_proba(row["features"], model)
        assert again == probs                              # exact, not approximately
        assert ps.decide(again) == est[0].value == row["personal_stage"] == row["final_stage"]
        assert row["personal_live"] and row["estimator_ran"]
    # and the consensus replay over the log says the same
    times = sorted(rows)
    rep = wc.make_logged_replay(lambda x: ps.predict_proba(x, model))(repo.conn, times)
    assert rep == [rows[t]["final_stage"] for t in times]
    assert wc.make_logged_replay()(repo.conn, times) == rep


def test_a_shadow_model_never_answers_live_but_is_logged(repo):
    model = _toy_model()
    model["enabled"] = False
    ps.set_live_model(model)
    cfg = AppConfig.default()
    now = T0 + timedelta(hours=1)
    f = _frame(now, hr=71.0)
    est = se.estimate_sleep_stage(f, 60.0, [], cfg, minutes_since_start=60, minutes_since_onset=40)
    assert est is None or est[2] != "personal"
    assert f.stage_features is not None
    lg = ps.EpochLogger()
    lg._cache["model"] = (time.monotonic(), True)
    lg.after_decide(repo.conn, f, now, night_date="n", cfg=cfg)
    row = next(iter(ps.logged_epochs(repo.conn).values()))
    assert row["personal_stage"] == "awake" and not row["personal_live"]


def test_the_kill_switch_keeps_the_live_chain(repo):
    model = _toy_model()
    model["enabled"] = True
    ps.set_live_model(model)
    cfg = AppConfig.default()
    cfg.tunables.personal_stager_live = False
    f = _frame(T0 + timedelta(hours=1), hr=71.0)
    est = se.estimate_sleep_stage(f, 60.0, [], cfg, minutes_since_start=60, minutes_since_onset=40)
    assert est is None or est[2] != "personal"


# ------------------------------------------------------------------ training + gate
def test_it_learns_a_separable_problem_and_the_gate_enables_it(repo):
    _nights(repo.conn, 9, separable=True)
    st = ps.train(repo.conn)
    assert st["nights"] == 9 and st["enabled"] is True, st
    assert st["held_out"]["gain"] >= ps.GATE_MIN_GAIN
    assert st["held_out"]["kappa_personal"] > 0.8
    assert st["reason"].startswith("enabled")
    # the daemon picks it up, and it answers live
    m = ps.refresh_live_model(repo.conn)
    assert m and m["enabled"]
    f = _frame(T0 + timedelta(hours=1), hr=54.0)
    est = se.estimate_sleep_stage(f, 60.0, [], AppConfig.default(), minutes_since_start=60,
                                  minutes_since_onset=40)
    assert est[2] == "personal"
    stat = ps.status(repo.conn)
    assert stat["enabled"] and stat["logged_nights"] == 9 and "per_night" not in stat


def test_noise_keeps_it_in_shadow(repo):
    _nights(repo.conn, 9, separable=False, live_acc=0.7)
    st = ps.train(repo.conn)
    assert st["nights"] == 9 and st["enabled"] is False
    assert st["reason"].startswith("shadow")
    ps.refresh_live_model(repo.conn)
    f = _frame(T0 + timedelta(hours=1), hr=54.0)
    est = se.estimate_sleep_stage(f, 60.0, [], AppConfig.default(), minutes_since_start=60,
                                  minutes_since_onset=40)
    assert est is None or est[2] != "personal"


def test_too_few_nights_stay_in_shadow_however_good(repo):
    _nights(repo.conn, 5, separable=True)
    st = ps.train(repo.conn)
    assert st["enabled"] is False and "needs 8" in st["reason"]


def test_missing_tables_do_not_crash(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "empty.db"))
    assert ps.logged_epochs(conn) == {}
    assert ps.reference_labels(conn) == {}
    st = ps.train(conn)
    assert st["enabled"] is False and st["nights"] == 0
    assert ps.status(conn)["enabled"] is False
    assert ps.refresh_live_model(conn) is None
    # the daemon's hooks on a bare database: context gathering and the row both fail soft
    lg = ps.EpochLogger()
    f = SensorFrame(timestamp=T0, stage=SleepStage.UNKNOWN, heart_rate=None)
    lg.before_decide(conn, f, T0, client=None, context=None, breathing=None, night_events=None)
    lg.after_decide(conn, f, T0, night_date="n", cfg=AppConfig.default())
    assert len(ps.logged_epochs(conn)) == 1
    # and the consensus replay over an empty log is "nothing", not an error
    assert wc.make_logged_replay()(conn, [T0.timestamp()]) is None


def test_a_broken_feature_pass_never_reaches_the_controller(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(ps, "compute_epoch", boom)
    f = _frame(T0 + timedelta(hours=1))
    est = se.estimate_sleep_stage(f, 60.0, [], AppConfig.default(), minutes_since_start=60,
                                  minutes_since_onset=40)
    assert est is not None and est[2] != "personal"


def test_every_signal_is_inventoried_and_labels_are_not_features():
    inv = {s["signal"]: s for s in ps.inventory()}
    assert inv["Apple's sleep stages"]["logged"] is False
    assert inv["Eight Sleep final hypnogram"]["logged"] is False
    assert inv["Eight Sleep stage (lagged, at arrival) + age"]["used_by_model"]
    assert sum(1 for s in inv.values() if s["used_by_model"]) >= 20
    assert len(set(ps.FEATURE_NAMES)) == len(ps.FEATURE_NAMES)
    assert all(ps.FEATURE_GROUP[n] for n in ps.FEATURE_NAMES)


def test_pruning_keeps_the_newest_nights(repo):
    feats = {k: None for k in ps.FEATURE_NAMES}
    for d in range(5):
        ps.log_epoch(repo.conn, night_date=f"2026-10-0{d + 1}", now_unix=1e9 + d * 86400,
                     ts_local="x", feats=feats, sources={}, final_stage=None, final_source=None,
                     final_conf=None, estimator_ran=False)
    assert ps.prune(repo.conn, keep_nights=3) == 2
    left = [r[0] for r in repo.conn.execute("SELECT night_date FROM stage_features")]
    assert sorted(left) == ["2026-10-03", "2026-10-04", "2026-10-05"]


# ------------------------------------------------------------------ the morning comparison
def test_the_consensus_replays_the_log_and_reports_the_personal_stager(repo):
    rnd = random.Random(11)
    n = 400
    truth = _stage_seq(n, rnd)
    names = {"light": "core", "deep": "deep", "rem": "rem", "awake": "awake"}
    rows, i = [], 0
    while i < n:
        j = i
        while j < n and truth[j] == truth[i]:
            j += 1
        a = (T0 + timedelta(seconds=30 * i)).astimezone(timezone.utc).isoformat()
        b = (T0 + timedelta(seconds=30 * j)).astimezone(timezone.utc).isoformat()
        rows.append((a, b, names[truth[i]], "Apple Watch", "now"))
        i = j
    repo.conn.executemany("INSERT INTO health_sleep VALUES (?,?,?,?,?)", rows)
    feats = {k: None for k in ps.FEATURE_NAMES}
    raw = []
    for i, s in enumerate(truth):
        tick = T0 + timedelta(seconds=30 * i + 15)
        ours = s if rnd.random() < 0.6 else rnd.choice(ps.CLASSES)
        raw.append((tick.isoformat(), "2026-11-03", ours, "maintenance", tick.isoformat()))
        ps.log_epoch(repo.conn, night_date="2026-11-03", now_unix=tick.timestamp(), ts_local="x",
                     feats=feats, sources={}, final_stage=ours, final_source="openvitals",
                     final_conf=0.6, estimator_ran=True, personal=(s, 0.8))
    repo.conn.executemany("INSERT INTO raw_samples (ts, night_date, stage, controller_state, "
                          "sample_ts) VALUES (?,?,?,?,?)", raw)
    repo.conn.commit()
    rep = wc.build(repo.conn, openvitals=None, sleepecg=None)
    pk = rep["pooled_kappa"]
    assert pk["ours~ours_replay"] == 1.0                     # the log IS what ran live
    assert pk["apple~personal"] == 1.0
    assert "ours~consensus" in pk                           # the old keys are all still there
    snap = wc.snapshot(repo.conn)
    assert "personal_stager" in snap and "per_night" not in snap["personal_stager"]
