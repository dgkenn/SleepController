"""The bed's own recordings, staged at the time they were measured, then carried to now.

Eight Sleep reports heart rate, HRV, breathing and tossing every five minutes, several minutes
late. Read as "now" they describe a moment that has passed. Read at their own time they are a
clean record of the night, and on every night the Watch was worn Apple says what stage each
moment was. So: learn from those nights what the BED's signals look like in each stage, and on
any night -- the Watch on the charger included -- stage the bed's record as far as it goes, then
move that answer forward by its age using how this sleeper's stages follow each other.

Eight Sleep's own stages are never used, neither as a label (that would teach a copy of its
opinion) nor as an input. Every number is judged on nights the model did not see, at the delay
that was really there (``pod_phys_age_min`` as logged that night).

:func:`fit` / :func:`held_out` for the morning, :func:`answer` for one moment, live or replayed:
the same function, so a replay is what would have happened.
"""

from __future__ import annotations

import bisect
import math
from typing import Dict, List, Optional, Sequence, Tuple

STEP_S = 300.0
EPOCH_S = 30.0
SERIES = {"hr": "heartRate", "hrv": "rmssd", "rr": "respiratoryRate", "tnt": "tnt"}
#: a record older than this says nothing about now
MAX_AGE_MIN = 60.0
DEFAULT_AGE_MIN = 7.0
#: a five-minute step needs this much labelled time to be learned from
MIN_LABELLED = 6
#: what the stamp of a five-minute reading refers to is not documented: the start, the middle or
#: the end of it. Whichever fits Apple's stages best on the nights learned from.
OFFSETS_S = (0.0, 150.0, 300.0)
BETA = 0.7
#: Heart rate and HRV only as they compare with the night so far, never the numbers themselves:
#: with the Watch on, Eight Sleep may be passing on the Watch's, which do not sit at the same level.
NAMES = ["hr_vs_night", "hr_change_15m", "hr_change_30m", "hr_spread_30m",
         "hrv_vs_night", "hrv_change_15m",
         "rr", "rr_vs_night", "rr_change_15m", "rr_spread_30m",
         "tnt_5m", "tnt_15m", "tnt_30m", "min_in_bed", "min_in_bed_sq"]


def _finite(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _clean(series: Optional[dict]) -> Dict[str, List[Tuple[float, float]]]:
    out = {}
    for k in SERIES:
        pts = [(_finite(p[0]), _finite(p[1])) for p in (series or {}).get(k) or []]
        out[k] = sorted((t, v) for t, v in pts if t is not None and v is not None)
    return out


def _median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def steps(series: dict, upto: float):
    """``(times, X)``: one row per five-minute heart-rate reading taken by ``upto``, from
    nothing later than that reading."""
    import numpy as np
    s = _clean(series)
    ts = [t for t, _ in s["hr"] if t <= upto]
    if not ts:
        return [], np.empty((0, len(NAMES)))
    start, keys = ts[0], {k: [t for t, _ in s[k]] for k in s}
    rows = []
    for m in ts:
        f: dict = {"min_in_bed": (m - start) / 60.0}
        f["min_in_bed_sq"] = (f["min_in_bed"] / 60.0) ** 2
        for k in ("hr", "hrv", "rr"):
            hi = bisect.bisect_right(keys[k], m + 1.0)
            past = [v for _, v in s[k][:hi]]
            if not past or m - s[k][hi - 1][0] > 2 * STEP_S:
                continue
            f[k] = past[-1]
            f[f"{k}_vs_night"] = past[-1] - _median(past)
            for n, name in ((3, "15m"), (6, "30m")):
                if len(past) > n:
                    f[f"{k}_change_{name}"] = past[-1] - past[-1 - n]
            if len(past) >= 4:
                f[f"{k}_spread_30m"] = float(np.std(past[-6:]))
        if s["tnt"]:
            for n, name in ((1, "5m"), (3, "15m"), (6, "30m")):
                lo = bisect.bisect_right(keys["tnt"], m - n * STEP_S + 1.0)
                f[f"tnt_{name}"] = sum(v for _, v in s["tnt"][lo:bisect.bisect_right(keys["tnt"], m + 1.0)])
        rows.append([f.get(n, float("nan")) for n in NAMES])
    return ts, np.array(rows, dtype=float)


def _staged(model: dict, series: dict, upto: float):
    """The filtered stage probabilities at each reading taken by ``upto``."""
    import numpy as np
    from sleepctl.ml import personal_stager as ps
    ts, X = steps(series, upto)
    if not ts:
        return [], None
    P = ps._proba_matrix(model["model"], X)
    f = ps.StageFilter({"trans": model["trans"], "beta": model.get("beta", BETA)})
    f.max_gap = int(MAX_AGE_MIN * 60 / EPOCH_S)
    return ts, np.vstack([f.step(t, p) for t, p in zip(ts, P)])


def _forward(model: dict, q, t: float, now: float):
    """``q``, true at reading ``t``, moved on to ``now``."""
    from sleepctl.ml.personal_stager import carry
    k = int(round((now - (t + model.get("offset_s", 0.0) - STEP_S / 2)) / EPOCH_S))
    return carry(q, model["trans"], k) if k > 0 else q


def answer(model: Optional[dict], series: dict, now: float) -> Optional[Dict[str, float]]:
    """``{stage: p}`` for ``now`` from what the bed has reported so far, or None."""
    from sleepctl.ml.personal_stager import CLASSES
    if not model:
        return None
    ts, Q = _staged(model, series, now)
    if not ts or now - ts[-1] > MAX_AGE_MIN * 60:
        return None
    q = _forward(model, Q[-1], ts[-1], now)
    return {c: float(q[i]) for i, c in enumerate(CLASSES)}


# ------------------------------------------------------------------------------ learning
def nights(conn, labels: Dict[float, str]) -> List[dict]:
    """Each recorded night with Apple's stages: ``{"night_date", "series", "labels"}``."""
    from sleepctl.learning.night_metrics import eight_series, eight_sessions
    times, out = sorted(labels), []
    by_night: Dict[str, list] = {}
    for s in eight_sessions(conn):
        by_night.setdefault(s["night_date"], []).append(s)
    for nd, sess in sorted(by_night.items()):
        series = {k: eight_series(sess, name) for k, name in SERIES.items()}
        series["hrv"] = series["hrv"] or eight_series(sess, "hrv")
        if len(series["hr"]) < 24:                          # two hours
            continue
        lo = bisect.bisect_left(times, series["hr"][0][0] - STEP_S)
        hi = bisect.bisect_right(times, series["hr"][-1][0] + 2 * STEP_S)
        lab = {t: labels[t] for t in times[lo:hi]}
        if len(lab) >= 120:
            out.append({"night_date": nd, "series": series, "labels": lab})
    return out


def _rows(night: dict, offset: float):
    """The night's readings with the stage that held during each five minutes. ``offset`` is
    where the stamp sits: 0 = the end of its five minutes ... 300 = the start."""
    import numpy as np
    from sleepctl.ml.personal_stager import CLASSES
    if "steps" not in night:
        night["steps"] = steps(night["series"], float("inf"))
    ts, X = night["steps"]
    keep, y = [], []
    for i, t in enumerate(ts):
        first = math.ceil((t + offset - STEP_S) / EPOCH_S)
        got = [night["labels"].get(float((first + k) * EPOCH_S)) for k in range(int(STEP_S / EPOCH_S))]
        got = [s for s in got if s]
        if len(got) >= MIN_LABELLED:
            keep.append(i)
            y.append(CLASSES.index(max(set(got), key=got.count)))
    return X[keep] if keep else np.empty((0, len(NAMES))), np.array(y, dtype=int)


def _trans(ns: List[dict]):
    import numpy as np
    from sleepctl.ml import personal_stager as ps
    return ps.transitions([{"t": np.array(sorted(n["labels"])),
                            "y": np.array([ps.CLASSES.index(n["labels"][t]) for t in sorted(n["labels"])])}
                           for n in ns])


def fit(ns: List[dict], offset: Optional[float] = None) -> Optional[dict]:
    """The bed's model from these nights, or None with too little."""
    import numpy as np
    from sleepctl.ml import personal_stager as ps
    if len(ns) < 2:
        return None
    if offset is None:
        offset = _best_offset(ns)
    got = [_rows(n, offset) for n in ns]
    X, y = np.vstack([x for x, _ in got]), np.concatenate([v for _, v in got])
    if len(y) < 60 or len(set(y.tolist())) < 2:
        return None
    return {"model": ps.fit_model(X, y, NAMES, power=0.5), "trans": _trans(ns),
            "beta": BETA, "offset_s": offset, "shares": _shares(ns)}


def _shares(ns: List[dict]) -> List[float]:
    """How the nights divide between the stages. Minutes later "light" is nearly always the
    likeliest single answer, so a label is read off against these, as the main model's is."""
    from sleepctl.ml.personal_stager import CLASSES
    got = [s for n in ns for s in n["labels"].values()]
    return [round((got.count(c) + 1.0) / (len(got) + len(CLASSES)), 4) for c in CLASSES]


def _best_offset(ns: List[dict]) -> float:
    """Which reading of the stamp lets half the nights predict the other half best."""
    import numpy as np
    from sleepctl.ml import personal_stager as ps
    score = []
    for off in OFFSETS_S:
        k = []
        for a, b in ((ns[::2], ns[1::2]), (ns[1::2], ns[::2])):
            tr, te = [_rows(n, off) for n in a], [_rows(n, off) for n in b]
            X, y = np.vstack([x for x, _ in tr]), np.concatenate([v for _, v in tr])
            Z, z = np.vstack([x for x, _ in te]), np.concatenate([v for _, v in te])
            if len(y) < 60 or len(z) < 60:
                return 0.0
            p = ps._proba_matrix(ps.fit_model(X, y, NAMES, power=0.5), Z).argmax(axis=1)
            k.append(ps._kappa([ps.CLASSES[i] for i in z], [ps.CLASSES[i] for i in p]) or 0.0)
        score.append(sum(k))
    return OFFSETS_S[int(np.argmax(score))]


def held_out(ns: List[dict], ages: Dict[str, List[Tuple[float, float]]]) -> dict:
    """``{"answers": {epoch: probabilities}, "nights", "kappa", "kappa_on_time", "age_min"}``:
    every labelled moment answered by a model that never saw its night, from only what had
    arrived by then. ``ages``: night -> [(time, minutes late)] as logged."""
    from sleepctl.ml import personal_stager as ps
    out, k_late, k_time, used_age = {}, [], [], []
    for i, n in enumerate(ns):
        m = fit(ns[:i] + ns[i + 1:])
        if m is None:
            continue
        ts, Q = _staged(m, n["series"], float("inf"))
        log = ages.get(n["night_date"]) or []
        at = [t for t, _ in log]
        truth, late, ontime = [], [], []
        for t in sorted(n["labels"]):
            j = bisect.bisect_right(at, t) - 1
            age = log[j][1] if j >= 0 and t - at[j] <= 600 else DEFAULT_AGE_MIN
            h = bisect.bisect_right(ts, t - max(0.0, age) * 60.0 + 1.0) - 1
            if h < 0 or t - ts[h] > MAX_AGE_MIN * 60:
                continue
            q = _forward(m, Q[h], ts[h], t)
            out[t] = {c: float(q[c_i]) for c_i, c in enumerate(ps.CLASSES)}
            used_age.append((t - ts[h]) / 60.0)
            truth.append(n["labels"][t])
            late.append(ps.CLASSES[int((q / m["shares"]).argmax())])
            near = min(len(ts) - 1, bisect.bisect_left(ts, t))
            ontime.append(ps.CLASSES[int((Q[near] / m["shares"]).argmax())])
        if len(truth) >= 120:
            k_late.append(ps._kappa(truth, late) or 0.0)
            k_time.append(ps._kappa(truth, ontime) or 0.0)
    r = {"answers": out, "nights": len(k_late)}
    if k_late:
        r.update(kappa=round(sum(k_late) / len(k_late), 3),
                 kappa_on_time=round(sum(k_time) / len(k_time), 3),
                 age_min=round(_median(used_age), 1))
    return r


__all__ = ["NAMES", "SERIES", "answer", "fit", "held_out", "nights", "steps"]
