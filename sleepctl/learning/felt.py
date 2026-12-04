"""Which measurements match how you FEEL in the morning.

The controller optimises measured outcomes (awakenings, time awake, deep sleep, heart rate).
Those are only worth optimising if they track how rested you feel. Each morning check-in gives a
"rested" rating (0-10); once enough nights are rated, this ranks every measured outcome by how
closely it follows the rating (Spearman's rank correlation, robust to a few odd nights), so the
app can say "for you, time awake after 3 am predicts a bad morning; deep minutes do not".

Small samples mislead: nothing is called a match before ``MIN_RATED`` rated nights, and the
strength words are deliberately conservative. Private (never in the health snapshot).
"""

from __future__ import annotations

import json
import math
from typing import Dict, List, Optional, Sequence

MIN_RATED = 8
#: (column in night_reference, label, +1 if more is better for sleep)
MEASURES = (
    ("total_sleep_min", "Total sleep", +1),
    ("waso_min", "Time awake after falling asleep", -1),
    ("wake_events", "Awakenings", -1),
    ("sleep_efficiency", "Sleep efficiency", +1),
    ("deep_min", "Deep sleep", +1),
    ("rem_min", "REM sleep", +1),
    ("hr_min", "Lowest heart rate", -1),
    ("hrv_mean", "HRV", +1),
    ("resp_mean", "Breathing rate", -1),
    ("spo2_mean", "Blood oxygen", +1),
)
KV_FELT = "checkin_felt"


def _ranks(xs: Sequence[float]) -> List[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return r


def spearman(x: Sequence[float], y: Sequence[float]) -> Optional[float]:
    if len(x) < 3:
        return None
    rx, ry = _ranks(x), _ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sxx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    syy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if sxx == 0 or syy == 0:
        return None
    return sxy / (sxx * syy)


def _strength(rho: float, n: int) -> str:
    # |rho| needed for p<0.05 (two-sided) is about 2/sqrt(n): below it, call it unclear
    crit = 2.0 / math.sqrt(max(n, 1))
    a = abs(rho)
    if a < crit:
        return "unclear"
    return "strong" if a >= 0.6 else "moderate" if a >= 0.4 else "weak"


KV_SCALE_FIXED = "felt_review_scale_v1"


def fix_legacy_review_scale(conn) -> int:
    """One-time repair of ratings the wake review stored on its own 1..5 scale.

    Until the review converted its answer, it wrote the raw 1..5 into
    ``context.subjective_quality`` (and ``thermal_trials.subjective_rating``), whose scale is
    0..10, so "5/5 fully rested" read as a so-so 5/10. A stored value that equals that night's
    ``wake_review.rested`` exactly is such a legacy write and is rescaled ((r - 1) * 2.5); a
    converted value can never equal its own 1..5 answer, so this is safe to run after the fix.
    Runs once (a ``settings_kv`` flag). Returns the number of nights rescaled."""
    try:
        if conn.execute("SELECT 1 FROM settings_kv WHERE key = ?",
                        (KV_SCALE_FIXED,)).fetchone():
            return 0
    except Exception:
        return 0
    n = 0
    try:
        rows = conn.execute(
            "SELECT w.night_date, w.rested FROM wake_review w JOIN context c "
            "ON c.date = w.night_date WHERE w.rested BETWEEN 1 AND 5 "
            "AND c.subjective_quality = w.rested").fetchall()
    except Exception:
        rows = []   # no wake_review table (engine-only DB): nothing to repair
    for night_date, rested in rows:
        score = (float(rested) - 1.0) * 2.5
        conn.execute("UPDATE context SET subjective_quality = ? WHERE date = ?",
                     (score, night_date))
        try:
            conn.execute("UPDATE thermal_trials SET subjective_rating = ? WHERE night_date = ? "
                         "AND subjective_rating = ?", (score, night_date, float(rested)))
        except Exception:
            pass
        n += 1
    try:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                     "DO UPDATE SET value = excluded.value", (KV_SCALE_FIXED, str(n)))
        conn.commit()
    except Exception:
        pass
    return n


def ratings(conn) -> Dict[str, dict]:
    """{night_date: {"rested", "groggy", "awakenings_felt", "onset_feel"}} of rated nights."""
    fix_legacy_review_scale(conn)
    out: Dict[str, dict] = {}
    try:
        for d, q, g in conn.execute("SELECT date, subjective_quality, grogginess FROM context "
                                    "WHERE subjective_quality IS NOT NULL").fetchall():
            out[str(d)] = {"rested": float(q), "groggy": None if g is None else float(g)}
    except Exception:
        return {}
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_FELT,)).fetchone()
        extra = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        extra = {}
    for d, e in (extra or {}).items():
        if d in out and isinstance(e, dict):
            out[d].update({k: e.get(k) for k in ("awakenings_felt", "onset_feel")})
    return out


def remember_extra(conn, date: str, awakenings_felt=None, onset_feel=None) -> None:
    """Keep the check-in answers the context table has no column for (last 400 nights)."""
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_FELT,)).fetchone()
        extra = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        extra = {}
    prev = extra.get(str(date)) or {}
    new = {"awakenings_felt": awakenings_felt, "onset_feel": onset_feel}
    # a re-submitted check-in that skips a question keeps the earlier answer
    extra[str(date)] = {k: (v if v is not None else prev.get(k)) for k, v in new.items()}
    extra = dict(sorted(extra.items())[-400:])
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                 "SET value = excluded.value", (KV_FELT, json.dumps(extra)))
    conn.commit()


def analyse(conn) -> dict:
    """Rank measured outcomes by how well they track the morning "rested" rating."""
    from sleepctl.learning import recovery
    rated = ratings(conn)
    try:
        recovery.ensure_schema(conn)
        cols = ", ".join(c for c, _, _ in MEASURES)
        ref = {str(r[0]): r[1:] for r in conn.execute(
            f"SELECT date, {cols} FROM night_reference").fetchall()}
    except Exception:
        ref = {}
    nights = sorted(d for d in rated if d in ref)
    n = len(nights)
    out = {"rated_nights": len(rated), "rated_with_measurements": n, "min_rated": MIN_RATED,
           "status": "collecting" if n < MIN_RATED else "ready", "measures": []}
    felt_vs_measured = []
    for d in nights:
        f = rated[d].get("awakenings_felt")
        m = ref[d][[c for c, _, _ in MEASURES].index("wake_events")]
        if f is not None and m is not None:
            felt_vs_measured.append((float(f), float(m)))
    if felt_vs_measured:
        out["awakenings_remembered_vs_measured"] = {
            "nights": len(felt_vs_measured),
            "remembered_mean": round(sum(a for a, _ in felt_vs_measured) / len(felt_vs_measured), 1),
            "measured_mean": round(sum(b for _, b in felt_vs_measured) / len(felt_vs_measured), 1)}
    if n < MIN_RATED:
        return out
    y = [rated[d]["rested"] for d in nights]
    for i, (col, label, good) in enumerate(MEASURES):
        pairs = [(ref[d][i], yy) for d, yy in zip(nights, y) if ref[d][i] is not None]
        if len(pairs) < MIN_RATED:
            continue
        rho = spearman([float(a) for a, _ in pairs], [b for _, b in pairs])
        if rho is None:
            continue
        out["measures"].append({
            "measure": col, "label": label, "rho": round(rho, 2), "nights": len(pairs),
            "strength": _strength(rho, len(pairs)),
            # the expected direction: more of a good thing goes with feeling more rested
            "as_expected": (rho > 0) == (good > 0)})
    out["measures"].sort(key=lambda m: -abs(m["rho"]))
    return out


__all__ = ["analyse", "fix_legacy_review_scale", "ratings", "remember_extra", "spearman"]
