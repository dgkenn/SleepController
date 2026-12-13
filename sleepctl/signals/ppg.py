"""Pulse detection from a fingertip camera photoplethysmogram (PPG).

Input: mean red-channel value per video frame (~30-60 Hz) with a fingertip over the lens and the
torch on. More blood in the fingertip absorbs more light, so each pulse makes the value *drop*;
the signal is inverted so peaks are systolic maxima (Jonathan & Leahy 2010, "Investigating a
smartphone imaging unit for photoplethysmography", Physiol. Meas. 31(11); Allen 2007,
"Photoplethysmography and its application in clinical physiological measurement").

Method:

1. Artefact masking: samples clipped at the recording's min/max (saturated sensor, finger
   lifted) and samples within 3 s of a huge baseline jump (0.3 Hz low-pass moves by more than
   5x the pulse amplitude within 1 s: finger pressure change / lift) are masked. If more than
   half the recording is masked it is rejected.
2. Invert, detrend, zero-phase FFT band-pass 0.7-3.5 Hz (42-210 bpm).
3. Dominant period from the autocorrelation (half-lag check against locking onto every second
   beat); peak detection with an adaptive refractory of 0.6 x that period and a prominence of
   30 % of the robust pulse amplitude; parabolic sub-sample timing.
4. Beats in masked regions are dropped and intervals spanning a masked region are not used.

Assumes uniform frame timing (pass the effective frame rate). ``quality`` combines the
autocorrelation peak height, the unmasked fraction and the fraction of plausible IBIs.
Needs >= 10 s at >= 10 Hz.
"""

from __future__ import annotations

import math

import numpy as np

from . import _beats as B
from . import filters as F

MIN_FS = 10.0
MIN_DURATION_S = 10.0
JUMP_FACTOR = 5.0
JUMP_PAD_S = 3.0
CLIP_PAD_S = 0.5
MIN_AC = 0.2

__all__ = ["beats"]


def _dilate(mask: np.ndarray, k: int) -> np.ndarray:
    if k <= 0 or not mask.any():
        return mask
    c = np.convolve(mask.astype(float), np.ones(2 * k + 1), mode="same")
    return c > 0


@F.safe(B.empty)
def beats(t0: float, rate_hz: float, values) -> dict:
    """Pulse times from a fingertip PPG.

    Returns ``{"beats": [unix s], "ibis_ms": [ms], "hr_bpm": float|None, "quality": 0..1}``.
    """
    fs = F.valid_rate(rate_hz)
    t0 = float(t0)
    if fs is None or fs < MIN_FS or not math.isfinite(t0):
        return B.empty()
    arrs = F.prepare(values, min_len=int(MIN_DURATION_S * fs))
    if arrs is None:
        return B.empty()
    raw = arrs[0]
    n = raw.size
    rng = float(raw.max() - raw.min())
    if rng <= 0:
        return B.empty()

    # 1. artefact mask
    eps = 1e-6 * rng
    clipped = (raw >= raw.max() - eps) | (raw <= raw.min() + eps)
    if clipped.sum() <= max(3, 0.01 * n):
        clipped[:] = False
    mask = _dilate(clipped, int(round(CLIP_PAD_S * fs)))

    s = F.detrend(-raw)
    bp = F.bandpass(s, fs, 0.7, 3.5, lo_width=0.3, hi_width=1.0)
    p5, p50, p95 = np.percentile(bp[~mask] if (~mask).any() else bp, [5, 50, 95])
    amp = float(p95 - p5)
    if amp <= 0:
        return B.empty()
    base = F.lowpass(s, fs, 0.3, hi_width=0.2)
    sec = max(1, int(round(fs)))
    jump = np.zeros(n, dtype=bool)
    if n > sec:
        dj = np.abs(base[sec:] - base[:-sec]) > JUMP_FACTOR * amp
        jump[sec:] |= dj
        jump[:-sec] |= dj
    mask |= _dilate(jump, int(round(JUMP_PAD_S * fs)))
    good_frac = float(1.0 - mask.mean())
    if good_frac < 0.5:
        return B.empty()
    if mask.any():
        # recompute the pulse amplitude without the masked part
        p5, p95 = np.percentile(bp[~mask], [5, 95])
        amp = float(p95 - p5)

    # 3. dominant period (masked samples zeroed so they do not dominate the autocorrelation)
    x = np.where(mask, 0.0, bp)
    lag_lo = int(math.floor(60.0 / 210.0 * fs))
    lag_hi = int(math.ceil(60.0 / 42.0 * fs))
    ac = F.autocorr(x, lag_hi + 2)
    lag, ac_h = B.pick_period(ac, max(1, lag_lo), lag_hi)
    if lag is None or ac_h < MIN_AC:
        return B.empty()
    idx = F.find_peaks(bp, distance=0.6 * lag, prominence=0.3 * amp,
                       wlen=int(round(0.7 * lag)))
    idx = np.asarray([i for i in idx if not mask[i]], dtype=int)
    if idx.size < 3:
        return B.empty()
    pos = [i + F.parabolic_offset(bp, int(i)) for i in idx]
    times = [t0 + p / fs for p in pos]
    cm = np.concatenate([[0], np.cumsum(mask)])
    pair_ok = [cm[b + 1] - cm[a] == 0 for a, b in zip(idx[:-1], idx[1:])]
    ibis, kept = B.clean_ibis(times, pair_ok)
    if ibis.size < 2:
        return B.empty()
    quality = (0.5 * min(1.0, ac_h) + 0.5 * kept) * good_frac
    return B.result(times, ibis, quality)
