"""Active stand test: heart-rate response to standing up.

Standard autonomic function test (Ewing et al. 1978, "Immediate heart-rate response to standing:
simple test for autonomic neuropathy in diabetes", BMJ 1:145-147; Ewing & Clarke 1982,
BMJ 285:916-918). On standing, HR rises to a peak around the 15th beat (vagal withdrawal) and
falls back to a relative bradycardia around the 30th beat (baroreflex); the **30:15 ratio**
(longest RR around beat 30 / shortest RR around beat 15) is >= 1.04 in healthy adults and
<= 1.00 suggests impaired cardiovagal function. Here "around beat 15" = beats 10-20 and "around
beat 30" = beats 25-35 after the stand (beat 1 = first beat after ``t_stand``; RR interval *k*
ends at beat *k*).

Input is a list of beat times (unix s) from any detector; RR intervals outside 300-2000 ms are
discarded. This is a wellness measure, not a clinical autonomic test (no BP, no supine rest
standardisation).
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np

from . import filters as F

MIN_BEFORE_S = 20.0
MIN_AFTER_S = 30.0
LYING_WINDOW_S = 60.0
PEAK_WINDOW_S = 20.0
WIN_30S = (25.0, 35.0)

__all__ = ["stand_test"]


def _ok(ibi_s: np.ndarray) -> np.ndarray:
    return (ibi_s >= 0.3) & (ibi_s <= 2.0)


@F.safe(lambda: None)
def stand_test(beats: Sequence[float], t_stand: float) -> Optional[dict]:
    """HR response to standing at ``t_stand`` (unix s).

    Returns None unless beats cover >= 20 s before and >= 30 s after ``t_stand``. Otherwise
    ``{"hr_lying", "hr_peak", "hr_30s", "rise_bpm", "ratio_30_15", "rmssd_lying_ms"}`` (floats;
    ``ratio_30_15`` / ``rmssd_lying_ms`` / ``hr_30s`` may be None when their beats are missing):

    * ``hr_lying`` -- 60 / mean RR over the (up to) 60 s before standing;
    * ``hr_peak`` -- max of the 5-beat rolling mean HR for beats 0-20 s after standing;
    * ``hr_30s`` -- 60 / mean RR of beats 25-35 s after standing;
    * ``rise_bpm`` -- ``hr_peak - hr_lying``;
    * ``ratio_30_15`` -- Ewing 30:15 ratio (needs >= 35 beats after standing);
    * ``rmssd_lying_ms`` -- RMSSD of the lying RR intervals.
    """
    b = F.to_array(beats)
    try:
        ts = float(t_stand)
    except (TypeError, ValueError):
        return None
    if b is None or not math.isfinite(ts):
        return None
    b = np.unique(b[np.isfinite(b)])
    if b.size < 10:
        return None
    if b[0] > ts - MIN_BEFORE_S or b[-1] < ts + MIN_AFTER_S:
        return None
    rr = np.diff(b)
    rr_end = b[1:]
    ok = _ok(rr)

    lying = ok & (rr_end <= ts) & (rr_end > ts - LYING_WINDOW_S) & (b[:-1] >= ts - LYING_WINDOW_S)
    if lying.sum() < 5:
        return None
    rr_lying = rr[lying]
    hr_lying = 60.0 / float(np.mean(rr_lying))
    # RMSSD only over successive pairs that are both lying intervals
    li = np.where(lying)[0]
    succ = np.diff(li) == 1
    d = np.diff(rr)[li[:-1][succ]] if li.size > 1 else np.zeros(0)
    rmssd = float(math.sqrt(float(np.mean((d * 1000.0) ** 2)))) if d.size else None

    after = rr_end > ts
    # 5-beat rolling mean over the peak window
    pk_idx = np.where(after & (rr_end <= ts + PEAK_WINDOW_S))[0]
    hr_peak = None
    for i in pk_idx:
        w = rr[max(0, i - 4):i + 1]
        wok = _ok(w)
        if wok.sum() < 3:
            continue
        h = 60.0 / float(np.mean(w[wok]))
        hr_peak = h if hr_peak is None else max(hr_peak, h)
    if hr_peak is None:
        return None
    w30 = ok & (rr_end >= ts + WIN_30S[0]) & (rr_end <= ts + WIN_30S[1])
    hr_30 = 60.0 / float(np.mean(rr[w30])) if w30.any() else None

    # Ewing 30:15 -- beat numbering after standing
    first = int(np.searchsorted(b, ts, side="right"))   # index of beat 1
    ratio = None

    def rr_ending_at(k_lo: int, k_hi: int) -> np.ndarray:
        idx = [first + k - 1 for k in range(k_lo, k_hi + 1)]   # beat index
        idx = [j for j in idx if 1 <= j < b.size]
        vals = np.asarray([b[j] - b[j - 1] for j in idx])
        return vals[_ok(vals)] if vals.size else vals

    r15 = rr_ending_at(10, 20)
    r30 = rr_ending_at(25, 35)
    if r15.size and r30.size and first + 35 - 1 < b.size:
        ratio = float(r30.max() / r15.min())

    return {
        "hr_lying": float(hr_lying),
        "hr_peak": float(hr_peak),
        "hr_30s": None if hr_30 is None else float(hr_30),
        "rise_bpm": float(hr_peak - hr_lying),
        "ratio_30_15": ratio,
        "rmssd_lying_ms": rmssd,
    }
