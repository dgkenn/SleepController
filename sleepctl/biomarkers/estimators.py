"""Pure biomarker estimators: beat intervals, breathing, rest-activity and rhythm.

Everything here is a function of plain numbers (no database, no clock) so each estimator can be
checked against synthetic signals with a known answer (tests/test_biomarker_estimators.py).
Definitions follow the cited methods papers; where this implementation simplifies one, the
docstring says how (and docs/BIOMARKERS.md repeats it).

Beat series are ``[(t, rr_ms), ...]``: ``t`` is the unix time of the beat that ENDS the interval.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

Beat = Tuple[float, float]

#: Artefact filter (spec): an interval outside 300-2000 ms, or one that differs from the previous
#: accepted interval by more than 20 %, is dropped and ends the run.
RR_MIN_MS = 300.0
RR_MAX_MS = 2000.0
MAX_JUMP = 0.20
#: Two consecutive beats further apart in time than their interval says (by more than this) are
#: not continuous: a capture window ended, the sensor lost contact, or the row clocks disagree.
MAX_GAP_S = 3.0
#: Beat-pattern markers need clean continuous runs at least this long.
MIN_RUN_S = 300.0


# ----------------------------------------------------------------------------- beat runs
def clean_runs(beats: Sequence[Beat], min_run_s: float = MIN_RUN_S,
               max_gap_s: float = MAX_GAP_S) -> Tuple[List[List[Beat]], dict]:
    """Split a beat series into clean continuous runs.

    A beat is dropped (and the current run ended) when its interval is outside
    ``RR_MIN_MS``..``RR_MAX_MS`` or jumps more than ``MAX_JUMP`` from the previous accepted beat.
    A time discontinuity (the beat does not follow the previous one by its own interval, within
    ``max_gap_s``) also ends the run. Only runs of at least ``min_run_s`` are returned.

    Returns ``(runs, stats)`` where stats has ``n_beats``, ``n_dropped``, ``longest_run_s`` and
    ``clean_s`` (total duration of the returned runs)."""
    runs: List[List[Beat]] = []
    cur: List[Beat] = []
    dropped = 0
    longest = 0.0

    def _close():
        nonlocal cur, longest
        if cur:
            dur = sum(r for _, r in cur) / 1000.0
            longest = max(longest, dur)
            if dur >= min_run_s:
                runs.append(cur)
        cur = []

    for t, rr in sorted((float(a), float(b)) for a, b in beats
                        if a is not None and b is not None):
        if not (math.isfinite(t) and math.isfinite(rr)) or not (RR_MIN_MS <= rr <= RR_MAX_MS):
            dropped += 1
            _close()
            continue
        if cur:
            pt, prr = cur[-1]
            gap = (t - rr / 1000.0) - pt
            if abs(gap) > max_gap_s:
                _close()
            elif abs(rr - prr) > MAX_JUMP * prr:
                dropped += 1
                _close()
                continue
        cur.append((t, rr))
    _close()
    stats = {"n_beats": len(beats), "n_dropped": dropped, "longest_run_s": round(longest, 1),
             "clean_s": round(sum(sum(r for _, r in run) for run in runs) / 1000.0, 1)}
    return runs, stats


def rmssd(rr: Sequence[float]) -> Optional[float]:
    """Root mean square of successive differences (ms), or None with < 10 intervals."""
    x = np.asarray(rr, float)
    if x.size < 10:
        return None
    d = np.diff(x)
    return float(np.sqrt(np.mean(d * d)))


def segments(run: Sequence[Beat], seg_s: float = 300.0) -> List[List[Beat]]:
    """Consecutive non-overlapping segments of ``seg_s`` seconds of beats from one run (a short
    tail is dropped)."""
    out: List[List[Beat]] = []
    cur: List[Beat] = []
    acc = 0.0
    for b in run:
        cur.append(b)
        acc += b[1] / 1000.0
        if acc >= seg_s:
            out.append(cur)
            cur, acc = [], 0.0
    return out


# ----------------------------------------------------------------- deceleration capacity
def deceleration_capacity(runs: Sequence[Sequence[float]], max_change: float = 0.05
                          ) -> Tuple[Optional[float], int]:
    """Deceleration capacity by phase-rectified signal averaging (Bauer et al. 2006).

    Anchors are intervals longer than their predecessor (a deceleration); as in Bauer's method,
    anchors whose change exceeds ``max_change`` (5 %) are excluded as likely artefacts. Windows
    around the anchors are aligned and averaged to X(-2), X(-1), X(0), X(1) and
    ``DC = (X(0) + X(1) - X(-1) - X(-2)) / 4`` (ms). Anchors are taken within each run only (a
    window never spans two runs). Returns ``(dc, n_anchors)``."""
    sums = np.zeros(4)
    n = 0
    for run in runs:
        x = np.asarray(run, float)
        if x.size < 4:
            continue
        i = np.arange(2, x.size - 1)
        prev = x[i - 1]
        ok = (x[i] > prev) & (x[i] <= prev * (1.0 + max_change))
        idx = i[ok]
        if idx.size == 0:
            continue
        sums += np.array([x[idx - 2].sum(), x[idx - 1].sum(), x[idx].sum(), x[idx + 1].sum()])
        n += int(idx.size)
    if n == 0:
        return None, 0
    xm2, xm1, x0, x1 = sums / n
    return float((x0 + x1 - xm1 - xm2) / 4.0), n


# --------------------------------------------------------------- heart-rate fragmentation
def fragmentation(runs: Sequence[Sequence[float]]) -> Optional[Dict[str, float]]:
    """Heart-rate fragmentation indices (Costa, Davis & Goldberger 2017), pooled over runs.

    With dNN_i = NN_{i+1} - NN_i and its sign (+, -, or 0), a *segment* is a maximal stretch of
    equal signs (an acceleration or deceleration segment, or a flat one) and an *inflection
    point* is where the sign changes.

    * ``pip``  -- percentage of inflection points (of the NN intervals);
    * ``ials`` -- inverse of the average segment length;
    * ``pss``  -- percentage of NN intervals in short segments (length < 3);
    * ``pas``  -- percentage of NN intervals in alternation segments (>= 4 consecutive segments
      of length 1, i.e. the sign flips at every beat).

    Higher PIP/IALS/PSS/PAS = more fragmented. Returns None with fewer than 50 intervals."""
    n_nn = n_infl = 0
    seg_lens: List[int] = []
    alt_total = 0
    for run in runs:
        x = np.asarray(run, float)
        if x.size < 4:
            continue
        s = np.sign(np.diff(x)).astype(int)
        n_nn += int(x.size)
        n_infl += int(np.count_nonzero(s[1:] != s[:-1]))
        lens: List[int] = []
        k = 1
        for a, b in zip(s[:-1], s[1:]):
            if a == b:
                k += 1
            else:
                lens.append(k)
                k = 1
        lens.append(k)
        seg_lens += lens
        # alternation segments: runs of >= 4 consecutive length-1 segments
        streak = 0
        for L in lens + [0]:
            if L == 1:
                streak += 1
            else:
                if streak >= 4:
                    alt_total += streak
                streak = 0
    total = sum(seg_lens)
    if n_nn < 50 or total == 0:
        return None
    return {"pip": 100.0 * n_infl / n_nn,
            "ials": 1.0 / (total / len(seg_lens)),
            "pss": 100.0 * sum(L for L in seg_lens if L < 3) / total,
            "pas": 100.0 * alt_total / total}


# ------------------------------------------------------------------------------- DFA alpha1
def dfa_alpha1(rr: Sequence[float], n_min: int = 4, n_max: int = 16) -> Optional[float]:
    """Short-term detrended fluctuation exponent alpha1 (Peng et al. 1995; box sizes 4-16 beats
    as in Huikuri et al. 2000). Boxes are taken from both ends of the integrated series so every
    beat is used. ~0.5 for white noise, ~1.0 for 1/f-like series, ~1.5 for Brownian ones.
    None with fewer than 100 intervals."""
    x = np.asarray(rr, float)
    if x.size < 100:
        return None
    y = np.cumsum(x - x.mean())
    ns, fs = [], []
    for n in range(n_min, n_max + 1):
        k = y.size // n
        if k < 4:
            break
        resid = []
        for seg in (y[:k * n].reshape(k, n), y[y.size - k * n:].reshape(k, n)):
            t = np.arange(n, dtype=float)
            # linear detrend of every box at once (least squares on a shared design)
            tm = t - t.mean()
            slope = (seg - seg.mean(axis=1, keepdims=True)) @ tm / (tm @ tm)
            fit = seg.mean(axis=1, keepdims=True) + np.outer(slope, tm)
            resid.append(((seg - fit) ** 2).mean(axis=1))
        f = math.sqrt(float(np.mean(np.concatenate(resid))))
        if f > 0:
            ns.append(math.log(n))
            fs.append(math.log(f))
    if len(ns) < 4:
        return None
    return float(np.polyfit(ns, fs, 1)[0])


# ----------------------------------------------------------- cardiopulmonary coupling (CPC)
CPC_FS = 2.0
CPC_WIN = 512            # samples per window (256 s at 2 Hz)
CPC_SEG = 256            # Welch sub-window (3 sub-windows, 50 % overlap, as Thomas 2005)
CPC_HOP = 256
HF_BAND = (0.1, 0.4)
LF_BAND = (0.01, 0.1)
VLF_BAND = (0.0039, 0.01)


def _welch_coupling(x: np.ndarray, y: np.ndarray, fs: float, nseg: int):
    """Frequencies and coherence^2 x |cross-spectrum| of two equal-length signals, Welch-averaged
    over Hann-windowed sub-windows with 50 % overlap."""
    step = nseg // 2
    w = np.hanning(nseg)
    pxx = pyy = pxy = 0.0
    k = 0
    for s in range(0, x.size - nseg + 1, step):
        a = x[s:s + nseg]
        b = y[s:s + nseg]
        a = (a - a.mean()) * w
        b = (b - b.mean()) * w
        fa, fb = np.fft.rfft(a), np.fft.rfft(b)
        pxx = pxx + (fa * fa.conj()).real
        pyy = pyy + (fb * fb.conj()).real
        pxy = pxy + fa.conj() * fb
        k += 1
    if k == 0:
        return None, None
    pxx, pyy, pxy = pxx / k, pyy / k, pxy / k
    denom = pxx * pyy
    coh = np.where(denom > 0, np.abs(pxy) ** 2 / np.where(denom > 0, denom, 1.0), 0.0)
    freqs = np.fft.rfftfreq(nseg, 1.0 / fs)
    return freqs, coh * np.abs(pxy)


def cpc_windows(beats: Sequence[Beat], resp: Sequence[Tuple[float, float]],
                fs: float = CPC_FS) -> List[dict]:
    """Cardiopulmonary coupling (after Thomas et al. 2005) of a beat-interval series and a
    simultaneous respiration signal.

    Both are resampled to 2 Hz over their common span; each 256 s window (hop 128 s) is split
    into three 128 s Hann sub-windows (50 % overlap), and the product of the squared coherence
    and the cross-spectral power is summed in the high (0.1-0.4 Hz), low (0.01-0.1 Hz) and very
    low (0.0039-0.01 Hz) frequency bands. Simplification vs the original (which used 8.5-min
    windows of ECG-derived respiration and fixed published thresholds): a window is classed by
    its dominant band, ``hfc`` when high-frequency coupling exceeds low- and very-low-frequency
    coupling. Returns ``[{"t", "hfc", "lfc", "vlfc", "class"}]``."""
    if len(beats) < 10 or len(resp) < 10:
        return []
    bt = np.asarray([b[0] for b in beats], float)
    br = np.asarray([b[1] for b in beats], float)
    rt = np.asarray([r[0] for r in resp], float)
    rv = np.asarray([r[1] for r in resp], float)
    lo, hi = max(bt[0], rt[0]), min(bt[-1], rt[-1])
    if hi - lo < CPC_WIN / fs:
        return []
    grid = np.arange(lo, hi, 1.0 / fs)
    x = np.interp(grid, bt, br)
    y = np.interp(grid, rt, rv)
    out = []
    for s in range(0, grid.size - CPC_WIN + 1, CPC_HOP):
        xa = x[s:s + CPC_WIN]
        ya = y[s:s + CPC_WIN]
        # linear detrend of each window
        tt = np.arange(CPC_WIN, dtype=float)
        xa = xa - np.polyval(np.polyfit(tt, xa, 1), tt)
        ya = ya - np.polyval(np.polyfit(tt, ya, 1), tt)
        f, cp = _welch_coupling(xa, ya, fs, CPC_SEG)
        if f is None:
            continue

        def band(b):
            m = (f >= b[0]) & (f < b[1])
            return float(cp[m].sum())
        hf, lf, vlf = band(HF_BAND), band(LF_BAND), band(VLF_BAND)
        cls = "hfc" if hf > lf and hf > vlf else ("lfc" if lf >= vlf else "vlfc")
        out.append({"t": float(grid[s] + CPC_WIN / fs / 2.0), "hfc": hf, "lfc": lf,
                    "vlfc": vlf, "class": cls})
    return out


def hfc_fraction(windows: Sequence[dict]) -> Optional[float]:
    if not windows:
        return None
    return sum(1 for w in windows if w["class"] == "hfc") / len(windows)


# ------------------------------------------------------------------- sleep regularity index
def sleep_regularity_index(days: Sequence[Optional[Sequence[int]]]) -> Tuple[Optional[float], int]:
    """Sleep Regularity Index (Phillips et al. 2017): the probability that you are in the same
    state (asleep/awake) at any two time points 24 h apart, rescaled to -100..100
    (``SRI = -100 + 200 * P(same)``); 100 = identical schedules every day, 0 = random.

    ``days`` is consecutive days of equal-length 0/1 epoch vectors (1 = asleep), ``None`` where
    a day is unobserved; only pairs of consecutive observed days count. Returns
    ``(sri, n_pairs)``."""
    agree = total = 0
    pairs = 0
    for a, b in zip(days[:-1], days[1:]):
        if a is None or b is None:
            continue
        x, y = np.asarray(a, int), np.asarray(b, int)
        if x.size != y.size or x.size == 0:
            continue
        agree += int(np.count_nonzero(x == y))
        total += int(x.size)
        pairs += 1
    if pairs == 0:
        return None, 0
    return -100.0 + 200.0 * agree / total, pairs


# ------------------------------------------------------- non-parametric rest-activity rhythm
def rest_activity(days: Sequence[Optional[Sequence[float]]]) -> Optional[Dict[str, float]]:
    """Non-parametric rest-activity indices (Van Someren et al. 1999) from hourly activity.

    ``days`` is consecutive days of 24 hourly activity values (``None`` = unobserved day).
    * IS (interdaily stability, 0..1): how alike the days are;
      ``IS = N * sum_h (xbar_h - xbar)^2 / (p * sum_i (x_i - xbar)^2)``, p = 24.
    * IV (intradaily variability, 0..~2): hour-to-hour fragmentation, over consecutive observed
      hours only; ``IV = N * sum (x_i - x_{i-1})^2 / ((N - 1) * sum (x_i - xbar)^2)``.
    * M10 / L5: the most active 10 h and least active 5 h of the average day (circular), with
      their start hours; ``RA = (M10 - L5) / (M10 + L5)``.
    None with fewer than 3 observed days or no variance."""
    obs = [np.asarray(d, float) for d in days if d is not None]
    if len(obs) < 3 or any(d.size != 24 for d in obs):
        return None
    allx = np.concatenate(obs)
    xbar = allx.mean()
    ss = float(((allx - xbar) ** 2).sum())
    if ss <= 0:
        return None
    N = allx.size
    prof = np.mean(np.vstack(obs), axis=0)
    is_ = N * float(((prof - xbar) ** 2).sum()) / (24.0 * ss)
    # IV over contiguous stretches of observed days
    num = 0.0
    ndiff = 0
    block: List[float] = []
    for d in list(days) + [None]:
        if d is None:
            if len(block) > 1:
                b = np.asarray(block)
                num += float((np.diff(b) ** 2).sum())
                ndiff += b.size - 1
            block = []
        else:
            block += list(np.asarray(d, float))
    iv = (N * num) / (ndiff * ss) if ndiff else None
    ext = np.concatenate([prof, prof])
    m10 = [(ext[h:h + 10].mean(), h) for h in range(24)]
    l5 = [(ext[h:h + 5].mean(), h) for h in range(24)]
    M10, m10h = max(m10)
    L5, l5h = min(l5)
    ra = (M10 - L5) / (M10 + L5) if (M10 + L5) > 0 else None
    return {"is": float(is_), "iv": None if iv is None else float(iv),
            "ra": None if ra is None else float(ra), "m10": float(M10), "l5": float(L5),
            "m10_start_h": int(m10h), "l5_start_h": int(l5h), "days": len(obs)}


# ---------------------------------------------------------------------------------- cosinor
def cosinor(t_hours: Sequence[float], y: Sequence[float], period_h: float = 24.0
            ) -> Optional[Dict[str, float]]:
    """Single-component cosinor (Cornelissen 2014): least squares fit of
    ``y = M + A cos(2 pi (t - phi) / period)``. ``t_hours`` is clock time in hours (any origin
    whose zero is local midnight). Returns MESOR, amplitude, acrophase (clock hour of the peak,
    0..24) and R^2; None with fewer than 6 points."""
    t = np.asarray(t_hours, float)
    v = np.asarray(y, float)
    if t.size < 6 or t.size != v.size:
        return None
    w = 2.0 * math.pi * t / period_h
    X = np.column_stack([np.ones_like(t), np.cos(w), np.sin(w)])
    coef, *_ = np.linalg.lstsq(X, v, rcond=None)
    m, b, g = (float(c) for c in coef)
    amp = math.hypot(b, g)
    acro = (math.atan2(g, b) * period_h / (2.0 * math.pi)) % period_h
    fit = X @ coef
    ss_tot = float(((v - v.mean()) ** 2).sum())
    r2 = 1.0 - float(((v - fit) ** 2).sum()) / ss_tot if ss_tot > 0 else 0.0
    return {"mesor": m, "amplitude": amp, "acrophase_h": acro, "r2": r2, "n": int(t.size)}


# ----------------------------------------------------------------------------- small helpers
def energy_mean_db(levels: Sequence[float]) -> Optional[float]:
    """Energy (equivalent-continuous) average of sound levels in dB: 10 log10(mean 10^(L/10))."""
    x = [float(v) for v in levels if v is not None and math.isfinite(float(v))]
    if not x:
        return None
    return 10.0 * math.log10(sum(10.0 ** (v / 10.0) for v in x) / len(x))


def rolling_nadir(samples: Sequence[Tuple[float, float]], window_s: float = 300.0
                  ) -> Optional[Tuple[float, float]]:
    """(time, value) of the lowest ``window_s`` rolling mean of per-minute medians, or None.
    A window needs at least half the minutes the series' own sampling density would put in it
    (so a reading every 5 min needs one, a reading every few seconds needs three of five)."""
    if not samples:
        return None
    by_min: Dict[int, List[float]] = {}
    for t, v in samples:
        by_min.setdefault(int(t // 60), []).append(float(v))
    mins = sorted(by_min)
    med = {m: float(np.median(by_min[m])) for m in mins}
    w = max(1, int(round(window_s / 60.0)))
    step = float(np.median(np.diff(mins))) if len(mins) > 1 else 1.0
    need = max(1, int(math.ceil(0.5 * w / max(1.0, step))))
    best = None
    for m in mins:
        vals = [med[k] for k in range(m, m + w) if k in med]
        if len(vals) < need:
            continue
        mv = sum(vals) / len(vals)
        if best is None or mv < best[1]:
            best = ((m + w / 2.0) * 60.0, mv)
    return best


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularized incomplete beta (Numerical Recipes)."""
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > 1e-30 else 1e-30)
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > 1e-30 else 1e-30)
        c = 1.0 + aa / c if abs(c) > 1e-30 else 1e-30
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > 1e-30 else 1e-30)
        c = 1.0 + aa / c if abs(c) > 1e-30 else 1e-30
        de = d * c
        h *= de
        if abs(de - 1.0) < 3e-12:
            break
    return h


def _betai(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    lb = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    bt = math.exp(lb + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def t_two_sided_p(t: float, df: int) -> float:
    """Two-sided p-value of Student's t with ``df`` degrees of freedom."""
    if df <= 0 or not math.isfinite(t):
        return 1.0
    return _betai(df / 2.0, 0.5, df / (df + t * t))


def linear_trend(x: Sequence[float], y: Sequence[float]) -> Optional[Dict[str, float]]:
    """OLS slope of y on x with its two-sided p-value (t-test on the slope). None with < 6
    points or no spread in x."""
    xa, ya = np.asarray(x, float), np.asarray(y, float)
    n = xa.size
    if n < 6:
        return None
    xm, ym = xa.mean(), ya.mean()
    sxx = float(((xa - xm) ** 2).sum())
    if sxx <= 0:
        return None
    slope = float(((xa - xm) * (ya - ym)).sum() / sxx)
    resid = ya - (ym + slope * (xa - xm))
    s2 = float((resid ** 2).sum()) / (n - 2)
    if s2 <= 0:
        return {"slope": slope, "p": 0.0 if slope != 0 else 1.0, "n": int(n)}
    se = math.sqrt(s2 / sxx)
    return {"slope": slope, "p": t_two_sided_p(slope / se, n - 2), "n": int(n)}
