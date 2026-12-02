"""OpenVitals as the live stager, its morning re-tuning, and the estimator routing."""
import json
import math
import sqlite3
from datetime import datetime, timedelta

import numpy as np
import pytest

from sleepctl.ml import openvitals as ov

pytestmark = pytest.mark.skipif(not ov.available(), reason="onnxruntime / model not available")


def _night_hr(hours=4.0, step=10.0, t0=1_764_640_000.0):
    """A synthetic night: HR drifting down with ~90-min oscillation and noise."""
    rng = np.random.default_rng(1)
    out, t = [], t0
    while t < t0 + hours * 3600:
        h = (t - t0) / 3600.0
        v = 62 - 4 * min(h, 2) + 3 * math.sin(2 * math.pi * h / 1.5) + rng.normal(0, 1.5)
        out.append((t, float(v)))
        t += step
    return out


def test_live_stager_needs_twenty_minutes_then_labels_the_newest_epoch():
    from sleepctl.ml.openvitals.live import LiveOpenVitals
    hr = _night_hr()
    t0 = hr[0][0]
    s = LiveOpenVitals()
    assert s.predict([x for x in hr if x[0] < t0 + 600], t0, t0 + 600) is None
    res = s.predict([x for x in hr if x[0] < t0 + 3600], t0, t0 + 3600)
    assert res is not None and res[0] in ("awake", "light", "deep", "rem")
    assert abs(sum(res[2]) - 1.0) < 1e-6
    # no heart rate near now -> no label
    assert LiveOpenVitals().predict([x for x in hr if x[0] < t0 + 3600], t0, t0 + 3 * 3600) is None


def test_offsets_shift_the_posterior():
    from sleepctl.ml.openvitals.live import apply_offsets
    p = apply_offsets([0.4, 0.3, 0.2, 0.1], {"awake": -3.0}, ["awake", "light", "deep", "rem"])
    assert p.argmax() == 1 and abs(p.sum() - 1) < 1e-9


def test_fit_offsets_recovers_a_bias():
    from sleepctl.ml.openvitals.live import fit_offsets
    rng = np.random.default_rng(0)
    classes = ["awake", "light", "deep", "rem"]
    y = list(rng.choice(classes, 400, p=[0.1, 0.5, 0.15, 0.25]))
    P = []
    for lab in y:
        p = np.full(4, 0.1)
        p[classes.index(lab)] = 0.5
        p[0] += 0.45                       # a model that over-calls wake
        P.append(p / p.sum())
    w = fit_offsets(P, y, classes)
    assert w["awake"] < 0


def test_calibration_is_provisional_then_validated(tmp_path):
    from sleepctl.learning import ov_calibration as oc
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE consensus_hypnogram (night_date TEXT, epoch_unix REAL, apple TEXT)")
    classes = ["awake", "light", "deep", "rem"]
    rng = np.random.default_rng(3)

    def add_night(nd, t0):
        labs = list(rng.choice(classes, 600, p=[0.1, 0.5, 0.15, 0.25]))
        for k, lab in enumerate(labs):
            conn.execute("INSERT INTO consensus_hypnogram VALUES (?,?,?)", (nd, t0 + 30 * k, lab))
        return {t0 + 30 * k: lab for k, lab in enumerate(labs)}

    truth = {}

    def fake_replay(hr, lo, hi):
        out = {}
        for t, lab in truth.items():
            if lo <= t <= hi:
                p = np.full(4, 0.1)
                p[classes.index(lab)] = 0.5
                p[0] += 0.45
                out[t] = list(p / p.sum())
        return out

    import sleepctl.learning.wearable_consensus as wc
    orig = wc.night_hr
    wc.night_hr = lambda c, lo, hi: [(lo + 30.0 * i, 60.0) for i in range(int((hi - lo) / 30))]
    try:
        truth.update(add_night("2026-12-01", 1_764_640_000.0))
        r1 = oc.calibrate(conn, replay=fake_replay, classes=classes)
        assert r1["mode"] == "provisional" and r1["offsets"]["awake"] < 0
        assert oc.active_offsets(conn) == r1["offsets"]
        for i, nd in enumerate(("2026-12-02", "2026-12-03")):
            truth.update(add_night(nd, 1_764_740_000.0 + i * 100_000))
        r3 = oc.calibrate(conn, replay=fake_replay, classes=classes)
        assert r3["mode"] == "validated" and r3["kappa_tuned"] > r3["kappa_raw"]
        assert "kappa_tuned" in oc.snapshot(conn)
        # a night with Apple Health's sparse heart rate is not used for tuning
        wc.night_hr = lambda c, lo, hi: [(lo + 300.0 * i, 60.0) for i in range(int((hi - lo) / 300))]
        conn.execute("DELETE FROM ov_replay")
        assert oc.calibrate(conn, replay=fake_replay, classes=classes)["mode"] == "none"
    finally:
        wc.night_hr = orig


def test_estimator_prefers_openvitals_when_the_night_is_attached():
    from sleepctl.config import AppConfig
    from sleepctl.controller.state_estimator import estimate_sleep_stage
    from sleepctl.models import SensorFrame
    hr = _night_hr()
    t0 = hr[0][0]
    now = t0 + 2 * 3600
    f = SensorFrame(timestamp=datetime.fromtimestamp(now), heart_rate=55.0, presence=True)
    f.hr_night = [x for x in hr if x[0] <= now]
    f.night_start_unix = t0
    est = estimate_sleep_stage(f, 55.0, [], AppConfig.default(), minutes_since_start=120,
                               minutes_since_onset=100)
    assert est is not None and est[2] == "openvitals"
    cfg = AppConfig.default()
    cfg.tunables.live_stager = "learned"
    est2 = estimate_sleep_stage(f, 55.0, [], cfg, minutes_since_start=120, minutes_since_onset=100)
    assert est2 is None or est2[2] != "openvitals"
