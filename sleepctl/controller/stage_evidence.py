"""Phone and Watch evidence on the live sleep stage, applied right after the stager.

The stagers read heart rate (and, in the fallback, beat intervals and wrist counts). Cheap,
reliable signals from the phone and the Watch said nothing about the label until now
(2026-12-15 audit):

* the nightstand phone picked up, or someone talking -> **awake**, whatever heart rate says;
* snoring (and no pickup / talking) -> **asleep**: an uncertain "awake" becomes light sleep;
* breathing from wrist motion or the phone's sonar (``recent_breathing``): very regular
  breathing while still is NREM, so an uncertain "awake" becomes light sleep and an uncertain
  REM is doubted; irregular breathing argues against deep sleep;
* snoring doubts an unsure REM (snoring runs belong to NREM);
* a cough or noise spike (2 min) or a wrist-detected position change (5 min) doubts an unsure
  DEEP. None of these makes AWAKE: wake detection is exactly as sensitive as before;
* a body movement the phone's sonar saw in the last 2 min (``sonar_movement``, handed in only
  while no wrist counts arrive; ``signals.sonar_motion``) doubts an unsure DEEP the same way.
  It never makes AWAKE either.

Each adjustment appends its reason to the stage source ("openvitals+snore"), so the nightly
cross-check against Apple / Eight Sleep / AutoSleep can measure whether it helps. Pure: no I/O.
"""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional, Tuple

from sleepctl.models import SleepStage

#: Seconds an event counts for.
AWAKE_EVENT_S = 120.0
SNORE_S = 180.0
DISTURB_S = 120.0
TURN_S = 300.0
#: Breathing regularity (coefficient of variation of breath intervals).
REGULAR_CV = 0.10
IRREGULAR_CV = 0.30
#: Only labels the stager is unsure of are overruled by breathing / snoring.
UNSURE = 0.6
BREATH_MAX_AGE_S = 180.0

Estimate = Tuple[SleepStage, float, str]


def _recent(events: Iterable[dict], now: datetime, kinds, seconds: float) -> bool:
    for e in events or []:
        try:
            if e.get("kind") not in kinds:
                continue
            dt = (now - e["ts"]).total_seconds()
        except Exception:
            continue
        if -30.0 <= dt <= seconds:
            return True
    return False


def _sonar_restless(sonar_movement: Optional[dict], now: datetime) -> bool:
    if not sonar_movement:
        return False
    try:
        from sleepctl.signals import sonar_motion
        return sonar_motion.restless(sonar_movement, now.timestamp()) is True
    except Exception:
        return False


def adjust(est: Estimate, events: Iterable[dict], breathing: Optional[dict],
           now: datetime, sonar_movement: Optional[dict] = None) -> Estimate:
    """``est`` = (stage, confidence, source); ``events`` = night events (naive local ``ts``,
    ``kind``); ``breathing`` = ``{"rate_bpm", "cv", "t"}`` (unix) or None; ``sonar_movement`` =
    the phone's sonar movement reading (``biosignals.recent_sonar_movement``) or None."""
    stage, conf, src = est
    conf = float(conf or 0.0)
    events = list(events or [])
    if _recent(events, now, ("pickup", "speech"), AWAKE_EVENT_S):
        if stage is not SleepStage.AWAKE:
            return SleepStage.AWAKE, max(conf, 0.85), f"{src}+phone_awake"
        return stage, max(conf, 0.85), src
    snoring = _recent(events, now, ("snore",), SNORE_S)
    if snoring:
        if stage is SleepStage.AWAKE and conf < UNSURE + 0.2:
            return SleepStage.LIGHT, 0.6, f"{src}+snore"
        if stage is not SleepStage.AWAKE:
            conf = min(0.95, conf + 0.05)
    if snoring and stage is SleepStage.REM and conf < UNSURE:
        # Snoring belongs to NREM (N2/N3) far more than to REM, where the airway muscles are
        # atonic but the snore is usually broken into apneas, not a run.
        return SleepStage.LIGHT, conf, f"{src}+snore"
    # A cough, a noise spike or a change of position in the last couple of minutes is not
    # slow-wave sleep: an unsure DEEP becomes light. (No AWAKE from these: wake detection
    # stays exactly as sensitive as it was.)
    if stage is SleepStage.DEEP and conf < UNSURE + 0.1 and (
            _recent(events, now, ("cough", "noise_spike"), DISTURB_S)
            # position changes are derived from the wrist every 5 min, so they land late
            or _recent(events, now, ("turn",), TURN_S)):
        return SleepStage.LIGHT, conf, f"{src}+disturbance"
    # The same for a body movement in the phone's sonar echo (a night without wrist counts).
    if stage is SleepStage.DEEP and conf < UNSURE + 0.1 and _sonar_restless(sonar_movement, now):
        return SleepStage.LIGHT, conf, f"{src}+sonar_movement"
    cv = None
    if breathing:
        try:
            fresh = abs(now.timestamp() - float(breathing.get("t"))) <= BREATH_MAX_AGE_S
            cv = float(breathing["cv"]) if fresh and breathing.get("cv") is not None else None
        except Exception:
            cv = None
    if cv is not None:
        if cv <= REGULAR_CV and stage is SleepStage.AWAKE and conf < UNSURE:
            return SleepStage.LIGHT, 0.55, f"{src}+breathing_regular"
        if cv <= REGULAR_CV and stage is SleepStage.REM and conf < UNSURE:
            return SleepStage.LIGHT, conf, f"{src}+breathing_regular"
        if cv >= IRREGULAR_CV and stage is SleepStage.DEEP and conf < UNSURE + 0.1:
            return SleepStage.LIGHT, conf, f"{src}+breathing_irregular"
    return stage, conf, src
