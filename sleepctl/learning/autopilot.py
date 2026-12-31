"""Autopilot: the bed learns this sleeper's best temperature for each part of the night.

The night is split into three phases, measured from sleep onset and from the wake time:

  early   the first ``EARLY_MIN`` minutes after onset (about two cycles: most deep sleep)
  late    the last ``LATE_MIN`` minutes before the wake (REM-rich, the cold-sensitive part)
  middle  everything between

Each phase runs at an OFFSET from the personal neutral N (°F of water), chosen from
``LADDER``. Every morning each phase of the night just ended is scored:

  - awakenings in that phase (Apple's awake segments when Apple has staged the night, else our
    own wake detector), per hour of the phase;
  - a manual temperature change in that phase. It counts as ``MANUAL_WEIGHT`` awakenings at the
    offset that was running, AND as directional evidence: turning the bed warmer says every
    offset at or below that one is too cold for this phase, cooler says the opposite. That is
    the strongest preference signal there is, and it spreads to the arms not yet tried.

Per (phase, offset) the cost is a Poisson rate with a Gamma prior (empirical Bayes: the
sleeper's own pooled rate). The current schedule's offsets get a little extra prior weight, so
nothing moves without evidence.

Choosing tonight (``plan``):
  - every phase runs its BEST offset (lowest posterior mean cost)...
  - ...except ONE phase, which may explore: Thompson sampling among the offsets within
    ``EXPLORE_STEP_F`` of its best. One phase at a time keeps the cost of exploring small and
    the attribution clean;
  - no exploring on a short (work) night or a sham night of the efficacy trial;
  - room temperature is the context: stats from the same room band count fully, the other
    bands at ``CROSS_CONTEXT_WEIGHT``.

Seeding: the earlier whole-night dose trial (``thermal_trials``) already ran offsets 0..+2 °F
with the night's awakenings recorded. Each such night is added to every phase at that offset,
its awakenings split by the phase's share of the night, at ``SEED_WEIGHT``.

Bounds stay where they are: the floors, the comfort clamp, cold rescue and the user's own
changes all still apply on top. Autopilot only chooses the offsets inside them.

Private data: per-night rows live in ``autopilot_nights``; the public snapshot gets only the
chosen offsets and night counts.
"""

from __future__ import annotations

import json
import math
import random
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple

PHASES = ("early", "middle", "late")
LADDER = (-1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0)
EARLY_MIN = 180.0
LATE_MIN = 180.0
#: Smooth phase changes over this long, so the bed never steps.
RAMP_MIN = 20.0
RAMP_MIN_PER_F = 6.0
EXPLORE_STEP_F = 1.0          # how far warmer than the best one night may try
#: ...and how far colder: this sleeper's cold side is the steep one (about 3x the awakenings one
#: degree colder), so colder steps are half as big. Simulated (bed dynamics measured, 40 nights):
#: symmetric 1 F steps cost ~1.4 extra events a night in the first 10 nights when the preset was
#: already right; 0.5 F steps cut that to ~0.7 but learned slower when it was far off.
EXPLORE_STEP_COLD_F = 0.5
#: The first nights run the research preset as it is: no exploring until this many nights of
#: Autopilot's own have been scored.
MIN_NIGHTS_BEFORE_EXPLORE = 3
#: Stop exploring a phase once its sweet spot is known this well (sd, °F).
EXPLORE_MIN_SD = 0.0
MANUAL_WEIGHT = 2.0
#: Directional evidence from a manual change, added to the arms it rules against.
DIRECTIONAL_WEIGHT = 1.0
SEED_WEIGHT = 0.5
CROSS_CONTEXT_WEIGHT = 0.3
#: Prior pseudo-exposure (hours) of an untried offset, and of the current schedule's offset.
PRIOR_HOURS = 1.5
PRIOR_HOURS_DEFAULT = 4.0
DEFAULT_RATE_PER_H = 0.5
#: An awake stretch shorter than this is not an awakening (brief arousals are normal).
MIN_AWAKE_MIN = 2.0
#: Re-score a night this many days after it ended (Apple's stages arrive later in the day).
RESCORE_DAYS = 2
#: An awakening is attributed to the phase running this long before it (thermal lag).
ATTRIBUTION_LAG_MIN = 30.0
#: Minutes after a manual change excluded from exposure and outcomes (the hold).
HOLD_EXCLUDE_MIN = 60.0

#: Nights whose plan did not actually run, never scored (their outcome says nothing about the
#: offsets on record). 2026-12-02: a deploy restarted the daemon mid-night and the plan was not
#: re-applied, so the bed ran the fixed schedule.
VOID_NIGHTS = {"2026-12-02"}

KV_PLAN = "autopilot_plan"            # tonight's plan (settings_kv)
KV_STATE = "autopilot_state"          # last fitted summary (settings_kv)
KV_ENABLED = "autopilot_enabled"      # dashboard switch (settings_kv), default on

_DDL = """
CREATE TABLE IF NOT EXISTS autopilot_nights (
    night_date TEXT NOT NULL,
    phase TEXT NOT NULL,
    offset_f REAL NOT NULL,
    context TEXT,
    hours REAL NOT NULL,
    awakenings REAL NOT NULL,
    manual_warmer INTEGER DEFAULT 0,
    manual_cooler INTEGER DEFAULT 0,
    source TEXT,
    explored INTEGER DEFAULT 0,
    weight REAL DEFAULT 1.0,
    scored_at TEXT,
    PRIMARY KEY (night_date, phase)
);
"""


# --------------------------------------------------------------------------- storage helpers
def ensure_schema(conn) -> None:
    conn.executescript(_DDL)


def _kv_get(conn, key, default=None):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] not in (None, "") else default
    except Exception:
        return default


def _kv_set(conn, key, value) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, json.dumps(value)))
    conn.commit()


def enabled(conn) -> bool:
    return bool(_kv_get(conn, KV_ENABLED, True))


def set_enabled(conn, on: bool) -> None:
    _kv_set(conn, KV_ENABLED, bool(on))


def context_of(room_temp_f: Optional[float]) -> str:
    """Room-temperature band (°F)."""
    if room_temp_f is None:
        return "unknown"
    r = float(room_temp_f)
    return "cool" if r < 66.0 else ("warm" if r > 72.0 else "mild")


#: The research preset: the curve the first nights run and every phase's prior sweet spot
#: (°F of water from the personal neutral N). docs/AUTOPILOT.md has the evidence.
#:   early  -0.5  a cooler first half deepens N3 in men (Moyen 2024; Herberger 2024); kept to
#:                half a degree because this sleeper wakes ~3x as often one degree colder, and
#:                the floor (maintenance_floor_f) and cold rescue still stand under it
#:   middle  0.0  neutral
#:   late   +1.0  skin warming suppresses early-morning waking (Raymann 2008); clearly warm late
#:                adds awakenings (Moyen 2024), so N..N+2 (``late_phase_warm_f``)
RESEARCH_PRESET = {"early": -0.5, "middle": 0.0, "late": 1.0}


def default_offsets(late_warm_f: Optional[float] = None) -> Dict[str, float]:
    out = dict(RESEARCH_PRESET)
    if late_warm_f is not None:
        out["late"] = float(late_warm_f)
    return out


# --------------------------------------------------------------------------- phase geometry
def phase_at(minutes_since_onset: float, minutes_to_wake: Optional[float]) -> str:
    if minutes_to_wake is not None and minutes_to_wake <= LATE_MIN:
        return "late"
    if minutes_since_onset < EARLY_MIN:
        return "early"
    return "middle"


def ramp_min(before: float, after: float) -> float:
    """Minutes a change is spread over: :data:`RAMP_MIN`, longer for a big one (your own
    bedtime-to-morning warmth can be 10 F and more), about 1 F per 6 minutes."""
    return max(RAMP_MIN, abs(float(after) - float(before)) * RAMP_MIN_PER_F)


def offset_at(offsets: Dict[str, float], minutes_since_onset: float,
              minutes_to_wake: Optional[float],
              leads: Optional[Dict[str, float]] = None) -> float:
    """The offset to COMMAND now. Each change is ramped over ``RAMP_MIN`` and finishes
    ``leads[boundary]`` minutes BEFORE the phase boundary, so the sleeper FEELS the new phase
    when it begins: the lead is the bed's reach time (measured heat/cool rate and lag,
    ``controller.thermal_latency``) plus the water-to-skin lag. ``leads`` keys:
    "early_middle", "middle_late"; missing = 0 (change starts at the boundary)."""
    leads = leads or {}
    t = float(minutes_since_onset)
    e, m, l = (float(offsets.get(k, 0.0)) for k in PHASES)
    b1 = EARLY_MIN
    b2 = None
    if minutes_to_wake is not None:
        b2 = t + float(minutes_to_wake) - LATE_MIN
        if b2 < b1:                                   # a short night: late takes over early
            b1 = b2
    # (time the ramp ends, value before, value after)
    steps = [(b1 - float(leads.get("early_middle", 0.0)), e, m)]
    if b2 is not None:
        steps.append((b2 - float(leads.get("middle_late", 0.0)), m, l))
        if b2 <= EARLY_MIN:                           # no middle phase at all
            steps = [(b2 - float(leads.get("middle_late", 0.0)), e, l)]
        elif steps[1][0] - ramp_min(m, l) < steps[0][0]:
            # The two ramps overlap (a ~6 h night): one ramp straight from early to late,
            # rather than the first finishing and the value then jumping.
            steps = [(steps[1][0], e, l)]
    val = e
    for end, before, after in steps:
        ramp = ramp_min(before, after)
        start = end - ramp
        if t >= end:
            val = after
        elif t > start:
            val = before + (after - before) * (t - start) / ramp
            break
        else:
            break
    return round(val, 3)


def transition_leads(offsets: Dict[str, float], neutral_f: float, latency=None,
                     skin_lag_min: float = 12.0) -> Dict[str, float]:
    """Minutes before each boundary the commanded change must finish: the bed's reach time for
    that step (per direction, measured) plus the water-to-skin lag."""
    out = {}
    for key, a, b in (("early_middle", "early", "middle"), ("middle_late", "middle", "late")):
        frm, to = neutral_f + float(offsets.get(a, 0.0)), neutral_f + float(offsets.get(b, 0.0))
        reach = 0.0
        if latency is not None and abs(to - frm) > 1e-6:
            try:
                reach = float(latency.minutes_to_reach_f(frm, to))
            except Exception:
                reach = 0.0
        out[key] = round(reach + (skin_lag_min if abs(to - frm) > 1e-6 else 0.0), 1)
    return out


def attribution_lag_min(latency=None, neutral_f: float = 70.0, skin_lag_min: float = 12.0) -> float:
    """How long before an awakening the water that caused it was commanded: the reach time of a
    typical 1 °F step plus the skin lag plus ~10 min for the skin change to act (the 15-45 min
    window the evidence supports)."""
    reach = 3.0
    if latency is not None:
        try:
            reach = max(float(latency.minutes_to_reach_f(neutral_f, neutral_f + 1.0)),
                        float(latency.minutes_to_reach_f(neutral_f, neutral_f - 1.0)))
        except Exception:
            reach = 3.0
    return round(reach + skin_lag_min + 10.0, 1)


def phase_hours(onset: datetime, wake: datetime) -> Dict[str, Tuple[datetime, datetime]]:
    """[start, end) of each phase for a night from ``onset`` to ``wake``."""
    late_start = max(onset, wake - timedelta(minutes=LATE_MIN))
    early_end = min(late_start, onset + timedelta(minutes=EARLY_MIN))
    return {"early": (onset, early_end), "middle": (early_end, late_start),
            "late": (late_start, wake)}


# --------------------------------------------------------------------------- the model
# One shared curve per phase instead of one independent estimate per offset: with about one
# awakening per phase-night, telling two offsets apart independently would take ~150 nights an
# arm; a curve pools every night into it. The cost rate of phase p at offset x (events/hour):
#
#     log rate = a_p + b_p * x + c * x^2          sweet spot m_p = -b_p / (2c)
#
# A Poisson log-linear model, so the posterior is log-concave: one optimum, found exactly by
# Newton's method (numpy only), Laplace covariance for the Thompson draws. Priors put each
# phase's sweet spot on the research preset (sd ~1 °F) and the curvature c (shared by all
# phases) near 0.25 per °F^2 of log rate: about 1.3x the cost one degree off the sweet spot,
# 2.7x two degrees off.
PRIOR_A_SD = 1.0
PRIOR_C = 0.25
PRIOR_C_SD = 0.12
PRIOR_B_SD = 2 * PRIOR_C * 1.0
MIN_C = 0.03


def _data(rows, context: str):
    """Arrays (phase index, offset, hours, events, weight), with manual changes as events at the
    offset that was running AND as directional evidence half a degree beyond it."""
    P, X, H, Y, W = [], [], [], [], []
    for phase, off, ctx, hours, awak, mw, mc, w in rows:
        if phase not in PHASES or not hours:
            continue
        w = float(w or 1.0) * (1.0 if (ctx or "unknown") == context or context == "unknown"
                               else CROSS_CONTEXT_WEIGHT)
        pi, x = PHASES.index(phase), float(off)
        P.append(pi); X.append(x); H.append(float(hours))
        Y.append(float(awak or 0.0) + MANUAL_WEIGHT * (int(mw or 0) + int(mc or 0))); W.append(w)
        if mw:     # warmer by hand: colder than this is worse
            P.append(pi); X.append(x - 0.5); H.append(0.5); Y.append(DIRECTIONAL_WEIGHT * int(mw))
            W.append(w)
        if mc:     # cooler by hand: warmer than this is worse
            P.append(pi); X.append(x + 0.5); H.append(0.5); Y.append(DIRECTIONAL_WEIGHT * int(mc))
            W.append(w)
    import numpy as np
    return (np.array(P, int), np.array(X, float), np.array(H, float), np.array(Y, float),
            np.array(W, float))


def _design(P, X):
    import numpy as np
    Z = np.zeros((len(P), 7))
    for k, (p, x) in enumerate(zip(P, X)):
        Z[k, p] = 1.0
        Z[k, 3 + p] = x
        Z[k, 6] = x * x
    return Z


def _laplace(data, prior_mean, prior_sd):
    """MAP and covariance of the log-linear Poisson model (Newton; the posterior is
    log-concave, so this is the unique optimum)."""
    import numpy as np
    P, X, H, Y, W = data
    Z = _design(P, X)
    prec = 1.0 / prior_sd ** 2
    theta = prior_mean.copy()
    for _ in range(60):
        eta = np.clip(Z @ theta, -30.0, 30.0) if len(P) else np.zeros(0)
        mu = H * np.exp(eta)
        g = (Z.T @ (W * (mu - Y)) if len(P) else 0.0) + prec * (theta - prior_mean)
        Hm = (Z.T @ (Z * (W * mu)[:, None]) if len(P) else 0.0) + np.diag(prec)
        step = np.linalg.solve(Hm, g)
        lr = 1.0
        def nlp(t):
            e = np.clip(Z @ t, -30.0, 30.0) if len(P) else np.zeros(0)
            return (float(np.sum(W * (H * np.exp(e) - Y * e))) if len(P) else 0.0) + \
                float(np.sum(prec * (t - prior_mean) ** 2)) / 2
        cur = nlp(theta)
        while lr > 1e-4 and nlp(theta - lr * step) > cur + 1e-12:
            lr *= 0.5
        theta = theta - lr * step
        if np.max(np.abs(lr * step)) < 1e-7:
            break
    eta = np.clip(Z @ theta, -30.0, 30.0) if len(P) else np.zeros(0)
    Hm = (Z.T @ (Z * (W * H * np.exp(eta))[:, None]) if len(P) else 0.0) + np.diag(prec)
    return theta, np.linalg.inv(Hm)


def _sweet(theta, i) -> float:
    c = max(MIN_C, float(theta[6]))
    return max(LADDER[0] - 1.0, min(LADDER[-1] + 1.0, -float(theta[3 + i]) / (2 * c)))


def _base_rate(rows) -> float:
    ev = sum(float(r[4] or 0) * float(r[7] or 1) for r in rows)
    hrs = sum(float(r[3] or 0) * float(r[7] or 1) for r in rows)
    return max(0.1, ev / hrs) if hrs >= 6.0 else DEFAULT_RATE_PER_H


def _rows(conn) -> list:
    ensure_schema(conn)
    return conn.execute("SELECT phase, offset_f, context, hours, awakenings, manual_warmer, "
                        "manual_cooler, weight FROM autopilot_nights").fetchall()


def _snap(x: float) -> float:
    return min(LADDER, key=lambda o: abs(o - x))


def fit(conn, context: str = "unknown", late_warm_f: float = 1.0) -> dict:
    """Per phase: the best offset (the fitted sweet spot, on the ladder), the fitted cost rate
    per offset and how many hours each offset has run."""
    import numpy as np
    rows = _rows(conn) + _seed_rows(conn, late_warm_f)
    defaults = default_offsets(late_warm_f)
    base = math.log(_base_rate(rows))
    d = np.array([defaults[p] for p in PHASES])
    prior_mean = np.concatenate([base + PRIOR_C * d ** 2, -2 * PRIOR_C * d, [PRIOR_C]])
    prior_sd = np.array([PRIOR_A_SD] * 3 + [PRIOR_B_SD] * 3 + [PRIOR_C_SD])
    data = _data(rows, context)
    theta, cov = _laplace(data, prior_mean, prior_sd)
    # the sweet spot's uncertainty, by sampling the posterior
    rng = np.random.default_rng(0)
    draws = rng.multivariate_normal(theta, (cov + cov.T) / 2, size=400, method="cholesky")
    best, table, sd = {}, {}, {}
    P, X, H, _, W = data
    for i, p in enumerate(PHASES):
        best[p] = _snap(_sweet(theta, i))
        sd[p] = round(float(np.std([_sweet(t, i) for t in draws])), 2)
        table[p] = {f"{o:+.1f}": {
            "rate_per_h": round(math.exp(theta[i] + theta[3 + i] * o + theta[6] * o * o), 3),
            "hours": round(float(np.sum((H * W)[(P == i) & (np.abs(X - o) < 0.26)])), 1)}
            for o in LADDER}
    nights = conn.execute("SELECT COUNT(DISTINCT night_date) FROM autopilot_nights").fetchone()[0]
    return {"best": best, "arms": table, "theta": theta, "cov": cov, "defaults": defaults,
            "sweet_spot": {p: round(_sweet(theta, i), 2) for i, p in enumerate(PHASES)},
            "sweet_spot_sd": sd, "nights": int(nights or 0)}


def plan(conn, night_date: str, *, room_temp_f: Optional[float] = None,
         night_type: Optional[str] = None, sham: bool = False, late_warm_f: float = 1.0,
         rng: Optional[random.Random] = None, explore: bool = True) -> dict:
    """Tonight's offsets per phase. Deterministic per night (seeded by the date)."""
    import numpy as np
    ctx = context_of(room_temp_f)
    f = fit(conn, ctx, late_warm_f)
    offsets = dict(f["best"])
    explore_phase, why = None, "best known offsets"
    no_explore = sham or (night_type or "").lower() in ("work", "constrained", "nap")
    if f["nights"] < MIN_NIGHTS_BEFORE_EXPLORE:
        why = (f"research preset (learning: {f['nights']} of {MIN_NIGHTS_BEFORE_EXPLORE} nights "
               "before it starts trying changes)")
    elif not explore:
        why = "no exploring tonight (another experiment has tonight)"
    elif no_explore:
        why = "no exploring tonight (" + ("sham night" if sham else "short night") + ")"
    else:
        rng = rng or random.Random(f"autopilot:{night_date}")
        # Explore the phase whose sweet spot is least certain (ties broken by the date).
        sd = f["sweet_spot_sd"]
        explore_phase = max(PHASES, key=lambda p: (round(sd[p], 2),
                                                   (PHASES.index(p) + len(night_date)) % 3))
        if sd[explore_phase] < EXPLORE_MIN_SD:
            explore_phase = None
    if explore_phase is not None:
        i = PHASES.index(explore_phase)
        # Thompson: one draw of the whole curve from the posterior; its sweet spot, within a
        # degree of the best.
        import numpy as np
        th = np.random.default_rng(rng.randrange(2 ** 31)).multivariate_normal(
            f["theta"], (f["cov"] + f["cov"].T) / 2, method="cholesky")
        draw = _sweet(th, i)
        lo = offsets[explore_phase] - EXPLORE_STEP_COLD_F
        hi = offsets[explore_phase] + EXPLORE_STEP_F
        pick = _snap(max(lo, min(hi, float(draw))))
        if pick != offsets[explore_phase]:
            why = (f"trying {pick:+.1f}°F in the {explore_phase} phase "
                   f"(best so far {offsets[explore_phase]:+.1f}°F)")
            offsets[explore_phase] = pick
        else:
            why = f"best known offsets ({explore_phase} phase re-checked)"
            explore_phase = None
    out = {"night_date": night_date, "offsets": offsets, "best": f["best"],
           "explore_phase": explore_phase, "context": ctx, "why": why,
           "nights": f["nights"], "planned_at": datetime.now().isoformat(timespec="seconds")}
    _kv_set(conn, KV_PLAN, out)
    return out


def can_explore(conn, late_warm_f: float = 1.0) -> bool:
    """Would an exploring night try anything? (enough nights, and a phase still uncertain)"""
    f = fit(conn, "unknown", late_warm_f)
    return (f["nights"] >= MIN_NIGHTS_BEFORE_EXPLORE
            and max(f["sweet_spot_sd"].values()) >= EXPLORE_MIN_SD)


# --------------------------------------------------------------------------- scoring a night
def _parse(ts) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        # Time-zone AWARE (a naive value is read as local): durations across the DST
        # fall-back hour stay true -- a 20-minute awakening over the fold read as -40 minutes.
        return d.astimezone()
    except Exception:
        return None


def _apple_awake(conn, lo: datetime, hi: datetime, kinds=("apple",)):
    """Apple's sleep segments in [lo, hi]: (onset, final wake, [awake (start, end)]) or None.
    ``kinds``: which writers of Health sleep to read (``("eightsleep",)``: the Eight Sleep
    app's stages, the morning's data on a night without the Watch)."""
    try:
        from sleepctl.learning.wearable_consensus import source_kind
        from datetime import timezone as _tz
        lo_u = (lo.astimezone(_tz.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        hi_u = (hi.astimezone(_tz.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
        # a coarse prefilter by date (stored times are UTC ISO); exact bounds below
        rows = conn.execute("SELECT start, end, stage, source FROM health_sleep "
                            "WHERE end >= ? AND start <= ?", (lo_u, hi_u + "T99")).fetchall()
    except Exception:
        return None
    segs = []
    for st, en, stage, src in rows:
        try:
            if source_kind(src) not in kinds:
                continue
        except Exception:
            continue
        a, b = _parse(st), _parse(en)
        if a is None or b is None or b <= lo.astimezone() or a >= hi.astimezone():
            continue
        segs.append((a, b, str(stage or "").lower()))
    sleep = [s for s in segs if s[2] in ("core", "light", "deep", "rem", "asleep")]
    if len(sleep) < 5:
        return None
    # The main sleep episode only: a nap in the same noon-to-noon window is not the night.
    from sleepctl.learning.recovery import EPISODE_GAP_S
    eps = []
    for a, b, _ in sorted(sleep):
        if eps and (a - eps[-1][1]).total_seconds() <= EPISODE_GAP_S:
            eps[-1] = [eps[-1][0], max(eps[-1][1], b), eps[-1][2] + (b - a).total_seconds()]
        else:
            eps.append([a, b, (b - a).total_seconds()])
    onset, final, _ = max(eps, key=lambda e: e[2])
    awake = sorted((a, b) for a, b, s in segs if s in ("awake", "wake") and onset < a < final)
    return onset, final, awake


def _own_awake(conn, night_date: str):
    """Our detector's awakenings for the night from ``raw_samples``: (onset, final, [awake])."""
    try:
        rows = conn.execute("SELECT ts, stage, wake_event FROM raw_samples WHERE night_date=? "
                            "ORDER BY ts", (night_date,)).fetchall()
    except Exception:
        return None
    pts = [(_parse(t), (s or "").lower(), int(w or 0)) for t, s, w in rows]
    pts = [p for p in pts if p[0] is not None]
    asleep = [t for t, s, _ in pts if s in ("light", "deep", "rem")]
    if len(asleep) < 30:
        return None
    onset, final = asleep[0], asleep[-1]
    awake, cur = [], None
    for t, s, w in pts:
        if not (onset < t < final):
            continue
        if w or s == "awake":
            cur = (cur[0], t) if cur else (t, t)
        elif cur:
            awake.append((cur[0], cur[1] + timedelta(minutes=1)))
            cur = None
    return onset, final, awake


def _manual_changes(conn, lo: datetime, hi: datetime):
    out = []
    try:
        rows = conn.execute("SELECT ts, data FROM events WHERE code='user_override_adopted'"
                            ).fetchall()
    except Exception:
        return out
    for ts, data in rows:
        t = _parse(ts)
        if t is None or not (lo <= t <= hi):
            continue
        try:
            warmer = bool(json.loads(data or "{}").get("warmer"))
        except Exception:
            continue
        out.append((t, warmer))
    return out


#: Awakening weight by minutes awake: 1 up to SHORT_AWAKE_MIN, +1 per LONG_AWAKE_STEP_MIN more.
SHORT_AWAKE_MIN = 5.0
LONG_AWAKE_STEP_MIN = 15.0
LONG_AWAKE_MAX = 3.0


def awakening_weight(minutes_awake: float) -> float:
    extra = max(0.0, float(minutes_awake) - SHORT_AWAKE_MIN) / LONG_AWAKE_STEP_MIN
    return min(LONG_AWAKE_MAX, 1.0 + extra)


#: The scoring scale stored rows were made with; a change rescores every night once.
SCORE_VERSION = 2
KV_SCORE_VERSION = "autopilot_score_version"


def typical_awakening_weight(conn, days: int = 60) -> float:
    """Your average awakening weight over recent nights, counting exactly what ``score_night``
    counts (awake segments between Apple's onset and final wake, merged, at least
    MIN_AWAKE_MIN): the dose trial's older seed nights only have a COUNT of awakenings, so they
    are put on the same scale with this. Lying awake before sleep and the morning's final
    waking are not awakenings (counting them doubled the scale)."""
    ws = []
    today = datetime.now().date()
    for k in range(1, days + 1):
        d = datetime.combine(today - timedelta(days=k), datetime.min.time())
        night = _apple_awake(conn, (d + timedelta(hours=16)).astimezone(),
                             (d + timedelta(hours=38)).astimezone())
        if night is None:
            continue
        merged = []
        for x, y in night[2]:
            if merged and (x - merged[-1][1]).total_seconds() <= 60:
                merged[-1] = (merged[-1][0], max(merged[-1][1], y))
            else:
                merged.append((x, y))
        ws += [awakening_weight((y - x).total_seconds() / 60.0) for x, y in merged
               if (y - x).total_seconds() / 60.0 >= MIN_AWAKE_MIN]
    return round(sum(ws) / len(ws), 3) if len(ws) >= 10 else 1.0


def score_night(conn, night_date: str, plan_rec: dict,
                lag_min: Optional[float] = None) -> Optional[list]:
    """Write the night's per-phase rows. Returns them, or None when the night has too little
    data to score (it is then retried on later passes until ``RESCORE_DAYS``)."""
    ensure_schema(conn)
    offsets = plan_rec.get("offsets") or {}
    d = datetime.fromisoformat(night_date)
    lo, hi = (d + timedelta(hours=16)).astimezone(), (d + timedelta(hours=38)).astimezone()
    night = _apple_awake(conn, lo, hi)
    source = "apple"
    if night is None:
        # No Watch: the Eight Sleep app's own stages (written to Apple Health) are the morning's
        # data, and better than our detector, which had no heart rate to work with.
        night, source = _apple_awake(conn, lo, hi, kinds=("eightsleep",)), "eightsleep"
    if night is None:
        if is_curve_night(plan_rec):
            return None        # blind for most of it: wait for the morning's sleep data
        night, source = _own_awake(conn, night_date), "ours"
    if night is None:
        return None
    onset, final, awake = night
    # The phases ran from the onset the controller assumed (no live heart rate), not from the
    # measured one: score each offset over the hours it actually ran.
    assumed = _parse(plan_rec.get("assumed_onset")) if plan_rec.get("assumed_onset") else None
    if assumed is not None and lo <= assumed < final:
        onset = assumed
    if (final - onset).total_seconds() < 3 * 3600:
        return None
    # merge Apple's adjacent awake segments, keep the ones long enough to be awakenings
    merged = []
    for a, b in awake:
        if merged and (a - merged[-1][1]).total_seconds() <= 60:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    # Each awakening counts by how long it kept him up: a brief one is 1, every further
    # LONG_AWAKE_STEP_MIN awake adds 1 (up to LONG_AWAKE_MAX), so an hour lying awake weighs
    # more than a turn-over he never remembers (what leaves him unrefreshed is time awake).
    starts = [(a, awakening_weight((b - a).total_seconds() / 60.0)) for a, b in merged
              if (b - a).total_seconds() / 60.0 >= MIN_AWAKE_MIN]
    # An awakening a sound explains (the nightstand phone heard a noise spike, a snore, a cough
    # or talking just before it) says nothing about the temperature that was running.
    try:
        from sleepctl.learning import night_events
        keep = set(night_events.drop_explained(conn, [a for a, _ in starts]))
        starts = [(a, w) for a, w in starts if a in keep]
    except Exception:
        pass
    manual = _manual_changes(conn, onset, final)
    # After a manual change the bed runs the sleeper's own temperature (held ~an hour), not the
    # phase's offset: that stretch is neither exposure nor outcome for the offset.
    held = [(t, t + timedelta(minutes=HOLD_EXCLUDE_MIN)) for t, _ in manual]

    def in_hold(t):
        return any(h0 < t <= h1 for h0, h1 in held)
    conn.execute("DELETE FROM autopilot_nights WHERE night_date = ?", (night_date,))
    out = []
    for p, (a, b) in phase_hours(onset, final).items():
        hrs = max(0.0, (b - a).total_seconds() / 3600.0)
        for h0, h1 in held:
            ov = (min(b, h1) - max(a, h0)).total_seconds() / 3600.0
            hrs -= max(0.0, ov)
        if hrs < 0.25:
            continue
        # An awakening is the water's doing ~30 min earlier (the bed takes 10-15 min to reach
        # the skin): it counts against the phase that was running then.
        lag = timedelta(minutes=ATTRIBUTION_LAG_MIN if lag_min is None else float(lag_min))
        n = round(sum(w for t, w in starts if a <= t - lag < b and not in_hold(t)), 2)
        mw = sum(1 for t, w in manual if a <= t < b and w)
        mc = sum(1 for t, w in manual if a <= t < b and not w)
        row = (night_date, p, float(offsets.get(p, 0.0)), plan_rec.get("context"), hrs, float(n),
               mw, mc, source, int(plan_rec.get("explore_phase") == p), 1.0,
               datetime.now().isoformat(timespec="seconds"))
        conn.execute("INSERT OR REPLACE INTO autopilot_nights (night_date, phase, offset_f, "
                     "context, hours, awakenings, manual_warmer, manual_cooler, source, explored, "
                     "weight, scored_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
        out.append(row)
    conn.commit()
    return out


def _plan_ran(rec: dict) -> bool:
    """Did the plan actually run for most of the night? Nights without the counters (older
    records) are taken as run."""
    n = int(rec.get("maint_ticks") or 0)
    if n < 60:
        return True
    return int(rec.get("applied_ticks") or 0) / n >= MIN_APPLIED_FRACTION


def note_tick(conn, night_date: str, applied: bool, flush_every: int = 10,
              curve: bool = False) -> None:
    """Count a maintenance tick against tonight's plan: was the plan in force (auto mode,
    Autopilot on, offsets set)? ``curve``: was it running with no live heart rate (the
    learned curve alone, SleepController._curve_tick)? Buffered in memory, written every
    ``flush_every`` ticks."""
    buf = _TICKS.setdefault(night_date, [0, 0, 0])
    if len(buf) < 3:
        buf.append(0)
    buf[0] += 1
    buf[1] += 1 if applied else 0
    buf[2] += 1 if curve else 0
    if buf[0] < flush_every:
        return
    hist = _kv_get(conn, "autopilot_plans", {}) or {}
    rec = hist.get(night_date)
    if rec is not None:
        rec["maint_ticks"] = int(rec.get("maint_ticks") or 0) + buf[0]
        rec["applied_ticks"] = int(rec.get("applied_ticks") or 0) + buf[1]
        rec["curve_ticks"] = int(rec.get("curve_ticks") or 0) + buf[2]
        _kv_set(conn, "autopilot_plans", hist)
    _TICKS[night_date] = [0, 0, 0]


_ASSUMED_NOTED: Dict[str, str] = {}


def note_assumed_onset(conn, night_date: str, onset: datetime) -> None:
    """Record the onset the controller ASSUMED with no live heart rate. The curve's phases ran
    from it, so the morning scoring attributes each awakening to the offset that was actually
    running (Apple's later onset would shift every phase boundary). Written once per value."""
    iso = onset.isoformat(timespec="seconds")
    if _ASSUMED_NOTED.get(night_date) == iso:
        return
    hist = _kv_get(conn, "autopilot_plans", {}) or {}
    rec = hist.get(night_date)
    if rec is None:
        return
    rec["assumed_onset"] = iso
    _kv_set(conn, "autopilot_plans", hist)
    _ASSUMED_NOTED[night_date] = iso


#: A night that ran the curve (no live signal) for at least this share of its maintenance ticks
#: is scored only from the morning's sleep data: our own detector saw nothing for those hours.
CURVE_NIGHT_FRACTION = 0.3


def is_curve_night(rec: dict) -> bool:
    n = int(rec.get("maint_ticks") or 0)
    return n > 0 and int(rec.get("curve_ticks") or 0) / n >= CURVE_NIGHT_FRACTION


_TICKS: Dict[str, list] = {}


def record_plan_history(conn, plan_rec: dict) -> None:
    hist = _kv_get(conn, "autopilot_plans", {}) or {}
    prev = hist.get(plan_rec["night_date"]) or {}
    hist[plan_rec["night_date"]] = {k: plan_rec.get(k) for k in
                                    ("offsets", "explore_phase", "context")}
    for k in ("maint_ticks", "applied_ticks"):
        if prev.get(k) is not None:
            hist[plan_rec["night_date"]][k] = prev[k]
    for k in sorted(hist)[:-30]:
        hist.pop(k, None)
    _kv_set(conn, "autopilot_plans", hist)


#: Below this share of the night's maintenance ticks with the plan actually in force (mode
#: auto, Autopilot on), the night is not scored: its outcome is not the offsets' doing.
MIN_APPLIED_FRACTION = 0.7
KV_LAG = "autopilot_lag_min"


def update(conn, lag_min: Optional[float] = None) -> dict:
    """Score every planned night not yet scored with Apple's stages (re-scored for
    ``RESCORE_DAYS`` days, so Apple's later arrival replaces our own detector).

    ``lag_min``: the attribution lag from the bed's measured reach time (the daemon passes it
    and it is stored, so the Apple-ingest path, which has no thermal model, uses the same)."""
    ensure_schema(conn)
    if lag_min is not None:
        _kv_set(conn, KV_LAG, float(lag_min))
    else:
        lag_min = _kv_get(conn, KV_LAG, None)
    hist = _kv_get(conn, "autopilot_plans", {}) or {}
    today = datetime.now().date()
    scored = []
    rewards: Dict[str, str] = {}
    # Once per scoring change, every night is rescored whatever its age, so the fit never mixes
    # two scales (2: awakenings weighted by time awake).
    rescore_all = int(_kv_get(conn, KV_SCORE_VERSION, 1) or 1) < SCORE_VERSION
    from sleepctl.learning import bed_faults
    void = VOID_NIGHTS | bed_faults.nights(conn)
    for nd in void:
        conn.execute("DELETE FROM autopilot_nights WHERE night_date = ?", (nd,))
    conn.commit()
    for nd, rec in sorted(hist.items()):
        if nd in void or not _plan_ran(rec):
            conn.execute("DELETE FROM autopilot_nights WHERE night_date = ?", (nd,))
            conn.commit()
            continue
        try:
            age = (today - datetime.fromisoformat(nd).date()).days
        except Exception:
            continue
        if age < 0 or (age > RESCORE_DAYS + 1 and not rescore_all):
            continue
        have = conn.execute("SELECT source FROM autopilot_nights WHERE night_date=? LIMIT 1",
                            (nd,)).fetchone()
        # Apple-scored nights are scored again while inside the window: Apple's night often
        # arrives in parts (a first sync to 05:30, the rest later), and a night scored from the
        # first part was locked at it.
        if have and have[0] == "apple" and not rescore_all and age > RESCORE_DAYS:
            continue
        rows = score_night(conn, nd, rec, lag_min=lag_min)
        if rows:
            scored.append(nd)
            # The night's reward (sleepctl.insight.reward): the night-outcome score in this
            # model's own unit, the old awakening reward logged beside it. A night below the
            # coverage threshold is not learned from; a night without a score, or any failure
            # here, keeps the awakening reward score_night just wrote. No bound is touched:
            # only the ``awakenings`` number of the rows above can change.
            try:
                from sleepctl.insight import reward as _reward
                rewards[nd] = _reward.apply(conn, nd, rows)["used"]
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                rewards[nd] = "awakenings"
    if rescore_all:
        _kv_set(conn, KV_SCORE_VERSION, SCORE_VERSION)
    state = {"updated": datetime.now().isoformat(timespec="seconds"), "scored": scored,
             "reward": rewards}
    try:
        f = fit(conn)
        state.update(best=f["best"], nights=f["nights"])
    except Exception:
        pass
    _kv_set(conn, KV_STATE, state)
    return state


# --------------------------------------------------------------------------- seeding
def _seed_rows(conn, late_warm_f: float) -> list:
    """Nights of the earlier whole-night dose trial as weak per-phase evidence."""
    try:
        rows = conn.execute("SELECT t.night_date, t.offset_f, t.wake_events, n.total_sleep_min "
                            "FROM thermal_trials t LEFT JOIN nightly_summaries n "
                            "ON n.date = t.night_date WHERE t.wake_events IS NOT NULL"
                            ).fetchall()
    except Exception:
        try:
            rows = [(r[0], r[1], r[2], None) for r in conn.execute(
                "SELECT night_date, offset_f, wake_events FROM thermal_trials "
                "WHERE wake_events IS NOT NULL").fetchall()]
        except Exception:
            return []
    have = {r[0] for r in conn.execute("SELECT DISTINCT night_date FROM autopilot_nights")}
    scale = typical_awakening_weight(conn)
    out = []
    for nd, off, wakes, total in rows:
        if nd in have:
            continue
        hours = max(4.0, min(10.0, (float(total) / 60.0) if total else 7.0))
        split = {"early": min(hours, EARLY_MIN / 60), "late": min(hours, LATE_MIN / 60)}
        split["middle"] = max(0.0, hours - split["early"] - split["late"])
        for p, h in split.items():
            if h <= 0:
                continue
            out.append((p, float(off or 0.0), "unknown", h, float(wakes) * scale * h / hours,
                        0, 0, SEED_WEIGHT))
    return out


def snapshot(conn) -> dict:
    """Public-safe: on/off, tonight's offsets and the night count. No per-night outcomes."""
    p = _kv_get(conn, KV_PLAN, {}) or {}
    s = _kv_get(conn, KV_STATE, {}) or {}
    return {"enabled": enabled(conn), "tonight": p.get("offsets"),
            "explore_phase": p.get("explore_phase"), "nights": s.get("nights"),
            "updated": s.get("updated")}


__all__ = ["PHASES", "LADDER", "plan", "update", "fit", "score_night", "offset_at", "phase_at",
           "enabled", "set_enabled", "snapshot", "context_of", "record_plan_history"]
