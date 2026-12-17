"""Biomarker estimators against synthetic signals with a known answer (no personal data)."""

import math

import numpy as np
import pytest

from sleepctl.biomarkers import estimators as E
from sleepctl.biomarkers import baseline as B


def _beats_from_rr(rr, t0=1_700_000_000.0):
    t = t0
    out = []
    for v in rr:
        t += v / 1000.0
        out.append((t, float(v)))
    return out


def _pink(n, rng):
    """1/f ("pink") noise by spectral shaping of white noise."""
    w = rng.standard_normal(n)
    f = np.fft.rfftfreq(n)
    spec = np.fft.rfft(w)
    spec[1:] /= np.sqrt(f[1:])
    spec[0] = 0
    return np.fft.irfft(spec, n)


# ------------------------------------------------------------------------- artefact filter
def test_clean_runs_drops_out_of_range_and_jumps_and_splits_runs():
    rr = [1000.0] * 400 + [2500.0] + [1000.0] * 400 + [1300.0] + [1000.0] * 100
    runs, st = E.clean_runs(_beats_from_rr(rr))
    assert st["n_dropped"] == 2
    assert [len(r) for r in runs] == [400, 400]          # the 100-beat tail is < 5 min
    assert st["longest_run_s"] == pytest.approx(400.0)


def test_clean_runs_breaks_on_time_gap():
    a = _beats_from_rr([1000.0] * 350)
    b = _beats_from_rr([1000.0] * 350, t0=a[-1][0] + 60.0)    # a minute with no beats
    runs, _ = E.clean_runs(a + b)
    assert len(runs) == 2


def test_short_series_gives_no_run():
    runs, st = E.clean_runs(_beats_from_rr([1000.0] * 200))   # 200 s < 5 min
    assert runs == [] and st["longest_run_s"] == pytest.approx(200.0)


# ----------------------------------------------------------------- deceleration capacity
def test_dc_matches_hand_computed_value():
    # repeating ramp 1000, 1004, 1008, 1012: anchors at 1004/1008/1012 (each <= 5 % change)
    rr = [1000.0, 1004.0, 1008.0, 1012.0] * 200
    dc, n = E.deceleration_capacity([rr])
    # per anchor kind the windows are known; averaged over the three kinds (edge anchors aside):
    x0 = (1004 + 1008 + 1012) / 3
    x1 = (1008 + 1012 + 1000) / 3
    xm1 = (1000 + 1004 + 1008) / 3
    xm2 = (1012 + 1000 + 1004) / 3
    assert dc == pytest.approx((x0 + x1 - xm1 - xm2) / 4.0, abs=0.01)
    assert n > 500


def test_dc_grows_with_vagal_modulation_amplitude():
    rng = np.random.default_rng(1)
    t = np.arange(3000)
    small = 1000 + 5 * np.sin(2 * np.pi * t / 4.5) + rng.normal(0, 1, t.size)
    large = 1000 + 25 * np.sin(2 * np.pi * t / 4.5) + rng.normal(0, 1, t.size)
    dc_s, _ = E.deceleration_capacity([small], max_change=0.2)
    dc_l, _ = E.deceleration_capacity([large], max_change=0.2)
    assert dc_l > dc_s > 0


def test_dc_none_without_decelerations():
    assert E.deceleration_capacity([[1000.0] * 50]) == (None, 0)


# ----------------------------------------------------------------------------- fragmentation
def test_fragmentation_alternating_series_is_maximal():
    rr = [1000.0, 1040.0] * 300
    f = E.fragmentation([rr])
    assert f["pip"] > 99.0 and f["pas"] == pytest.approx(100.0)
    assert f["pss"] == pytest.approx(100.0) and f["ials"] == pytest.approx(1.0)


def test_fragmentation_smooth_oscillation_is_low():
    t = np.arange(600)
    rr = 1000 + 50 * np.sin(2 * np.pi * t / 20.0)          # long monotone stretches
    f = E.fragmentation([rr])
    assert f["pip"] < 15.0 and f["pas"] == 0.0 and f["ials"] < 0.15


def test_fragmentation_needs_data():
    assert E.fragmentation([[1000.0, 1010.0, 1005.0]]) is None


# ------------------------------------------------------------------------------- DFA alpha1
def test_dfa_alpha1_white_noise_is_half():
    rng = np.random.default_rng(7)
    vals = [E.dfa_alpha1(1000 + 30 * rng.standard_normal(3000)) for _ in range(5)]
    assert np.mean(vals) == pytest.approx(0.5, abs=0.1)


def test_dfa_alpha1_pink_noise_is_one():
    rng = np.random.default_rng(11)
    vals = [E.dfa_alpha1(1000 + 30 * _pink(4096, rng) / 1.0) for _ in range(5)]
    assert np.mean(vals) == pytest.approx(1.0, abs=0.15)


def test_dfa_alpha1_brownian_is_above_one():
    rng = np.random.default_rng(3)
    walk = 1000 + np.cumsum(rng.standard_normal(3000))
    assert E.dfa_alpha1(walk) > 1.3


def test_dfa_needs_100_beats():
    assert E.dfa_alpha1([1000.0] * 50) is None


# -------------------------------------------------------------- cardiopulmonary coupling
def _rr_driven(mod_fn, seconds=1200.0, t0=1_700_000_000.0, noise=2.0, seed=0):
    rng = np.random.default_rng(seed)
    t, out = t0, []
    while t < t0 + seconds:
        rr = 1000.0 + mod_fn(t - t0) + rng.normal(0, noise)
        t += rr / 1000.0
        out.append((t, rr))
    return out


def _resp(fn, seconds=1200.0, t0=1_700_000_000.0, fs=5.0, noise=0.1, seed=1):
    rng = np.random.default_rng(seed)
    ts = t0 + np.arange(0, seconds, 1.0 / fs)
    return [(float(t), float(fn(t - t0) + rng.normal(0, noise))) for t in ts]


def test_cpc_high_frequency_coupling_when_rr_follows_breathing():
    f = 0.25
    beats = _rr_driven(lambda s: 40 * math.sin(2 * math.pi * f * s))
    resp = _resp(lambda s: math.sin(2 * math.pi * f * s))
    wins = E.cpc_windows(beats, resp)
    assert len(wins) >= 6
    assert E.hfc_fraction(wins) >= 0.9


def test_cpc_low_frequency_coupling_when_coupled_slowly():
    beats = _rr_driven(lambda s: 40 * math.sin(2 * math.pi * 0.04 * s))
    resp = _resp(lambda s: math.sin(2 * math.pi * 0.25 * s) + 1.5 * math.sin(2 * math.pi * 0.04 * s))
    wins = E.cpc_windows(beats, resp)
    assert wins and E.hfc_fraction(wins) <= 0.1


def test_cpc_needs_overlap():
    beats = _rr_driven(lambda s: 0.0, seconds=200)
    resp = _resp(lambda s: 0.0, seconds=200)
    assert E.cpc_windows(beats, resp) == []


# ------------------------------------------------------------------ sleep regularity index
def test_sri_identical_schedules_is_100():
    day = [1] * 480 + [0] * 960
    sri, pairs = E.sleep_regularity_index([day] * 7)
    assert sri == pytest.approx(100.0) and pairs == 6


def test_sri_shifted_schedules_are_lower_and_missing_days_skip_pairs():
    a = [1] * 480 + [0] * 960
    b = [0] * 240 + [1] * 480 + [0] * 720           # 4 h later
    sri, pairs = E.sleep_regularity_index([a, b, a, None, a])
    assert pairs == 2
    assert sri == pytest.approx(-100 + 200 * (1440 - 480) / 1440)
    assert E.sleep_regularity_index([a, None, a]) == (None, 0)


# --------------------------------------------------------------------- rest-activity rhythm
def test_rest_activity_square_wave():
    day = [0.0] * 7 + [100.0] * 16 + [0.0]
    r = E.rest_activity([day] * 7)
    assert r["is"] == pytest.approx(1.0)
    assert r["ra"] == pytest.approx(1.0)
    assert r["l5"] == 0.0 and r["m10"] == 100.0
    assert 7 <= r["m10_start_h"] <= 13
    # two 100-count transitions a day over a 16/8 h square wave: IV = 2e4 / (5.33e4) ~ 0.375
    assert r["iv"] == pytest.approx(0.375, abs=0.01)


def test_rest_activity_random_noise_is_unstable_and_fragmented():
    rng = np.random.default_rng(5)
    days = [list(rng.uniform(0, 100, 24)) for _ in range(14)]
    r = E.rest_activity(days)
    assert r["is"] < 0.25 and r["iv"] > 1.5


def test_rest_activity_needs_three_days():
    assert E.rest_activity([[1.0] * 24, None, [2.0] * 24]) is None


# ---------------------------------------------------------------------------------- cosinor
def test_cosinor_recovers_amplitude_and_acrophase():
    t = np.arange(0, 72, 0.25)
    y = 62 + 9 * np.cos(2 * np.pi * (t - 16.5) / 24) + np.random.default_rng(2).normal(0, 1, t.size)
    c = E.cosinor(t % 24, y)
    assert c["amplitude"] == pytest.approx(9.0, abs=0.4)
    assert c["acrophase_h"] == pytest.approx(16.5, abs=0.2)
    assert c["mesor"] == pytest.approx(62.0, abs=0.3)


# ----------------------------------------------------------------------- helpers / stats
def test_energy_mean_db_weighs_loud_moments():
    assert E.energy_mean_db([40, 40]) == pytest.approx(40.0)
    assert E.energy_mean_db([30, 60]) > 55


def test_rolling_nadir_finds_the_dip_and_its_time():
    t0 = 1_700_000_000.0
    s = [(t0 + i * 30, 60.0 - (10.0 if 400 <= i < 420 else 0.0)) for i in range(800)]
    when, val = E.rolling_nadir(s)
    assert val == pytest.approx(50.0, abs=0.5)
    assert t0 + 400 * 30 <= when <= t0 + 420 * 30


def test_linear_trend_and_p_value():
    x = np.arange(30)
    tr = E.linear_trend(x, 2.0 * x + np.random.default_rng(0).normal(0, 1, 30))
    assert tr["slope"] == pytest.approx(2.0, abs=0.1) and tr["p"] < 1e-6
    flat = E.linear_trend(x, np.random.default_rng(1).normal(0, 1, 30))
    assert flat["p"] > 0.01
    # t-distribution check: t = 2.042 with 30 df is the 5 % two-sided critical value
    assert E.t_two_sided_p(2.042, 30) == pytest.approx(0.05, abs=0.001)


# -------------------------------------------------------------------------------- baselines
def test_baseline_status_against_own_range():
    hist = [50.0, 52.0, 48.0, 51.0, 49.0, 50.0, 53.0, 47.0]
    b = B.robust_baseline(hist)
    assert b["median"] == pytest.approx(50.0) and b["n"] == 8
    assert b["low"] < 50 < b["high"]
    assert B.status(50.5, b) == "normal"
    assert B.status(70.0, b) == "high"
    assert B.status(30.0, b) == "low"
    assert B.status(50.0, B.robust_baseline([50.0, 51.0])) == "insufficient"


def test_baseline_flat_history_uses_a_spread_floor():
    b = B.robust_baseline([60.0] * 10, floor=1.0)
    assert b["high"] > 60.0 > b["low"]
    assert B.status(60.4, b) == "normal"
