"""Small-n statistics kept honest, shared by the day/insight analyses.

These features run on one person's handful of nights, where a difference in means means little
without a sense of how wide the uncertainty is and how few nights it rests on. So every claim
here carries an effect size with a bootstrap confidence interval and the sample size, and the
callers refuse to say anything at all below a minimum n. Nothing is published; this is maths.

* :func:`bootstrap_diff_ci` -- difference of two group means, percentile bootstrap CI.
* :func:`cohens_d` -- standardized effect size (pooled SD), for "how big, in SD units".
* :func:`spearman` / :func:`bootstrap_spearman_ci` -- rank correlation with a bootstrap CI,
  for dose-response and "does X track Y" without assuming a straight line.
"""

from __future__ import annotations

import math
import random
import statistics
from typing import List, Optional, Sequence, Tuple

#: Below this many observations on a side, callers should not claim an effect.
MIN_N = 5
BOOTSTRAP = 2000


def _clean(xs: Sequence) -> List[float]:
    out = []
    for x in xs:
        if x is None:
            continue
        try:
            f = float(x)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            out.append(f)
    return out


def cohens_d(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    """Standardized mean difference (a - b), pooled SD. None if either side is too small or
    both sides have no spread."""
    a, b = _clean(a), _clean(b)
    if len(a) < 2 or len(b) < 2:
        return None
    va, vb = statistics.variance(a), statistics.variance(b)
    sp = math.sqrt(((len(a) - 1) * va + (len(b) - 1) * vb) / (len(a) + len(b) - 2))
    if sp <= 1e-9:
        return 0.0 if abs(statistics.fmean(a) - statistics.fmean(b)) < 1e-9 else None
    return (statistics.fmean(a) - statistics.fmean(b)) / sp


def bootstrap_diff_ci(a: Sequence[float], b: Sequence[float], iters: int = BOOTSTRAP,
                      alpha: float = 0.05, seed: int = 7
                      ) -> Optional[Tuple[float, float, float]]:
    """``(diff, lo, hi)`` for ``mean(a) - mean(b)`` with a percentile bootstrap CI. Each side
    is resampled with replacement. None if either side is empty."""
    a, b = _clean(a), _clean(b)
    if not a or not b:
        return None
    diff = statistics.fmean(a) - statistics.fmean(b)
    rng = random.Random(seed)
    na, nb = len(a), len(b)
    diffs = []
    # the same draws as ``rng.randrange(n)`` (so every result is unchanged), without its
    # argument checks: this loop ran ~800k draws per analysis and held the interpreter for
    # seconds; ``fsum(...) / n`` is what ``fmean`` computes
    below = rng._randbelow
    fsum = math.fsum
    for _ in range(iters):
        ra = fsum([a[below(na)] for _ in range(na)]) / na
        rb = fsum([b[below(nb)] for _ in range(nb)]) / nb
        diffs.append(ra - rb)
    diffs.sort()
    lo = diffs[max(0, int((alpha / 2) * iters) - 1)]
    hi = diffs[min(iters - 1, int((1 - alpha / 2) * iters))]
    return diff, lo, hi


def _ranks(xs: Sequence[float]) -> List[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    """Spearman rank correlation. None if fewer than 3 paired points or no spread."""
    pairs = [(float(x), float(y)) for x, y in zip(xs, ys)
             if x is not None and y is not None
             and math.isfinite(float(x)) and math.isfinite(float(y))]
    if len(pairs) < 3:
        return None
    rx = _ranks([p[0] for p in pairs])
    ry = _ranks([p[1] for p in pairs])
    mx, my = statistics.fmean(rx), statistics.fmean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if dx <= 1e-9 or dy <= 1e-9:
        return None
    return num / (dx * dy)


def bootstrap_spearman_ci(xs: Sequence[float], ys: Sequence[float], iters: int = BOOTSTRAP,
                          alpha: float = 0.05, seed: int = 7
                          ) -> Optional[Tuple[float, float, float, int]]:
    """``(rho, lo, hi, n)`` for Spearman with a percentile bootstrap CI over resampled pairs."""
    pairs = [(float(x), float(y)) for x, y in zip(xs, ys)
             if x is not None and y is not None
             and math.isfinite(float(x)) and math.isfinite(float(y))]
    if len(pairs) < 3:
        return None
    rho = spearman([p[0] for p in pairs], [p[1] for p in pairs])
    if rho is None:
        return None
    rng = random.Random(seed)
    n = len(pairs)
    rhos = []
    for _ in range(iters):
        sample = [pairs[rng.randrange(n)] for _ in range(n)]
        r = spearman([p[0] for p in sample], [p[1] for p in sample])
        if r is not None:
            rhos.append(r)
    if not rhos:
        return rho, rho, rho, n
    rhos.sort()
    lo = rhos[max(0, int((alpha / 2) * len(rhos)) - 1)]
    hi = rhos[min(len(rhos) - 1, int((1 - alpha / 2) * len(rhos)))]
    return rho, lo, hi, n


def ci_excludes_zero(ci: Optional[Tuple[float, float, float]]) -> bool:
    """True when a ``(_, lo, hi)`` bootstrap CI is wholly one side of zero."""
    if not ci:
        return False
    _, lo, hi = ci[0], ci[1], ci[2]
    return lo > 0 or hi < 0


def d_word(d: Optional[float]) -> str:
    """Plain-language size for a Cohen's d (absolute)."""
    if d is None:
        return "unclear"
    a = abs(d)
    if a < 0.2:
        return "negligible"
    if a < 0.5:
        return "small"
    if a < 0.8:
        return "moderate"
    return "large"


__all__ = ["MIN_N", "bootstrap_diff_ci", "cohens_d", "spearman", "bootstrap_spearman_ci",
           "ci_excludes_zero", "d_word"]
