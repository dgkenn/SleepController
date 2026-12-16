"""Which thermal measurement explains what you find comfortable. ANALYSIS ONLY: nothing here
moves the bed, the band or a setpoint.

The bed steers on one number, your comfort temperature (``comfort_revealed``), nudged by the
room (``room_comfort``). The question this answers is whether some other measurement, or a
difference between two of them, would explain your comfort better than the bed temperature
alone: the room, the weather outside, your wrist (skin) temperature from the Watch, or a gap
such as skin minus bed or bed minus room.

Two framings, both with leave-one-night-out validation so a lucky fit on a dozen nights is not
mistaken for a finding:

1. **What explains the temperature you choose?** ``y`` = each night's time-weighted chosen
   temperature (``comfort_revealed``, overall and per phase). ``x`` = measurements the bed does
   not set (room, HomeKit room, outside, wrist, wrist minus room). A 1-feature linear model is
   compared with a constant -- the single comfort temperature the bed uses today. Bed
   measurements are left out here: the bed follows your choice, so they would "explain" it
   trivially.
2. **What separates the nights you were cold from the nights you were warm?** ``y`` = each
   night's signed comfort error in °F (``room_comfort.comfort_errors``: your hand on the dial
   plus the morning "too cold / just right / too warm" answer; + = wanted warmer). Here the bed
   temperature is the baseline every other measurement has to beat, on the same nights.

Per metric: n, Pearson r, Spearman rho with a bootstrap 95% interval, and the leave-one-out
mean absolute error of the 1-feature model against the baseline. A metric is called better only
when it cuts the leave-one-out error by at least ``CLEAR_GAIN`` AND the interval for rho
excludes 0. Two-feature models are reported only from ``MIN_N_PAIR`` nights.

``analyse`` only reads. ``refresh`` (the daemon's nightly close-out) also caches the result in
``settings_kv`` (``comfort_correlates``, private); the public health snapshot gets ``snapshot``,
which carries metric names, n, r and verdicts only -- never a night or a temperature.
"""

from __future__ import annotations

import json
import math
import random
import statistics
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional, Sequence, Tuple

KV_KEY = "comfort_correlates"
MIN_N = 6              # below this, no statistics at all
MIN_N_PAIR = 12        # two-feature models only from here (2 slopes + intercept)
CLEAR_GAIN = 0.10      # leave-one-out error must drop by at least 10%
BOOTSTRAP = 300
SEED = 20261215
HISTORY_DAYS = 400

#: metric -> (label, plain noun for sentences)
METRICS: Dict[str, Tuple[str, str]] = {
    "bed_set": ("Bed setting (water °F)", "bed setting"),
    "bed_surface": ("Bed surface (Pod sensor °F)", "measured bed surface temperature"),
    "room": ("Room (Pod, thermometer-corrected °F)", "room temperature"),
    "room_homekit": ("Room (HomeKit °F)", "HomeKit room temperature"),
    "outside": ("Outside (°F)", "outside temperature"),
    "skin": ("Wrist skin (Watch °F)", "wrist temperature"),
    "skin_minus_bed": ("Wrist minus bed setting", "wrist-minus-bed gap"),
    "skin_minus_surface": ("Wrist minus bed surface", "wrist-minus-bed-surface gap"),
    "skin_minus_room": ("Wrist minus room", "wrist-minus-room gap"),
    "bed_minus_room": ("Bed setting minus room", "bed-minus-room gap"),
    "bed_minus_outside": ("Bed setting minus outside", "bed-minus-outside gap"),
    "bed_room_adjusted": ("Bed corrected for the room", "bed setting corrected for the room"),
    # The thermal strategy's inputs (learning.thermal_strategy): the wrist against YOUR baseline
    # (what steers tonight's starting offset) and the room's overnight fall or rise.
    "wrist_dev": ("Wrist vs your baseline (°F)", "wrist temperature against your baseline"),
    "room_trend": ("Room trend overnight (°F/h)", "room's overnight trend"),
}
#: Measurements the bed does not set: the only fair explanations of a chosen bed temperature.
EXOGENOUS = ("room", "room_homekit", "outside", "skin", "skin_minus_room", "wrist_dev",
             "room_trend")
PAIRS_CHOSEN = (("room", "outside"), ("room", "skin"), ("skin", "outside"))
PAIRS_ERROR = (("bed_set", "room"), ("bed_set", "skin_minus_bed"), ("bed_set", "outside"),
               ("bed_set", "room_homekit"))
MISSING_WORDS = {"skin": "wrist temperature", "room": "room temperature",
                 "room_trend": "room trend",
                 "room_homekit": "HomeKit room reading", "outside": "outside temperature",
                 "bed_set": "bed setting", "bed_surface": "bed surface reading"}


# --------------------------------------------------------------------------- statistics
def pearson(x: Sequence[float], y: Sequence[float]) -> Optional[float]:
    n = len(x)
    if n < 3:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y))
    sxx = math.sqrt(sum((a - mx) ** 2 for a in x))
    syy = math.sqrt(sum((b - my) ** 2 for b in y))
    if sxx < 1e-12 or syy < 1e-12:
        return None
    return sxy / (sxx * syy)


def _spearman(x, y):
    from sleepctl.learning.felt import spearman
    return spearman(x, y)


def bootstrap_ci(x: Sequence[float], y: Sequence[float],
                 fn: Callable = None, b: int = BOOTSTRAP,
                 seed: int = SEED) -> Optional[Tuple[float, float]]:
    """95% percentile interval of ``fn`` (Spearman by default) over resampled nights."""
    fn = fn or _spearman
    n = len(x)
    if n < MIN_N:
        return None
    rng = random.Random(seed)
    vals = []
    for _ in range(b):
        idx = [rng.randrange(n) for _ in range(n)]
        v = fn([x[i] for i in idx], [y[i] for i in idx])
        if v is not None and math.isfinite(v):
            vals.append(v)
    if len(vals) < b // 2:
        return None
    vals.sort()
    lo = vals[int(0.025 * (len(vals) - 1))]
    hi = vals[int(math.ceil(0.975 * (len(vals) - 1)))]
    return lo, hi


def _solve(a: List[List[float]], b: List[float]) -> Optional[List[float]]:
    """Gaussian elimination with partial pivoting; None when singular."""
    k = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(k):
        p = max(range(c, k), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-10:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(k):
            if r != c:
                f = m[r][c] / m[c][c]
                for j in range(c, k + 1):
                    m[r][j] -= f * m[c][j]
    return [m[i][k] / m[i][i] for i in range(k)]


def ols(xs: Sequence[Sequence[float]], y: Sequence[float]) -> Optional[List[float]]:
    """[intercept, slope...] of y on the feature columns ``xs`` (each a list per feature)."""
    n = len(y)
    if n < len(xs) + 2:
        return None
    rows = [[1.0] + [col[i] for col in xs] for i in range(n)]
    k = len(rows[0])
    xtx = [[sum(r[i] * r[j] for r in rows) for j in range(k)] for i in range(k)]
    xty = [sum(r[i] * yy for r, yy in zip(rows, y)) for i in range(k)]
    return _solve(xtx, xty)


def loo_predictions(xs: Sequence[Sequence[float]], y: Sequence[float]) -> List[float]:
    """Leave-one-night-out predictions of a linear model (constant when ``xs`` is empty or a
    training fold is degenerate)."""
    n = len(y)
    out = []
    for i in range(n):
        ty = [y[j] for j in range(n) if j != i]
        txs = [[col[j] for j in range(n) if j != i] for col in xs]
        beta = ols(txs, ty) if xs else None
        if beta is None:
            out.append(sum(ty) / len(ty))
        else:
            out.append(beta[0] + sum(b * col[i] for b, col in zip(beta[1:], xs)))
    return out


def _mae(pred, y) -> float:
    return sum(abs(p - t) for p, t in zip(pred, y)) / len(y)


def _sse(pred, y) -> float:
    return sum((p - t) ** 2 for p, t in zip(pred, y))


# --------------------------------------------------------------------------- the data
def _kv(conn, key, default=None):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else default
    except Exception:
        return default


def _table_exists(conn, name: str) -> bool:
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (name,)).fetchone() is not None
    except Exception:
        return False


def _ok(v, lo=30.0, hi=115.0) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and lo <= f <= hi else None


def _chosen(conn) -> Dict[str, dict]:
    """{night: {"all", "early", "middle", "late"}} from comfort_revealed's stored summaries."""
    from sleepctl.learning import comfort_revealed as cr
    out = {}
    for night, rec in (cr._kv_get(conn, {}) or {}).items():
        if isinstance(rec, dict) and _ok(rec.get("all")) is not None:
            out[str(night)] = rec
    return out


def _bed(conn) -> Tuple[Dict[str, float], Dict[str, float]]:
    """({night: mean commanded °F}, {night: mean measured bed-surface °F}) while a session ran."""
    from sleepctl.controller.calibration import level_to_fahrenheit
    bed_set: Dict[str, float] = {}
    surface: Dict[str, float] = {}
    active = ("controller_state IS NOT NULL AND LOWER(controller_state) NOT IN "
              "('idle', 'off', '')")
    try:
        acc: Dict[str, List[float]] = {}
        for nd, lvl, cnt in conn.execute(
                "SELECT night_date, commanded_level, COUNT(*) FROM raw_samples WHERE night_date "
                f"IS NOT NULL AND commanded_level IS NOT NULL AND {active} "
                "GROUP BY night_date, commanded_level").fetchall():
            f = _ok(level_to_fahrenheit(int(lvl)))
            if f is not None:
                a = acc.setdefault(str(nd), [0.0, 0.0])
                a[0] += f * cnt
                a[1] += cnt
        bed_set = {n: round(s / c, 2) for n, (s, c) in acc.items() if c > 0}
    except Exception:
        pass
    try:
        for nd, mean in conn.execute(
                "SELECT night_date, AVG(bed_temp_f) FROM raw_samples WHERE night_date IS NOT NULL "
                f"AND bed_temp_f BETWEEN 50 AND 115 AND {active} GROUP BY night_date").fetchall():
            f = _ok(mean)
            if f is not None:
                surface[str(nd)] = round(f, 2)
    except Exception:
        pass
    # state_history (7 days) for nights raw_samples has no setting for
    try:
        from sleepctl.learning.comfort_revealed import _night_of, _parse
        acc2: Dict[str, List[float]] = {}
        for ts, st, tf in conn.execute(
                "SELECT ts, state, target_temp_f FROM state_history WHERE target_temp_f IS NOT NULL"
                ).fetchall():
            t = _parse(ts)
            f = _ok(tf)
            if t is None or f is None or str(st or "").lower() in ("idle", "off", ""):
                continue
            acc2.setdefault(_night_of(t), []).append(f)
        for n, vs in acc2.items():
            bed_set.setdefault(n, round(sum(vs) / len(vs), 2))
    except Exception:
        pass
    return bed_set, surface


def _homekit(conn) -> Dict[str, float]:
    if not _table_exists(conn, "room_climate"):
        return {}
    try:
        from sleepctl.learning import room_climate
        return {k: float(v["temp_f"]) for k, v in room_climate.night_means(
            conn, days=HISTORY_DAYS).items() if _ok((v or {}).get("temp_f")) is not None}
    except Exception:
        return {}


def _outside(conn) -> Dict[str, float]:
    try:
        return {str(d): float(f) for d, f in conn.execute(
            "SELECT date, outdoor_temp_f FROM context WHERE outdoor_temp_f IS NOT NULL"
        ).fetchall() if _ok(f, -40.0, 130.0) is not None}
    except Exception:
        return {}


def _c_to_f(c) -> Optional[float]:
    v = _ok(c, 25.0, 45.0)         # Apple's sleeping wrist temperature, absolute °C
    return round(v * 1.8 + 32.0, 2) if v is not None else None


def _skin(conn, today: date) -> Dict[str, float]:
    """{night: wrist °F}: night_reference (recovery) first, else the raw Apple Health values."""
    out: Dict[str, float] = {}
    try:
        for d, c in conn.execute("SELECT date, wrist_temp FROM night_reference "
                                 "WHERE wrist_temp IS NOT NULL").fetchall():
            f = _c_to_f(c)
            if f is not None:
                out[str(d)] = f
    except Exception:
        pass
    if _table_exists(conn, "apple_health"):
        try:
            from sleepctl.learning.morning import _nightly
            for d, c in _nightly(conn, "apple_sleeping_wrist_temperature",
                                 today + timedelta(days=1), HISTORY_DAYS).items():
                f = _c_to_f(c)
                if f is not None:
                    out.setdefault(d.isoformat(), f)
        except Exception:
            pass
    return out


def _wrist_dev(skin: Dict[str, float]) -> Dict[str, float]:
    """{night: wrist °F minus the median of the previous 28 nights' (from 2 nights back; the
    morning readiness' baseline rule)}, from 7 baseline nights."""
    out: Dict[str, float] = {}
    try:
        days = sorted((date.fromisoformat(n), v) for n, v in skin.items())
    except ValueError:
        return out
    for d, v in days:
        base = [b for e, b in days if d - timedelta(days=29) <= e <= d - timedelta(days=2)]
        if len(base) >= 7:
            out[d.isoformat()] = round(v - statistics.median(base), 2)
    return out


def _strategy_nights(conn) -> Dict[str, dict]:
    try:
        from sleepctl.learning import thermal_strategy
        return thermal_strategy.night_values(conn)
    except Exception:
        return {}


def _excluded(conn) -> set:
    try:
        from sleepctl.learning.thermal_strategy import excluded_nights
        return excluded_nights(conn)
    except Exception:
        return set()


def _season(night: str) -> Optional[float]:
    """+1 mid-January .. -1 mid-July: a smooth "how wintry" term for the personal model."""
    try:
        doy = date.fromisoformat(night).timetuple().tm_yday
    except ValueError:
        return None
    return round(math.cos(2.0 * math.pi * (doy - 15) / 365.25), 3)


def _usual_room(rooms: Dict[str, float]) -> float:
    from sleepctl.learning import room_comfort as rc
    vals = list(rooms.values())
    return (statistics.median(vals) if len(vals) >= rc.MIN_NIGHTS_FOR_USUAL
            else rc.DEFAULT_USUAL_F)


def gather(conn, now: Optional[datetime] = None) -> dict:
    """Every night's labels and candidate measurements (private: per-night values)."""
    from sleepctl.learning import room_comfort as rc
    now = now or datetime.now()
    chosen = _chosen(conn)
    try:
        errors = {n: e for n, (e, _w) in rc.comfort_errors(conn, now).items()}
    except Exception:
        errors = {}
    try:
        rooms = rc.night_rooms(conn)
    except Exception:
        rooms = {}
    try:
        biased = set(rc.night_biases(conn))
    except Exception:
        biased = set()
    bed_set, surface = _bed(conn)
    homekit = _homekit(conn)
    outside = _outside(conn)
    skin = _skin(conn, now.date())
    wrist_dev = _wrist_dev(skin)
    strat = _strategy_nights(conn)
    usual = _usual_room(rooms)
    k = rc.PRIOR_SLOPE
    # Fever nights (learning.thermal_strategy) teach a fever's preference, not yours.
    skip = _excluded(conn)
    nights = sorted((set(chosen) | set(errors)) - skip)
    rows: Dict[str, dict] = {}
    for n in nights:
        sv = strat.get(n) or {}
        m = {"bed_set": bed_set.get(n),
             # raw_samples' surface when the frame carried one, else the Pod's late tempBedC
             # as the shadow surface loop saw it with a body on the bed
             "bed_surface": surface.get(n, _ok(sv.get("surface_f"), 50.0, 115.0)),
             "room": rooms.get(n), "room_homekit": homekit.get(n), "outside": outside.get(n),
             "skin": skin.get(n), "wrist_dev": wrist_dev.get(n),
             "room_trend": _ok(sv.get("room_trend_f_h"), -10.0, 10.0)}

        def diff(a, b):
            return round(m[a] - m[b], 2) if m[a] is not None and m[b] is not None else None
        m["skin_minus_bed"] = diff("skin", "bed_set")
        m["skin_minus_surface"] = diff("skin", "bed_surface")
        m["skin_minus_room"] = diff("skin", "room")
        m["bed_minus_room"] = diff("bed_set", "room")
        m["bed_minus_outside"] = diff("bed_set", "outside")
        # What the bed felt like for the room: a colder room makes the same water feel colder by
        # about k °F per °F (room_comfort's prior slope; fixed, so no fitting to these labels).
        m["bed_room_adjusted"] = (round(m["bed_set"] - k * (usual - m["room"]), 2)
                                  if m["bed_set"] is not None and m["room"] is not None else None)
        rec = chosen.get(n) or {}
        rows[n] = {"chosen_f": _ok(rec.get("all")),
                   "chosen_phase_f": {ph: _ok(rec.get(ph)) for ph in ("early", "middle", "late")},
                   "comfort_error_f": errors.get(n), "room_bias_ran": n in biased,
                   "season": _season(n), "metrics": m}
    return {"nights": rows, "usual_room_f": round(usual, 1), "room_slope_k": k,
            "excluded_nights": len(skip & (set(chosen) | set(errors)))}


# --------------------------------------------------------------------------- evaluation
def _evaluate(xs_by_metric: Dict[str, List[Optional[float]]], y: List[Optional[float]],
              metric: str) -> dict:
    """One metric against y (1-feature LOO vs a constant)."""
    xv = xs_by_metric[metric]
    pairs = [(a, b) for a, b in zip(xv, y) if a is not None and b is not None]
    row = {"metric": metric, "label": METRICS[metric][0], "n": len(pairs)}
    if len(pairs) < MIN_N:
        row["verdict"] = "too few nights"
        return row
    x = [a for a, _ in pairs]
    yy = [b for _, b in pairs]
    r = pearson(x, yy)
    rho = _spearman(x, yy)
    ci = bootstrap_ci(x, yy)
    beta = ols([x], yy)
    pred = loo_predictions([x], yy)
    const = loo_predictions([], yy)
    mae, mae_c = _mae(pred, yy), _mae(const, yy)
    sse_c = _sse(const, yy)
    row.update({
        "r": None if r is None else round(r, 3), "rho": None if rho is None else round(rho, 3),
        "rho_ci": None if ci is None else [round(ci[0], 3), round(ci[1], 3)],
        "slope": None if beta is None else round(beta[1], 3),
        "loo_mae_f": round(mae, 3), "const_mae_f": round(mae_c, 3),
        "loo_r2": round(1.0 - _sse(pred, yy) / sse_c, 3) if sse_c > 1e-12 else None,
        "loo_gain": round(1.0 - mae / mae_c, 3) if mae_c > 1e-12 else 0.0,
        "ci_excludes_0": bool(ci is not None and (ci[0] > 0 or ci[1] < 0)),
        "verdict": None,          # set by the framing
    })
    return row


def _vs_baseline(xs_by_metric, y, metric: str, base: str) -> Optional[dict]:
    """LOO error of ``metric`` vs ``base`` alone, on the nights both (and y) exist."""
    idx = [i for i, t in enumerate(y) if t is not None and xs_by_metric[metric][i] is not None
           and xs_by_metric[base][i] is not None]
    if len(idx) < MIN_N:
        return None
    yy = [y[i] for i in idx]
    m = _mae(loo_predictions([[xs_by_metric[metric][i] for i in idx]], yy), yy)
    b = _mae(loo_predictions([[xs_by_metric[base][i] for i in idx]], yy), yy)
    return {"n": len(idx), "loo_mae_f": round(m, 3), "base_mae_f": round(b, 3),
            "gain": round(1.0 - m / b, 3) if b > 1e-12 else 0.0}


def _pair(xs_by_metric, y, a: str, b: str, base: Optional[str]) -> dict:
    idx = [i for i, t in enumerate(y) if t is not None and xs_by_metric[a][i] is not None
           and xs_by_metric[b][i] is not None]
    row = {"metrics": [a, b], "label": f"{METRICS[a][0]} + {METRICS[b][0]}", "n": len(idx)}
    if len(idx) < MIN_N_PAIR:
        row["verdict"] = f"too few nights (two-feature models need {MIN_N_PAIR})"
        return row
    yy = [y[i] for i in idx]
    ca = [xs_by_metric[a][i] for i in idx]
    cb = [xs_by_metric[b][i] for i in idx]
    mae = _mae(loo_predictions([ca, cb], yy), yy)
    ref_cols = [[xs_by_metric[base][i] for i in idx]] if base else []
    ref = _mae(loo_predictions(ref_cols, yy), yy)
    gain = round(1.0 - mae / ref, 3) if ref > 1e-12 else 0.0
    better = gain >= CLEAR_GAIN
    row.update({"loo_mae_f": round(mae, 3), "base_mae_f": round(ref, 3), "loo_gain": gain})
    if base:
        row["verdict"] = ("better than bed temp alone" if better
                          else "no better than bed temp alone")
    else:
        row["verdict"] = ("explains your choices" if better
                          else "no better than one comfort temperature")
    return row


def _strength(rho: Optional[float]) -> str:
    a = abs(rho or 0.0)
    return "strongly" if a >= 0.6 else "moderately" if a >= 0.4 else "weakly"


def _sentence_chosen(row: dict) -> str:
    noun = METRICS[row["metric"]][1]
    if row["verdict"] == "too few nights":
        return f"Not enough nights with {noun} yet ({row['n']} of {MIN_N} needed)."
    rho, slope = row.get("rho") or 0.0, row.get("slope") or 0.0
    if row["verdict"] == "explains your choices":
        way = "warmer" if slope < 0 else "cooler"
        return (f"On nights with a lower {noun} you chose a {way} bed: about "
                f"{abs(slope):.1f} °F per °F ({row['n']} nights, rho {rho:+.2f}). Knowing it "
                f"cuts the error of one fixed comfort temperature by {row['loo_gain'] * 100:.0f}%.")
    return (f"The {noun} does not explain which nights you chose warmer ({row['n']} nights, "
            f"rho {rho:+.2f}; not clearly better than one comfort temperature).")


def _sentence_error(row: dict) -> str:
    noun = METRICS[row["metric"]][1]
    if row["verdict"] == "too few nights":
        return f"Not enough rated or adjusted nights with {noun} yet ({row['n']} of {MIN_N})."
    rho = row.get("rho") or 0.0
    lean = ("the lower it was, the colder you felt" if rho < 0
            else "the higher it was, the colder you felt")
    v = row["verdict"]
    if v == "better than bed temp alone":
        return (f"The {noun} separates cold from warm nights better than the bed setting alone "
                f"({row['n']} nights, rho {rho:+.2f}, {lean}; error "
                f"{row['vs_bed']['gain'] * 100:.0f}% lower).")
    if v == "tracks your comfort":
        return (f"The {noun} {_strength(rho)} tracks how you felt ({row['n']} nights, rho "
                f"{rho:+.2f}: {lean}).")
    if row["metric"] == "bed_set":
        return (f"The bed setting alone does not clearly separate cold from warm nights "
                f"({row['n']} nights, rho {rho:+.2f}).")
    return (f"The {noun} is no better than the bed setting at separating cold from warm nights "
            f"({row['n']} nights, rho {rho:+.2f}).")


def _rank(rows: List[dict]) -> List[dict]:
    return sorted(rows, key=lambda r: (r.get("loo_gain") is None, -(r.get("loo_gain") or 0.0),
                                       -abs(r.get("rho") or 0.0)))


def _framing_chosen(rows: Dict[str, dict], phase: Optional[str] = None,
                    with_pairs: bool = True) -> dict:
    nights = sorted(rows)
    if phase is None:
        y = [rows[n]["chosen_f"] for n in nights]
    else:
        y = [rows[n]["chosen_phase_f"].get(phase) for n in nights]
    xs = {m: [rows[n]["metrics"][m] for n in nights] for m in METRICS}
    out_rows = []
    for m in EXOGENOUS:
        r = _evaluate(xs, y, m)
        if r["verdict"] != "too few nights":
            r["verdict"] = ("explains your choices"
                            if r["ci_excludes_0"] and r["loo_gain"] >= CLEAR_GAIN
                            else "no better than one comfort temperature")
        r["sentence"] = _sentence_chosen(r)
        out_rows.append(r)
    ranking = _rank(out_rows)
    res = {"n_nights": sum(1 for t in y if t is not None),
           "baseline": "one comfort temperature (a constant)", "ranking": ranking}
    if with_pairs:
        res["pairs"] = [_pair(xs, y, a, b, None) for a, b in PAIRS_CHOSEN]
        res["excluded"] = [{"metric": m, "why": "the bed follows your choice, so it would "
                                                "explain it trivially"}
                           for m in METRICS if m not in EXOGENOUS]
    best = next((r for r in ranking if r["verdict"] == "explains your choices"), None)
    res["best"] = best["metric"] if best else None
    if best:
        res["sentence"] = best["sentence"]
    elif res["n_nights"] < MIN_N:
        res["sentence"] = (f"Only {res['n_nights']} nights with a chosen temperature so far; "
                           f"{MIN_N} are needed before anything is compared.")
    else:
        res["sentence"] = ("Nothing measured explains your chosen temperature better than one "
                           "fixed comfort temperature yet.")
    return res


def _framing_error(rows: Dict[str, dict]) -> dict:
    nights = sorted(rows)
    y = [rows[n]["comfort_error_f"] for n in nights]
    xs = {m: [rows[n]["metrics"][m] for n in nights] for m in METRICS}
    out_rows = []
    base_ok = False
    for m in METRICS:
        r = _evaluate(xs, y, m)
        if r["verdict"] != "too few nights":
            if m == "bed_set":
                base_ok = True
                r["verdict"] = ("tracks your comfort"
                                if r["ci_excludes_0"] and r["loo_gain"] >= CLEAR_GAIN
                                else "no better than a constant")
            else:
                vb = _vs_baseline(xs, y, m, "bed_set")
                r["vs_bed"] = vb
                if vb is not None:
                    r["verdict"] = ("better than bed temp alone"
                                    if r["ci_excludes_0"] and vb["gain"] >= CLEAR_GAIN
                                    else "no better than bed temp alone")
                else:   # no bed setting on these nights: judged against a constant
                    r["verdict"] = ("tracks your comfort"
                                    if r["ci_excludes_0"] and r["loo_gain"] >= CLEAR_GAIN
                                    else "no better than a constant")
        r["sentence"] = _sentence_error(r)
        out_rows.append(r)
    ranking = _rank(out_rows)
    pairs = [_pair(xs, y, a, b, "bed_set") for a, b in PAIRS_ERROR]
    best = next((r for r in ranking if r["verdict"] == "better than bed temp alone"), None)
    best_pair = next((p for p in pairs if p["verdict"] == "better than bed temp alone"), None)
    n_err = sum(1 for t in y if t is not None)
    if best:
        sentence = best["sentence"]
    elif n_err < MIN_N:
        sentence = (f"Only {n_err} nights where you said or showed you were cold or warm so far; "
                    f"{MIN_N} are needed before anything is compared.")
    elif best_pair:
        sentence = (f"{best_pair['label']} together separate cold from warm nights better than "
                    f"the bed setting alone ({best_pair['n']} nights, error "
                    f"{best_pair['loo_gain'] * 100:.0f}% lower).")
    else:
        sentence = ("Nothing measured separates your cold and warm nights better than the bed "
                    "setting alone yet.")
    return {"n_nights": n_err,
            "baseline": "bed setting alone" if base_ok else "a constant (no bed setting stored)",
            "ranking": ranking, "pairs": pairs,
            "best": best["metric"] if best else None, "sentence": sentence}


def _missing(rows: Dict[str, dict]) -> List[dict]:
    labelled = [n for n, r in rows.items()
                if r["chosen_f"] is not None or r["comfort_error_f"] is not None]
    out = []
    for m, word in MISSING_WORDS.items():
        miss = sum(1 for n in labelled if rows[n]["metrics"][m] is None)
        if miss:
            out.append({"metric": m, "nights_missing": miss, "nights_labelled": len(labelled),
                        "sentence": f"No {word} on {miss} of {len(labelled)} nights."})
    return out


# --------------------------------------------------------------------------- the personal model
#: term -> (label, typical size: the ridge prior shrinks each coefficient toward 0 as if
#: ``SHRINK_NIGHTS`` nights sat at this size with no effect)
MODEL_TERMS: Dict[str, Tuple[str, float]] = {
    "room": ("Room below your usual (°F)", 3.0),
    "wrist": ("Wrist vs your baseline (°F)", 0.5),
    "season": ("Season (+1 mid-winter, -1 mid-summer)", 0.7),
}
SHRINK_NIGHTS = 5.0


def _ridge(cols: List[List[float]], y: List[float], lams: List[float]) -> Optional[List[float]]:
    """[intercept, coef...] of a ridge fit (intercept free, columns centred)."""
    n = len(y)
    if n < 3:
        return None
    ym = sum(y) / n
    if not cols:
        return [ym]
    means = [sum(c) / n for c in cols]
    k = len(cols)
    cc = [[v - mu for v in c] for c, mu in zip(cols, means)]
    a = [[sum(cc[i][r] * cc[j][r] for r in range(n)) + (lams[i] if i == j else 0.0)
          for j in range(k)] for i in range(k)]
    b = [sum(cc[i][r] * (y[r] - ym) for r in range(n)) for i in range(k)]
    beta = _solve(a, b)
    if beta is None:
        return None
    return [ym - sum(bb * mu for bb, mu in zip(beta, means))] + beta


def _ridge_loo(cols, y, lams) -> List[float]:
    n = len(y)
    out = []
    for i in range(n):
        tc = [[c[j] for j in range(n) if j != i] for c in cols]
        ty = [y[j] for j in range(n) if j != i]
        beta = _ridge(tc, ty, lams)
        if beta is None:
            out.append(sum(ty) / len(ty))
        else:
            out.append(beta[0] + sum(bb * c[i] for bb, c in zip(beta[1:], cols)))
    return out


def personal_model(rows: Dict[str, dict], usual_room_f: float) -> dict:
    """ONE model of the temperature you choose: neutral + room + wrist + season, each term shrunk
    toward 0 (ridge, ``SHRINK_NIGHTS``) and IN USE only once it cuts the leave-one-night-out
    error by ``CLEAR_GAIN`` against the same model without it. A missing feature counts as its
    neutral value (your usual room, your baseline wrist). Analysis only: the bed reads the
    wrist term's verdict through ``learning.thermal_strategy`` and nothing else."""
    nights = sorted(n for n, r in rows.items() if r.get("chosen_f") is not None)
    y = [float(rows[n]["chosen_f"]) for n in nights]
    feats = {
        "room": [(usual_room_f - rows[n]["metrics"]["room"])
                 if rows[n]["metrics"].get("room") is not None else None for n in nights],
        "wrist": [rows[n]["metrics"].get("wrist_dev") for n in nights],
        "season": [rows[n].get("season") for n in nights],
    }
    present = {t: sum(1 for v in vs if v is not None) for t, vs in feats.items()}
    out = {"n_nights": len(y), "terms": {}, "shrink_nights": SHRINK_NIGHTS,
           "validation": "leave-one-night-out, each term against the model without it"}
    if len(y) < MIN_N:
        out["status"] = "too few nights"
        out["sentence"] = (f"Only {len(y)} nights with a chosen temperature; the personal model "
                           f"needs {MIN_N}.")
        for t, (label, _) in MODEL_TERMS.items():
            out["terms"][t] = {"label": label, "n": present[t], "coef": None,
                               "validated": False, "in_use_coef": 0.0}
        return out
    names = [t for t in MODEL_TERMS if present[t] >= 2]
    cols = [[float(v) if v is not None else 0.0 for v in feats[t]] for t in names]
    lams = [SHRINK_NIGHTS * MODEL_TERMS[t][1] ** 2 for t in names]
    beta = _ridge(cols, y, lams) or [sum(y) / len(y)] + [0.0] * len(names)
    full_mae = _mae(_ridge_loo(cols, y, lams), y)
    const_mae = _mae(loo_predictions([], y), y)
    for t, (label, _) in MODEL_TERMS.items():
        row = {"label": label, "n": present[t], "coef": None, "validated": False,
               "in_use_coef": 0.0, "loo_gain": None}
        if t in names:
            i = names.index(t)
            row["coef"] = round(beta[1 + i], 3)
            rest = [c for j, c in enumerate(cols) if j != i]
            rl = [lam for j, lam in enumerate(lams) if j != i]
            without = _mae(_ridge_loo(rest, y, rl), y)
            gain = round(1.0 - full_mae / without, 3) if without > 1e-12 else 0.0
            row["loo_gain"] = gain
            row["validated"] = bool(present[t] >= MIN_N and gain >= CLEAR_GAIN)
            row["in_use_coef"] = row["coef"] if row["validated"] else 0.0
        out["terms"][t] = row
    used = [t for t, r in out["terms"].items() if r["validated"]]
    out.update({"status": "fitted", "neutral_f": round(beta[0], 2),
                "loo_mae_f": round(full_mae, 3), "const_mae_f": round(const_mae, 3),
                "sentence": ("Validated terms: " + ", ".join(used) + "." if used else
                             "No term beats one comfort temperature on held-out nights yet; "
                             "every term stays at 0.")})
    return out


def analyse(conn, now: Optional[datetime] = None) -> dict:
    """The whole analysis (private: carries per-night values). Reads only; never raises."""
    now = now or datetime.now()
    try:
        data = gather(conn, now)
    except Exception as exc:
        return {"status": "error", "error": type(exc).__name__}
    rows = data["nights"]
    n_chosen = sum(1 for r in rows.values() if r["chosen_f"] is not None)
    n_err = sum(1 for r in rows.values() if r["comfort_error_f"] is not None)
    try:
        n_rested = conn.execute("SELECT COUNT(*) FROM context WHERE subjective_quality IS NOT NULL"
                                ).fetchone()[0]
    except Exception:
        n_rested = 0
    chosen = _framing_chosen(rows)
    chosen["phases"] = {}
    for ph in ("early", "middle", "late"):
        fr = _framing_chosen(rows, ph, with_pairs=False)
        chosen["phases"][ph] = {"n_nights": fr["n_nights"], "best": fr["best"],
                                "ranking": [{k: r.get(k) for k in (
                                    "metric", "n", "rho", "loo_gain", "verdict")}
                                    for r in fr["ranking"]]}
    error = _framing_error(rows)
    caveats = [f"Small samples mislead: a metric is called better only when it cuts the "
               f"leave-one-night-out error by {CLEAR_GAIN * 100:.0f}% or more and the 95% "
               f"interval of its rank correlation excludes zero.",
               "A correlation is not proof of cause: a cold room and a cold night outside "
               "travel together."]
    nb = sum(1 for r in rows.values() if r["room_bias_ran"] and r["chosen_f"] is not None)
    if nb:
        caveats.append(f"On {nb} of the chosen nights the bed already ran warmer for a cold "
                       f"room; time asleep in Auto counts (weakly) as a choice, so part of any "
                       f"room link there is the bed's own room adjustment.")
    coverage = {m: sum(1 for r in rows.values() if r["metrics"][m] is not None) for m in METRICS}
    status = "ready" if max(chosen["n_nights"], error["n_nights"]) >= MIN_N else "collecting"
    return {
        "status": status, "generated": now.isoformat(timespec="seconds"),
        "nights": {"chosen": n_chosen, "comfort_error": n_err, "rated_rested": int(n_rested)},
        "chosen_temperature": chosen, "comfort_error": error,
        "missing": _missing(rows), "coverage": coverage, "caveats": caveats,
        "usual_room_f": data["usual_room_f"], "room_slope_k": data["room_slope_k"],
        "personal_model": _safe_model(rows, data["usual_room_f"]),
        "excluded_nights": data.get("excluded_nights", 0),
        "method": {"min_n": MIN_N, "min_n_pair": MIN_N_PAIR, "clear_gain": CLEAR_GAIN,
                   "bootstrap": BOOTSTRAP, "validation": "leave-one-night-out",
                   "error_sign": "+ = wanted warmer (was cold)"},
        "per_night": [{"night": n, "chosen_f": r["chosen_f"], "comfort_error_f": r["comfort_error_f"],
                       **{m: v for m, v in r["metrics"].items() if v is not None}}
                      for n, r in sorted(rows.items())],
    }


def _safe_model(rows, usual) -> dict:
    try:
        return personal_model(rows, float(usual))
    except Exception as exc:
        return {"status": "error", "error": type(exc).__name__, "terms": {}}


def refresh(conn, now: Optional[datetime] = None) -> dict:
    """Bring the chosen-temperature summaries up to date, analyse, cache (nightly close-out)."""
    try:
        from sleepctl.learning import comfort_revealed as cr
        cr.update(conn, now)
    except Exception:
        pass
    res = analyse(conn, now)
    try:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                     "DO UPDATE SET value = excluded.value", (KV_KEY, json.dumps(res)))
        conn.commit()
    except Exception:
        pass
    return res


def cached(conn) -> Optional[dict]:
    return _kv(conn, KV_KEY)


def snapshot(conn) -> dict:
    """For the PUBLIC health snapshot: metric names, n, r/rho and verdicts only."""
    res = cached(conn)
    if not isinstance(res, dict):
        return {"status": "not run yet"}

    def rows(fr):
        return [{"metric": r.get("metric"), "n": r.get("n"),
                 "r": None if r.get("r") is None else round(float(r["r"]), 2),
                 "rho": None if r.get("rho") is None else round(float(r["rho"]), 2),
                 "verdict": r.get("verdict")} for r in (fr or {}).get("ranking") or []]
    ct, ce = res.get("chosen_temperature") or {}, res.get("comfort_error") or {}
    nights = res.get("nights") or {}
    # no "generated" time: the close-out runs when you get up, and that is personal
    return {"status": res.get("status"),
            "nights_chosen": nights.get("chosen"), "nights_comfort_error": nights.get("comfort_error"),
            "chosen_temperature": {"best": ct.get("best"), "ranking": rows(ct)},
            "comfort_error": {"best": ce.get("best"), "ranking": rows(ce)},
            "missing": [{"metric": m.get("metric"), "nights_missing": m.get("nights_missing")}
                        for m in res.get("missing") or []],
            # term names, n, the fitted coefficient and whether it is in use (°F per unit)
            "personal_model": {
                "status": (res.get("personal_model") or {}).get("status"),
                "terms": {t: {k: r.get(k) for k in ("n", "coef", "validated", "in_use_coef")}
                          for t, r in ((res.get("personal_model") or {}).get("terms")
                                       or {}).items()}}}


__all__ = ["analyse", "bootstrap_ci", "cached", "gather", "loo_predictions", "ols", "pearson",
           "refresh", "snapshot", "KV_KEY"]
