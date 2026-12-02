"""Real-time wearable fusion — the GUARANTEED zero-device-risk path to fast physiology.

The Eight Sleep cloud floor is ~60s for vitals (even a rooted Pod only derives HR/HRV per
minute). A separate sensor — a BLE chest strap / wrist HR + accelerometer, or a bedside
non-contact radar — gives **sub-second movement and faster HR** with ZERO risk to the Pod
(it is a different device; the Pod is never touched or modified).

``FusedPodSensorSource`` wraps the existing Pod source and OVERLAYS a fresher wearable sample
(HR / movement / HRV) onto the frame the controller already consumes — so the precursor /
wake-risk detectors see fast movement and HR with no controller changes. When the wearable is
absent or its sample is stale, it transparently falls back to the Pod frame.

Movement is the highest-value fast signal for awakening pre-emption (it is the immediate
arousal precursor the 60s cloud bins away). The live BLE reader is the Polar Verity
forwarder (``scripts/verity_forwarder.py`` + ``adapters/polar_pmd.py``); the simulated source
backs the tests.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sleepctl.adapters.base import PodSensorSource
from sleepctl.models import NightSummary, SensorFrame


@dataclass
class WearableSample:
    """One fast sample from a separate (non-Pod) sensor."""

    timestamp: datetime
    heart_rate: Optional[float] = None
    hrv: Optional[float] = None
    movement: Optional[float] = None      # 0..1 restlessness/motion index (sub-second source)
    respiratory_rate: Optional[float] = None   # breaths/min (RSA-derived; None when unmeasurable)
    respiratory_rate_conf: Optional[float] = None   # 0..1 confidence of the fused breathing rate
    respiratory_rate_source: Optional[str] = None   # "rsa" | "acc" | "rsa+acc" | "...(disagree)"
    age_seconds: Optional[float] = None    # freshness of this sample
    hr_source: Optional[str] = None        # which sensor supplied heart_rate


class RealtimeWearableSource(ABC):
    """A separate fast sensor (BLE strap / bedside radar). Distinct from the daytime-context
    ``WearableSource`` in base.py — this one streams live samples for fusion."""

    @abstractmethod
    def read_sample(self) -> Optional[WearableSample]:
        """Return the freshest wearable sample, or None if unavailable."""


class SimulatedWearableSource(RealtimeWearableSource):
    """Scripted source for tests/demo. ``samples`` is consumed one per read; a single
    ``fixed`` sample is returned every read when no script is given."""

    def __init__(self, samples=None, fixed: Optional[WearableSample] = None) -> None:
        self._samples = list(samples or [])
        self._fixed = fixed

    def read_sample(self) -> Optional[WearableSample]:
        if self._samples:
            return self._samples.pop(0)
        return self._fixed


RESP_MIN_CONF_FOR_FRAME = 0.5


def fuse_sample(frame: SensorFrame, sample, max_age_s: float = 30.0) -> bool:
    """Overlay a fresh wearable ``sample`` onto ``frame`` in place (HR / movement / HRV +
    freshness). Returns True if the overlay happened. Shared by ``FusedPodSensorSource`` and the
    live daemon so both fuse identically. Unknown/stale sample -> no change, returns False."""
    if sample is None:
        return False
    age = getattr(sample, "age_seconds", None)
    if age is None or age > max_age_s:  # only trust a sample we know is fresh enough
        return False
    if sample.heart_rate is not None:
        frame.heart_rate = sample.heart_rate
        frame.hr_source = getattr(sample, "hr_source", None)
    if sample.movement is not None:
        frame.movement = sample.movement
    if sample.hrv is not None:
        frame.hrv = sample.hrv
    # Only overlay respiration when the wearable actually measured it -- a None must never
    # clobber a real Pod reading on an account where that channel does work.
    if getattr(sample, "respiratory_rate", None) is not None:
        conf = getattr(sample, "respiratory_rate_conf", None)
        # A contested breathing rate (the two estimators disagree) is withheld from the frame:
        # the onset detector BREAKS its run on breathing irregularity and the arousal grader
        # scores it, so a wrong rate does harm where a missing one only loses a signal.
        if conf is None or conf >= RESP_MIN_CONF_FOR_FRAME:
            frame.respiratory_rate = sample.respiratory_rate
        frame.respiratory_rate_conf = conf
        frame.respiratory_rate_source = getattr(sample, "respiratory_rate_source", None)
    prior = frame.data_age_seconds
    frame.data_age_seconds = age if prior is None else min(prior, age)
    return True


class FusedPodSensorSource(PodSensorSource):
    """Drop-in ``PodSensorSource`` that overlays a fresher wearable sample onto the Pod frame.

    Zero device risk: the wearable is a separate device and the Pod source is untouched. The
    controller consumes this exactly like the bare Pod source — fusion is invisible upstream.
    """

    def __init__(self, pod: PodSensorSource, wearable: RealtimeWearableSource,
                 max_sample_age_s: float = 30.0) -> None:
        self.pod = pod
        self.wearable = wearable
        self.max_sample_age_s = max_sample_age_s
        self.last_fused = False  # whether the most recent frame used wearable data

    def read_frame(self) -> SensorFrame:
        frame = self.pod.read_frame()
        try:
            sample = self.wearable.read_sample()
        except Exception:
            sample = None
        self.last_fused = fuse_sample(frame, sample, self.max_sample_age_s)
        return frame

    # Non-frame reads delegate to the wrapped Pod source (it owns night summaries + caps).
    def fetch_night_summary(self, date: str) -> NightSummary:
        return self.pod.fetch_night_summary(date)

    def capabilities(self) -> dict:
        caps = dict(self.pod.capabilities() or {})
        caps["wearable_fusion"] = True
        caps["wearable_max_sample_age_s"] = self.max_sample_age_s
        return caps
