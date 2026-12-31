"""Several hypnograms, one answer: our live stager vs Apple's stages vs Bevel's vs OpenVitals'.

Every morning Health Auto Export brings in the night's sleep stages from every app that writes
them into Apple Health (``health_sleep``: Apple's own, and Bevel's if Bevel writes them). Our
live stager's labels are already on disk (``raw_samples.stage``). This module lines the three up
on 30-second epochs, decides what the night most likely was, measures how each algorithm
behaves, and hands the agreed parts to the existing personal calibration
(``learning.eeg_calibration``) as its reference.

How disagreements are handled
-----------------------------
None of the three is ground truth -- only an EEG night is, and one imported through the EEG path
always wins. So instead of picking a favourite, each source is modelled as a noisy rater with its
own **confusion matrix** (Dawid & Skene 1979): P(source says l | night really was k). The
matrices and the night's true stages are estimated together by EM over every night on file:

* a source is trusted on a stage exactly as far as it has agreed with the others there -- if
  Bevel calls REM what both others call light, its REM column learns that, and a lone Bevel REM
  stops carrying weight;
* each matrix starts from a prior that says "mostly right" (ours weakest), except Apple's, which
  starts from what lab PSG says about it: it under-calls deep sleep (much of true deep is labelled
  "core") and some wake (:data:`PRIOR_MATRIX`); the data take over within a few nights;
* the fitted matrices ARE the reverse-engineered fingerprint of each algorithm's habits, kept in
  the report as the start of the "learn their algorithms" work.

The label our stager is calibrated against is the posterior from the reference raters: Apple
and Bevel, plus AutoSleep and OpenVitals once each has earned a vote. Neither of those two has an
independent validation (AutoSleep none published, and it can simply re-use Apple's stages;
OpenVitals only its author's benchmark), so each votes only after agreeing with Apple -- the
independently PSG-validated rater -- at kappa >= 0.4 over 3+ of this sleeper's nights, and never
while it is a near-copy of Apple (kappa >= 0.95), which would be no second opinion at all.

Our own stager never votes on its own label, and does not even inform the references' confusion
matrices (they are fitted from the references alone); its matrix is measured against the
reference posterior, for the report. An epoch becomes a training label only at posterior >=
:data:`CONF_MIN`; below that it abstains. "Asleep (unspecified)" and "in bed" are not stages and
abstain too. The watch-based raters all read the same watch, so their errors are not
independent and agreement between them is somewhat over-counted; the confidence threshold and
the calibration's own held-out gate (it switches on only when it beats the unadjusted stager on
nights it was not fitted on) are the guards against that.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from sleepctl.eval.eeg_agreement import _to_unix, align, cohen_kappa, recorded_labels
from sleepctl.eval.hypnogram_import import CLASSES, imported_nights, local_naive

EPOCH_S = 30.0
CONF_MIN = 0.7                 # reference posterior needed for an epoch to become a label
MAX_NIGHTS = 21                # recent nights considered
MIN_REF_EPOCHS = 120           # an hour of referenced epochs before a night counts
EM_ITERS = 25
SOURCES = ("apple", "bevel", "autosleep", "openvitals", "eightsleep", "sleepwave", "sleepecg",
           "ours", "ours_replay", "personal")
#: The raters whose votes set the label our stager is calibrated against. OpenVitals
#: (sleepctl.ml.openvitals: PSG-trained, heart-rate only, whole-night) is independent of Apple's
#: algorithm and corrects its known deep-sleep under-call; ours never votes on its own label.
#: OpenVitals is NOT a reference any more: since 2026-12 it IS the live stager (ml.openvitals.live),
#: so a label it votes on would be the target it is graded and re-tuned against -- circular. It
#: and our older stager also share one input (the Watch's heart rate), so their errors are
#: correlated and must never count as two independent votes (docs/STAGING_GROUND_TRUTH.md).
REFERENCES = ("apple", "bevel", "autosleep", "eightsleep", "sleepwave")
#: Raters with no independent PSG validation: they vote only after earning it on this sleeper's
#: nights (see :func:`_earned_gate`). AutoSleep has no published validation and, in its "Apple
#: sleep stages" mode, re-uses Apple's own stages; OpenVitals' accuracy is its author's benchmark.
#: The Pod's own stages (Eight Sleep's cloud, from the cover's sensors) are the maker's claim,
#: with no independent PSG validation of this Pod, so they earn their vote the same way.
#: Sleepwave stages from the iPhone (microphone / accelerometer on or near the bed), the
#: weakest modality here, so it starts with the smallest prior and earns its vote like the rest.
#: SleepECG (BSD-3, PSG-trained on MESA; kappa 0.70 wake/REM/NREM on SHHS ECG) stages from
#: heartbeat TIMES -- heart-rate variability, which none of the other raters read -- but only
#: when the Verity's beat intervals cover the night, and on armband PPI rather than ECG. It
#: cannot split NREM, so its NREM is recorded as "light"; its learned confusion row for true
#: deep then says exactly that. Gated like the other unvalidated-here raters.
GATED = ("autosleep", "openvitals", "eightsleep", "sleepwave", "sleepecg")
#: Prior pseudo-counts on each confusion row: this many "agreed" epochs on the diagonal, one per
#: off-diagonal cell. Apple's stages are PSG-validated; Bevel's method is unpublished; ours is
#: what is being corrected.
PRIOR_DIAG = {"apple": 40.0, "bevel": 20.0, "autosleep": 12.0, "openvitals": 25.0, "eightsleep": 15.0,
              "sleepwave": 8.0, "sleepecg": 12.0,
              "ours": 10.0, "ours_replay": 6.0, "personal": 10.0}
#: Apple's prior is not "mostly right everywhere". Against lab PSG (Apple Watch Series 8, 35
#: healthy adults; Sensors 2024, PMC11511193) Apple under-called deep sleep by ~43 min and wake by
#: ~7 min and over-called light ("core") by ~45 min: much of true deep, and some true wake, is
#: labelled core. Rows = true awake/light/deep/rem, columns = what Apple says. Pseudo-counts, so
#: the user's own nights still override it within a couple of weeks.
PRIOR_MATRIX = {
    "apple": [[30.0, 8.0, 1.0, 1.0],
              [2.0, 34.0, 2.0, 2.0],
              [1.0, 18.0, 20.0, 1.0],
              [1.0, 6.0, 1.0, 32.0]],
}
#: "ours_replay" is the LOGGED live epochs (ml.personal_stager's ``stage_features``) re-scored:
#: by default the stage the live chain used, or a candidate model's answer on the exact features
#: it would have seen live (``make_logged_replay(scorer)``). "ours~ours_replay" is then the
#: logging-parity check and "ours_replay~consensus" measures exactly what runs live.
#:
#: It replaced the Apple-Health replay (``make_health_replay``, still available as
#: ``replay="health"``), which scored ~0 against everything independent (apple~ours_replay
#: 0.006, ours_replay~consensus 0.016 over 19 nights) for two reasons, both structural:
#:   * it ran the BUNDLED PhysioNet stager, not the live chain (OpenVitals since 2026-12), so it
#:     measured a model that no longer steers anything;
#:   * on Apple Health's heart rate (one reading every ~4 min) that stager's 2- and 5-min HR
#:     windows are usually EMPTY, and ``features.compute_features`` encodes an empty window as
#:     hr_mean = hr_min = hr_max = 0 bpm -- far outside its training range (dense, and 1/min
#:     decimated), so the trees answered from garbage inputs.
#: ``replay="health"`` still runs it, and then only on nights whose live labels cover less of
#: the grid than this.
LIVE_COVERAGE_MIN = 0.2
REPLAY_STALE_S = 900.0         # newest Health HR reading at most 15 min old
REPLAY_MIN_HR = 3              # readings in the trailing 45 min
_K = len(CLASSES)
_IDX = {c: i for i, c in enumerate(CLASSES)}
_HEALTH_STAGE = {"core": "light", "light": "light", "deep": "deep", "rem": "rem",
                 "awake": "awake", "wake": "awake"}

CONSENSUS_DDL = """
CREATE TABLE IF NOT EXISTS consensus_hypnogram (
    night_date TEXT NOT NULL,
    epoch_unix REAL NOT NULL,      -- epoch START, UTC seconds
    epoch_ts TEXT NOT NULL,        -- naive LOCAL, like raw_samples.ts
    epoch_s REAL NOT NULL DEFAULT 30,
    stage TEXT NOT NULL,           -- awake|light|deep|rem, or unknown (abstained)
    confidence REAL,               -- reference posterior of that stage
    apple TEXT, bevel TEXT, ours TEXT, openvitals TEXT, autosleep TEXT, eightsleep TEXT,
    sleepwave TEXT, sleepecg TEXT,
    fallback INTEGER NOT NULL DEFAULT 0,  -- 1: no Apple stage, labelled from the Pod's (weaker)
    PRIMARY KEY (night_date, epoch_unix)
);
-- the Pod's own hypnogram (Eight Sleep trends), kept apart from Apple Health's uploads
CREATE TABLE IF NOT EXISTS eight_nights (
    day TEXT PRIMARY KEY,          -- Eight Sleep's night label (local wake date)
    fetched TEXT,
    n_sessions INTEGER,
    data TEXT                      -- the day's JSON: sessions with heart rate/HRV/breathing series, stages, scores
);
CREATE TABLE IF NOT EXISTS pod_sleep (
    start TEXT NOT NULL, end TEXT NOT NULL, stage TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'eightsleep', received TEXT,
    PRIMARY KEY (start, end, stage, source)
);
CREATE TABLE IF NOT EXISTS staging_consensus (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    ts TEXT,
    report TEXT
);
"""


#: Raters that arrive as Apple Health sleep samples (the rest are computed here).
HEALTH_KINDS = ("apple", "bevel", "autosleep", "sleepwave")
#: Raters read from a stored hypnogram (Health uploads + the Pod's own).
STORED_KINDS = HEALTH_KINDS + ("eightsleep",)


def ensure_schema(conn) -> None:
    conn.executescript(CONSENSUS_DDL)
    try:
        have = {r[1] for r in conn.execute("PRAGMA table_info(consensus_hypnogram)").fetchall()}
        for col in ("openvitals", "autosleep", "eightsleep", "sleepwave", "sleepecg"):
            if col not in have:
                conn.execute(f"ALTER TABLE consensus_hypnogram ADD COLUMN {col} TEXT")
        if "fallback" not in have:
            conn.execute("ALTER TABLE consensus_hypnogram ADD COLUMN fallback "
                         "INTEGER NOT NULL DEFAULT 0")
    except Exception:
        pass


def source_kind(src) -> Optional[str]:
    """Which algorithm wrote a Health sleep sample, from the writing app/device name."""
    s = str(src or "").lower()
    if "bevel" in s:
        return "bevel"
    if "autosleep" in s or "auto sleep" in s:
        return "autosleep"
    if "sleepwave" in s or "sleep wave" in s:
        return "sleepwave"
    if "eight" in s or "8slp" in s:
        return "eightsleep"           # the Eight Sleep app writing its stages to Apple Health
    if not s or any(k in s for k in ("watch", "iphone", "apple", "health")):
        return "apple"
    return None   # another app (AutoSleep, Pillow, ...) -- not one of the three


def _iso_unix(s) -> Optional[float]:
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        return None
    return dt.timestamp()


# --------------------------------------------------------------------------- assembling a night
def recent_nights(conn, limit: int = MAX_NIGHTS) -> List[Tuple[str, float, float]]:
    """(night_date, first, last) of our recorded nights, newest first, as unix seconds."""
    try:
        rows = conn.execute(
            "SELECT night_date, MIN(COALESCE(sample_ts, ts)), MAX(COALESCE(sample_ts, ts)) "
            "FROM raw_samples WHERE night_date IS NOT NULL GROUP BY night_date "
            "ORDER BY night_date DESC LIMIT ?", (limit,)).fetchall()
    except Exception:
        return []
    out = []
    for nd, lo, hi in rows:
        a, b = _to_unix(lo), _to_unix(hi)
        if a is not None and b is not None and b > a:
            out.append((str(nd), a, b))
    return out


def store_eight_nights(conn, days) -> int:
    """Keep each night Eight Sleep recorded, whole (private DB, never published): the per-5-min
    heart rate / HRV / breathing series and the stages are training data for the personal
    stager, and Eight Sleep only serves a rolling window. A night still being processed is
    replaced as it grows. Returns how many nights were new or changed."""
    import json as _json
    from datetime import datetime as _dt
    ensure_schema(conn)
    n = 0
    for d in days or []:
        day = (d or {}).get("day")
        if not day or not d.get("sessions"):
            continue
        blob = _json.dumps(d, separators=(",", ":"))
        row = conn.execute("SELECT data FROM eight_nights WHERE day=?", (day,)).fetchone()
        if row and row[0] == blob:
            continue
        conn.execute("INSERT INTO eight_nights (day, fetched, n_sessions, data) VALUES (?,?,?,?) "
                     "ON CONFLICT(day) DO UPDATE SET fetched=excluded.fetched, "
                     "n_sessions=excluded.n_sessions, data=excluded.data",
                     (day, _dt.now().isoformat(timespec="seconds"), len(d["sessions"]), blob))
        n += 1
    conn.commit()
    return n


#: Pod segments further apart than this belong to separate sessions (re-staged separately).
POD_SESSION_GAP_S = 3 * 3600


def store_pod_hypnogram(conn, segments) -> int:
    """Keep the Pod's own stages (``[{start, end, stage}]``, UTC ISO) for the comparison.

    Eight Sleep re-reads a night it is still processing and its final staging differs from
    the early one. The newest read REPLACES what was stored for that stretch of time: every
    ``pod_sleep`` row overlapping a session's span is dropped before its segments go in.
    ``INSERT OR IGNORE`` alone kept both versions side by side and the consensus rater read
    whichever came first. Idempotent: the same night re-read unchanged stores nothing.
    Returns how many segments were new."""
    if not segments:
        return 0
    ensure_schema(conn)
    now = datetime.now(timezone.utc).isoformat()
    parsed = []
    for g in segments:
        if not (g.get("start") and g.get("end") and g.get("stage")):
            continue
        a, b = _to_unix(g["start"]), _to_unix(g["end"])
        if a is None or b is None or b <= a:
            continue
        parsed.append((a, b, (str(g["start"]), str(g["end"]), str(g["stage"]))))
    parsed.sort(key=lambda x: x[0])
    sessions: List[List[tuple]] = []
    for item in parsed:
        if sessions and item[0] - max(x[1] for x in sessions[-1]) <= POD_SESSION_GAP_S:
            sessions[-1].append(item)
        else:
            sessions.append([item])
    added = 0
    for sess in sessions:
        lo, hi = min(x[0] for x in sess), max(x[1] for x in sess)
        incoming = {x[2] for x in sess}
        # String bounds a day wide to narrow the scan; the exact overlap test is numeric.
        lo_s = datetime.fromtimestamp(lo - 86400, timezone.utc).isoformat()
        hi_s = datetime.fromtimestamp(hi + 86400, timezone.utc).isoformat()
        stored = set()
        for st, en, stage in conn.execute(
                "SELECT start, end, stage FROM pod_sleep WHERE source = 'eightsleep' "
                "AND end > ? AND start < ?", (lo_s, hi_s)).fetchall():
            a, b = _to_unix(st), _to_unix(en)
            if a is not None and b is not None and b > lo and a < hi:
                stored.add((str(st), str(en), str(stage)))
        if stored == incoming:
            continue
        conn.executemany("DELETE FROM pod_sleep WHERE source = 'eightsleep' AND start = ? "
                         "AND end = ? AND stage = ?", sorted(stored - incoming))
        new = sorted(incoming - stored)
        conn.executemany("INSERT OR IGNORE INTO pod_sleep (start, end, stage, received) "
                         "VALUES (?,?,?,?)", [(a, b, st, now) for a, b, st in new])
        added += len(new)
    conn.commit()
    return added


def _segments(conn, lo: float, hi: float) -> Dict[str, List[Tuple[float, float, str]]]:
    """Health sleep segments overlapping [lo, hi), per source kind, mapped to our classes."""
    out: Dict[str, List[Tuple[float, float, str]]] = {k: [] for k in STORED_KINDS}
    lo_s = datetime.fromtimestamp(lo - 86400, timezone.utc).isoformat()
    hi_s = datetime.fromtimestamp(hi + 86400, timezone.utc).isoformat()
    try:
        rows = conn.execute("SELECT start, end, stage, source FROM health_sleep "
                            "WHERE end > ? AND start < ?", (lo_s, hi_s)).fetchall()
    except Exception:
        return out
    try:
        rows = list(rows) + [(st, en, stage, "eightsleep") for st, en, stage in conn.execute(
            "SELECT start, end, stage FROM pod_sleep WHERE end > ? AND start < ?",
            (lo_s, hi_s)).fetchall()]
    except Exception:
        pass
    for st, en, stage, src in rows:
        kind = "eightsleep" if src == "eightsleep" else source_kind(src)
        cls = _HEALTH_STAGE.get(str(stage or "").lower())
        a, b = _iso_unix(st), _iso_unix(en)
        if kind in out and cls and a is not None and b is not None and b > lo and a < hi:
            out[kind].append((a, b, cls))
    for v in out.values():
        v.sort()
    return out


def _unstaged_kinds(conn, lo: float, hi: float) -> set:
    """Source kinds with Health sleep samples overlapping [lo, hi) that carry NO sleep stage
    (only "asleep" / "in bed"). AutoSleep writes its nights to Health this way, so it has
    nothing to compare epoch by epoch; the gate says so instead of a bare 0 nights."""
    lo_s = datetime.fromtimestamp(lo - 86400, timezone.utc).isoformat()
    hi_s = datetime.fromtimestamp(hi + 86400, timezone.utc).isoformat()
    try:
        rows = conn.execute("SELECT start, end, stage, source FROM health_sleep "
                            "WHERE end > ? AND start < ?", (lo_s, hi_s)).fetchall()
    except Exception:
        return set()
    seen, staged = set(), set()
    for st, en, stage, src in rows:
        kind = source_kind(src)
        a, b = _iso_unix(st), _iso_unix(en)
        if kind is None or a is None or b is None or not (b > lo and a < hi):
            continue
        seen.add(kind)
        if _HEALTH_STAGE.get(str(stage or "").lower()):
            staged.add(kind)
    return seen - staged


def _label_at(segs: Sequence[Tuple[float, float, str]], t: float) -> Optional[str]:
    for a, b, c in segs:
        if a <= t < b:
            return c
        if a > t:
            break
    return None


def assemble_night(conn, night_date: str, lo: float, hi: float,
                   replay=None, openvitals=None, sleepecg=None) -> Optional[dict]:
    """The night's epoch grid with each source's label (None where it says nothing)."""
    segs = _segments(conn, lo, hi)
    starts = [a for v in segs.values() for a, _, _ in v]
    ends = [b for v in segs.values() for _, b, _ in v]
    if not starts:
        return None
    g0 = max(lo, min(starts))
    g1 = min(hi, max(ends))
    if g1 - g0 < EPOCH_S:
        return None
    g0 = math.floor(g0 / EPOCH_S) * EPOCH_S
    times = [g0 + i * EPOCH_S for i in range(int((g1 - g0) // EPOCH_S))]
    labels = {k: [_label_at(segs[k], t + EPOCH_S / 2) for t in times] for k in STORED_KINDS}
    ours = recorded_labels(conn, night_date)
    labels["ours"] = align([(t, EPOCH_S, "") for t in times], ours) if ours else [None] * len(times)
    labels["openvitals"] = [None] * len(times)
    if openvitals is not None:
        try:
            got = openvitals(conn, times)
        except Exception:
            got = None
        if got:
            labels["openvitals"] = got
    labels["sleepecg"] = [None] * len(times)
    if sleepecg is not None:
        try:
            got = sleepecg(conn, times)
        except Exception:
            got = None
        if got:
            labels["sleepecg"] = got
    labels["ours_replay"] = [None] * len(times)
    labels["personal"] = _logged_personal(conn, times)
    live = sum(1 for v in labels["ours"] if v) / len(times)
    if replay is not None and (getattr(replay, "always", False) or live < LIVE_COVERAGE_MIN):
        try:
            got = replay(conn, times)
        except Exception:
            got = None
        if got:
            labels["ours_replay"] = got
    return {"night_date": night_date, "times": times, "labels": labels}


def health_hr(conn, lo: float, hi: float) -> List[Tuple[float, float]]:
    """Apple Health heart-rate readings (``apple_health``) in [lo, hi], as (unix, bpm)."""
    a = datetime.fromtimestamp(lo, timezone.utc).isoformat()
    b = datetime.fromtimestamp(hi, timezone.utc).isoformat()
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = 'heart_rate' "
                            "AND ts >= ? AND ts <= ? ORDER BY ts", (a, b)).fetchall()
    except Exception:
        return []
    out = []
    for ts, v in rows:
        t = _iso_unix(ts)
        if t is not None and v is not None:
            out.append((t, float(v)))
    return out


def night_hr(conn, lo: float, hi: float) -> List[Tuple[float, float]]:
    """The night's heart rate: the live feed (sensor_samples, a reading every few seconds) when
    it covers the night, else Apple Health's overnight readings."""
    try:
        from sleepctl.learning.eeg_calibration import _dense_series
        live, _ = _dense_series(conn, lo, hi)
    except Exception:
        live = []
    if len(live) >= 0.5 * (hi - lo) / 60.0:          # at least one reading per two minutes
        return live
    return health_hr(conn, lo, hi) or live


def make_openvitals_rater():
    """A ``rater(conn, times)`` staging the night with the vendored OpenVitals model, or None
    when onnxruntime is not installed (the watchdog installs it once)."""
    try:
        from sleepctl.ml import openvitals as ov
    except Exception:
        return None
    if not ov.available():
        return None

    def rater(conn, times):
        hr = night_hr(conn, times[0] - 3600.0, times[-1] + EPOCH_S + 1800.0)
        out = ov.stage(hr)
        if not out:
            return None
        labs, start = out["labels"], out["start"]
        res = []
        for t in times:
            k = int((t + EPOCH_S / 2 - start) // ov.EPOCH_SECONDS)
            res.append(labs[k] if 0 <= k < len(labs) else None)
        return res if any(res) else None

    return rater


def _logged_personal(conn, times) -> List[Optional[str]]:
    """The personal stager's live (shadow or enabled) answer per grid epoch, from the log. Each
    was made by a model fitted before that night, so it is a genuinely held-out prediction."""
    try:
        from sleepctl.ml.personal_stager import logged_epochs
        rows = logged_epochs(conn, times[0], times[-1])
    except Exception:
        rows = {}
    out = []
    for t in times:
        st = (rows.get(t) or {}).get("personal_stage")
        out.append(st if st in _IDX else None)
    return out


def make_logged_replay(scorer=None):
    """A ``replay(conn, times)`` over the LOGGED live epochs (``stage_features``): the stage the
    live chain used, or ``scorer(features) -> {stage: p}`` (a candidate model) re-scoring the
    exact vector the live estimator saw. Runs on every night (``always``), not only nights
    without live labels; None for a night with nothing logged."""

    def replay(conn, times):
        try:
            from sleepctl.ml.personal_stager import logged_epochs
            rows = logged_epochs(conn, times[0], times[-1])
        except Exception:
            return None
        if not rows:
            return None
        out = []
        for t in times:
            r = rows.get(t)
            if r is None:
                out.append(None)
                continue
            if scorer is None:
                st = r.get("final_stage")
            else:
                try:
                    p = scorer(r["features"])
                    st = max(p, key=p.get) if p else None
                except Exception:
                    st = None
            out.append(st if st in _IDX else None)
        return out if any(out) else None

    replay.always = True
    return replay


def make_health_replay(stager=None):
    """A ``replay(conn, times)`` that stages a night from Apple Health's heart rate with the
    bundled, un-personalised stager and the live smoothing, for nights with no live feed."""
    import bisect

    from sleepctl.learning.eeg_calibration import (HISTORY_MIN, _hmm_with, decide,
                                                   population_hmm, windowed_posteriors)
    state = {"stager": stager, "hmm": None}

    def replay(conn, times):
        hr = health_hr(conn, times[0] - HISTORY_MIN * 60.0, times[-1] + EPOCH_S)
        if len(hr) < 10:
            return None
        if state["stager"] is None:
            from sleepctl.ml.sleep_staging.infer import SleepStager
            state["stager"] = SleepStager.load()
        st = state["stager"]
        if not getattr(st, "available", False):
            return None
        if state["hmm"] is None:
            state["hmm"] = _hmm_with(population_hmm(), {})
        ts = [t for t, _ in hr]
        em = []
        for t in times:
            end = t + EPOCH_S
            lo, hi = bisect.bisect_left(ts, end - HISTORY_MIN * 60.0), bisect.bisect_right(ts, end)
            if hi - lo < REPLAY_MIN_HR or ts[hi - 1] < end - REPLAY_STALE_S:
                em.append(None)
                continue
            try:
                est = st.predict(hr[lo:hi], minutes_since_start=(end - times[0]) / 60.0,
                                 minutes_since_onset=None, smooth=False)
            except Exception:
                est = None
            if est is None:
                em.append(None)
                continue
            pr = est.probs
            em.append([float(pr.get("wake", 0.0)), float(pr.get("light", 0.0)),
                       float(pr.get("deep", 0.0)), float(pr.get("rem", 0.0))])
        if not any(em):
            return None
        h = state["hmm"]
        post = windowed_posteriors(em, h["trans"], h["start"], h["emission_prior"],
                                   h["temper"], h["window"])
        return [decide(p) for p in post]

    return replay


# --------------------------------------------------------------------------- Dawid-Skene
def _prior_matrix(src: str) -> List[List[float]]:
    if src in PRIOR_MATRIX:
        return [list(r) for r in PRIOR_MATRIX[src]]
    d = PRIOR_DIAG.get(src, 10.0)
    return [[d + 1.0 if k == l else 1.0 for l in range(_K)] for k in range(_K)]


def _normalize(row: List[float]) -> List[float]:
    s = sum(row)
    return [v / s for v in row] if s > 0 else [1.0 / len(row)] * len(row)


def dawid_skene(obs: Sequence[Dict[str, int]], iters: int = EM_ITERS):
    """EM over epochs of {source: class index}. Returns (confusion per source, class prior,
    full posteriors). Epochs with no observation are skipped by the caller."""
    srcs = sorted({s for o in obs for s in o})
    # start from a weighted vote so EM begins near "the sources mostly agree"
    post = []
    for o in obs:
        v = [1e-3] * _K
        for s, l in o.items():
            v[l] += PRIOR_DIAG.get(s, 10.0)
        post.append(_normalize(v))
    conf: Dict[str, List[List[float]]] = {}
    prior = [1.0 / _K] * _K
    for _ in range(iters):
        counts = {s: _prior_matrix(s) for s in srcs}
        pc = [1.0] * _K
        for o, p in zip(obs, post):
            for k in range(_K):
                pc[k] += p[k]
                for s, l in o.items():
                    counts[s][k][l] += p[k]
        conf = {s: [_normalize(r) for r in counts[s]] for s in srcs}
        prior = _normalize(pc)
        post = [_posterior(o, conf, prior) for o in obs]
    return conf, prior, post


def _posterior(o: Dict[str, int], conf, prior, only: Optional[Sequence[str]] = None):
    logp = [math.log(prior[k]) for k in range(_K)]
    for s, l in o.items():
        if only is not None and s not in only:
            continue
        for k in range(_K):
            logp[k] += math.log(max(conf[s][k][l], 1e-9))
    m = max(logp)
    return _normalize([math.exp(v - m) for v in logp])


# --------------------------------------------------------------------------- the whole pass
def make_sleepecg_rater():
    """A ``rater(conn, times)`` staging the night with SleepECG from the beat intervals, or None
    when the sidecar environment is not installed (``ml.oss_sidecar``)."""
    try:
        from sleepctl.ml import oss_sidecar as sc
    except Exception:
        return None
    if not sc.available():
        return None
    names = ("awake", "rem", "light")          # SleepECG wake / REM / NREM

    def rater(conn, times):
        beats = sc.beat_times(sc.rr_batches(conn, times[0] - 600.0, times[-1] + EPOCH_S + 600.0))
        out = sc.sleepecg_stage(beats)
        if not out or not out["probs"]:
            return None
        start, step, probs = out["start"], out["epoch_s"], out["probs"]
        res = []
        for t in times:
            k = int((t + EPOCH_S / 2 - start) // step)
            p = probs[k] if 0 <= k < len(probs) else None
            res.append(names[max(range(3), key=lambda j: p[j])] if p else None)
        return res if any(res) else None

    return rater


def build(conn, nights: Optional[Sequence[Tuple[str, float, float]]] = None,
          replay="logged", openvitals="auto", sleepecg="auto") -> dict:
    """Assemble, fit, store the consensus epochs and return the agreement report.

    ``replay``: "logged" (default) re-reads the logged live epochs (:func:`make_logged_replay`);
    "health" stages nights without a live feed from Apple Health's heart rate (see
    :func:`make_health_replay`); a callable is used as is; None disables it."""
    ensure_schema(conn)
    if replay == "logged":
        replay = make_logged_replay()
    elif replay == "health":
        replay = make_health_replay()
    if openvitals == "auto":
        openvitals = make_openvitals_rater()
    if sleepecg == "auto":
        sleepecg = make_sleepecg_rater()
    nights = list(nights if nights is not None else recent_nights(conn))
    assembled = [a for nd, lo, hi in nights
                 if (a := assemble_night(conn, nd, lo, hi, replay, openvitals, sleepecg))]
    obs_all: List[Dict[str, int]] = []
    where: List[Tuple[int, int]] = []
    for ni, a in enumerate(assembled):
        for ei in range(len(a["times"])):
            o = {s: _IDX[a["labels"][s][ei]] for s in SOURCES if a["labels"][s][ei] in _IDX}
            if any(s in o for s in REFERENCES):
                obs_all.append(o)
                where.append((ni, ei))
    report: dict = {"fitted_ts": datetime.now().replace(microsecond=0).isoformat(),
                    "classes": list(CLASSES), "conf_min": CONF_MIN, "nights": []}
    if not obs_all:
        report["rationale"] = "no Apple/Bevel sleep stages overlapping a recorded night yet"
        _save_report(conn, report)
        return report
    # The reference raters' matrices and the label posterior are fitted from the references
    # ALONE. Fitting them with our stager's votes in the EM let it shape (through Apple's learned
    # confusion) the very labels it is then calibrated against. Our stager's own matrix is then
    # measured against that posterior, for the report only.
    # OpenVitals votes only once it has EARNED it on this sleeper's nights: its accuracy figures
    # are its author's own benchmark, not peer-reviewed, whereas Apple's stages have independent
    # PSG validations. So it must agree with Apple at kappa >= OV_MIN_KAPPA over at least
    # OV_MIN_NIGHTS nights first; until then it is reported, not counted.
    refs = set(REFERENCES)
    was = (load_report(conn) or {}).get("gates") or {}
    gates = {src: _earned_gate(assembled, src, bool((was.get(src) or {}).get("echoes_apple")))
             for src in GATED}
    unstaged: Dict[str, int] = {}
    for a in assembled:
        if a.get("times"):
            for kind in _unstaged_kinds(conn, a["times"][0], a["times"][-1] + EPOCH_S):
                unstaged[kind] = unstaged.get(kind, 0) + 1
    for src, g in gates.items():
        if g["nights"] == 0 and unstaged.get(src):
            g["why"] = (f"present on {unstaged[src]} compared night(s) but writes only "
                        f"asleep / in-bed to Apple Health, no stages: nothing to compare")
    for src, g in gates.items():
        if not g["votes"]:
            refs.discard(src)
    ref_obs = [{s: l for s, l in o.items() if s in refs} for o in obs_all]
    conf, prior, ref_post = dawid_skene([r for r in ref_obs if r] or [{}])
    ref_post = iter(ref_post)
    ref_post = [next(ref_post) if r else list(prior) for r in ref_obs]
    conf = dict(conf)
    for src in SOURCES:
        if src in refs:
            continue
        counts = _prior_matrix(src)
        seen = False
        for o, p, used in zip(obs_all, ref_post, ref_obs):
            if src in o and used:        # an epoch nobody voted on says nothing about it
                seen = True
                for k in range(_K):
                    counts[k][o[src]] += p[k]
        if seen:
            conf[src] = [_normalize(r) for r in counts]

    # Without the Watch the Pod's finished stages may stand in: an echo of Apple when Apple is
    # there (so no vote above), but the only staging of this night when it is not.
    pod = gates["eightsleep"]
    pod_usable = pod["votes"] or (pod["echoes_apple"] and pod["nights"] >= OV_MIN_NIGHTS)
    per_night: Dict[int, dict] = {}
    rows = []
    for (ni, ei), o, p, used in zip(where, obs_all, ref_post, ref_obs):
        a = assembled[ni]
        fallback = pod_usable and "apple" not in o and "eightsleep" in o
        if fallback and "eightsleep" not in used:
            used = {**used, "eightsleep": o["eightsleep"]}
            p = _posterior(used, conf, prior)
        k = max(range(_K), key=lambda i: p[i])
        top = min(p[k], FALLBACK_CONF) if fallback else p[k]
        # One rater alone, with nothing independent to dispute it -- Apple beside an echo that was
        # set aside, or the Pod on a night without the Watch: its stage stands, at the lowest
        # confidence that counts. (One rater cannot teach EM anything; without this, "light" and
        # "awake" drift under the bar and drop out of the night.)
        lone = next(iter(used)) if used and len(used) == 1 else None
        if (lone in ("apple", "eightsleep") and k == o[lone]
                and (fallback or any(gates[s]["echoes_apple"] for s in o if s in gates))):
            top = max(top, CONF_MIN)
        stage = CLASSES[k] if used and top >= CONF_MIN else "unknown"
        t = a["times"][ei]
        ours_l = a["labels"]["ours"][ei] or (f"replay:{a['labels']['ours_replay'][ei]}"
                                             if a["labels"]["ours_replay"][ei] else None)
        rows.append((a["night_date"], t, local_naive(t), EPOCH_S, stage, round(top, 4),
                     a["labels"]["apple"][ei], a["labels"]["bevel"][ei], ours_l,
                     a["labels"]["openvitals"][ei], a["labels"]["autosleep"][ei],
                     a["labels"]["eightsleep"][ei], a["labels"]["sleepwave"][ei],
                     a["labels"]["sleepecg"][ei], int(fallback)))
        per_night.setdefault(ni, {"n": 0, "labelled": 0, "fallback": 0})
        per_night[ni]["n"] += 1
        per_night[ni]["labelled"] += stage != "unknown"
        per_night[ni]["fallback"] += stage != "unknown" and fallback
    for ni in {ni for ni, _ in where}:
        conn.execute("DELETE FROM consensus_hypnogram WHERE night_date = ?",
                     (assembled[ni]["night_date"],))
    conn.executemany("INSERT OR REPLACE INTO consensus_hypnogram (night_date, epoch_unix, "
                     "epoch_ts, epoch_s, stage, confidence, apple, bevel, ours, openvitals, "
                     "autosleep, eightsleep, sleepwave, sleepecg, fallback) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()

    pooled: Dict[str, Tuple[list, list]] = {}
    for ni, a in enumerate(assembled):
        cons = {t: r[4] for r in rows if r[0] == a["night_date"] for t in [r[1]]}
        counts = per_night.get(ni, {})
        entry = {"night_date": a["night_date"],
                 # most of what was labelled came from the Pod alone
                 "fallback": counts.get("fallback", 0) > counts.get("labelled", 0) / 2,
                 "epochs": per_night.get(ni, {}).get("n", 0),
                 "labelled": per_night.get(ni, {}).get("labelled", 0),
                 "sources": [s for s in SOURCES if any(a["labels"][s])],
                 "kappa": {}}
        streams = dict(a["labels"])
        streams["consensus"] = [cons.get(t) if cons.get(t) in _IDX else None for t in a["times"]]
        for x, y in (("apple", "bevel"), ("apple", "autosleep"), ("apple", "openvitals"),
                     ("autosleep", "openvitals"), ("bevel", "openvitals"),
                     ("apple", "ours"), ("bevel", "ours"), ("openvitals", "ours"),
                     ("ours", "consensus"), ("ours_replay", "consensus"),
                     ("apple", "ours_replay"), ("openvitals", "ours_replay"),
                     ("apple", "eightsleep"), ("eightsleep", "ours"),
                     ("openvitals", "eightsleep"), ("apple", "sleepwave"),
                     ("sleepwave", "ours"), ("eightsleep", "sleepwave"),
                     ("apple", "sleepecg"), ("openvitals", "sleepecg"), ("sleepecg", "ours"),
                     ("ours", "ours_replay"), ("personal", "consensus"), ("apple", "personal"),
                     ("eightsleep", "personal"), ("ours", "personal")):
            pairs = [(u, v) for u, v in zip(streams[x], streams[y]) if u in _IDX and v in _IDX]
            if len(pairs) >= MIN_REF_EPOCHS:
                kap = cohen_kappa([u for u, _ in pairs], [v for _, v in pairs])
                entry["kappa"][f"{x}~{y}"] = None if kap is None else round(kap, 3)
                pt = pooled.setdefault(f"{x}~{y}", ([], []))
                pt[0].extend(u for u, _ in pairs)
                pt[1].extend(v for _, v in pairs)
        report["nights"].append(entry)
    report["pooled_kappa"] = {k: (None if (kv := cohen_kappa(*v)) is None else round(kv, 3))
                              for k, v in pooled.items()}
    report["confusion"] = {s: [[round(v, 3) for v in r] for r in m] for s, m in conf.items()}
    report["class_prior"] = [round(v, 3) for v in prior]
    report["n_nights"] = sum(1 for e in report["nights"] if e["labelled"] >= MIN_REF_EPOCHS)
    report["n_fallback_nights"] = sum(1 for e in report["nights"]
                                      if e["fallback"] and e["labelled"] >= MIN_REF_EPOCHS)
    report["autosleep_check"] = _autosleep_check(conn, assembled, rows)
    report["openvitals_gate"] = gates["openvitals"]
    report["gates"] = gates
    _save_report(conn, report)
    return report


OV_MIN_NIGHTS = 3
OV_MIN_KAPPA = 0.4
#: Two consumer stagers judging independently cannot agree with each other much better than two
#: human scorers of the same PSG do (kappa about 0.75-0.8). Above ECHO_ENTER a rater is re-using
#: Apple's judgement (or its heart rate and stages arrive through Health): it adds no second
#: opinion, so it does not vote where Apple staged. It has to fall below ECHO_LEAVE to get its
#: vote back, so a source near the line does not flip from one morning to the next.
ECHO_ENTER = 0.85
ECHO_LEAVE = 0.75
#: Confidence ceiling of a label that rests on the Pod's stages because Apple's are missing.
FALLBACK_CONF = 0.75
#: AutoSleep's nightly sleep total within this of the reference's is "plausible".
AUTOSLEEP_TOLERANCE_H = 1.0


def _autosleep_check(conn, assembled: Sequence[dict], rows: Sequence[tuple]) -> dict:
    """AutoSleep's nightly sleep total against the reference's, as a sanity check of the whole
    night only: it never touches a label. Missing table or night: simply not checked."""
    try:
        got = dict(conn.execute("SELECT night_date, data FROM autosleep_nights").fetchall())
    except Exception:
        got = {}
    checked = close = 0
    for a in assembled:
        nd = a["night_date"]
        try:
            hours = float(json.loads(got[nd])["rings"]["Sleep"])
        except Exception:
            continue
        asleep = [r for r in rows if r[0] == nd and r[4] in ("light", "deep", "rem")]
        if not 0 < hours <= 16 or len(asleep) < MIN_REF_EPOCHS:
            continue
        checked += 1
        close += abs(len(asleep) * EPOCH_S / 3600.0 - hours) <= AUTOSLEEP_TOLERANCE_H
    return {"nights_checked": checked, "within_an_hour": int(close)}


def _earned_gate(assembled: Sequence[dict], src: str, was_echo: bool = False) -> dict:
    """Has ``src`` earned a vote? It must agree with Apple (the independently PSG-validated
    rater) at kappa >= OV_MIN_KAPPA over >= OV_MIN_NIGHTS nights, and not be a near-copy."""
    nights, a_all, o_all = 0, [], []
    for a in assembled:
        pairs = [(x, y) for x, y in zip(a["labels"]["apple"], a["labels"].get(src) or [])
                 if x in _IDX and y in _IDX]
        if len(pairs) >= MIN_REF_EPOCHS:
            nights += 1
            a_all += [x for x, _ in pairs]
            o_all += [y for _, y in pairs]
    kap = cohen_kappa(a_all, o_all) if a_all else None
    echo = was_echo if kap is None else kap >= (ECHO_LEAVE if was_echo else ECHO_ENTER)
    votes = nights >= OV_MIN_NIGHTS and kap is not None and OV_MIN_KAPPA <= kap and not echo
    return {"nights": nights, "kappa_vs_apple": None if kap is None else round(kap, 3),
            "votes": bool(votes), "echoes_apple": bool(echo),
            "needs": f"{OV_MIN_NIGHTS} nights at kappa >= {OV_MIN_KAPPA}, below {ECHO_ENTER}"}


def consensus_epochs(conn, night_date: str) -> List[Tuple[float, float, str]]:
    """``(epoch_unix, epoch_s, stage)`` -- the calibration's reference loader (``epochs_fn``).
    Pod-only fallback labels are not training truth and are left out, and so is a night with a
    second person in the bed."""
    try:
        from sleepctl.learning.shared_nights import nights as shared_nights
        if night_date in shared_nights(conn):
            return []
        rows = conn.execute("SELECT epoch_unix, epoch_s, stage FROM consensus_hypnogram "
                            "WHERE night_date = ? AND COALESCE(fallback, 0) = 0 "
                            "ORDER BY epoch_unix", (night_date,)).fetchall()
    except Exception:
        return []
    return [(float(r[0]), float(r[1] or EPOCH_S), str(r[2])) for r in rows]


def consensus_nights(conn) -> List[str]:
    try:
        rows = conn.execute(
            "SELECT night_date FROM consensus_hypnogram WHERE stage != 'unknown' "
            "AND COALESCE(fallback, 0) = 0 "
            "GROUP BY night_date HAVING COUNT(*) >= ? ORDER BY night_date DESC",
            (MIN_REF_EPOCHS,)).fetchall()
    except Exception:
        return []
    from sleepctl.learning.shared_nights import nights as shared_nights
    shared = shared_nights(conn)
    return [r[0] for r in rows if r[0] not in shared]


def _save_report(conn, report: dict) -> None:
    conn.execute("INSERT INTO staging_consensus (id, ts, report) VALUES (1,?,?) "
                 "ON CONFLICT(id) DO UPDATE SET ts=excluded.ts, report=excluded.report",
                 (report.get("fitted_ts"), json.dumps(report)))
    conn.commit()


def load_report(conn) -> Optional[dict]:
    try:
        ensure_schema(conn)
        row = conn.execute("SELECT report FROM staging_consensus WHERE id = 1").fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None


# --------------------------------------------------------------------------- calibrating ours
def calibrate(repo, *, stager=None, emission_fn=None) -> dict:
    """Refit the personal calibration against the consensus -- unless EEG nights exist, which
    are real ground truth and keep the calibration slot. Stored only through the existing
    profile (enabled only when it beats the unadjusted stager on held-out nights)."""
    from sleepctl.learning import eeg_calibration as ec
    if len(imported_nights(repo.conn)) >= ec.MIN_NIGHTS:
        return {"skipped": "EEG nights on file -- they stay the calibration's reference"}
    nights = consensus_nights(repo.conn)[:ec.MAX_NIGHTS]
    prof = ec.build_calibration(repo, nights=nights, stager=stager, emission_fn=emission_fn,
                                epochs_fn=consensus_epochs, reference="Apple/Bevel consensus")
    ec.save_calibration(repo.conn, prof)
    return prof


def run(repo, **kw) -> dict:
    """The morning pass: rebuild the consensus, then recalibrate against it."""
    report = build(repo.conn)
    out = {"report": report}
    # Apple-measured night outcomes + the recovery score, and the deepen/REM nudges re-graded by
    # Apple's hypnogram (learning.recovery): what experiments and the steer learners are judged by.
    try:
        from sleepctl.learning.recovery import build as build_reference
        out["reference"] = build_reference(repo.conn)
    except Exception as exc:
        out["reference"] = {"error": repr(exc)[:200]}
    if report.get("n_nights", 0) > 0:
        out["calibration"] = calibrate(repo, **kw)
    # Re-tune the live OpenVitals stager against Apple's stages (learning.ov_calibration).
    try:
        from sleepctl.learning.ov_calibration import calibrate as ov_calibrate
        out["ov_live"] = ov_calibrate(repo.conn)
    except Exception as exc:
        out["ov_live"] = {"error": repr(exc)[:200]}
    # Is the accelerometer's wake override right for this sleeper? Replayed on the logged
    # nights and adopted only on a held-out win (learning.motion_wake_tuning).
    try:
        from sleepctl.learning.motion_wake_tuning import run as tune_motion_wake
        out["motion_wake"] = tune_motion_wake(repo.conn)
    except Exception as exc:
        out["motion_wake"] = {"error": repr(exc)[:200]}
    # What each app is good at, scored on known awakenings (learning.rater_strengths). Before the
    # personal stager, whose labels take the winner's awake.
    try:
        from sleepctl.learning.rater_strengths import run as score_raters
        out["rater_strengths"] = score_raters(repo.conn)
    except Exception as exc:
        out["rater_strengths"] = {"error": repr(exc)[:200]}
    # The personal stager: refit on the logged epochs against this consensus, gated on held-out
    # nights (ml.personal_stager). Shadow until it beats the live chain.
    try:
        from sleepctl.ml.personal_stager import train as train_personal
        out["personal"] = train_personal(repo.conn)
    except Exception as exc:
        out["personal"] = {"error": repr(exc)[:200]}
    # Which live source is right for this sleeper: every logged source, the Pod's late label
    # and the final label by supplier, each against this consensus (learning.live_sources).
    try:
        from sleepctl.learning.live_sources import run as score_live_sources
        out["live_sources"] = score_live_sources(repo.conn)
    except Exception as exc:
        out["live_sources"] = {"error": repr(exc)[:200]}
    # What the bed may steer by: trust per question, honest percentages, the forecast's skill,
    # and when you usually change the bed yourself (learning.steer_skill).
    try:
        from sleepctl.learning.steer_skill import morning
        out["steer_skill"] = morning(repo)
    except Exception as exc:
        out["steer_skill"] = {"error": repr(exc)[:200]}
    return out


#: Trust gate for acting on our own stage labels in the night (the deepen maneuver). Consumer
#: staging agrees with PSG at kappa ~0.2-0.5; acting on a label needs this stager to have done
#: at least as well as the bar the other raters must clear to vote, on enough recent nights.
TRUST_MIN_KAPPA = OV_MIN_KAPPA
TRUST_MIN_NIGHTS = 3
TRUST_WINDOW_NIGHTS = 7
#: Graded against Apple directly first (the independently PSG-validated rater), not against a
#: blended label; the consensus and Eight Sleep only when Apple has no stages that night.
_TRUST_PAIRS = ("apple~ours", "ours~consensus", "eightsleep~ours")


def staging_trust(conn) -> dict:
    """Is our live stager good enough to steer the bed by? Reads the last morning comparison:
    of the latest ``TRUST_WINDOW_NIGHTS`` compared nights, at least ``TRUST_MIN_NIGHTS`` must
    agree with the reference (the Apple/Bevel consensus, else Apple, else Eight Sleep) at kappa
    >= ``TRUST_MIN_KAPPA``, and the pooled agreement over those nights must clear it too.
    Returns ``{"trusted", "reason", "nights", "passing"}`` (no stage data)."""
    rep = load_report(conn) or {}
    rows = []
    for n in rep.get("nights") or []:
        kap = n.get("kappa") or {}
        for pair in _TRUST_PAIRS:
            if kap.get(pair) is not None:
                rows.append((str(n.get("night_date") or ""), float(kap[pair]),
                             0.5 if n.get("fallback") else 1.0))
                break
    rows.sort()
    rows = rows[-TRUST_WINDOW_NIGHTS:]
    # a night only the Pod staged is weaker evidence: it counts half towards passing
    passing = sum(w for _, k, w in rows if k >= TRUST_MIN_KAPPA)
    mean = (sum(k for _, k, _ in rows) / len(rows)) if rows else None
    trusted = passing >= TRUST_MIN_NIGHTS and mean is not None and mean >= TRUST_MIN_KAPPA
    if not rows:
        reason = "no night compared against Apple / Eight Sleep yet"
    elif trusted:
        reason = (f"stager agreed with the reference on {passing}/{len(rows)} recent nights "
                  f"(mean kappa {mean:.2f})")
    else:
        reason = (f"stager agreed on {passing}/{len(rows)} recent nights (need "
                  f"{TRUST_MIN_NIGHTS} at kappa >= {TRUST_MIN_KAPPA}; mean {mean:.2f})")
    return {"trusted": bool(trusted), "reason": reason, "nights": len(rows),
            "passing": passing, "mean_kappa": None if mean is None else round(mean, 3)}


def snapshot(conn) -> dict:
    """Agreement figures only -- no stage minutes or times (the health branch is public)."""
    rep = load_report(conn)
    if not rep:
        return {"status": "no comparison yet"}
    out = {"fitted": rep.get("fitted_ts"), "nights": rep.get("n_nights", 0),
           "pooled_kappa": rep.get("pooled_kappa"),
           "sources": sorted({s for n in rep.get("nights", []) for s in n.get("sources", [])}),
           "fallback_nights": rep.get("n_fallback_nights"),
           "echo_raters": sorted(k for k, g in (rep.get("gates") or {}).items()
                                 if g.get("echoes_apple")),
           "autosleep_check": rep.get("autosleep_check")}
    try:
        from sleepctl.learning.ov_calibration import snapshot as ov_snapshot
        out["live_stager_tuning"] = ov_snapshot(conn)
    except Exception:
        pass
    try:
        from sleepctl.learning.rater_strengths import snapshot as strengths
        out["rater_strengths"] = strengths(conn)
    except Exception:
        pass
    try:
        from sleepctl.ml.personal_stager import status as personal_status
        out["personal_stager"] = personal_status(conn)
    except Exception:
        pass
    try:
        from sleepctl.learning.live_sources import snapshot as live_sources_snapshot
        out["live_sources"] = live_sources_snapshot(conn)
    except Exception:
        pass
    try:
        from sleepctl.learning.motion_wake_tuning import snapshot as motion_wake_snapshot
        out["motion_wake"] = motion_wake_snapshot(conn)
    except Exception:
        pass
    try:
        from sleepctl.learning.eeg_calibration import load_calibration
        cal = load_calibration(conn) or {}
        out["calibration"] = {"reference": cal.get("reference"), "enabled": cal.get("enabled"),
                              "rationale": str(cal.get("rationale") or "")[:200]}
    except Exception:
        pass
    return out


__all__ = ["staging_trust", "source_kind", "assemble_night", "dawid_skene", "build", "consensus_epochs",
           "make_logged_replay", "make_health_replay",
           "consensus_nights", "calibrate", "run", "snapshot", "load_report", "CONF_MIN"]
