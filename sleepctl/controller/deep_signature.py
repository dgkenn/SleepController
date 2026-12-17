"""Direct physiological signatures of deep sleep (upgrade LIGHT) and against REM (doubt REM).

DEEP. Slow-wave sleep has a textbook autonomic + respiratory picture: the body still, heart
rate at or below the settled-sleep level, vagal tone high (RMSSD / HF power up), and breathing
at its most regular of the night. The live stager calls deep in ~5% of sleep (2026-12-15),
against 13-23% adult norms. This module looks for the picture directly and lets a LIGHT label
become DEEP at a moderate confidence (``DEEP_CONF``, below every model label) when:

  * stillness is SUSTAINED -- the wrist's own counts below the burst threshold for 5 min, or the
    movement index below ``est_stage_deep_movement`` for the last ``est_stage_deep_sustain``
    ticks, and no Pod toss-and-turn -- AND
  * heart rate is at or below the settled-sleep baseline, AND
  * at least one of: RMSSD from the beat intervals in the top 40% of tonight's values (or the
    Pod's HRV >= 110% of its sleep baseline), or very regular breathing (wrist / sonar cv
    <= 0.10, or a steady Pod breathing rate),
  * and none of the evidence is from a band that is off the arm.

On a night the wrist is not measuring movement, the nightstand phone's sonar is handed in
(``sonar``, ``signals.sonar_motion``; the daemon passes it only then). It is a low-confidence
stand-in that speaks only where the movement index (the bed's own live movement) does not: a
movement it saw in the last 5 min means NOT still (also against wrist counts, which are stale
whenever the sonar is handed in), and its own 5 still minutes count as stillness only where
nothing else measured it and the same echo shows breathing.

It is deliberately stricter than the retired ``deep_corroboration`` (stillness + HR below
baseline only; on held-out BIDSleep nights 7% of its upgrades were EEG deep): it requires an
independent vagal or respiratory marker on top.

REM. REM carries irregular breathing and a variable heart rate. A REM label the stager is
unsure of (< 0.6) with a heart rate flat to within ``REM_MIN_HR_SD`` bpm over 5 min AND regular
breathing is doubted to LIGHT. (Regular breathing alone already does this in
``stage_evidence``; this adds the heart-rate side.)

Pure functions plus a small per-night RMSSD history. Every input is optional; missing inputs
mean "no evidence", never an upgrade.
"""

from __future__ import annotations

import math
import statistics
from typing import List, Optional, Tuple

from sleepctl.models import SleepStage

DEEP_CONF = 0.5
REGULAR_CV = 0.10
STEADY_RESP_SD = 0.5
REM_MIN_HR_SD = 1.0
WINDOW_S = 300.0
MIN_RMSSD_HISTORY = 6


def rmssd(rr: Optional[list], t_end: Optional[float] = None,
          window_s: float = WINDOW_S) -> Optional[float]:
    """RMSSD (ms) of beat intervals ``[(t, rr_ms), ...]`` in the trailing window, or None."""
    if not rr:
        return None
    try:
        pts = sorted((float(t), float(v)) for t, v in rr if v is not None and 300 <= float(v) <= 2000)
    except Exception:
        return None
    if not pts:
        return None
    t_end = pts[-1][0] if t_end is None else float(t_end)
    vals = [v for t, v in pts if t_end - window_s < t <= t_end]
    if len(vals) < 60:
        return None
    d = [(b - a) for a, b in zip(vals, vals[1:]) if abs(b - a) <= 250]
    if len(d) < 50:
        return None
    return math.sqrt(sum(x * x for x in d) / len(d))


def _counts_still(frame, pim: float) -> Optional[bool]:
    if getattr(frame, "activity_units", None) != "counts" or getattr(frame, "wearable_off_arm", False):
        return None
    hist = getattr(frame, "activity_history", None)
    if not hist:
        return None
    try:
        t_end = max(float(t) for t, _ in hist)
        vals = [float(v) for t, v in hist if v is not None and t_end - WINDOW_S < float(t) <= t_end]
    except Exception:
        return None
    if len(vals) < 20:
        return None
    return max(vals) < pim


def _movement_still(frame, recent, deep_movement: float, sustain: int) -> Optional[bool]:
    tail = list(recent or [])[-sustain:]
    moves = [getattr(f, "movement", None) for f in tail] + [getattr(frame, "movement", None)]
    if any(m is None for m in moves) or len(tail) < sustain:
        return None
    return all(float(m) <= deep_movement for m in moves)


def _resp_sd(frame, recent) -> Optional[float]:
    vals = [getattr(f, "respiratory_rate", None) for f in list(recent or [])[-6:]] + \
        [getattr(frame, "respiratory_rate", None)]
    vals = [float(v) for v in vals if v is not None]
    if len(vals) < 5:
        return None
    return statistics.pstdev(vals)


class DeepSignature:
    """Per-night state: tonight's RMSSD values (the 'high' threshold is the night's own)."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._rmssd: List[float] = []
        self._last_t: Optional[float] = None
        self.last: Optional[dict] = None
        self.upgrades = 0
        self.rem_doubts = 0
        self.last_applied: Optional[str] = None

    def _note_rmssd(self, frame) -> Optional[float]:
        rr = getattr(frame, "rr_history", None)
        if not rr or getattr(frame, "wearable_off_arm", False):
            return None
        val = rmssd(rr)
        try:
            t_end = max(float(t) for t, _ in rr)
        except Exception:
            t_end = None
        if val is not None and t_end is not None and (self._last_t is None or t_end - self._last_t >= 60):
            self._rmssd.append(val)
            self._rmssd = self._rmssd[-600:]
            self._last_t = t_end
        return val

    def assess(self, frame, recent, cfg, hr_base: Optional[float], hrv_base: Optional[float],
               breathing: Optional[dict], now_unix: Optional[float] = None,
               sonar: Optional[dict] = None) -> dict:
        """``{"deep": bool, "still", "hr_low", "hrv_high", "breath_regular", "rem_doubt"}``.
        ``sonar`` = the phone's sonar movement reading (only given while no wrist counts
        arrive), or None."""
        t = getattr(cfg, "tunables", cfg)
        out = {"deep": False, "rem_doubt": False}
        r = self._note_rmssd(frame)
        pim = float(getattr(t, "est_stage_actigraphy_wake_pim", 5.0))
        def _index_still():
            return _movement_still(frame, recent, float(getattr(t, "est_stage_deep_movement", 0.06)),
                                   int(getattr(t, "est_stage_deep_sustain", 4)))
        still = _counts_still(frame, pim)
        indexed = None                                # what the movement index said, if asked
        if still is None:
            still = indexed = _index_still()
        still_source = None
        if sonar and now_unix is not None:
            try:
                from sleepctl.signals import sonar_motion
                s_still = sonar_motion.still(sonar, now_unix)
                if s_still is not None and still is not None and indexed is None:
                    indexed = _index_still()
            except Exception:
                s_still = None
            # The bed's own movement index outranks the echo wherever it has an answer.
            if s_still is False and still is not False and indexed is None:
                still, still_source = False, "phone_sonar"       # it saw a movement
            elif s_still is True and still is None:
                still, still_source = True, "phone_sonar"        # nothing else measured it
        tnt = getattr(frame, "pod_tnt", None)
        if still and tnt is not None:
            try:
                still = float(tnt) <= 0
            except (TypeError, ValueError):
                pass
        hr = getattr(frame, "heart_rate", None)
        hr_low = None
        if hr is not None and hr_base is not None:
            hr_low = float(hr) <= float(hr_base)
        hrv_high = None
        if r is not None and len(self._rmssd) >= MIN_RMSSD_HISTORY:
            q = sorted(self._rmssd)
            hrv_high = r >= q[int(0.6 * (len(q) - 1))]
        elif getattr(frame, "hrv", None) is not None and hrv_base:
            hrv_high = float(frame.hrv) >= 1.1 * float(hrv_base)
        breath_regular = None
        cv = None
        if breathing:
            try:
                fresh = now_unix is None or abs(float(now_unix) - float(breathing.get("t"))) <= 180
                cv = float(breathing["cv"]) if fresh and breathing.get("cv") is not None else None
            except Exception:
                cv = None
        if cv is not None:
            breath_regular = cv <= REGULAR_CV
        else:
            sd = _resp_sd(frame, recent)
            if sd is not None:
                breath_regular = sd <= STEADY_RESP_SD
        out.update(still=still, hr_low=hr_low, hrv_high=hrv_high, breath_regular=breath_regular,
                   rmssd=None if r is None else round(r, 1))
        if still_source:
            out["still_source"] = still_source
        out["deep"] = bool(still and hr_low and (hrv_high or breath_regular))
        # REM doubt: a flat heart rate and regular breathing are not REM.
        hist = getattr(frame, "hr_history", None) or []
        try:
            t_end = max(float(x[0]) for x in hist) if hist else None
            hrs = [float(v) for ts, v in hist if v is not None and t_end - WINDOW_S < float(ts) <= t_end] \
                if t_end is not None else []
        except Exception:
            hrs = []
        hr_sd = statistics.pstdev(hrs) if len(hrs) >= 10 else None
        out["hr_sd"] = None if hr_sd is None else round(hr_sd, 2)
        out["rem_doubt"] = bool(hr_sd is not None and hr_sd < REM_MIN_HR_SD and breath_regular)
        self.last = out
        return out

    def apply(self, est: Tuple, sig: dict, unsure: float = 0.6) -> Tuple:
        """The label after the signature: LIGHT -> DEEP on a deep signature; an unsure REM ->
        LIGHT when it looks like NREM. Anything else passes through."""
        stage, conf, src = est[0], est[1], est[2]
        # ``source`` stays the estimator's name (a fixed vocabulary other code matches); what
        # this step did is recorded in ``last_applied`` and published in the stage telemetry.
        self.last_applied = None
        if stage is SleepStage.LIGHT and sig.get("deep"):
            self.upgrades += 1
            self.last_applied = "deep_signature"
            return (SleepStage.DEEP, round(min(DEEP_CONF, max(float(conf or 0.0), 0.45)), 3), src)
        if stage is SleepStage.REM and sig.get("rem_doubt") and float(conf or 0.0) < unsure:
            self.rem_doubts += 1
            self.last_applied = "rem_steady"
            return (SleepStage.LIGHT, conf, src)
        return est

    def summary(self) -> dict:
        return {"upgrades": self.upgrades, "rem_doubts": self.rem_doubts,
                "applied": self.last_applied, "last": self.last}
