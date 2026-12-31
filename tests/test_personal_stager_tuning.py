"""How the personal stager is fitted and read, chosen on held-out nights; the nights without a
heart rate; the nights without the Watch. Synthetic nights only."""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")

from sleepctl.config import AppConfig
from sleepctl.controller.controller import SleepController
from sleepctl.controller.state_machine import ControllerState
from sleepctl.learning import live_sources, wearable_consensus as wc
from sleepctl.ml import bed_stager, personal_stager as ps
from sleepctl.models import SensorFrame, SleepStage
from sleepctl.storage.repository import Repository

F = {n: i for i, n in enumerate(ps.FEATURE_NAMES)}
BASE = datetime(2026, 10, 1, 23, 0).timestamp()
RESP = {"awake": 18.0, "light": 14.0, "deep": 12.0, "rem": 16.0}
HR = {"awake": 70.0, "light": 60.0, "deep": 54.0, "rem": 64.0}
NEXT = {"awake": ["light"], "light": ["deep", "rem", "awake"], "deep": ["light"], "rem": ["light"]}


@pytest.fixture(autouse=True)
def _clean():
    ps.set_live_model(None)
    yield
    ps.set_live_model(None)


def night(j, rnd, *, noise=4.0, resp=0.5, n=400, bout=1.0):
    """One night of long bouts, mostly light, read through noisy features."""
    seq, cur = [], "light"
    while len(seq) < n:
        seq += [cur] * int(bout * rnd.randint(*((40, 90) if cur == "light" else (15, 40))))
        cur = rnd.choice(NEXT[cur])
    X = np.full((n, len(ps.FEATURE_NAMES)), np.nan)
    for i, s in enumerate(seq[:n]):
        X[i, F["hr_mean_5m"]] = HR[s] + rnd.gauss(0, noise)
        X[i, F["resp_rate_frame"]] = RESP[s] + rnd.gauss(0, resp * 4)
        X[i, F["mins_since_onset"]] = i / 2.0
        X[i, F["caffeine"]] = float(j % 2)
    return {"night_date": f"n{j:02d}", "X": X, "y": np.array([ps.CLASSES.index(s) for s in seq[:n]]),
            "t": BASE + j * 86400.0 + 30.0 * np.arange(n), "live": ["light"] * n}


def nights(k, seed=1, **kw):
    rnd = random.Random(seed)
    return [night(j, rnd, **kw) for j in range(k)]


def test_smoothing_is_adopted_when_it_wins_and_not_on_few_nights():
    ns = nights(9)
    got = ps.tune(ns)
    assert got["adopted"], got
    assert got["config"]["smooth"] and got["gain"] >= ps.TUNE_MIN_GAIN and got["wins"] > 4
    assert ps.tune(ns[:5])["config"] == ps.BASE_CONFIG


def test_nothing_changes_when_the_features_say_nothing():
    rnd = random.Random(5)
    ns = nights(9)
    for n in ns:
        n["X"][:, [F["hr_mean_5m"], F["resp_rate_frame"]]] = np.array(
            [[rnd.gauss(60, 5), rnd.gauss(14, 2)] for _ in n["y"]])
    assert ps.tune(ns)["config"] == ps.BASE_CONFIG


def test_the_filter_answers_the_same_live_and_replayed():
    n = nights(1)[0]
    sm = {"trans": ps.transitions([n]), "beta": 0.3}
    P = np.abs(np.random.default_rng(1).normal(size=(60, 4)))
    P /= P.sum(axis=1, keepdims=True)
    once = ps._smoothed(P, n["t"][:60], sm)
    f = ps.StageFilter(sm)
    for t, p, want in zip(n["t"], P, once):
        f.step(t + 3, p[::-1])                              # an earlier tick in the same epoch
        assert np.allclose(f.step(t + 20, p), want)         # is replaced, not counted twice
    assert np.allclose(f.step(n["t"][59] + 3600, P[0]), P[0])       # an hour's gap: starts afresh
    assert np.allclose(f.step(n["t"][0], P[1]), P[1])               # a clock set back: likewise


def test_the_filter_survives_a_reload_of_the_same_model_only():
    m = ps._fit_on(nights(2), ps.FEATURE_NAMES)
    m["smooth"] = {"trans": ps.transitions(nights(2)), "beta": 0.3}
    ps.set_live_model(dict(m))
    first = ps._LIVE_FILTER
    ps.set_live_model(dict(m))
    assert ps._LIVE_FILTER is first
    ps.set_live_model({**m, "smooth": {**m["smooth"], "beta": 0.7}})
    assert ps._LIVE_FILTER is not first


def test_breathing_stages_a_night_without_a_heart_rate():
    q = ps.quiet_model(nights(9))
    assert q["enabled"] and q["kappa"] > q["kappa_clock"] + ps.QUIET_MIN_GAIN, q
    assert not any(ps.FEATURE_GROUP[n] in ("hr", "hrv", "pod", "bed") for n in q["model"]["names"])
    dull = nights(9)
    for n in dull:
        n["X"][:, F["resp_rate_frame"]] = 14.0
    assert not ps.quiet_model(dull)["enabled"]


@pytest.mark.parametrize("on", [True, False])
def test_live_it_labels_the_night_but_never_steers(on):
    q = ps.quiet_model(nights(9))
    ps.set_live_model({**ps._fit_on(nights(2), ps.FEATURE_NAMES), "enabled": True,
                       "quiet": {"enabled": on, "model": q["model"]}})
    c = SleepController(AppConfig())
    now = datetime(2026, 11, 4, 2, 0)
    c._sleep_onset_time = now - timedelta(hours=2)
    c.sm.state = ControllerState.MAINTENANCE
    f = SensorFrame(timestamp=now, stage=SleepStage.UNKNOWN, heart_rate=None, presence=True,
                    movement=0.0, respiratory_rate=12.0)
    ps.compute_epoch(f, minutes_since_onset=120.0)
    assert not ps.has_core_signal(f.stage_features)
    assert c._fill_weak_stage(f, now, c.config if hasattr(c, "config") else AppConfig())
    assert (f.stage_source == "quiet") is on
    if on:
        assert f.stage is SleepStage.DEEP                    # slow, steady breathing
    assert f.stage_weak and f.stage_confidence <= 0.35
    assert c._weak_masked(f).stage is SleepStage.UNKNOWN     # the bed never acts on it


# ------------------------------------------------------------------ the bed's own record
PHYS = {"awake": (70, 25, 18, 3), "light": (60, 45, 14, 0), "deep": (54, 65, 12, 0), "rem": (64, 30, 16, 0)}


def _bed_night(j, rnd, *, useful=True):
    """A night's labels every 30 s, and the bed's five-minute means of what went with them."""
    n = night(j, rnd, n=840, bout=2.0)         # deep and REM run 15 to 40 min
    lab = {float(t): ps.CLASSES[int(y)] for t, y in zip(n["t"], n["y"])}
    ts, series = sorted(lab), {"hr": [], "hrv": [], "rr": [], "tnt": []}
    for k in range(10, 841, 10):
        got = [PHYS[lab[t] if useful else "light"] for t in ts[k - 10:k]]
        for i, key in enumerate(series):
            series[key].append((ts[0] + 30.0 * k, sum(g[i] for g in got) / 10 + rnd.gauss(0, (2, 6, .7, .3)[i])))
    return {"night_date": n["night_date"], "series": series, "labels": lab, "n": n}


def _bed_nights(k, **kw):
    rnd = random.Random(4)
    return [_bed_night(j, rnd, **kw) for j in range(k)]


def test_the_bed_is_read_at_its_own_time_and_carried_to_now():
    ns = _bed_nights(9)
    ages = {n["night_date"]: [(t, 7.0) for t in sorted(n["labels"])] for n in ns}
    got = bed_stager.held_out(ns, ages)
    # These stages last 15 to 40 min: KNOWING the stage nine minutes ago scores only 0.58 now.
    assert got["nights"] == 9 and got["kappa_on_time"] > 0.6, {k: v for k, v in got.items() if k != "answers"}
    assert 0.25 < got["kappa"] < 0.58
    late = bed_stager.held_out(ns, {k: [(t, 30.0) for t, _ in v] for k, v in ages.items()})
    assert late["kappa"] < got["kappa"] and late["age_min"] > 29
    assert bed_stager.held_out(_bed_nights(9, useful=False), ages)["kappa"] < 0.1


def test_nothing_that_had_not_arrived_is_used():
    ns = _bed_nights(6)
    m = bed_stager.fit(ns[:5])
    s = ns[5]["series"]
    now = s["hr"][40][0] + 400.0
    seen = {k: [p for p in v if p[0] <= now] for k, v in s.items()}
    assert bed_stager.answer(m, s, now) == bed_stager.answer(m, seen, now)
    p = bed_stager.answer(m, seen, now + 1800)
    assert abs(sum(p.values()) - 1) < 1e-6
    assert max(p.values()) < max(bed_stager.answer(m, seen, now).values())   # surer when fresher
    assert bed_stager.answer(m, seen, now + 2 * 3600) is None                 # a closed session
    for bad in ({}, {"hr": []}, {"hr": [(None, 60), (now, float("nan"))]}, {"hr": [(now, 60)]}):
        got = bed_stager.answer(m, bad, now)
        assert got is None or abs(sum(got.values()) - 1) < 1e-6


def test_the_live_answer_is_the_replayed_one():
    ns = _bed_nights(6)
    m = bed_stager.fit(ns[:5])
    ps.set_live_model({**ps._fit_on(nights(2), ps.FEATURE_NAMES), "bed": m})
    s, now = ns[5]["series"], ns[5]["series"]["hr"][50][0] + 420.0
    f = SensorFrame(timestamp=datetime.fromtimestamp(now), stage=SleepStage.UNKNOWN, presence=True)
    seen = {k: [p for p in v if p[0] <= now] for k, v in s.items()}
    f.stage_ctx = {"now_unix": now, "pod": {"phys": {"series": seen}}}
    feats, _ = ps.compute_epoch(f)
    want = bed_stager.answer(m, s, now)
    assert {c: feats[f"bed_p_{c}"] for c in ps.CLASSES} == {c: ps._r(v) for c, v in want.items()}


def _store(conn, b, *, apple=True):
    n = b["n"]
    for t, row, y in zip(n["t"], n["X"], n["y"]):
        feats = {k: (None if v != v else float(v)) for k, v in zip(ps.FEATURE_NAMES, row)}
        feats["pod_phys_age_min"] = 7.0
        s = ps.CLASSES[int(y)]
        ps.log_epoch(conn, night_date=n["night_date"], now_unix=t + 5, ts_local="x", feats=feats,
                     sources={"openvitals": "light"}, final_stage="light",
                     final_source="openvitals", final_conf=0.5, estimator_ran=True)
        conn.execute("INSERT INTO consensus_hypnogram (night_date, epoch_unix, epoch_ts, epoch_s, "
                     "stage, confidence, eightsleep, fallback) VALUES (?,?,?,?,?,?,?,?)",
                     (n["night_date"], t, "x", 30.0, s, 0.9 if apple else 0.6, s, int(not apple)))
    iso = lambda u: datetime.fromtimestamp(u, timezone.utc).isoformat()
    names = {"hr": "heartRate", "hrv": "rmssd", "rr": "respiratoryRate", "tnt": "tnt"}
    day = {"day": iso(n["t"][-1])[:10], "sessions": [{
        "ts": iso(n["t"][0]), "stages": [{"stage": "deep", "duration": 25200}],
        "timeseries": {names[k]: [[iso(t), v] for t, v in pts] for k, pts in b["series"].items()}}]}
    wc.store_eight_nights(conn, [day])
    conn.commit()


@pytest.mark.parametrize("useful", [True, False])
def test_the_bed_joins_the_model_only_when_it_helps(tmp_path, useful):
    conn = Repository(str(tmp_path / "p.db")).conn
    wc.ensure_schema(conn)
    ps.ensure_schema(conn)
    rnd = random.Random(4)
    ns = [_bed_night(j, rnd, useful=useful) for j in range(10)]
    for b in ns:                                             # a weak wrist, so there is room
        b["n"]["X"][:, F["hr_mean_5m"]] = [rnd.gauss(60, 5) for _ in b["n"]["y"]]
        b["n"]["X"][:, F["resp_rate_frame"]] = [rnd.gauss(14, 2) for _ in b["n"]["y"]]
    for b in ns[:9]:
        _store(conn, b)
    _store(conn, ns[9], apple=False)                         # no Watch: Eight Sleep's stages only
    st = ps.train(conn)
    rec = st["bed_record"]
    assert st["nights"] == 9 and rec["nights"] == 9, st      # its opinion teaches nothing
    assert rec["model_gain"]["used"] is useful, rec
    m = ps.refresh_live_model(conn)
    assert ("bed_p_deep" in m["names"]) is useful and m["bed"]
    assert ps.status(conn)["bed_record"]["kappa"] == rec["kappa"]


def test_the_scoreboard_says_whether_what_follows_the_model_helps():
    t0, rows, labels = BASE, {}, {}
    for i in range(400):
        t = t0 + 30.0 * i
        s = ps.CLASSES[(i // 40) % 4]
        labels[t] = s
        rows[t] = {"night_date": "a", "final_source": "personal", "final_stage": "light",
                   "personal_stage": s, "features": {}, "sources": {}}
    got = live_sources.build(None, labels=labels, rows=rows)["after_the_model"]
    assert got["kappa_model"] == 1.0 and got["kappa_final"] == 0.0 and got["gain"] == -1.0
