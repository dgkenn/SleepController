"""Shared beat-list helpers for the bcg / ecg / ppg detectors (internal)."""

from __future__ import annotations

from typing import Optional, Sequence, Tuple

import numpy as np

MIN_IBI_MS = 250.0     # 240 bpm
MAX_IBI_MS = 2000.0    # 30 bpm
REL_TOL = 0.30         # IBI must be within +/-30 % of the local (9-beat) median


def empty() -> dict:
    return {"beats": [], "ibis_ms": [], "hr_bpm": None, "quality": 0.0}


def clean_ibis(beats: Sequence[float], pair_ok: Optional[Sequence[bool]] = None
               ) -> Tuple[np.ndarray, float]:
    """Consecutive-beat intervals (ms) with artefacts removed, and the kept fraction.

    Removes intervals outside 250-2000 ms, intervals flagged by ``pair_ok`` (e.g. spanning a
    rejected segment) and intervals deviating > 30 % from the running 9-interval median
    (missed / extra beats, ectopy).
    """
    b = np.asarray(beats, dtype=float)
    if b.size < 2:
        return np.zeros(0), 0.0
    ibi = np.diff(b) * 1000.0
    ok = (ibi >= MIN_IBI_MS) & (ibi <= MAX_IBI_MS)
    if pair_ok is not None:
        ok &= np.asarray(pair_ok, dtype=bool)
    if ok.sum() == 0:
        return np.zeros(0), 0.0
    med = np.empty_like(ibi)
    for i in range(ibi.size):
        lo, hi = max(0, i - 4), min(ibi.size, i + 5)
        w = ibi[lo:hi][ok[lo:hi]]
        med[i] = np.median(w) if w.size else np.nan
    ok &= np.abs(ibi - med) <= REL_TOL * med
    return ibi[ok], float(ok.sum() / ibi.size)


def result(beats: Sequence[float], ibis_ms: np.ndarray, quality: float) -> dict:
    hr = 60000.0 / float(np.median(ibis_ms)) if len(ibis_ms) else None
    return {
        "beats": [float(t) for t in beats],
        "ibis_ms": [float(v) for v in ibis_ms],
        "hr_bpm": None if hr is None else float(hr),
        "quality": float(np.clip(quality, 0.0, 1.0)),
    }


def pick_period(ac: np.ndarray, lag_lo: int, lag_hi: int, half_ratio: float = 0.75
                ) -> Tuple[Optional[float], float]:
    """Dominant period (in samples, sub-sample refined) from an autocorrelation.

    Takes the highest local maximum in ``[lag_lo, lag_hi]``; if a local maximum near half that
    lag (still >= ``lag_lo``) reaches ``half_ratio`` of its height, the shorter period wins
    (guards against locking onto every second beat). Returns (lag, ac height).
    """
    lag_hi = min(lag_hi, ac.size - 2)
    if lag_lo < 1 or lag_hi <= lag_lo:
        return None, 0.0
    seg = ac[lag_lo - 1:lag_hi + 2]
    d = np.diff(seg)
    loc = np.where((d[:-1] > 0) & (d[1:] <= 0))[0] + lag_lo
    if loc.size == 0:
        return None, 0.0
    best = int(loc[np.argmax(ac[loc])])
    h = float(ac[best])
    half = [int(c) for c in loc if abs(c - best / 2.0) <= max(2.0, 0.1 * best)]
    if half:
        c = max(half, key=lambda i: ac[i])
        if ac[c] >= half_ratio * h:
            best, h = c, float(ac[c])
    y0, y1, y2 = ac[best - 1], ac[best], ac[best + 1]
    den = y0 - 2 * y1 + y2
    off = 0.5 * (y0 - y2) / den if den != 0 else 0.0
    return float(best + np.clip(off, -0.5, 0.5)), h
