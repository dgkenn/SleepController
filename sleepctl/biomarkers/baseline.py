"""Personal baselines: your own usual range for each marker, and where the latest value sits.

* Baseline = rolling median and robust spread (MAD x 1.4826, a robust standard deviation) of the
  marker's daily values over the previous 30 days (and, alongside, 90 days), never including the
  day being judged. The "usual range" is median +/- 2 robust SD (about the middle 95 % for a
  normal-shaped spread). A flat history gets a minimum spread (``floor``) so that one decimal of
  rounding is not read as "abnormal".
* Status: ``normal`` inside the range, ``high`` / ``low`` outside it, ``insufficient`` when the
  history has fewer than ``MIN_BASELINE_N`` values.
* Trend: ordinary least squares slope over the last 30 days, reported per week, with its
  two-sided p-value (t-test on the slope); needs ``MIN_TREND_N`` values.

Judged against the user's own history only; never a population norm.
"""

from __future__ import annotations

import statistics
from datetime import date, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from sleepctl.biomarkers.estimators import linear_trend

MAD_TO_SD = 1.4826
RANGE_K = 2.0
MIN_BASELINE_N = 7
MIN_TREND_N = 6


def robust_baseline(values: Sequence[float], floor: float = 0.0) -> Dict:
    """``{"median", "low", "high", "spread", "n"}`` (spread = robust SD)."""
    xs = [float(v) for v in values if v is not None]
    n = len(xs)
    if n == 0:
        return {"median": None, "low": None, "high": None, "spread": None, "n": 0}
    med = statistics.median(xs)
    mad = statistics.median([abs(x - med) for x in xs])
    spread = max(MAD_TO_SD * mad, float(floor), 1e-9)
    return {"median": med, "low": med - RANGE_K * spread, "high": med + RANGE_K * spread,
            "spread": spread, "n": n}


def status(value: Optional[float], base: Dict) -> str:
    if value is None or not base or (base.get("n") or 0) < MIN_BASELINE_N \
            or base.get("median") is None:
        return "insufficient"
    if value > base["high"]:
        return "high"
    if value < base["low"]:
        return "low"
    return "normal"


def window(series: Sequence[Tuple[str, float]], end: str, days: int,
           include_end: bool = False) -> List[float]:
    """Values of ``series`` ((iso date, value), any order) in the ``days`` before ``end``."""
    e = date.fromisoformat(end)
    lo = (e - timedelta(days=days)).isoformat()
    out = []
    for d, v in series:
        if v is None:
            continue
        if lo <= d < end or (include_end and d == end):
            out.append(float(v))
    return out


def trend_30d(series: Sequence[Tuple[str, float]], end: str) -> Optional[Dict]:
    """``{"slope_per_week", "p", "n"}`` over the 30 days up to and including ``end``."""
    e = date.fromisoformat(end)
    lo = e - timedelta(days=29)
    pts = [((date.fromisoformat(d) - lo).days, float(v)) for d, v in series
           if v is not None and lo.isoformat() <= d <= end]
    if len(pts) < MIN_TREND_N:
        return None
    tr = linear_trend([p[0] for p in pts], [p[1] for p in pts])
    if tr is None:
        return None
    return {"slope_per_week": tr["slope"] * 7.0, "p": tr["p"], "n": tr["n"]}


__all__ = ["robust_baseline", "status", "window", "trend_30d", "MIN_BASELINE_N"]
