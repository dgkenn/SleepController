"""sleepctl.signals -- synthetic signals with known ground truth."""

import math

import numpy as np
import pytest

from sleepctl.signals import audio_apnea, bcg, ecg, filters, orthostatic, posture, ppg, respiration

T0 = 1_760_000_000.0


def _plain(obj):
    """Assert a returned structure contains only plain Python types (no numpy scalars)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert isinstance(k, str)
            _plain(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _plain(v)
    else:
        assert obj is None or type(obj) in (float, int, bool, str), type(obj)


# --------------------------------------------------------------------------- filters
def test_bandpass_keeps_inband_and_removes_outband():
    fs = 50.0
    t = np.arange(int(60 * fs)) / fs
    keep = np.sin(2 * np.pi * 1.0 * t)
    x = keep + np.sin(2 * np.pi * 10.0 * t) + 3 * np.sin(2 * np.pi * 0.05 * t)
    y = filters.bandpass(x, fs, 0.5, 3.0)
    core = slice(int(5 * fs), -int(5 * fs))
    assert np.max(np.abs(y[core] - keep[core])) < 0.05


def test_find_peaks_refractory():
    a = np.zeros(100)
    a[[10, 12, 50, 90]] = [1.0, 2.0, 1.0, 1.0]
    assert filters.find_peaks(a, distance=5).tolist() == [12, 50, 90]


# --------------------------------------------------------------------------- respiration
def _breathing_acc(fs=5.0, dur=600.0, bpm=15.0, seed=0, amp=0.004, gap=None):
    rng = np.random.default_rng(seed)
    t = np.arange(int(dur * fs)) / fs
    resp = amp * np.sin(2 * np.pi * bpm / 60.0 * t)
    if gap is not None:
        resp = np.where((t >= gap[0]) & (t < gap[1]), 0.0, resp)
    x = resp + rng.normal(0, 0.001, t.size)
    y = -0.30 + rng.normal(0, 0.001, t.size)
    z = -0.95 + rng.normal(0, 0.001, t.size)
    return t, x, y, z


def test_breathing_rate_15bpm_one_axis():
    _, x, y, z = _breathing_acc()
    w = respiration.breathing_windows(T0, 5.0, x, y, z)
    assert len(w) == 19
    _plain(w)
    for d in w:
        assert d["still"] is True
        assert abs(d["rate_bpm"] - 15.0) <= 1.0
        assert d["quality"] > 0.7
        assert d["cv"] is not None and d["cv"] < 0.15
    assert abs(w[0]["t"] - (T0 + 30.0)) < 1e-6


def test_breathing_rate_sonar_1d_10hz():
    fs = 10.0
    rng = np.random.default_rng(1)
    t = np.arange(int(300 * fs)) / fs
    s = np.sin(2 * np.pi * 12 / 60 * t) + rng.normal(0, 0.3, t.size)
    w = respiration.breathing_windows(T0, fs, s)
    assert w and all(abs(d["rate_bpm"] - 12.0) <= 1.0 for d in w)


def test_breathing_motion_window_not_still():
    rng = np.random.default_rng(2)
    _, x, y, z = _breathing_acc()
    x = x.copy()
    x[1000:1100] += rng.normal(0, 0.2, 100)      # 20 s of arm movement at t=200..220 s
    w = respiration.breathing_windows(T0, 5.0, x, y, z)
    moving = [d for d in w if not d["still"]]
    assert moving and all(d["rate_bpm"] is None for d in moving)
    assert all(abs(d["t"] - T0 - 210) < 60 for d in moving)
    assert all(abs(d["rate_bpm"] - 15) <= 1 for d in w if d["still"])


def test_breathing_noise_only_has_no_rate():
    rng = np.random.default_rng(3)
    w = respiration.breathing_windows(T0, 5.0, rng.normal(0, 1, 1500))
    assert w and all(d["rate_bpm"] is None for d in w)


def test_breath_times_and_pause_end_to_end():
    t, x, y, z = _breathing_acc(gap=(300.0, 312.5))
    bt = respiration.breath_times(T0, 5.0, x, y, z)
    assert 140 <= len(bt) <= 150
    spans = respiration.still_spans(T0, 5.0, x, y, z)
    assert spans == [(T0, T0 + 600.0)]
    p = respiration.pauses(bt, spans)
    assert len(p) == 1
    assert 12.0 <= p[0]["duration_s"] <= 18.0
    assert abs(p[0]["t"] - (T0 + 297)) < 3
    _plain(p)


def test_pauses_synthetic_breath_list():
    breaths = [T0 + 4.0 * i for i in range(20)]
    breaths += [breaths[-1] + 12.0 + 4.0 * i for i in range(20)]
    p = respiration.pauses(breaths)
    assert p == [{"t": T0 + 76.0, "duration_s": 12.0}]
    # outside the still spans -> not a pause
    assert respiration.pauses(breaths, [(T0, T0 + 60)]) == []
    assert len(respiration.pauses(breaths, [(T0, T0 + 200)])) == 1
    assert respiration.pauses(breaths, min_gap_s=15.0) == []


# --------------------------------------------------------------------------- posture
def _orient(fs, segments, seed=0):
    """segments: [(duration_s, gravity_xyz)] -> x, y, z arrays."""
    rng = np.random.default_rng(seed)
    cols = []
    for dur, g in segments:
        n = int(dur * fs)
        cols.append(np.tile(np.asarray(g, float)[:, None], (1, n)) + rng.normal(0, 0.01, (3, n)))
    X = np.hstack(cols)
    return X[0], X[1], X[2]


FACE_UP = (0.0, 0.0, -1.0)
SIDE = (-1.0, 0.0, 0.0)
FACE_DOWN = (0.0, 0.0, 1.0)


def test_wrist_angles_definitions():
    x, y, z = _orient(1.0, [(120, FACE_UP), (120, SIDE), (120, (0.0, -1.0, 0.0))])
    a = posture.wrist_angles(T0, 1.0, x, y, z)
    assert len(a) == 6
    _plain(a)
    assert abs(a[0]["pitch_deg"]) < 3 and abs(a[0]["roll_deg"]) < 3
    assert abs(a[2]["roll_deg"] - 90) < 3
    assert abs(a[4]["pitch_deg"] - 90) < 3
    assert a[0]["t"] == T0 + 30.0


def test_turn_one_when_rotated_and_held():
    x, y, z = _orient(1.0, [(600, FACE_UP), (300, SIDE)])
    a = posture.wrist_angles(T0, 1.0, x, y, z)
    tr = posture.turns(a)
    assert len(tr) == 1 and abs(tr[0] - (T0 + 600)) <= 60


def test_turn_there_and_back_and_brief_excursion():
    x, y, z = _orient(1.0, [(600, FACE_UP), (300, SIDE), (600, FACE_UP)])
    a = posture.wrist_angles(T0, 1.0, x, y, z)
    assert len(posture.turns(a)) == 2
    # a 60 s excursion (one interval) shorter than min_hold_s=120 is ignored
    x, y, z = _orient(1.0, [(600, FACE_UP), (60, SIDE), (600, FACE_UP)])
    a = posture.wrist_angles(T0, 1.0, x, y, z)
    assert posture.turns(a, min_hold_s=120.0) == []


def test_clusters_and_labels():
    x, y, z = _orient(1.0, [(1200, FACE_UP), (900, SIDE), (600, FACE_DOWN)])
    a = posture.wrist_angles(T0, 1.0, x, y, z)
    lab = posture.clusters(a)
    assert len(lab) == len(a)
    assert lab[:20] == [0] * 20 and lab[20:35] == [1] * 15 and lab[35:] == [2] * 10
    centers = posture.cluster_centers(a, lab)
    names = [posture.cluster_label(c) for c in centers]
    assert names == ["face up", "on its side", "face down"]
    # a single orientation -> one cluster
    x, y, z = _orient(1.0, [(900, FACE_UP)])
    assert set(posture.clusters(posture.wrist_angles(T0, 1.0, x, y, z))) == {0}
    assert posture.cluster_label((0.0, 0.5, -0.6)) == "tilted face up"
    assert posture.cluster_label("junk") == "unknown"


# --------------------------------------------------------------------------- bcg
def _synth_bcg(seed=0, bpm=62.0, fs=100.0, dur=30.0, noise=0.0005, amp=0.004):
    rng = np.random.default_rng(seed)
    n = int(dur * fs)
    t = np.arange(n) / fs
    beats_true, c = [], 0.5
    while c < dur - 0.5:
        beats_true.append(c)
        c += 60.0 / bpm * (1 + rng.uniform(-0.05, 0.05))
    beats_true = np.asarray(beats_true)
    burst = np.zeros(n)
    for b in beats_true:
        m = t >= b
        tt = t[m] - b
        burst[m] += np.exp(-tt / 0.06) * np.sin(2 * np.pi * 8.0 * tt)
    d = np.array([0.3, 0.8, 0.5])
    d /= np.linalg.norm(d)
    g = np.array([0.1, -0.2, -0.97])
    X = [g[i] + amp * d[i] * burst + rng.normal(0, noise, n) for i in range(3)]
    return beats_true, X


def _ibi_errors(det, truth):
    det = np.asarray(det)
    j = np.array([np.argmin(np.abs(truth - d)) for d in det])
    ok = np.abs(det - truth[j]) < 0.2
    det, j = det[ok], j[ok]
    cons = np.diff(j) == 1
    return np.abs(np.diff(det) - np.diff(truth[j]))[cons] * 1000.0


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_bcg_recovers_ibis_and_hr(seed):
    truth, X = _synth_bcg(seed)
    r = bcg.beats(T0, 100.0, *X)
    _plain(r)
    assert r["hr_bpm"] is not None
    true_hr = 60000.0 / np.median(np.diff(truth) * 1000)
    assert abs(r["hr_bpm"] - true_hr) <= 3.0
    assert len(r["beats"]) >= len(truth) - 2
    err = _ibi_errors(np.asarray(r["beats"]) - T0, truth)
    assert err.size >= len(truth) - 4
    assert float(np.median(err)) <= 15.0
    assert r["quality"] > 0.5


def test_bcg_hint_and_rejections():
    truth, X = _synth_bcg(0)
    assert abs(bcg.beats(T0, 100.0, *X, hr_hint_bpm=60)["hr_bpm"] - 62) <= 3
    rng = np.random.default_rng(5)
    noise = [rng.normal(0, 0.001, 3000) for _ in range(3)]
    assert bcg.beats(T0, 100.0, *noise)["hr_bpm"] is None
    moved = [a.copy() for a in X]
    moved[0][1000:1100] += 0.3                    # arm movement
    assert bcg.beats(T0, 100.0, *moved)["beats"] == []
    assert bcg.beats(T0, 100.0, *(a[:500] for a in X))["beats"] == []   # 5 s: too short


# --------------------------------------------------------------------------- ecg
def _synth_ecg(r_times, fs=512.0, dur=30.0, seed=0, invert=False):
    rng = np.random.default_rng(seed)
    t = np.arange(int(dur * fs)) / fs
    v = 150.0 * np.sin(2 * np.pi * 0.3 * t)                   # baseline wander (uV)
    for r in r_times:
        v += 1000.0 * np.exp(-0.5 * ((t - r) / 0.010) ** 2)   # R
        v -= 150.0 * np.exp(-0.5 * ((t - r + 0.030) / 0.008) ** 2)  # Q
        v -= 250.0 * np.exp(-0.5 * ((t - r - 0.030) / 0.010) ** 2)  # S
        v += 300.0 * np.exp(-0.5 * ((t - r - 0.280) / 0.050) ** 2)  # T
        v += 100.0 * np.exp(-0.5 * ((t - r + 0.180) / 0.030) ** 2)  # P
    v += rng.normal(0, 20.0, t.size)
    v += 30.0 * np.sin(2 * np.pi * 50.0 * t)                  # mains
    return -v if invert else v


@pytest.mark.parametrize("invert", [False, True])
def test_ecg_r_peaks_within_10ms(invert):
    rng = np.random.default_rng(7)
    r_times, c = [], 0.6
    while c < 29.5:
        r_times.append(c)
        c += 0.85 * (1 + rng.uniform(-0.08, 0.08))
    r_times = np.asarray(r_times)
    v = _synth_ecg(r_times, invert=invert)
    out = ecg.r_peaks(T0, 512.0, v.tolist())
    _plain(out)
    det = np.asarray(out["beats"]) - T0
    assert len(det) == len(r_times)
    assert np.max(np.abs(det - r_times)) <= 0.010
    assert abs(out["hr_bpm"] - 60.0 / np.median(np.diff(r_times))) < 1.0
    assert out["quality"] > 0.7


def test_ecg_garbage():
    assert ecg.r_peaks(T0, 512.0, [])["beats"] == []
    assert ecg.r_peaks(T0, 512.0, np.zeros(512 * 30))["hr_bpm"] is None
    assert ecg.r_peaks(T0, 512.0, ["a"] * 10)["beats"] == []


# --------------------------------------------------------------------------- ppg
def _synth_ppg(bpm=72.0, fs=30.0, dur=30.0, seed=0):
    rng = np.random.default_rng(seed)
    t = np.arange(int(dur * fs)) / fs
    ph = 2 * np.pi * bpm / 60.0 * t
    pulse = np.sin(ph) + 0.35 * np.sin(2 * ph + 0.8)          # systolic + dicrotic harmonic
    resp = 0.5 * np.sin(2 * np.pi * 0.25 * t)
    # value DROPS with each pulse: subtract
    return 180.0 - 2.0 * pulse + resp + 0.02 * t + rng.normal(0, 0.3, t.size)


@pytest.mark.parametrize("fs,bpm", [(30.0, 72.0), (60.0, 55.0), (30.0, 110.0)])
def test_ppg_hr(fs, bpm):
    r = ppg.beats(T0, fs, _synth_ppg(bpm=bpm, fs=fs))
    _plain(r)
    assert r["hr_bpm"] is not None and abs(r["hr_bpm"] - bpm) <= 3.0
    assert r["quality"] > 0.5
    ibi = 60000.0 / bpm
    assert abs(np.median(r["ibis_ms"]) - ibi) < 0.05 * ibi


def test_ppg_masks_jump_and_rejects_clipping():
    v = _synth_ppg()
    v2 = v.copy()
    v2[450:] += 60.0                                          # finger pressure change
    r = ppg.beats(T0, 30.0, v2)
    assert r["hr_bpm"] is not None and abs(r["hr_bpm"] - 72) <= 3
    assert all(abs(b - (T0 + 15.0)) > 2.0 for b in r["beats"])
    clipped = np.minimum(v, np.percentile(v, 30))             # 70 % of samples saturated
    assert ppg.beats(T0, 30.0, clipped)["beats"] == []


# --------------------------------------------------------------------------- orthostatic
def _beats_from_hr(hr_fn, t_start, t_end):
    out, t = [], t_start
    while t < t_end:
        out.append(t)
        t += 60.0 / hr_fn(t)
    return out


def test_stand_test_rise_25():
    ts = T0 + 120.0
    b = _beats_from_hr(lambda t: 60.0 if t < ts else 85.0, T0, T0 + 200)
    r = orthostatic.stand_test(b, ts)
    _plain(r)
    assert abs(r["hr_lying"] - 60) < 0.5
    assert abs(r["rise_bpm"] - 25) < 1.0
    assert abs(r["hr_peak"] - 85) < 1.0
    assert abs(r["hr_30s"] - 85) < 1.0
    assert abs(r["ratio_30_15"] - 1.0) < 0.01
    assert r["rmssd_lying_ms"] is not None and r["rmssd_lying_ms"] < 1.0


def test_stand_test_ewing_ratio_and_insufficient_data():
    ts = T0 + 120.0

    def hr(t):  # peak ~100 bpm ~10 s after standing, settling to 70 by ~25 s
        if t < ts:
            return 60.0
        dt = t - ts
        return 60.0 + 40.0 * math.exp(-((dt - 10.0) / 6.0) ** 2) + 10.0 * min(1.0, dt / 10.0)

    r = orthostatic.stand_test(_beats_from_hr(hr, T0, T0 + 200), ts)
    assert r["hr_peak"] > 95 and r["ratio_30_15"] > 1.2
    assert orthostatic.stand_test(_beats_from_hr(lambda t: 60.0, T0, T0 + 140), ts) is None
    assert orthostatic.stand_test(_beats_from_hr(lambda t: 60.0, ts - 10, T0 + 200), ts) is None


# --------------------------------------------------------------------------- audio apnea
def _snore_night(pause_at=120, pause_len=15, dur=300):
    levels, snores = [], []
    for i in range(dur):
        if pause_at <= i < pause_at + pause_len:
            levels.append(-65.0)
        elif i == pause_at + pause_len:
            levels.append(-20.0)                                 # gasp
        else:
            loud = (i % 4) in (0, 1)
            levels.append(-30.0 if loud else -45.0)
            if i % 4 == 0:
                snores.append(T0 + i)
    return levels, snores


def test_audio_snore_silence_gasp_one_pause():
    levels, snores = _snore_night()
    p = audio_apnea.pauses_from_audio(T0, 1.0, levels, snores)
    _plain(p)
    assert len(p) == 1
    assert abs(p[0]["duration_s"] - 15) <= 2
    assert abs(p[0]["t"] - (T0 + 120)) <= 2
    assert p[0]["recovery_db"] >= 40


def test_audio_requires_snoring_and_gasp():
    levels, snores = _snore_night()
    assert audio_apnea.pauses_from_audio(T0, 1.0, levels, []) == []          # no snoring
    quiet_end = list(levels)
    quiet_end[135:165] = [-36.0] * 30            # breathing resumes quietly: no loud onset
    assert audio_apnea.pauses_from_audio(T0, 1.0, quiet_end, snores) == []
    short, s2 = _snore_night(pause_len=6)
    assert audio_apnea.pauses_from_audio(T0, 1.0, short, s2) == []          # < 10 s
    lv = [float("-inf") if v == -65.0 else v for v in levels]                # digital silence
    assert len(audio_apnea.pauses_from_audio(T0, 1.0, lv, snores)) == 1


# --------------------------------------------------------------------------- garbage in
GARBAGE = [None, [], "abc", [None, None], [float("nan")] * 50, {"a": 1}, 5, [[1, 2], [3]]]


@pytest.mark.parametrize("g", GARBAGE)
def test_garbage_inputs_return_empty(g):
    for rate in (5.0, 0, -1, float("nan"), "x", None):
        assert respiration.breathing_windows(T0, rate, g) == []
        assert respiration.breathing_windows(T0, rate, g, g, g) == []
        assert respiration.breath_times(T0, rate, g, g, g) == []
        assert respiration.still_spans(T0, rate, g) == []
        assert posture.wrist_angles(T0, rate, g, g, g) == []
        assert bcg.beats(T0, rate, g, g, g)["beats"] == []
        assert ecg.r_peaks(T0, rate, g)["beats"] == []
        assert ppg.beats(T0, rate, g)["beats"] == []
        assert audio_apnea.pauses_from_audio(T0, rate, g, g) == []
    assert respiration.pauses(g) == []
    assert posture.turns(g) == []
    assert posture.clusters(g) in ([], [-1] * len(g) if isinstance(g, list) else [])
    assert posture.cluster_label(g) == "unknown"
    assert orthostatic.stand_test(g, T0) is None
    assert ecg.r_peaks(g, 512.0, np.zeros(10))["beats"] == []


def test_short_inputs_return_empty():
    short = [0.0] * 20
    assert respiration.breathing_windows(T0, 5.0, short, short, short) == []
    assert respiration.breath_times(T0, 5.0, short) == []
    assert bcg.beats(T0, 100.0, short, short, short) == {"beats": [], "ibis_ms": [],
                                                           "hr_bpm": None, "quality": 0.0}
    assert ecg.r_peaks(T0, 512.0, short)["hr_bpm"] is None
    assert ppg.beats(T0, 30.0, short)["hr_bpm"] is None
    assert orthostatic.stand_test([T0, T0 + 1], T0 + 0.5) is None
    assert audio_apnea.pauses_from_audio(T0, 1.0, [-30.0], [T0]) == []
    assert posture.turns([{"t": T0, "pitch_deg": 0, "roll_deg": 0}]) == []
    assert posture.clusters([{"t": T0, "pitch_deg": 0, "roll_deg": 0}]) == [0]
    assert posture.clusters([]) == []
