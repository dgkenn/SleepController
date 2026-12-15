"""Personal sleep architecture from the consensus nights: transitions, cycle length, shares.

The live chain used population numbers for three things it can learn from this sleeper:

* the stage TRANSITION matrix (30-s epochs; the stager's HMM smoothing and the nowcast's bout
  lengths). ``learning.hypnogram_priors`` already blends one in, but from the stager's OWN
  labels, which is a feedback loop (a night that under-calls deep makes deep harder to enter);
* the ultradian CYCLE length (the prior hypnogram and the nowcast's cycle phase);
* the deep / REM SHARE of sleep (the label-shift correction of the live stager, which calls
  deep in ~5% of sleep against 13-23% adult norms).

Here they come from the nightly consensus hypnogram (``learning.wearable_consensus``: Apple,
Bevel, Eight Sleep... as noisy raters, Dawid-Skene posterior >= 0.7; our stager never votes on
it), so the loop is open. Every estimate is SHRUNK toward the population by the amount of data:
a row of the matrix by ``PSEUDO_COUNT`` population epochs, the cycle length by
``CYCLE_PSEUDO_NIGHTS``, the shares by ``SHARE_PSEUDO_NIGHTS``. The personal matrix and cycle
switch on (``in_use == "personal"``) only after ``MIN_NIGHTS`` consensus nights, and only when
the shares are physiologically possible; until then ``in_use == "population"`` and the profile
says why. The shares are used from the first night, shrunk (they only move a prior).

Private: the profile (fractions and a matrix, no times or per-night values) lives in
``settings_kv`` (``personal_staging``); only ``in_use`` and night counts are ever logged.
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime
from typing import Dict, List, Optional, Sequence

CLASSES = ("awake", "light", "deep", "rem")
_IDX = {c: i for i, c in enumerate(CLASSES)}
KV_KEY = "personal_staging"
MIN_NIGHTS = 5
PSEUDO_COUNT = 200.0
CYCLE_PSEUDO_NIGHTS = 5.0
SHARE_PSEUDO_NIGHTS = 3.0
EPOCH_S = 30.0
POP_CYCLE_MIN = 90.0
NORM_SHARES = {"light": 0.61, "deep": 0.17, "rem": 0.22}
MIN_DEEP_SHARE = 0.04
MIN_REM_SHARE = 0.08
#: Population 30-s transition matrix (rows: from awake/light/deep/rem) when no bundled HMM is
#: given: bouts of ~5 min awake, ~10 min light, ~10 min deep, ~14 min REM.
POP_TRANS = [[0.90, 0.09, 0.005, 0.005],
             [0.012, 0.950, 0.025, 0.013],
             [0.005, 0.045, 0.950, 0.000],
             [0.008, 0.025, 0.002, 0.965]]


def _norm_rows(m) -> List[List[float]]:
    out = []
    for r in m:
        s = sum(r)
        out.append([v / s for v in r] if s > 0 else [0.25] * 4)
    return out


def _night_sequences(conn, nights: Sequence[str]) -> Dict[str, List[tuple]]:
    from sleepctl.learning.wearable_consensus import consensus_epochs
    out = {}
    for nd in nights:
        try:
            ep = consensus_epochs(conn, nd)
        except Exception:
            ep = []
        ep = [(t, s) for t, _es, s in ep if s in _IDX]
        if ep:
            out[nd] = ep
    return out


def _rem_bout_starts(seq: List[tuple], min_epochs: int = 10, merge_gap_epochs: int = 2):
    starts, run_start, run_n, last_t = [], None, 0, None
    for t, s in seq:
        if s == "rem":
            if run_start is not None and last_t is not None and \
                    t - last_t <= (merge_gap_epochs + 1) * EPOCH_S:
                run_n += 1
            else:
                if run_start is not None and run_n >= min_epochs:
                    starts.append(run_start)
                run_start, run_n = t, 1
            last_t = t
    if run_start is not None and run_n >= min_epochs:
        starts.append(run_start)
    return starts


def learn(conn, population: Optional[dict] = None, *, min_nights: int = MIN_NIGHTS,
          max_nights: int = 21) -> dict:
    """The profile: ``{"in_use", "n_nights", "trans", "prior", "cycle_min", "shares",
    "ours_share", "rationale"}``. ``population`` is the bundled HMM dict (``trans``)."""
    from sleepctl.learning.wearable_consensus import consensus_nights
    pop_t = (population or {}).get("trans") or POP_TRANS
    try:
        pop_t = _norm_rows([[float(v) for v in r] for r in pop_t])
    except Exception:
        pop_t = POP_TRANS
    try:
        nights = consensus_nights(conn)[:max_nights]
    except Exception:
        nights = []
    seqs = _night_sequences(conn, nights)
    counts = [[0.0] * 4 for _ in range(4)]
    cycles: List[float] = []
    night_shares: List[Dict[str, float]] = []
    for nd, seq in seqs.items():
        occ = {c: 0 for c in CLASSES}
        prev = None
        for t, s in seq:
            occ[s] += 1
            if prev is not None and t - prev[0] <= 1.5 * EPOCH_S:
                counts[_IDX[prev[1]]][_IDX[s]] += 1
            prev = (t, s)
        sleep = occ["light"] + occ["deep"] + occ["rem"]
        if sleep >= 120:
            night_shares.append({c: occ[c] / sleep for c in ("light", "deep", "rem")})
        st = _rem_bout_starts(seq)
        for a, b in zip(st, st[1:]):
            gap = (b - a) / 60.0
            if 60.0 <= gap <= 140.0:
                cycles.append(gap)
    n = len(night_shares)
    # shares: from the first night, shrunk toward adult norms
    shares = {}
    for c in ("light", "deep", "rem"):
        mean = statistics.fmean(s[c] for s in night_shares) if night_shares else NORM_SHARES[c]
        shares[c] = (n * mean + SHARE_PSEUDO_NIGHTS * NORM_SHARES[c]) / (n + SHARE_PSEUDO_NIGHTS)
    tot = sum(shares.values()) or 1.0
    shares = {c: round(v / tot, 4) for c, v in shares.items()}
    # how often OUR stager says each stage on the same epochs (the correction's fallback)
    ours_share = _ours_share(conn, nights)
    trans = []
    for i in range(4):
        row_n = sum(counts[i])
        row = [(counts[i][j] + PSEUDO_COUNT * pop_t[i][j]) / (row_n + PSEUDO_COUNT)
               for j in range(4)]
        for j in (2, 3):              # never close a state off (see hypnogram_priors)
            if i != j:
                row[j] = max(row[j], 0.5 * pop_t[i][j])
        s = sum(row)
        trans.append([round(v / s, 5) for v in row])
    n_cyc = len(cycles)
    cyc_mean = statistics.fmean(cycles) if cycles else POP_CYCLE_MIN
    # nights-equivalent shrinkage: ~3 cycles a night
    cyc_n_nights = n_cyc / 3.0
    cycle_min = round((cyc_n_nights * cyc_mean + CYCLE_PSEUDO_NIGHTS * POP_CYCLE_MIN)
                      / (cyc_n_nights + CYCLE_PSEUDO_NIGHTS), 1)
    plausible = shares["deep"] >= MIN_DEEP_SHARE and shares["rem"] >= MIN_REM_SHARE
    personal = n >= min_nights and plausible
    if personal:
        why = (f"personal transitions and cycle from {n} consensus nights "
               f"(shrunk toward the population: {PSEUDO_COUNT:.0f} epochs per row)")
    elif n < min_nights:
        why = f"population transitions -- {n}/{min_nights} consensus nights so far"
    else:
        why = "population transitions -- the consensus deep/REM share is implausibly low"
    occ_tot = [sum(counts[i]) for i in range(4)]
    s_occ = sum(occ_tot) or 1.0
    try:
        pop_p = [float(v) for v in ((population or {}).get("prior") or [0.25] * 4)][:4]
    except Exception:
        pop_p = [0.25] * 4
    prior = [(occ_tot[j] + 4 * PSEUDO_COUNT * pop_p[j]) / (s_occ + 4 * PSEUDO_COUNT)
             for j in range(4)]
    prior = [round(v / (sum(prior) or 1.0), 5) for v in prior]
    return {"in_use": "personal" if personal else "population", "n_nights": n,
            "n_cycles": n_cyc, "trans": trans if personal else [list(r) for r in pop_t],
            "personal_trans": trans, "prior": prior, "cycle_min": cycle_min if personal
            else POP_CYCLE_MIN, "shares": shares, "ours_share": ours_share,
            "fitted": datetime.now().replace(microsecond=0).isoformat(), "rationale": why}


def _ours_share(conn, nights: Sequence[str]) -> Optional[Dict[str, float]]:
    if not nights:
        return None
    try:
        q = ",".join("?" for _ in nights)
        rows = conn.execute(
            f"SELECT ours, COUNT(*) FROM consensus_hypnogram WHERE night_date IN ({q}) "
            "AND stage != 'unknown' GROUP BY ours", list(nights)).fetchall()
    except Exception:
        return None
    occ = {c: 0 for c in ("light", "deep", "rem")}
    for lab, cnt in rows:
        if lab in occ:
            occ[lab] += int(cnt)
    tot = sum(occ.values())
    if tot < 240:
        return None
    return {c: round(v / tot, 4) for c, v in occ.items()}


def save(conn, profile: dict) -> None:
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (KV_KEY, json.dumps(profile)))
        conn.commit()
    except Exception:
        pass


def load(conn) -> Optional[dict]:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None


def refresh(conn, population: Optional[dict] = None, **kw) -> dict:
    """Learn, cache in ``settings_kv``, return. On any failure the cached profile (or a
    population one) comes back instead."""
    try:
        prof = learn(conn, population, **kw)
        save(conn, prof)
        return prof
    except Exception as exc:
        cached = load(conn)
        if cached:
            return cached
        return {"in_use": "population", "n_nights": 0, "trans": POP_TRANS,
                "cycle_min": POP_CYCLE_MIN, "shares": dict(NORM_SHARES),
                "rationale": f"population (learning failed: {type(exc).__name__})"}


__all__ = ["learn", "refresh", "load", "save", "KV_KEY", "MIN_NIGHTS", "POP_TRANS"]
