"""Wrist ballistocardiography (BCG): heartbeats from a still wrist's accelerometer.

Each heartbeat ejects blood into the aorta; the recoil shakes the body by a few milli-g, which a
resting wrist picks up as a short 4-15 Hz burst per beat. Method after the wrist/seismo-
cardiography literature (Hernandez, McDuff & Picard 2015 "BioWatch" / "BioWatch: estimation of
heart and breathing rates from wrist motions"; Inan et al. 2015 "Ballistocardiography and
seismocardiography: a review of recent advances", IEEE JBHI 19(4)):

1. Motion gate: detrended std of the raw vector > 50 mg, or any 1 s RMS of the 4-15 Hz band
   > 8x the median 1 s RMS (a transient), rejects the window.
2. Zero-phase FFT band-pass 4-15 Hz per axis; combine axes by projecting onto their first
   principal component (the beat direction for the current wrist pose; it beat the 3-axis
   magnitude by ~sqrt(3) in noise on synthetic tests), then Hilbert envelope smoothed over 100 ms.
3. Autocorrelation of the envelope gives the dominant beat period within 40-150 bpm (or the hint
   +/-25 %), with a half-lag check against locking onto every other beat.
4. Peak picking on the envelope with a refractory of 0.6 x period, then each beat is re-timed
   by cross-correlation with the ensemble-average beat (+/-80 ms search) on the first principal
   component of the band-passed axes (template matching, Bruser et al. 2011).
5. Reject when the autocorrelation peak < 0.2, fewer than max(5, 50 % of expected) beats, or the
   cleaned IBI coefficient of variation > 0.25.

``quality = (0.6*ac_peak + 0.4*(1 - cv/0.25)) * kept_fraction``.

Input expectations: ~100 Hz (>= 40 Hz), three axes in g, >= 10 s (30 s typical), recorded while
still. Beat times mark the envelope maximum of each burst -- a fixed physiological delay after
the R wave (~200-300 ms, the "R-J interval"), so IBIs are comparable to ECG IBIs but absolute
beat times are not.
"""

from __future__ import annotations

import math
from typing import Optional

import numpy as np

from . import _beats as B
from . import filters as F

MIN_FS = 40.0
MIN_DURATION_S = 10.0
MOTION_STD_G = 0.050
TRANSIENT_RATIO = 8.0
MIN_AC = 0.2
MAX_CV = 0.25
TEMPLATE_HALF_S = 0.20
SEARCH_S = 0.08

__all__ = ["beats"]


def _principal(bps):
    """First principal component of the band-passed axes (beat axis varies with wrist pose)."""
    M = np.vstack(bps)
    w, V = np.linalg.eigh(M @ M.T)
    return V[:, int(np.argmax(w))] @ M


def _refine(s: np.ndarray, idx: np.ndarray, half: int, search: int, iters: int = 2) -> np.ndarray:
    """Ensemble-template refinement of beat positions (sample units, sub-sample precision).

    The envelope peak is noise-limited (~10 ms jitter); cross-correlating each beat with the
    ensemble-average beat uses the burst's oscillation phase as well, cutting timing jitter
    several-fold (template matching as in Bruser et al. 2011, IEEE TBME 58(5)). If the best
    shift sits on the edge of the +/-``search`` range (no local maximum, likely a cycle slip),
    the envelope position is kept. Beats too close to the edges for a full template are dropped.
    """
    n = s.size
    pos = np.asarray([float(i) for i in idx if half + search <= i < n - half - search])
    if pos.size < 3:
        return pos
    for _ in range(iters):
        ci = np.round(pos).astype(int)
        tpl = np.mean([s[c - half:c + half + 1] for c in ci], axis=0)
        tpl = tpl - tpl.mean()
        if not np.any(tpl):
            return pos
        new = np.empty_like(pos)
        for k, c in enumerate(ci):
            seg = s[c - half - search:c + half + search + 1]
            cc = np.correlate(seg, tpl, mode="valid")  # length 2*search+1, shift = j - search
            j = int(np.argmax(cc))
            if j == 0 or j == cc.size - 1:
                new[k] = pos[k]
            else:
                new[k] = c + (j - search) + F.parabolic_offset(cc, j)
        pos = new
    return pos


@F.safe(B.empty)
def beats(t0: float, rate_hz: float, x, y, z, hr_hint_bpm: Optional[float] = None) -> dict:
    """Beat-to-beat heart timing from a wrist accelerometer window.

    Returns ``{"beats": [unix s], "ibis_ms": [ms], "hr_bpm": float|None, "quality": 0..1}``.
    ``ibis_ms`` are consecutive-beat intervals with artefacts removed (so it may be shorter than
    ``len(beats) - 1``); ``hr_bpm`` is 60000 / median IBI.
    """
    fs = F.valid_rate(rate_hz)
    t0 = float(t0)
    if fs is None or fs < MIN_FS or not math.isfinite(t0):
        return B.empty()
    arrs = F.prepare(x, y, z, min_len=int(MIN_DURATION_S * fs))
    if arrs is None or len(arrs) != 3:
        return B.empty()
    n = arrs[0].size

    # 1. motion gate
    sd = math.sqrt(sum(float(np.var(F.detrend(a))) for a in arrs))
    if sd > MOTION_STD_G:
        return B.empty()
    bps = [F.bandpass(F.detrend(a), fs, 4.0, 15.0, lo_width=2.0, hi_width=3.0) for a in arrs]
    sec = int(round(fs))
    pw = sum(v ** 2 for v in bps)
    rms1 = np.array([math.sqrt(float(np.mean(pw[i:i + sec]))) for i in range(0, n - sec + 1, sec)])
    med = float(np.median(rms1)) if rms1.size else 0.0
    if med <= 0 or float(rms1.max()) > TRANSIENT_RATIO * med:
        return B.empty()

    # 2. envelope
    pc = _principal(bps)
    env = F.envelope(pc)
    env = F.moving_average(env, int(round(0.10 * fs)))
    e = env - env.mean()

    # 3. dominant period
    lo_bpm, hi_bpm = 40.0, 150.0
    hint = None
    try:
        if hr_hint_bpm is not None and math.isfinite(float(hr_hint_bpm)) and hr_hint_bpm > 0:
            hint = float(hr_hint_bpm)
    except (TypeError, ValueError):
        hint = None
    if hint is not None:
        lo_bpm, hi_bpm = max(lo_bpm, hint * 0.75), min(hi_bpm, hint * 1.25)
        if lo_bpm >= hi_bpm:
            return B.empty()
    lag_lo = int(math.floor(60.0 / hi_bpm * fs))
    lag_hi = int(math.ceil(60.0 / lo_bpm * fs))
    ac = F.autocorr(e, lag_hi + 2)
    lag, ac_h = B.pick_period(ac, max(1, lag_lo), lag_hi,
                              half_ratio=0.75 if hint is None else 2.0)
    if lag is None or ac_h < MIN_AC:
        return B.empty()
    period_s = lag / fs

    # 4. peaks on the envelope, then template refinement on the dominant band-passed axis
    p50, p95 = np.percentile(env, [50, 95])
    idx = F.find_peaks(env, distance=0.6 * lag, height=float(p50 + 0.35 * (p95 - p50)),
                       prominence=0.25 * float(p95 - p50), wlen=int(round(0.5 * lag)))
    if idx.size < 2:
        return B.empty()
    pos = _refine(pc, idx, half=int(round(TEMPLATE_HALF_S * fs)),
                  search=int(round(SEARCH_S * fs)))
    times = sorted(t0 + p / fs for p in pos)

    # 5. acceptance
    expected = n / fs / period_s
    if len(times) < max(5, 0.5 * expected):
        return B.empty()
    ibis, kept = B.clean_ibis(times)
    if ibis.size < 4:
        return B.empty()
    cv = float(np.std(ibis) / np.mean(ibis))
    if cv > MAX_CV:
        return B.empty()
    quality = (0.6 * min(1.0, ac_h) + 0.4 * max(0.0, 1.0 - cv / MAX_CV)) * kept
    return B.result(times, ibis, quality)
