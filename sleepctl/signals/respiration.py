"""Breathing rate, breath timing and breathing pauses from a low-frequency motion signal.

Inputs
------
* Wrist accelerometer decimated to ~5 Hz, three axes in **g** (Apple Watch frame), or
* a 1-D phone-sonar phase/displacement signal at ~10 Hz (any unit; pass ``y=z=None``).

Method (standard accelerometer/radar respiration pipeline, e.g. Bates et al. 2010 "Respiratory
rate and flow waveform estimation from tri-axial accelerometer data"; Hernandez et al. 2015
"BioWatch"; Nandakumar et al. 2015 "ApneaApp" for sonar):

1. Motion screening in 10 s blocks (see *Stillness* below); only still data is analysed.
2. Linear detrend, zero-phase FFT band-pass 0.1-0.6 Hz (6-36 breaths/min).
3. Three axes are reduced to their first principal component of the band-passed data, which is
   by construction the direction with the most respiratory-band power (it is never worse than
   the best single axis).
4. Rate from two independent estimators -- peak counting with a 1.5 s refractory, and the
   dominant periodogram peak -- whose agreement, together with the spectral peak's
   prominence, gives ``quality = prominence * (0.5 + 0.5*agreement)``.

Stillness
---------
A 10 s block counts as *moving* when any of these holds:

* (accelerometer only) RMS of the >1 Hz high-pass vector exceeds **10 mg**. Breathing moves a
  resting wrist by ~1-5 mg peak and the watch's sensor noise in that band is well under 1 mg,
  while any voluntary limb movement is >= 50 mg; 10 mg sits between with margin on both sides.
* (accelerometer only) detrended standard deviation of the vector exceeds **50 mg** (a posture
  change rotates gravity across axes by hundreds of mg).
* (any unit) >1 Hz RMS exceeds **3x** the 0.1-0.6 Hz RMS: at rest the respiratory band dominates
  (white sensor noise alone gives a ratio of ~1.7), movement is broadband.
* (any unit) the block's detrended standard deviation exceeds **4x** the median block of the
  same call (robust "night baseline"; a deep sigh is ~2-3x).

Moving blocks are dilated by one block on each side (filter ringing / settling). A window is
``still`` only if all blocks it overlaps are still.

Limitations
-----------
* Minimum analysable span: 30 s (the 0.1 Hz band edge needs a few cycles).
* Accelerometer polarity is not identifiable, so ``breath_times`` are peaks of the dominant
  breathing component and may be consistently half a breath away from true inhalation peaks;
  intervals, rates and pauses are unaffected.
* ``rate_bpm`` is None outside 6-30 /min or when quality < 0.2.
"""

from __future__ import annotations

import math
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np

from . import filters as F

BAND_LO_HZ = 0.1
BAND_HI_HZ = 0.6
HF_CUTOFF_HZ = 1.0
REFRACTORY_S = 1.5
MIN_RATE_BPM = 6.0
MAX_RATE_BPM = 30.0
MIN_QUALITY = 0.2
MIN_SPAN_S = 30.0

BLOCK_S = 10.0
ACC_HF_RMS_G = 0.010
ACC_STD_G = 0.050
HF_TO_BAND_RATIO = 3.0
REL_STD_FACTOR = 4.0
PEAK_PROMINENCE_REL = 0.8     # x local 60 s RMS (a clean breath is ~2.8x; noise ripple <1x)
LOCAL_RMS_S = 60.0

__all__ = ["breathing_windows", "breath_times", "pauses", "still_spans"]


# --------------------------------------------------------------------------- internals
def _axes(rate_hz, x, y, z) -> Tuple[Optional[float], Optional[List[np.ndarray]], bool]:
    fs = F.valid_rate(rate_hz)
    if fs is None:
        return None, None, False
    is_acc = y is not None and z is not None
    arrs = F.prepare(x, y, z) if is_acc else F.prepare(x)
    if arrs is None:
        return None, None, False
    return fs, arrs, is_acc


def _motion_blocks(fs: float, arrs: List[np.ndarray], is_acc: bool) -> Tuple[int, np.ndarray]:
    """Per-block moving flags (dilated). Returns (block length in samples, bool array)."""
    n = arrs[0].size
    blk = max(1, int(round(BLOCK_S * fs)))
    nb = max(1, int(math.ceil(n / blk)))
    have_hf = fs / 2.0 > HF_CUTOFF_HZ * 1.2
    hf = [F.highpass(a, fs, HF_CUTOFF_HZ, lo_width=0.3) for a in arrs] if have_hf else None
    bp = [F.bandpass(a, fs, BAND_LO_HZ, BAND_HI_HZ, lo_width=0.05, hi_width=0.15) for a in arrs]
    hf_rms = np.zeros(nb)
    bp_rms = np.zeros(nb)
    sd = np.zeros(nb)
    for b in range(nb):
        s = slice(b * blk, min(n, (b + 1) * blk))
        if s.stop - s.start < 2:
            sd[b] = sd[b - 1] if b else 0.0
            continue
        sd[b] = math.sqrt(sum(float(np.var(F.detrend(a[s]))) for a in arrs))
        bp_rms[b] = math.sqrt(sum(float(np.mean(v[s] ** 2)) for v in bp))
        if hf is not None:
            hf_rms[b] = math.sqrt(sum(float(np.mean(v[s] ** 2)) for v in hf))
    moving = np.zeros(nb, dtype=bool)
    if is_acc:
        moving |= hf_rms > ACC_HF_RMS_G
        moving |= sd > ACC_STD_G
    if hf is not None:
        moving |= hf_rms > HF_TO_BAND_RATIO * np.maximum(bp_rms, 1e-12)
    base = float(np.median(sd)) if nb else 0.0
    if nb >= 3 and base > 0:
        moving |= sd > REL_STD_FACTOR * base
    dil = moving.copy()
    dil[1:] |= moving[:-1]
    dil[:-1] |= moving[1:]
    return blk, dil


def _spans_from_blocks(t0: float, fs: float, n: int, blk: int, moving: np.ndarray
                       ) -> List[Tuple[int, int]]:
    spans = []
    start = None
    for b, mv in enumerate(moving):
        if not mv and start is None:
            start = b * blk
        elif mv and start is not None:
            spans.append((start, b * blk))
            start = None
    if start is not None:
        spans.append((start, n))
    return [(a, min(b, n)) for a, b in spans if b > a]


def _principal(bps: List[np.ndarray]) -> np.ndarray:
    """Project band-passed axes onto their first principal component (deterministic sign)."""
    if len(bps) == 1:
        return bps[0]
    B = np.vstack(bps)
    C = B @ B.T
    w, V = np.linalg.eigh(C)
    v = V[:, int(np.argmax(w))]
    if v[int(np.argmax(np.abs(v)))] < 0:
        v = -v
    return v @ B


def _component(fs: float, segs: List[np.ndarray]) -> np.ndarray:
    bps = [F.bandpass(F.detrend(s), fs, BAND_LO_HZ, BAND_HI_HZ, lo_width=0.05, hi_width=0.15)
           for s in segs]
    return _principal(bps)


def _peaks(fs: float, sig: np.ndarray) -> np.ndarray:
    """Breath peak indices: refractory 1.5 s, above zero, prominence >= 0.8 x local RMS."""
    n = sig.size
    if n < 3:
        return np.zeros(0, dtype=int)
    rms = np.sqrt(F.moving_average(sig ** 2, int(round(LOCAL_RMS_S * fs))))
    dist = REFRACTORY_S * fs
    idx = F.find_peaks(sig, distance=dist, height=0.0)
    if idx.size == 0:
        return idx
    w = int(round(2.5 * fs))
    keep = []
    for i in idx:
        left = sig[max(0, i - w):i + 1].min()
        right = sig[i:min(n, i + w + 1)].min()
        if sig[i] - max(left, right) >= PEAK_PROMINENCE_REL * rms[i]:
            keep.append(i)
    return np.asarray(keep, dtype=int)


def _empty_window(t: float, still: bool) -> dict:
    return {"t": float(t), "rate_bpm": None, "cv": None, "still": bool(still), "quality": 0.0}


# --------------------------------------------------------------------------- public API
@F.safe(list)
def still_spans(t0: float, rate_hz: float, x, y=None, z=None) -> List[Tuple[float, float]]:
    """Still (motion-free) spans ``[(t_start, t_end), ...]`` in unix seconds.

    Same motion rule as ``breathing_windows``; pass the result to :func:`pauses`.
    """
    fs, arrs, is_acc = _axes(rate_hz, x, y, z)
    if fs is None or not math.isfinite(float(t0)):
        return []
    n = arrs[0].size
    if n < 2:
        return []
    blk, moving = _motion_blocks(fs, arrs, is_acc)
    return [(float(t0 + a / fs), float(t0 + b / fs))
            for a, b in _spans_from_blocks(t0, fs, n, blk, moving)]


@F.safe(list)
def breathing_windows(t0: float, rate_hz: float, x, y=None, z=None,
                      window_s: float = 60.0, hop_s: float = 30.0) -> List[dict]:
    """Per-window breathing rate.

    Returns ``[{"t": window centre (unix s), "rate_bpm": float|None, "cv": float|None,
    "still": bool, "quality": 0..1}, ...]``. ``cv`` is the coefficient of variation of the
    breath-to-breath intervals in the window (needs >= 3 intervals). A recording shorter than
    ``window_s`` but at least 30 s long is analysed as one window.
    """
    fs, arrs, is_acc = _axes(rate_hz, x, y, z)
    t0 = float(t0)
    if fs is None or not math.isfinite(t0):
        return []
    window_s, hop_s = float(window_s), float(hop_s)
    if not (window_s > 0 and hop_s > 0):
        return []
    if fs < 2.0 * BAND_HI_HZ * 1.1:
        return []
    n = arrs[0].size
    win = int(round(window_s * fs))
    hop = max(1, int(round(hop_s * fs)))
    if n < int(MIN_SPAN_S * fs):
        return []
    if n < win:
        win = n
    starts = list(range(0, n - win + 1, hop))
    blk, moving = _motion_blocks(fs, arrs, is_acc)
    out = []
    for s0 in starts:
        s1 = s0 + win
        tc = t0 + (s0 + s1) / 2.0 / fs
        b0, b1 = s0 // blk, max(s0 // blk, (s1 - 1) // blk)
        still = not bool(moving[b0:b1 + 1].any())
        if not still:
            out.append(_empty_window(tc, False))
            continue
        sig = _component(fs, [a[s0:s1] for a in arrs])
        if not np.any(sig):
            out.append(_empty_window(tc, True))
            continue
        fpk, frac = F.spectral_peak(sig, fs, BAND_LO_HZ, BAND_HI_HZ)
        spec_rate = 60.0 * fpk if fpk else None
        pk = _peaks(fs, sig)
        intervals = np.diff(pk) / fs if pk.size >= 2 else np.zeros(0)
        peak_rate = 60.0 / float(np.mean(intervals)) if intervals.size >= 2 else None
        # white noise gives frac ~0.2-0.38 (60 s window), real breathing ~0.6-0.95
        prom = float(np.clip((frac - 0.35) / (0.75 - 0.35), 0.0, 1.0))
        if peak_rate and spec_rate:
            rel = abs(peak_rate - spec_rate) / spec_rate
            agree = float(np.clip(1.0 - rel / 0.3, 0.0, 1.0))
        else:
            agree = 0.0
        # Both must hold: a prominent spectral line AND peak counting that agrees with it.
        quality = float(np.clip(prom * (0.5 + 0.5 * agree), 0.0, 1.0))
        if peak_rate and spec_rate and agree >= 0.5:
            rate = 0.5 * (peak_rate + spec_rate)
        else:
            rate = spec_rate
        cv = None
        if rate is None or not (MIN_RATE_BPM <= rate <= MAX_RATE_BPM) or quality < MIN_QUALITY:
            rate = None
        elif intervals.size >= 3:
            cv = float(np.std(intervals) / np.mean(intervals))
        out.append({"t": float(tc), "rate_bpm": None if rate is None else float(rate),
                    "cv": cv, "still": True, "quality": quality})
    return out


@F.safe(list)
def breath_times(t0: float, rate_hz: float, x, y=None, z=None) -> List[float]:
    """Individual breath peak times (unix s) over the whole span, still segments only.

    Each still span (>= 30 s) is band-passed on its own -- so movement never rings into it --
    and reduced to one principal component (posture cannot change inside a still span).
    """
    fs, arrs, is_acc = _axes(rate_hz, x, y, z)
    t0 = float(t0)
    if fs is None or not math.isfinite(t0) or fs < 2.0 * BAND_HI_HZ * 1.1:
        return []
    n = arrs[0].size
    if n < int(MIN_SPAN_S * fs):
        return []
    blk, moving = _motion_blocks(fs, arrs, is_acc)
    times: List[float] = []
    for a, b in _spans_from_blocks(t0, fs, n, blk, moving):
        if b - a < int(MIN_SPAN_S * fs):
            continue
        sig = _component(fs, [v[a:b] for v in arrs])
        for i in _peaks(fs, sig):
            times.append(float(t0 + (a + i + F.parabolic_offset(sig, int(i))) / fs))
    times.sort()
    return times


@F.safe(list)
def pauses(breaths: Sequence[float], still_spans: Optional[Iterable[Tuple[float, float]]] = None,
           min_gap_s: float = 10.0, max_gap_s: float = 120.0) -> List[dict]:
    """Gaps between consecutive breaths lasting ``min_gap_s``..``max_gap_s`` seconds.

    With ``still_spans`` given, a gap counts only if it lies entirely inside one still span
    (a gap that overlaps movement is "no data", not a pause). Gaps longer than ``max_gap_s``
    are treated as missing data. Returns ``[{"t": gap start, "duration_s": float}]``.
    """
    bt = F.to_array(breaths)
    if bt is None:
        return []
    bt = np.sort(bt[np.isfinite(bt)])
    if bt.size < 2:
        return []
    min_gap_s = float(min_gap_s)
    max_gap_s = float(max_gap_s) if max_gap_s is not None else math.inf
    spans = None
    if still_spans is not None:
        spans = []
        for sp in still_spans:
            try:
                s, e = float(sp[0]), float(sp[1])
            except (TypeError, ValueError, IndexError):
                continue
            if math.isfinite(s) and math.isfinite(e) and e > s:
                spans.append((s, e))
    out = []
    for a, b in zip(bt[:-1], bt[1:]):
        gap = float(b - a)
        if gap < min_gap_s or gap > max_gap_s:
            continue
        if spans is not None and not any(s <= a and b <= e for s, e in spans):
            continue
        out.append({"t": float(a), "duration_s": gap})
    return out
