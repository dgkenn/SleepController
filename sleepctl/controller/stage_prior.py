"""Stage probabilities, a prior hypnogram, and a nowcast from late Eight Sleep stages.

Four jobs in the live staging chain (``controller.decide``), each pure or per-night state, each
failing soft to the behaviour before it existed:

1. **Probabilities** (``Est``). The chain used to carry ``(stage, confidence, source)`` only. An
   ``Est`` IS that 3-tuple (every ``stage, conf, src = est`` and ``est == (...)`` still works)
   with a ``probs`` attribute: ``{"awake", "light", "deep", "rem"} -> p`` or None. Steps that
   only return plain tuples lose it; :func:`reconcile` puts a consistent vector back on the
   final label (``None`` stays ``None``, so a label without probabilities behaves as before).

2. **A prior hypnogram** (:func:`cycle_prior`): what stage a sleeper is likely in, from the
   minutes into the current ultradian cycle and which cycle it is. Deep is front-loaded, REM
   back-loaded; each cycle runs light (descent) -> deep -> light (ascent) -> REM, and the time
   uncertainty is smeared with a Gaussian that widens with time since the last anchor. Used
   when there is no stage at all (no live heart rate, no fresh Pod stage: the 2026-12-15 night
   sat "unknown" from 23:00 to 01:30). Its confidence is capped at ``WEAK_CONF_CAP`` (0.35)
   and the label is flagged weak, so nothing steers by it (``controller._actuation_frame``).

3. **A nowcast from late Eight Sleep stages** (:class:`PodStageHistory`, :func:`nowcast`).
   Eight Sleep's stages agree with Apple at kappa ~0.85 but arrive 30-40 min late. The newest
   known Pod stage S, ended ``age`` minutes ago, survives with p = exp(-age / mu_S) (mu_S = the
   mean bout length, from the personal transition matrix when there is one: mu = epoch /
   (1 - P(S->S))); the remainder is the cycle prior at the current time, anchored on the
   Pod's own history (the end of its last REM bout starts a new cycle). With live heart rate
   the nowcast is FUSED with the live stager (``fuse``): sleep-stage probabilities multiplied,
   the nowcast's weight decaying with its age; a live AWAKE is never overruled.

4. **Class-prior correction** (:func:`prior_shift`). The live stager under-calls deep (5% of
   sleep on the 2026-12-15 night, vs 13-23% adult norms and the user's own consensus share).
   The standard label-shift correction (Saerens et al. 2002) re-weights each sleep class by
   target share / the stager's own average share, clipped to [1/3, 3], so only ticks where the
   stager already gives deep real mass flip. Context (sleep debt, alcohol, caffeine, clock
   time, a hot bed) nudges the target shares by at most +-30% (``context_multipliers``): it
   shifts priors, it never overrides physiology.

Nothing here can produce a stage before sleep onset or outside a session; the controller
decides when it applies.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from sleepctl.models import SleepStage

CLASSES = ("awake", "light", "deep", "rem")
SLEEP_CLASSES = ("light", "deep", "rem")
_STAGE_KEY = {SleepStage.AWAKE: "awake", SleepStage.LIGHT: "light",
              SleepStage.DEEP: "deep", SleepStage.REM: "rem"}
_KEY_STAGE = {v: k for k, v in _STAGE_KEY.items()}
_ALIASES = {"wake": "awake", "awake": "awake", "w": "awake", "light": "light", "n1": "light",
            "n2": "light", "core": "light", "deep": "deep", "n3": "deep", "rem": "rem", "r": "rem"}

#: Confidence ceiling of a stage with no live physiology behind it (prior / stale nowcast).
WEAK_CONF_CAP = 0.35
#: Sources this module emits without live physiology. The controller treats these as weak.
WEAK_SOURCES = ("prior", "nowcast", "quiet")
#: Adult norms as shares of SLEEP (not of time in bed): ~61% light, ~17% deep, ~22% REM.
NORM_SHARES = {"light": 0.61, "deep": 0.17, "rem": 0.22}
CYCLE_MIN = 90.0
EPOCH_MIN = 0.5

#: Per-cycle template, fraction of the cycle in deep / REM (population). Deep fades, REM grows.
_DEEP_FRAC = (0.45, 0.35, 0.15, 0.06, 0.03)
_REM_FRAC = (0.12, 0.20, 0.27, 0.32, 0.35)
_TEMPLATE_DEEP_MEAN = sum(_DEEP_FRAC) / len(_DEEP_FRAC)
_TEMPLATE_REM_MEAN = sum(_REM_FRAC) / len(_REM_FRAC)
#: Population mean bout lengths (minutes) when no personal transition matrix is in use.
DEFAULT_BOUT_MIN = {"awake": 3.0, "light": 12.0, "deep": 15.0, "rem": 15.0}
FIRST_CYCLE_DEEP_BOUT_MIN = 25.0


# ------------------------------------------------------------------------- probability tuple
class Est(tuple):
    """``(stage, confidence, source)`` with an optional ``probs`` vector attached."""

    def __new__(cls, stage, conf, source, probs: Optional[Dict[str, float]] = None):
        obj = super().__new__(cls, (stage, conf, source))
        obj.probs = normalize(probs) if probs else None
        return obj


def probs_of(est) -> Optional[Dict[str, float]]:
    return getattr(est, "probs", None) if est is not None else None


def normalize(p) -> Optional[Dict[str, float]]:
    """A probability dict over :data:`CLASSES` (aliases folded, negatives dropped), or None."""
    if not p:
        return None
    out = {c: 0.0 for c in CLASSES}
    try:
        items = p.items() if isinstance(p, dict) else zip(CLASSES, p)
        for k, v in items:
            key = _ALIASES.get(str(k).lower())
            if key is not None and v is not None and float(v) == float(v):
                out[key] += max(0.0, float(v))
    except Exception:
        return None
    s = sum(out.values())
    if s <= 0:
        return None
    return {c: out[c] / s for c in CLASSES}


def from_list(values: Sequence[float], classes: Sequence[str]) -> Optional[Dict[str, float]]:
    try:
        return normalize({str(c): float(v) for c, v in zip(classes, values)})
    except Exception:
        return None


def stage_key(stage) -> Optional[str]:
    return _STAGE_KEY.get(stage)


def key_stage(key: str):
    return _KEY_STAGE.get(key, SleepStage.UNKNOWN)


def argmax(p: Dict[str, float], among: Sequence[str] = CLASSES) -> str:
    return max(among, key=lambda c: p.get(c, 0.0))


def reconcile(probs: Optional[Dict[str, float]], stage, conf) -> Optional[Dict[str, float]]:
    """The probability vector consistent with the label the chain finally adopted.

    Evidence, the hypnogram constraints and the hysteresis may change the label after the
    stager scored it; the vector must not then still say the old one. Unchanged label: the
    vector stands. Changed label: the adopted stage gets at least its confidence and at least
    the old winner's mass, and the other classes are scaled into the rest."""
    p = normalize(probs)
    key = stage_key(stage)
    if p is None or key is None:
        return p if key is not None else None
    if argmax(p) == key:
        return p
    target = max(float(conf or 0.0), max(p.values()), p[key])
    target = min(0.99, target)
    rest = sum(v for c, v in p.items() if c != key)
    out = {}
    for c in CLASSES:
        out[c] = target if c == key else ((p[c] / rest) * (1.0 - target) if rest > 0
                                          else (1.0 - target) / 3.0)
    return normalize(out)


# --------------------------------------------------------------------------- context priors
def context_multipliers(*, now: Optional[datetime] = None, minutes_since_onset=None,
                        sleep_debt_min=None, caffeine=None, alcohol=None, bed_temp_f=None,
                        bound: float = 0.3) -> Dict[str, float]:
    """Modest class-prior multipliers from the night's context; each within [1-bound, 1+bound].

    * sleep debt (minutes short over recent nights): slow-wave pressure -> more deep in the
      first two cycles (up to +20% at >= 2 h of debt);
    * alcohol: suppresses REM in the first half of the night (-30% in the first ~3.5 h), a
      mild REM rebound afterwards (+10%);
    * caffeine: less slow-wave sleep (-15% deep);
    * clock time: REM propensity rises toward the circadian low and the morning (+15% from
      03:00 to 06:00, local);
    * a hot bed (cover >= 95 F): both deep and REM a little less likely (-10%).
    """
    m = {"light": 1.0, "deep": 1.0, "rem": 1.0}
    mso = None if minutes_since_onset is None else float(minutes_since_onset)
    try:
        debt = float(sleep_debt_min or 0.0)
        if debt > 0 and (mso is None or mso <= 2 * CYCLE_MIN):
            m["deep"] *= 1.0 + 0.2 * min(1.0, debt / 120.0)
    except (TypeError, ValueError):
        pass
    if alcohol:
        if mso is None or mso <= 210.0:
            m["rem"] *= 0.7
        else:
            m["rem"] *= 1.1
    if caffeine:
        m["deep"] *= 0.85
    if now is not None:
        try:
            h = now.hour + now.minute / 60.0
            if 3.0 <= h <= 9.0:
                m["rem"] *= 1.0 + 0.15 * min(1.0, (h - 3.0) / 3.0)
        except Exception:
            pass
    try:
        if bed_temp_f is not None and float(bed_temp_f) >= 95.0:
            m["deep"] *= 0.9
            m["rem"] *= 0.9
    except (TypeError, ValueError):
        pass
    lo, hi = 1.0 - bound, 1.0 + bound
    return {c: min(hi, max(lo, v)) for c, v in m.items()}


# -------------------------------------------------------------------------- prior hypnogram
def _template(k: int, u: float, deep_scale: float, rem_scale: float) -> str:
    """Hard stage at phase ``u`` in [0, 1) of cycle ``k`` (0-based)."""
    i = min(k, len(_DEEP_FRAC) - 1)
    d = _DEEP_FRAC[i] * deep_scale
    r = _REM_FRAC[i] * rem_scale
    if d + r > 0.85:
        f = 0.85 / (d + r)
        d, r = d * f, r * f
    light = 1.0 - d - r
    a = 0.6 * light
    if u < a:
        return "light"
    if u < a + d:
        return "deep"
    if u < a + d + 0.4 * light:
        return "light"
    return "rem"


def cycle_prior(minutes_from_anchor: float, *, cycle_index0: int = 0,
                cycle_min: float = CYCLE_MIN, shares: Optional[Dict[str, float]] = None,
                spread_min: Optional[float] = None) -> Dict[str, float]:
    """P(stage) ``minutes_from_anchor`` after the start of cycle ``cycle_index0``.

    ``shares`` (fractions of sleep, e.g. the user's consensus deep / REM share) rescale the
    template's deep and REM portions; ``spread_min`` is the timing uncertainty (default widens
    by 15% of the elapsed time, from 8 min)."""
    c = max(60.0, min(130.0, float(cycle_min or CYCLE_MIN)))
    m0 = max(0.0, float(minutes_from_anchor))
    sh = shares or NORM_SHARES
    deep_scale = max(0.3, min(2.0, float(sh.get("deep", NORM_SHARES["deep"])) / _TEMPLATE_DEEP_MEAN))
    rem_scale = max(0.3, min(2.0, float(sh.get("rem", NORM_SHARES["rem"])) / _TEMPLATE_REM_MEAN))
    sigma = float(spread_min) if spread_min is not None else 8.0 + 0.15 * m0
    acc = {"light": 0.0, "deep": 0.0, "rem": 0.0}
    wsum = 0.0
    steps = 21
    for j in range(steps):
        z = -2.0 + 4.0 * j / (steps - 1)
        w = math.exp(-0.5 * z * z)
        m = max(0.0, m0 + z * sigma)
        k = cycle_index0 + int(m // c)
        u = (m % c) / c
        acc[_template(k, u, deep_scale, rem_scale)] += w
        wsum += w
    out = {"awake": 0.03}
    for s in SLEEP_CLASSES:
        out[s] = 0.97 * acc[s] / wsum
    return normalize(out)


def bout_minutes(stage_key_: str, trans: Optional[Sequence[Sequence[float]]] = None,
                 cycle_index: int = 0) -> float:
    """Mean bout length of a stage: from a 30-s transition matrix (rows awake/light/deep/rem)
    when one is given, else population defaults (first-cycle deep bouts run long)."""
    if trans:
        try:
            i = CLASSES.index(stage_key_)
            stay = float(trans[i][i])
            if 0.0 < stay < 1.0:
                return max(1.0, min(60.0, EPOCH_MIN / (1.0 - stay)))
        except Exception:
            pass
    if stage_key_ == "deep" and cycle_index == 0:
        return FIRST_CYCLE_DEEP_BOUT_MIN
    return DEFAULT_BOUT_MIN.get(stage_key_, 12.0)


# ----------------------------------------------------------------- Eight Sleep stage history
def _to_local_naive(s) -> Optional[datetime]:
    if isinstance(s, datetime):
        d = s
    else:
        try:
            d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is not None:
        d = d.astimezone().replace(tzinfo=None)
    return d


class PodStageHistory:
    """Tonight's Eight Sleep stages as they arrive (late), for backfill, cycle anchoring and
    the nowcast. Per night; ``reset`` between sessions."""

    #: A Pod stage older than this is too old to nowcast from (the prior takes over).
    MAX_NOWCAST_AGE_MIN = 120.0
    #: A REM run at least this long marks the end of a cycle.
    REM_BOUT_MIN = 5.0

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.segments: List[Tuple[datetime, datetime, str]] = []
        self._sig = None
        self.backfilled_segments = 0

    def ingest(self, raw, onset: Optional[datetime] = None) -> List[Tuple[datetime, datetime, str]]:
        """Merge ``[{start, end, stage}]`` (UTC ISO or naive local); return the segments that
        are NEW or CHANGED since the last call (Eight Sleep re-stages a night it is still
        processing: a re-read replaces what overlapped it). Segments ending before ``onset``
        minus 6 h are ignored (another night)."""
        if not raw:
            return []
        try:
            sig = (len(raw), str(raw[-1].get("end")), str(raw[0].get("start")))
        except Exception:
            return []
        if sig == self._sig:
            return []
        self._sig = sig
        parsed = []
        for g in raw:
            try:
                a, b = _to_local_naive(g.get("start")), _to_local_naive(g.get("end"))
                st = _ALIASES.get(str(g.get("stage") or "").lower())
            except Exception:
                continue
            if a is None or b is None or b <= a or st is None:
                continue
            if onset is not None and b < onset - timedelta(hours=6):
                continue
            parsed.append((a, b, st))
        if not parsed:
            return []
        parsed.sort()
        lo, hi = parsed[0][0], parsed[-1][1]
        old = set(self.segments)
        kept = [s for s in self.segments if s[1] <= lo or s[0] >= hi]
        self.segments = sorted(kept + parsed)
        new = [s for s in parsed if s not in old]
        self.backfilled_segments += len(new)
        return new

    def last(self) -> Optional[Tuple[datetime, datetime, str]]:
        return self.segments[-1] if self.segments else None

    def cycle_anchor(self, onset: Optional[datetime]) -> Tuple[Optional[datetime], int]:
        """(start of the current cycle, its 0-based index) from the Pod's REM bouts after
        onset: each REM run of ``REM_BOUT_MIN``+ ends a cycle. Falls back to (onset, 0)."""
        rem_runs: List[Tuple[datetime, datetime]] = []
        for a, b, st in self.segments:
            if onset is not None and b <= onset:
                continue
            if st == "rem":
                if rem_runs and (a - rem_runs[-1][1]).total_seconds() <= 180:
                    rem_runs[-1] = (rem_runs[-1][0], b)
                else:
                    rem_runs.append((a, b))
        bouts = [r for r in rem_runs if (r[1] - r[0]).total_seconds() / 60.0 >= self.REM_BOUT_MIN]
        if not bouts:
            return onset, 0
        return bouts[-1][1], len(bouts)

    def minutes_by_stage(self, since: Optional[datetime] = None) -> Dict[str, float]:
        out = {c: 0.0 for c in CLASSES}
        for a, b, st in self.segments:
            if since is not None:
                if b <= since:
                    continue
                a = max(a, since)
            out[st] = out.get(st, 0.0) + (b - a).total_seconds() / 60.0
        return out

    def summary(self, now: Optional[datetime] = None) -> dict:
        last = self.last()
        age = None
        if last is not None and now is not None:
            age = round((now - last[1]).total_seconds() / 60.0, 1)
        return {"segments": len(self.segments), "backfilled": self.backfilled_segments,
                "last_stage": last[2] if last else None, "last_age_min": age}


def nowcast(history: PodStageHistory, now: datetime, onset: Optional[datetime], *,
            cycle_min: float = CYCLE_MIN, shares: Optional[Dict[str, float]] = None,
            trans=None, max_age_min: Optional[float] = None) -> Optional[Tuple[Dict[str, float], float]]:
    """``(probs, age_min)`` predicted for ``now`` from the newest Pod stage, or None when the
    history is empty or too old. See the module doc for the model."""
    last = history.last()
    if last is None:
        return None
    a, b, st = last
    age = (now - b).total_seconds() / 60.0
    limit = PodStageHistory.MAX_NOWCAST_AGE_MIN if max_age_min is None else float(max_age_min)
    if age < -5.0 or age > limit:
        return None
    age = max(0.0, age)
    anchor, k = history.cycle_anchor(onset)
    if anchor is None:
        anchor = onset or a
    prior = cycle_prior((now - anchor).total_seconds() / 60.0, cycle_index0=k,
                        cycle_min=cycle_min, shares=shares,
                        spread_min=6.0 + 0.2 * age)
    mu = bout_minutes(st, trans, k)
    p_stay = math.exp(-age / mu)
    out = {c: (1.0 - p_stay) * prior.get(c, 0.0) for c in CLASSES}
    out[st] = out.get(st, 0.0) + p_stay
    return normalize(out), age


# ------------------------------------------------------------------------------ combination
def apply_multipliers(p: Dict[str, float], mult: Dict[str, float]) -> Dict[str, float]:
    out = dict(p)
    for c, w in (mult or {}).items():
        if c in out:
            out[c] = out[c] * float(w)
    return normalize(out) or p


def prior_shift(p: Dict[str, float], target: Optional[Dict[str, float]],
                model: Optional[Dict[str, float]], *, lo: float = 1.0 / 3.0,
                hi: float = 3.0) -> Dict[str, float]:
    """Label-shift correction of the SLEEP classes: w_c = target_c / model_c, clipped; the
    awake probability is left exactly as the stager gave it."""
    if not target or not model:
        return p
    out = dict(p)
    sleep_mass = sum(p.get(c, 0.0) for c in SLEEP_CLASSES)
    if sleep_mass <= 0:
        return p
    raw = {}
    for c in SLEEP_CLASSES:
        tm, mm = float(target.get(c, 0.0) or 0.0), float(model.get(c, 0.0) or 0.0)
        w = (tm / mm) if (tm > 0 and mm > 0) else 1.0
        raw[c] = p.get(c, 0.0) * min(hi, max(lo, w))
    s = sum(raw.values())
    if s <= 0:
        return p
    for c in SLEEP_CLASSES:
        out[c] = sleep_mass * raw[c] / s
    return normalize(out) or p


def fuse(live: Dict[str, float], other: Dict[str, float], weight: float,
         floor: float = 0.05) -> Dict[str, float]:
    """Combine two estimates of the SLEEP-stage split: log p = log live + weight * log other
    (``other`` floored so one source cannot zero a class). The live awake mass is kept."""
    if weight <= 0 or not other:
        return live
    awake = live.get("awake", 0.0)
    sleep_mass = 1.0 - awake
    if sleep_mass <= 0:
        return live
    raw = {}
    for c in SLEEP_CLASSES:
        lv = max(1e-6, live.get(c, 0.0))
        ov = max(floor, other.get(c, 0.0))
        raw[c] = math.exp(math.log(lv) + weight * math.log(ov))
    s = sum(raw.values())
    out = {"awake": awake}
    for c in SLEEP_CLASSES:
        out[c] = sleep_mass * raw[c] / s
    return normalize(out) or live


def weak_evidence(p: Dict[str, float], *, movement=None, breath_cv=None,
                  resp_sd=None, tnt=None, awake_movement: float = 0.25,
                  sonar_restless: bool = False) -> Dict[str, float]:
    """Whatever physiology exists without a heart rate, applied to a prior: body movement or a
    Pod toss-and-turn argues against deep (and REM); regular breathing (wrist / sonar cv, or a
    steady Pod breathing rate) is NREM; irregular breathing argues against deep. A movement in
    the phone's sonar echo (``sonar_restless``, a night without wrist counts) halves deep
    like a toss-and-turn, only when neither of the other two spoke, and hands that share to
    light and REM alone: the awake probability is exactly what it is without the sonar."""
    m = {"light": 1.0, "deep": 1.0, "rem": 1.0}
    sonar = False
    try:
        if movement is not None and float(movement) >= awake_movement:
            m["deep"] *= 0.3
            m["rem"] *= 0.7
        elif tnt is not None and float(tnt) > 0:
            m["deep"] *= 0.5
        elif sonar_restless:
            sonar = True
    except (TypeError, ValueError):
        pass
    regular = irregular = False
    try:
        if breath_cv is not None:
            regular = float(breath_cv) <= 0.10
            irregular = float(breath_cv) >= 0.30
        elif resp_sd is not None:
            regular = float(resp_sd) <= 0.5
            irregular = float(resp_sd) >= 2.0
    except (TypeError, ValueError):
        pass
    if regular:
        m["rem"] *= 0.5
        m["deep"] *= 1.3
    elif irregular:
        m["deep"] *= 0.4
        m["rem"] *= 1.3
    out = apply_multipliers(p, m)
    if sonar:
        try:
            deep = float(out.get("deep", 0.0))
            rest = float(out.get("light", 0.0)) + float(out.get("rem", 0.0))
            if deep > 0 and rest > 0:
                k = 1.0 + 0.5 * deep / rest
                out = dict(out, deep=0.5 * deep, light=out.get("light", 0.0) * k,
                           rem=out.get("rem", 0.0) * k)
        except (TypeError, ValueError):
            pass
    return out


class ShareTracker:
    """The live stager's own average sleep-class probabilities tonight (raw, before any
    correction): the denominator of the label-shift correction."""

    MIN_OBS = 60          # ~30 min of sleep ticks before the night's own share is used

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.n = 0
        self.sum = {c: 0.0 for c in SLEEP_CLASSES}

    def observe(self, p: Optional[Dict[str, float]]) -> None:
        if not p:
            return
        s = sum(p.get(c, 0.0) for c in SLEEP_CLASSES)
        if s <= 0.5:          # mostly awake: not a sleep tick
            return
        self.n += 1
        for c in SLEEP_CLASSES:
            self.sum[c] += p.get(c, 0.0) / s

    def share(self) -> Optional[Dict[str, float]]:
        if self.n < self.MIN_OBS:
            return None
        return {c: self.sum[c] / self.n for c in SLEEP_CLASSES}


__all__ = ["Est", "PodStageHistory", "ShareTracker", "cycle_prior", "nowcast", "fuse",
           "prior_shift", "context_multipliers", "weak_evidence", "reconcile", "normalize",
           "WEAK_CONF_CAP", "WEAK_SOURCES", "NORM_SHARES"]
