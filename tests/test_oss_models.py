"""Open-source model integration: SleepECG (live vote + morning rater), the Hannay body-clock
model, and DFA alpha1. The sidecar subprocess is faked except in the last test, which runs the
real worker when ``SLEEPCTL_OSS_PYTHON`` points at an environment with the packages."""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from sleepctl.ml import oss_sidecar as sc
from sleepctl.ml.sleep_staging.hrv_features import dfa_alpha1, nonlinear


# ------------------------------------------------------------------ DFA alpha1
def test_dfa_alpha1_matches_neurokit_reference():
    # reference values from neurokit2.fractal_dfa(x, scale=range(4, 17), overlap=False)
    rng = np.random.default_rng(3)
    white = 1000 + 50 * rng.standard_normal(300)
    ar = np.zeros(300)
    for i in range(1, 300):
        ar[i] = 0.95 * ar[i - 1] + rng.standard_normal()
    pink = 1000 + 20 * ar
    brown = 1000 + np.cumsum(rng.standard_normal(300))
    assert dfa_alpha1(list(white)) == pytest.approx(0.5162, abs=1e-3)
    assert dfa_alpha1(list(pink)) == pytest.approx(1.4168, abs=1e-3)
    assert dfa_alpha1(list(brown)) == pytest.approx(1.3811, abs=1e-3)


def test_dfa_alpha1_needs_enough_beats():
    assert dfa_alpha1([1000.0] * 20) is None
    feats = nonlinear([1000 + 30 * np.sin(i) for i in range(200)], sampen=False)
    assert "ibi_dfa_a1" in feats


def test_deep_call_needs_fractal_agreement():
    from sleepctl.controller import autonomic_rescoring as ar
    rng = np.random.default_rng(0)
    beats = []
    t = 0.0
    walk = 0.0
    for _ in range(400):                     # a random-walk tachogram: alpha1 well above 0.9
        walk += rng.standard_normal() * 4
        rr = 1000.0 + max(-150, min(150, walk))
        t += rr / 1000.0
        beats.append((t, rr))
    f = ar.epoch_hrv(beats, t)
    assert f is not None and f["dfa_a1"] is not None and f["dfa_a1"] > ar.DFA_DEEP_MAX


# ------------------------------------------------------------------ beats + blend
def test_beat_times_from_batches():
    out = sc.beat_times([(100.0, [1000, 1000, 1000]), (103.0, [1000, 1000, 1000]),
                         (50.0, [5000, 900])])        # 5000 ms dropped as an artefact
    assert out == [50.0, 98.0, 99.0, 100.0, 101.0, 102.0, 103.0]


def test_blend_splits_nrem_like_openvitals():
    post = sc.blend_with_openvitals([0.1, 0.6, 0.2, 0.1], ["awake", "light", "deep", "rem"],
                                    [0.0, 0.0, 1.0], ecg_weight=0.5)
    assert pytest.approx(sum(post.values())) == 1.0
    assert post["light"] == pytest.approx(0.5 * 0.6 + 0.5 * 0.75)
    assert post["deep"] == pytest.approx(0.5 * 0.2 + 0.5 * 0.25)
    assert post["awake"] == pytest.approx(0.05)


def test_live_sleepecg_runs_in_background(monkeypatch):
    calls = []

    def fake_stage(beats, age=None, gender=None, timeout=None):
        calls.append(len(beats))
        return {"start": beats[0], "epoch_s": 30.0,
                "probs": [[0.1, 0.1, 0.8]] * int((beats[-1] - beats[0]) // 30)}

    monkeypatch.setattr(sc, "sleepecg_stage", fake_stage)
    live = sc.LiveSleepECG()
    start = 1_000_000.0
    now = start + 3600.0

    def loader(lo, hi):
        return [(lo + 600.0 + k * 60.0, [1000.0] * 60) for k in range(int((hi - lo - 600) // 60))]

    assert live.predict(start, now, loader) is None        # first call only starts the run
    for _ in range(100):
        if calls and not live._running:
            break
        time.sleep(0.02)
    got = live.predict(start, now + 10, loader)
    assert got is not None and got[0] == "nrem" and got[1] == pytest.approx(0.8)
    assert len(calls) == 1                                  # not re-run within RERUN_S
    assert live.predict(start + 5, now + 20, loader) is None  # a new night forgets the old answer


def test_estimator_blends_when_both_answer(monkeypatch):
    from sleepctl.config import AppConfig
    from sleepctl.controller import state_estimator as se
    from sleepctl.models import SleepStage

    class OV:
        def predict(self, hr, start, now):
            return ("light", 0.5, [0.05, 0.5, 0.4, 0.05])

    class ECG:
        def predict(self, start, now, loader, age=None, gender=None):
            return ("nrem", 0.9, [0.05, 0.05, 0.9])

    monkeypatch.setattr(se, "live_openvitals", lambda: OV())
    monkeypatch.setattr(sc, "live_sleepecg", lambda: ECG())
    import sleepctl.ml.openvitals.live as ovl
    monkeypatch.setattr(ovl, "_classes", lambda: ["awake", "light", "deep", "rem"])
    cfg = AppConfig()
    frame = SimpleNamespace(hr_night=[(1.0, 60.0)], night_start_unix=0.0,
                            timestamp=datetime(2026, 12, 14, 2, 0), rr_loader=lambda a, b: [])
    stage, conf, src = se._openvitals_estimate(frame, cfg)
    assert src == "openvitals+sleepecg" and stage is SleepStage.LIGHT
    frame.rr_loader = None
    assert se._openvitals_estimate(frame, cfg)[2] == "openvitals"


def test_sleepecg_alone_never_claims_deep(monkeypatch):
    from sleepctl.config import AppConfig
    from sleepctl.controller import state_estimator as se
    from sleepctl.models import SleepStage

    class OV:
        def predict(self, hr, start, now):
            return None

    class ECG:
        def predict(self, start, now, loader, age=None, gender=None):
            return ("nrem", 0.95, [0.0, 0.05, 0.95])

    monkeypatch.setattr(se, "live_openvitals", lambda: OV())
    monkeypatch.setattr(sc, "live_sleepecg", lambda: ECG())
    frame = SimpleNamespace(hr_night=[(1.0, 60.0)], night_start_unix=0.0,
                            timestamp=datetime(2026, 12, 14, 2, 0), rr_loader=lambda a, b: [])
    stage, conf, src = se._openvitals_estimate(frame, AppConfig())
    assert (stage, src) == (SleepStage.LIGHT, "sleepecg") and conf <= 0.7


def test_no_sidecar_means_no_change(monkeypatch):
    monkeypatch.setenv("SLEEPCTL_OSS_PYTHON", "/nonexistent/python")
    sc._avail["at"] = 0.0
    assert sc.available(force=True) is False
    assert sc.live_sleepecg() is None
    from sleepctl.learning.wearable_consensus import make_sleepecg_rater
    assert make_sleepecg_rater() is None


# ------------------------------------------------------------------ body clock
def _db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
                 "received TEXT, PRIMARY KEY (ts, metric))")
    conn.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT, "
                 "received TEXT)")
    return conn


def _nights(now, n=14, bed_h=23.5, wake_h=7.5):
    out = []
    for d in range(n, 0, -1):
        day = (now - timedelta(days=d)).replace(hour=0, minute=0, second=0, microsecond=0)
        b = day + timedelta(hours=bed_h)
        w = day + timedelta(days=1, hours=wake_h)
        out.append(SimpleNamespace(bedtime=b, wake_time=w))
    return out


def test_light_history_is_dark_while_asleep_and_bright_outdoors():
    from sleepctl.learning import circadian_model as cm
    conn = _db()
    now = datetime(2026, 12, 14, 15, 0)
    noon = now.replace(hour=12) - timedelta(days=2)
    conn.execute("INSERT INTO apple_health VALUES (?,?,?,?,?)",
                 (noon.astimezone().isoformat(), "time_in_daylight", 30.0, None, "x"))
    light = cm.build_light(conn, _nights(now), now)
    assert light is not None and light["days_with_sleep"] >= 13
    start = light["start"]
    i_sleep = int(((now - timedelta(days=3)).replace(hour=3) - start).total_seconds() // 600)
    i_noon = int((noon - start).total_seconds() // 600)
    assert light["lux"][i_sleep] == 0.0
    assert light["lux"][i_noon] == pytest.approx(cm.INDOOR_DAY_LUX + cm.DAYLIGHT_LUX)
    assert light["lux"][i_noon + 3] == pytest.approx(cm.INDOOR_DAY_LUX)   # 30 min = 3 bins


def test_model_run_learns_personal_gap_and_natural_wake():
    from sleepctl.learning import circadian_model as cm
    conn = _db()
    now = datetime(2026, 12, 14, 15, 0)

    class FakeSidecar:
        @staticmethod
        def circadian_phase(hours, lux, start_clock_h=0.0):
            # CBTmin every day at 04:30, DLMO at 21:00 (hours from the series' midnight)
            days = int(hours[-1] // 24) + 1
            return {"ok": True, "model": "Hannay19TP",
                    "cbtmin_h": [d * 24 + 4.5 for d in range(days) if d * 24 + 4.5 <= hours[-1]],
                    "dlmo_h": [d * 24 + 21.0 for d in range(days) if d * 24 + 21.0 <= hours[-1]]}

    row = cm.run(conn, _nights(now, wake_h=7.0), now, sidecar=FakeSidecar)
    assert row["cbtmin_clock"] == "04:30" and row["dlmo_clock"] == "21:00"
    assert row["gap_h"] == pytest.approx(2.5)
    assert row["natural_wake_clock"] == "07:00"
    assert cm.natural_wake_min_of_day(conn, now) == 7 * 60
    assert cm.natural_wake_min_of_day(conn, now + timedelta(days=3)) is None   # stale


def test_too_little_history_runs_nothing():
    from sleepctl.learning import circadian_model as cm
    conn = _db()
    now = datetime(2026, 12, 14, 15, 0)
    assert cm.run(conn, _nights(now, n=3), now, sidecar=None) is None


# ------------------------------------------------------------------ the real worker
@pytest.mark.skipif(not os.environ.get("SLEEPCTL_OSS_PYTHON"),
                    reason="no sidecar environment (set SLEEPCTL_OSS_PYTHON)")
def test_real_worker_end_to_end():
    sc._avail["at"] = 0.0
    assert sc.available(force=True)
    rng = np.random.default_rng(1)
    rr = 1.0 + 0.05 * np.sin(np.arange(3 * 3600) * 2 * np.pi / 4) + 0.02 * rng.standard_normal(3 * 3600)
    beats = list(1_800_000_000.0 + np.cumsum(rr))
    out = sc.sleepecg_stage(beats)
    assert out and len(out["probs"]) > 300
    p = next(x for x in out["probs"] if x)
    assert len(p) == 3 and sum(p) == pytest.approx(1.0, abs=1e-3)
    hours = [i / 6 for i in range(10 * 24 * 6)]
    lux = [0.0 if (h % 24 >= 23.5 or h % 24 < 7.5) else 250.0 for h in hours]
    res = sc.circadian_phase(hours, lux, 0.0)
    assert res and res["cbtmin_h"]
    assert 2.0 <= res["cbtmin_h"][-1] % 24 <= 6.5
