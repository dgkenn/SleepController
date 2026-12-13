"""R-peak detection for a single-lead ECG (Apple Watch ECG: lead I-like, 512 Hz, microvolts).

"Pan-Tompkins-lite" after Pan & Tompkins 1985, "A real-time QRS detection algorithm",
IEEE Trans. Biomed. Eng. 32(3):230-236:

1. Zero-phase FFT band-pass 5-15 Hz (QRS energy; suppresses baseline wander, T waves, mains).
2. Derivative (five-point), squaring, 150 ms moving-window integration (MWI, centred).
3. MWI peaks at >= 200 ms spacing classified with the adaptive thresholds
   ``THR = NPKI + 0.25 (SPKI - NPKI)`` (SPKI/NPKI = running signal/noise peak levels, 1/8
   update), a 250 ms refractory, T-wave discrimination (a candidate within 360 ms of the last
   QRS whose maximal slope is < half that QRS's slope is a T wave), and search-back at
   ``THR/2`` when no beat is found for 1.66 x the recent mean RR.
4. Each detection is refined to the local maximum of the band-passed signal within +/-100 ms
   (polarity chosen per recording, so inverted leads -- watch worn on the other wrist with the
   crown setting mismatched -- still work), with parabolic sub-sample interpolation.

Units are irrelevant (all thresholds are relative). Needs >= 5 s at >= 100 Hz.
Irregular rhythms (e.g. AF) are *not* rejected: ``quality`` reflects detection confidence
(signal-to-noise of the integrated QRS energy and fraction of plausible IBIs), not regularity.
"""

from __future__ import annotations

import math

import numpy as np

from . import _beats as B
from . import filters as F

MIN_FS = 100.0
MIN_DURATION_S = 5.0
REFRACTORY_S = 0.25
T_WAVE_WINDOW_S = 0.36
MWI_S = 0.150
REFINE_S = 0.10

__all__ = ["r_peaks"]


def _derivative(a: np.ndarray, fs: float) -> np.ndarray:
    """Five-point derivative (Pan-Tompkins): (2x[n+2] + x[n+1] - x[n-1] - 2x[n-2]) * fs/8."""
    d = np.zeros_like(a)
    if a.size >= 5:
        d[2:-2] = (2 * a[4:] + a[3:-1] - a[1:-3] - 2 * a[:-4]) * (fs / 8.0)
    return d


@F.safe(B.empty)
def r_peaks(t0: float, rate_hz: float, voltage) -> dict:
    """R-peak times and RR intervals.

    Returns ``{"beats": [unix s], "ibis_ms": [ms], "hr_bpm": float|None, "quality": 0..1}``;
    ``ibis_ms`` excludes implausible intervals (see ``_beats.clean_ibis``) and may be shorter
    than ``len(beats) - 1``.
    """
    fs = F.valid_rate(rate_hz)
    t0 = float(t0)
    if fs is None or fs < MIN_FS or not math.isfinite(t0):
        return B.empty()
    arrs = F.prepare(voltage, min_len=int(MIN_DURATION_S * fs))
    if arrs is None:
        return B.empty()
    v = arrs[0]
    n = v.size
    filt = F.bandpass(v, fs, 5.0, 15.0, lo_width=2.0, hi_width=5.0)
    slope = _derivative(filt, fs)
    mwi = F.moving_average(slope ** 2, int(round(MWI_S * fs)))
    if not np.any(mwi > 0):
        return B.empty()

    cand = F.find_peaks(mwi, distance=0.2 * fs)
    if cand.size < 2:
        return B.empty()
    # learning phase: first 2 s
    learn = mwi[:int(2 * fs)]
    spki = 0.25 * float(learn.max())
    npki = 0.5 * float(learn.mean())
    thr = npki + 0.25 * (spki - npki)
    refr = int(round(REFRACTORY_S * fs))
    twin = int(round(T_WAVE_WINDOW_S * fs))
    half = int(round(0.075 * fs))

    def max_slope(i: int) -> float:
        return float(np.max(np.abs(slope[max(0, i - half):i + half + 1])))

    qrs: list = []
    qrs_slope: list = []
    rr: list = []
    last_ci = -1
    for ci, c in enumerate(cand):
        pk = float(mwi[c])
        # search-back for a missed beat
        if qrs and rr:
            rr_avg = float(np.mean(rr[-8:]))
            if c - qrs[-1] > 1.66 * rr_avg:
                lo = qrs[-1] + refr
                window = [k for k in cand[last_ci + 1:ci] if k > lo and mwi[k] > 0.5 * thr]
                if window:
                    k = max(window, key=lambda j: mwi[j])
                    spki = 0.25 * float(mwi[k]) + 0.75 * spki
                    rr.append(k - qrs[-1])
                    qrs.append(int(k))
                    qrs_slope.append(max_slope(int(k)))
                    thr = npki + 0.25 * (spki - npki)
        if pk > thr and (not qrs or c - qrs[-1] > refr):
            s = max_slope(int(c))
            if qrs and c - qrs[-1] < twin and s < 0.5 * qrs_slope[-1]:
                npki = 0.125 * pk + 0.875 * npki  # T wave
            else:
                spki = 0.125 * pk + 0.875 * spki
                if qrs:
                    rr.append(c - qrs[-1])
                qrs.append(int(c))
                qrs_slope.append(s)
                last_ci = ci
        else:
            npki = 0.125 * pk + 0.875 * npki
        thr = npki + 0.25 * (spki - npki)

    if len(qrs) < 2:
        return B.empty()

    # refine on the band-passed signal, polarity per recording
    w = int(round(REFINE_S * fs))
    pos_amp = np.median([filt[max(0, q - w):q + w + 1].max() for q in qrs])
    neg_amp = np.median([-filt[max(0, q - w):q + w + 1].min() for q in qrs])
    sig = filt if pos_amp >= neg_amp else -filt
    refined = []
    for q in qrs:
        lo, hi = max(0, q - w), min(n, q + w + 1)
        i = lo + int(np.argmax(sig[lo:hi]))
        refined.append(i + F.parabolic_offset(sig, i))
    refined.sort()
    beats_idx = []
    for r in refined:
        if beats_idx and r - beats_idx[-1] < refr:
            if sig[int(round(r))] > sig[int(round(beats_idx[-1]))]:
                beats_idx[-1] = r
            continue
        beats_idx.append(r)
    times = [t0 + r / fs for r in beats_idx]
    ibis, kept = B.clean_ibis(times)
    if ibis.size == 0:
        return B.empty()
    snr = float(np.clip(math.log10(max(spki, 1e-30) / max(npki, 1e-30)), 0.0, 1.0))
    quality = 0.5 * snr + 0.5 * kept
    return B.result(times, ibis, quality)
