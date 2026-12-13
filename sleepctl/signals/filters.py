"""Shared numpy-only DSP helpers for :mod:`sleepctl.signals`.

Everything here is deliberately scipy-free (scipy is not guaranteed on the production box).

* Band-pass filtering is a zero-phase FFT mask with raised-cosine transition bands, applied
  to a reflect-padded copy of the signal (reduces edge ringing; no phase delay, so peak times
  are not shifted -- important for beat timing).
* Peak detection mirrors ``scipy.signal.find_peaks`` semantics for the ``distance`` (refractory)
  rule: candidate local maxima are accepted greedily from the tallest down, and any candidate
  closer than ``distance`` samples to an accepted peak is dropped.

All helpers take/return ``numpy`` arrays; the public signal functions are responsible for
casting results to plain Python types.
"""

from __future__ import annotations

import functools
import math
from typing import Any, Callable, Optional, Sequence, Tuple

import numpy as np

__all__ = [
    "safe",
    "to_array",
    "fill_nonfinite",
    "prepare",
    "detrend",
    "fft_filter",
    "bandpass",
    "lowpass",
    "highpass",
    "moving_average",
    "find_peaks",
    "parabolic_offset",
    "envelope",
    "autocorr",
    "spectral_peak",
    "valid_rate",
    "as_list",
]


# --------------------------------------------------------------------------- robustness
def safe(default_factory: Callable[[], Any]) -> Callable:
    """Decorator: never raise; return ``default_factory()`` on any exception.

    The public API promises "garbage in -> empty result out". Inputs are validated explicitly
    first; this is the last-resort safety net (and also silences numpy floating warnings).
    """

    def deco(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                with np.errstate(all="ignore"):
                    return fn(*args, **kwargs)
            except Exception:  # noqa: BLE001 -- contract: never raise on bad input
                return default_factory()

        return wrapper

    return deco


def valid_rate(rate_hz: Any) -> Optional[float]:
    """Return ``rate_hz`` as a positive finite float, or None."""
    try:
        r = float(rate_hz)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(r) or r <= 0:
        return None
    return r


def _to_float(v: Any) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float("nan")
    return f


def to_array(values: Any) -> Optional[np.ndarray]:
    """Coerce a sequence to a 1-D float array. Non-numeric entries become NaN. None on failure."""
    if values is None or isinstance(values, (str, bytes, dict)):
        return None
    try:
        a = np.asarray(values, dtype=float)
    except (TypeError, ValueError):
        try:
            a = np.array([_to_float(v) for v in values], dtype=float)
        except TypeError:
            return None
    if a.ndim == 0:
        return None
    return a.ravel()


def fill_nonfinite(a: np.ndarray, max_bad_frac: float = 0.2) -> Optional[np.ndarray]:
    """Linearly interpolate over NaN/inf samples. None if more than ``max_bad_frac`` are bad."""
    if a.size == 0:
        return None
    good = np.isfinite(a)
    if good.all():
        return a.astype(float, copy=True)
    if good.sum() < 2 or (1.0 - good.mean()) > max_bad_frac:
        return None
    idx = np.arange(a.size)
    out = a.astype(float, copy=True)
    out[~good] = np.interp(idx[~good], idx[good], a[good])
    return out


def prepare(*series: Any, min_len: int = 1) -> Optional[list]:
    """Coerce one or more equally-sampled series to clean arrays truncated to a common length.

    ``None`` entries are skipped (so ``prepare(x, None, None)`` returns ``[x]``). Returns None
    when any non-None series is unusable or the common length is below ``min_len``.
    """
    arrs = []
    for s in series:
        if s is None:
            continue
        a = to_array(s)
        if a is None:
            return None
        arrs.append(a)
    if not arrs:
        return None
    n = min(a.size for a in arrs)
    if n < max(1, min_len):
        return None
    out = []
    for a in arrs:
        f = fill_nonfinite(a[:n])
        if f is None:
            return None
        out.append(f)
    return out


# --------------------------------------------------------------------------- filtering
def detrend(a: np.ndarray) -> np.ndarray:
    """Remove the least-squares straight line."""
    n = a.size
    if n < 2:
        return a - (a.mean() if n else 0.0)
    t = np.arange(n, dtype=float)
    t -= t.mean()
    slope = float(np.dot(t, a - a.mean()) / np.dot(t, t))
    return a - a.mean() - slope * t


def _next_pow2(n: int) -> int:
    return 1 << max(1, int(math.ceil(math.log2(max(2, n)))))


def fft_filter(a: np.ndarray, fs: float, lo: float = 0.0, hi: Optional[float] = None,
               lo_width: Optional[float] = None, hi_width: Optional[float] = None) -> np.ndarray:
    """Zero-phase FFT-mask filter passing ``[lo, hi]`` Hz.

    Gain is 1 inside the band and falls to 0 over raised-cosine transitions of width
    ``lo_width`` (below ``lo``; default ``0.5*lo``) and ``hi_width`` (above ``hi``; default
    ``0.25*hi``). ``lo=0`` gives a low-pass; ``hi=None`` (or >= Nyquist) a high-pass. The input is
    reflect-padded before the transform to tame circular wrap-around and edge ringing.
    """
    n = a.size
    if n < 4:
        return np.zeros(n)
    nyq = fs / 2.0
    hi_eff = None if hi is None or hi >= nyq else float(hi)
    lo_eff = max(0.0, float(lo))
    # Pad by ~2 periods of the lowest passband frequency (bounded by the signal length).
    f_ref = max(lo_eff, 0.05)
    pad = int(min(n - 1, max(8, round(2.0 * fs / f_ref))))
    x = np.pad(a - a.mean(), pad, mode="reflect")
    nfft = _next_pow2(x.size)
    spec = np.fft.rfft(x, nfft)
    f = np.fft.rfftfreq(nfft, 1.0 / fs)
    gain = np.ones_like(f)
    if lo_eff > 0:
        w = lo_width if lo_width is not None else 0.5 * lo_eff
        w = max(w, 1e-9)
        start = lo_eff - w
        gain[f <= start] = 0.0
        tr = (f > start) & (f < lo_eff)
        gain[tr] *= 0.5 - 0.5 * np.cos(np.pi * (f[tr] - start) / w)
    if hi_eff is not None:
        w = hi_width if hi_width is not None else 0.25 * hi_eff
        w = max(w, 1e-9)
        stop = hi_eff + w
        gain[f >= stop] = 0.0
        tr = (f > hi_eff) & (f < stop)
        gain[tr] *= 0.5 + 0.5 * np.cos(np.pi * (f[tr] - hi_eff) / w)
    y = np.fft.irfft(spec * gain, nfft)[pad:pad + n]
    if lo_eff == 0:
        y = y + a.mean()
    return y


def bandpass(a: np.ndarray, fs: float, lo: float, hi: float, **kw) -> np.ndarray:
    return fft_filter(a, fs, lo, hi, **kw)


def lowpass(a: np.ndarray, fs: float, hi: float, **kw) -> np.ndarray:
    return fft_filter(a, fs, 0.0, hi, **kw)


def highpass(a: np.ndarray, fs: float, lo: float, **kw) -> np.ndarray:
    return fft_filter(a, fs, lo, None, **kw)


def moving_average(a: np.ndarray, n: int) -> np.ndarray:
    """Centred moving average of ``n`` samples; edges averaged over the available samples."""
    n = int(max(1, n))
    if n == 1 or a.size == 0:
        return a.astype(float, copy=True)
    k = np.ones(n)
    num = np.convolve(a, k, mode="same")
    den = np.convolve(np.ones(a.size), k, mode="same")
    return num / den


# --------------------------------------------------------------------------- peaks
def find_peaks(a: np.ndarray, distance: float = 1, height: Optional[float] = None,
               prominence: Optional[float] = None, wlen: Optional[int] = None) -> np.ndarray:
    """Indices of local maxima, refractory ``distance`` samples, tallest-first.

    ``prominence`` is a *windowed* prominence: peak height minus the higher of the two minima
    found within ``wlen`` samples (default ``2*distance``) on either side. Cheaper than the
    full topographic definition and adequate for quasi-periodic physiological signals.
    """
    n = a.size
    if n < 3:
        return np.zeros(0, dtype=int)
    d = a[1:] - a[:-1]
    # rising into i, then non-rising out of i (first sample of a plateau counts)
    cand = np.where((d[:-1] > 0) & (d[1:] <= 0))[0] + 1
    if cand.size == 0:
        return cand
    if height is not None:
        cand = cand[a[cand] >= height]
    if prominence is not None and cand.size:
        w = int(wlen if wlen is not None else max(2, round(2 * distance)))
        keep = []
        for i in cand:
            left = a[max(0, i - w):i + 1].min()
            right = a[i:min(n, i + w + 1)].min()
            if a[i] - max(left, right) >= prominence:
                keep.append(i)
        cand = np.asarray(keep, dtype=int)
    dist = int(math.ceil(distance)) if distance and distance > 1 else 1
    if dist <= 1 or cand.size < 2:
        return np.sort(cand)
    order = cand[np.argsort(-a[cand], kind="stable")]
    taken = np.zeros(n, dtype=bool)
    keep = []
    for i in order:
        lo, hi = max(0, i - dist + 1), min(n, i + dist)
        if taken[lo:hi].any():
            continue
        taken[i] = True
        keep.append(i)
    return np.sort(np.asarray(keep, dtype=int))


def parabolic_offset(a: np.ndarray, i: int) -> float:
    """Sub-sample offset (-0.5..0.5) of the vertex of a parabola through a[i-1], a[i], a[i+1]."""
    if i <= 0 or i >= a.size - 1:
        return 0.0
    y0, y1, y2 = a[i - 1], a[i], a[i + 1]
    den = y0 - 2.0 * y1 + y2
    if den == 0 or not np.isfinite(den):
        return 0.0
    off = 0.5 * (y0 - y2) / den
    return float(np.clip(off, -0.5, 0.5))


# --------------------------------------------------------------------------- spectral
def envelope(a: np.ndarray) -> np.ndarray:
    """Magnitude of the analytic signal (FFT Hilbert transform)."""
    n = a.size
    if n < 2:
        return np.abs(a)
    spec = np.fft.fft(a)
    h = np.zeros(n)
    h[0] = 1.0
    if n % 2 == 0:
        h[n // 2] = 1.0
        h[1:n // 2] = 2.0
    else:
        h[1:(n + 1) // 2] = 2.0
    return np.abs(np.fft.ifft(spec * h))


def autocorr(a: np.ndarray, max_lag: int) -> np.ndarray:
    """Biased, normalised autocorrelation for lags 0..max_lag (ac[0] == 1)."""
    x = a - a.mean()
    n = x.size
    if n < 2:
        return np.zeros(max_lag + 1)
    nfft = _next_pow2(2 * n)
    s = np.fft.rfft(x, nfft)
    ac = np.fft.irfft(s * np.conj(s), nfft)[:max_lag + 1]
    if ac[0] <= 0:
        return np.zeros(max_lag + 1)
    out = ac / ac[0]
    if out.size < max_lag + 1:
        out = np.concatenate([out, np.zeros(max_lag + 1 - out.size)])
    return out


def spectral_peak(a: np.ndarray, fs: float, lo: float, hi: float,
                  min_pad: int = 8) -> Tuple[Optional[float], float]:
    """Dominant frequency in ``[lo, hi]`` Hz and its *prominence*.

    Hann-windowed, zero-padded periodogram with parabolic peak interpolation. Prominence is the
    fraction of in-band power within one main-lobe half-width (2/T Hz) of the peak: ~1 for a
    clean sinusoid, ~(4/T)/(hi-lo) for white noise.
    """
    n = a.size
    if n < 8:
        return None, 0.0
    x = (a - a.mean()) * np.hanning(n)
    nfft = _next_pow2(max(min_pad * n, 1024))
    p = np.abs(np.fft.rfft(x, nfft)) ** 2
    f = np.fft.rfftfreq(nfft, 1.0 / fs)
    band = (f >= lo) & (f <= hi)
    if not band.any():
        return None, 0.0
    idx = np.where(band)[0]
    total = p[idx].sum()
    if total <= 0 or not np.isfinite(total):
        return None, 0.0
    k = idx[np.argmax(p[idx])]
    off = parabolic_offset(p, int(k))
    fpk = float(f[k] + off * (f[1] - f[0]))
    half = 2.0 * fs / n
    near = band & (np.abs(f - fpk) <= half)
    frac = float(p[near].sum() / total)
    return fpk, frac


def as_list(a: Sequence[float]) -> list:
    """Plain-Python float list."""
    return [float(v) for v in a]
