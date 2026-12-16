"""ONE baseline service: "normal for you", computed in one place.

``baseline(conn, key, on=None)`` answers for any key the box tracks:

* a **biomarker** key (``sleepctl.biomarkers.catalog``; ``bio_<key>`` is accepted too): the
  median and robust spread of the marker's values from the SAME SOURCE in the 30 days before
  ``on`` (the 90-day window when 30 days hold fewer than 7 values), with the marker's minimum
  spread -- exactly ``biomarkers.engine.marker_view``'s rule, through
  ``biomarkers.baseline.robust_baseline``;
* a **night / day metric** key (``learning.night_metrics``: ``sleep_min``, ``efficiency``,
  ``deep_min``, ``hrv``, ``steps``, ... plus the table's other columns such as ``waso_min`` and
  ``onset_latency_min``): the median and robust spread of the 90 nights before ``on`` -- exactly
  the Trends band, through ``night_metrics.robust_band``.

The day being judged is never part of its own baseline. The result is a ``Baseline`` (a dict:
``median``, ``low``, ``high``, ``spread``, ``n``, ``window_days``, ``key``, ``kind``, and for a
metric the Trends band as ``band_low`` / ``band_high``) with three methods:

* ``status_of(value)`` -> ``normal`` | ``high`` | ``low`` | ``insufficient``;
* ``z_of(value)``      -> robust z (None when it cannot be judged);
* ``delta_of(value)``  -> value minus your median.

``low`` / ``high`` are the USUAL RANGE, median +/- 2 robust SD (about the middle 95 %), for
every kind; Trends draws the narrower +/- 1 SD band from the same median and spread.

``of_values(values)`` is the same arithmetic for a module that has its own list of history
values (the morning readiness' 28-day Apple Health vitals): one implementation of the median /
MAD / minimum-n rule instead of one per module.

Read-only. Never raises: an unknown key or a missing table is an ``insufficient`` baseline.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Dict, Iterable, Optional, Sequence, Tuple

from sleepctl.biomarkers import baseline as B
from sleepctl.learning import night_metrics as nm

RANGE_K = B.RANGE_K                 # usual range = median +/- RANGE_K robust SD
MIN_N = B.MIN_BASELINE_N            # values needed before anything is called high / low
METRIC_DAYS = 90                    # = learning.trends.BASELINE_DAYS
BIO_DAYS = (30, 90)
#: Columns of ``night_metrics.table`` beyond NIGHT_METRICS / DAY_METRICS that have a baseline.
EXTRA_METRICS = {
    "waso_min": ("Awake in the night", "min", -1),
    "awakenings": ("Awakenings", "", -1),
    "onset_latency_min": ("Time to fall asleep", "min", -1),
    "light_min": ("Light sleep", "min", 0),
    "spo2": ("Blood oxygen", "%", +1),
    "workout_min": ("Exercise", "min", +1),
    "bedtime_min": ("Sleep onset (min after 18:00)", "min", 0),
}


class Baseline(dict):
    """A personal baseline. A plain dict (JSON-safe) with the judging methods."""

    def status_of(self, value) -> str:
        v = nm.finite(value)
        if v is None or (self.get("n") or 0) < int(self.get("min_n") or MIN_N) \
                or self.get("median") is None or not self.get("spread"):
            return "insufficient"
        if v > self["high"]:
            return "high"
        if v < self["low"]:
            return "low"
        return "normal"

    def z_of(self, value) -> Optional[float]:
        v = nm.finite(value)
        if v is None or (self.get("n") or 0) < int(self.get("min_n") or MIN_N) \
                or self.get("median") is None or not self.get("spread"):
            return None
        return (v - self["median"]) / self["spread"]

    def delta_of(self, value) -> Optional[float]:
        v = nm.finite(value)
        if v is None or (self.get("n") or 0) < int(self.get("min_n") or MIN_N) \
                or self.get("median") is None:
            return None
        return v - self["median"]


def _empty(key: Optional[str], kind: str, window_days: Optional[int] = None,
           min_n: int = MIN_N) -> Baseline:
    return Baseline(key=key, kind=kind, median=None, low=None, high=None, spread=None, n=0,
                    window_days=window_days, min_n=min_n)


def of_values(values: Iterable, *, floor: Optional[float] = None, k: float = RANGE_K,
              min_n: int = MIN_N, key: Optional[str] = None, kind: str = "values",
              window_days: Optional[int] = None) -> Baseline:
    """A baseline from a list of history values.

    ``floor=None`` (the night / day metric rule, ``night_metrics.robust_band``): spread =
    1.4826 x MAD, falling back to the plain SD when the MAD is zero. A number (the biomarker
    rule, ``biomarkers.baseline.robust_baseline``): spread = max(1.4826 x MAD, floor).
    ``min_n`` is how many values ``status_of`` / ``z_of`` need."""
    vals = [v for v in (nm.finite(x) for x in values) if v is not None]
    if not vals:
        return _empty(key, kind, window_days, min_n)
    if floor is None:
        band = nm.robust_band(vals) or {}
        med, spread = band.get("median"), band.get("spread")
        out = Baseline(key=key, kind=kind, median=med, spread=spread, n=len(vals),
                       window_days=window_days, min_n=min_n,
                       band_low=band.get("low"), band_high=band.get("high"))
    else:
        rb = B.robust_baseline(vals, floor)
        med, spread = rb["median"], rb["spread"]
        out = Baseline(key=key, kind=kind, median=med, spread=spread, n=rb["n"],
                       window_days=window_days, min_n=min_n)
    out["low"] = None if med is None or spread is None else med - k * spread
    out["high"] = None if med is None or spread is None else med + k * spread
    return out


def of_series(series: Sequence[Tuple[str, float]], on: str, days: int, **kw) -> Baseline:
    """A baseline from ``(iso date, value)`` pairs: the ``days`` before ``on`` (never ``on``)."""
    return of_values(B.window(series, on, days), window_days=days, **kw)


# ------------------------------------------------------------------ what a key is
def kind_of(key: str) -> Optional[str]:
    from sleepctl.biomarkers.catalog import BY_KEY
    k = str(key or "")
    if k.startswith("bio_") and k[4:] in BY_KEY:
        return "biomarker"
    if k in nm.NIGHT_METRICS or k in nm.DAY_METRICS or k in EXTRA_METRICS:
        return "metric"
    if k in BY_KEY:
        return "biomarker"
    return None


def meta(key: str) -> Optional[dict]:
    """``{label, unit, better}`` (better: +1 higher, -1 lower, 0 neither) for any key."""
    from sleepctl.biomarkers.catalog import BY_KEY
    kind = kind_of(key)
    if kind == "metric":
        label, unit, better = (nm.NIGHT_METRICS.get(key) or nm.DAY_METRICS.get(key)
                               or EXTRA_METRICS[key])
        return {"label": label, "unit": unit, "better": better}
    if kind == "biomarker":
        m = BY_KEY[key[4:] if key.startswith("bio_") and key[4:] in BY_KEY else key]
        return {"label": m.name, "unit": m.unit,
                "better": {"higher": 1, "lower": -1}.get(m.good_direction, 0)}
    return None


def _as_date(on) -> Optional[date]:
    if on is None:
        return None
    if isinstance(on, datetime):
        return on.date()
    if isinstance(on, date):
        return on
    try:
        return date.fromisoformat(str(on)[:10])
    except ValueError:
        return None


class Context:
    """The stores read once for many ``baseline`` calls in one request (the feed asks for a
    dozen keys). Holds nothing between requests, so a result can never be stale."""

    def __init__(self, conn, today: Optional[date] = None):
        self.conn = conn
        self.today = today or datetime.now().date()
        self._tables: Dict[str, Dict[str, dict]] = {}
        self._bio: Dict[str, list] = {}

    def table(self, on: date) -> Dict[str, dict]:
        k = on.isoformat()
        if k not in self._tables:
            try:
                self._tables[k] = nm.table(self.conn, days=METRIC_DAYS, today=on)
            except Exception:
                self._tables[k] = {}
        return self._tables[k]

    def bio_rows(self, key: str) -> list:
        """``(date, value, quality, n, meta)`` ascending, as ``biomarkers.engine.series`` gives
        them, read with a plain SELECT: no schema statement, so a read path (the morning
        readiness runs in the daemon too) never creates a table or ends a caller's
        transaction. A missing table is no rows."""
        if key not in self._bio:
            import json
            rows = []
            try:
                for d, v, q, n, m in self.conn.execute(
                        "SELECT date, value, quality, n, meta FROM biomarkers WHERE key = ? "
                        "ORDER BY date", (key,)).fetchall():
                    try:
                        meta_ = json.loads(m) if m else {}
                    except Exception:
                        meta_ = {}
                    rows.append((d, float(v), q, int(n or 0), meta_ if isinstance(meta_, dict)
                                 else {}))
            except Exception:
                rows = []
            self._bio[key] = rows
        return self._bio[key]


def _bio_baseline(ctx: Context, key: str, on: Optional[date]) -> Baseline:
    from sleepctl.biomarkers.catalog import BY_KEY
    m = BY_KEY[key]
    rows = ctx.bio_rows(key)
    if on is not None:
        rows = [r for r in rows if r[0] <= on.isoformat()]
    if not rows:
        return _empty(key, "biomarker", BIO_DAYS[0])
    judged = on.isoformat() if on is not None else rows[-1][0]
    # the source of the value being judged (the one on that date, else the latest before it)
    src = rows[-1][4].get("src")
    same = [(d, v) for d, v, _, _, meta_ in rows if meta_.get("src") == src]
    out = None
    for days in BIO_DAYS:
        out = of_series(same, judged, days, floor=m.floor, key=key, kind="biomarker")
        if out["n"] >= MIN_N:
            break
    out["source"] = src
    out["on"] = judged
    return out


def _metric_baseline(ctx: Context, key: str, on: Optional[date]) -> Baseline:
    on = on or ctx.today
    table = ctx.table(on)
    vals = [x[key] for x in table.values() if x.get(key) is not None]
    out = of_values(vals, key=key, kind="metric", window_days=METRIC_DAYS)
    out["on"] = on.isoformat()
    return out


def baseline(conn, key: str, on=None, ctx: Optional[Context] = None) -> Baseline:
    """Your baseline for ``key`` as of ``on`` (a date / ISO date; default: the latest value's
    date for a biomarker, today for a metric). ``on`` itself is never in the baseline."""
    try:
        kind = kind_of(key)
        if kind is None:
            return _empty(key, "unknown")
        ctx = ctx or Context(conn)
        d = _as_date(on)
        if kind == "biomarker":
            from sleepctl.biomarkers.catalog import BY_KEY
            k = key[4:] if key.startswith("bio_") and key[4:] in BY_KEY else key
            out = _bio_baseline(ctx, k, d)
            out["key"] = key
            return out
        return _metric_baseline(ctx, key, d)
    except Exception:
        return _empty(key, "error")


def judge(conn, key: str, value=None, on=None, ctx: Optional[Context] = None) -> dict:
    """``baseline`` plus the verdict for one value, as a plain dict:
    ``{key, label, unit, better, value, status, z, delta, median, low, high, n}``. Without
    ``value`` a biomarker's stored value on ``on`` (else its latest) is judged."""
    ctx = ctx or Context(conn)
    b = baseline(conn, key, on, ctx)
    v = nm.finite(value)
    when = b.get("on")
    if v is None and b.get("kind") == "biomarker":
        from sleepctl.biomarkers.catalog import BY_KEY
        k = key[4:] if key.startswith("bio_") and key[4:] in BY_KEY else key
        rows = ctx.bio_rows(k)
        d = _as_date(on)
        if d is not None:
            rows = [r for r in rows if r[0] <= d.isoformat()]
        if rows:
            when, v = rows[-1][0], rows[-1][1]
    m = meta(key) or {"label": key, "unit": "", "better": 0}
    z = b.z_of(v)
    return {"key": key, **m, "value": v, "date": when, "status": b.status_of(v),
            "z": None if z is None else round(z, 2),
            "delta": b.delta_of(v), "median": b.get("median"), "low": b.get("low"),
            "high": b.get("high"), "n": b.get("n") or 0}


def favourable(status: str, better: int) -> Optional[bool]:
    """Is a ``high`` / ``low`` status the good side? None when neither side is (in-range
    markers) or the status is normal / insufficient."""
    if status not in ("high", "low") or not better:
        return None
    return (status == "high") == (better > 0)


__all__ = ["Baseline", "Context", "baseline", "judge", "of_values", "of_series", "kind_of",
           "meta", "favourable", "MIN_N", "RANGE_K", "METRIC_DAYS", "EXTRA_METRICS"]
