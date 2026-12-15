"""Independent ballistocardiogram (BCG) sensor — the ZERO-DEVICE-RISK path to the raw signal.

The Pod's own piezo waveform can't be reached without rooting (TLS upload / local Frank socket
both need root). But the *same physiology* — the ballistocardiogram (heartbeat + respiration +
movement imparted to the bed) — can be captured by our OWN sensor that never touches the Pod, so
it cannot ruin it. A cheap option (load cells under the bed legs, a piezo strip, an accelerometer
on the mattress, or a non-contact radar) streams a high-rate signal; this processes it into the
beat-to-beat HR / HRV and the SUB-SECOND movement the 60s cloud bins away, then fuses it onto the
Pod frame via the existing ``FusedPodSensorSource`` hook — controller unchanged.

This is the software path: it makes any high-rate bed sensor plug in. Validated on a synthetic
BCG (recovers HR, computes HRV, flags movement bursts); a real sensor feeds ``BCGProcessor.ingest``.
"""

from __future__ import annotations

import math
from collections import deque
from datetime import datetime
from typing import List, Optional

from sleepctl.adapters.wearable import RealtimeWearableSource, WearableSample
from sleepctl.recon.frame_decoder import detrend, find_beats, heart_rate_from_beats, movement_index


class BCGProcessor:
    """Rolling-window processor for a raw bed BCG/piezo/accelerometer stream."""

    def __init__(self, fs: float = 100.0, window_s: float = 30.0, move_scale: float = 0.5) -> None:
        self.fs = float(fs)
        self.move_scale = move_scale          # RMS that maps to movement≈1.0 (sensor-specific)
        self._buf: deque = deque(maxlen=int(fs * window_s))

    def ingest(self, samples) -> None:
        """Append raw samples (a chunk from the sensor, in native units)."""
        self._buf.extend(float(s) for s in samples)

    def vitals(self) -> Optional[dict]:
        """Beat-to-beat HR (bpm), HRV (RMSSD, ms), and a 0..1 movement index, or None if the
        window is too short / too noisy to trust.

        ``detrend(x, fs)`` and beat-detection are each run ONCE here and reused across the HR/
        HRV/movement helpers (previously ``find_beats`` detrended, ``heart_rate_from_bcg``
        detrended + re-ran beat detection again, and ``movement_index`` detrended a third time --
        3x the work for the same input, on every /bcg/ingest call)."""
        x = list(self._buf)
        if len(x) < int(self.fs * 5):         # need >=5 s to estimate a rate
            return None
        detrended = detrend(x, self.fs)
        beats = find_beats(x, self.fs, detrended=detrended)
        hr = heart_rate_from_beats(beats, self.fs)
        rms = movement_index(x, self.fs, detrended=detrended)
        movement = max(0.0, min(1.0, rms / self.move_scale)) if self.move_scale else 0.0
        hrv = self._rmssd_ms(beats)
        return {"hr": round(hr, 1) if hr else None, "hrv": hrv,
                "movement": round(movement, 3), "n_beats": len(beats)}

    def _rmssd_ms(self, beats: List[int]) -> Optional[float]:
        if len(beats) < 4:
            return None
        ibis = [(beats[i] - beats[i - 1]) / self.fs for i in range(1, len(beats))]  # seconds
        diffs = [ibis[i] - ibis[i - 1] for i in range(1, len(ibis))]
        if not diffs:
            return None
        return round(1000.0 * math.sqrt(sum(d * d for d in diffs) / len(diffs)), 1)


class BCGWearableSource(RealtimeWearableSource):
    """Adapts a ``BCGProcessor`` to the wearable-fusion interface so an independent bed sensor's
    fast HR/HRV/movement overlays the Pod frame (``FusedPodSensorSource`` / the live daemon).
    Zero device risk — it's a separate sensor; the Pod is never touched."""

    def __init__(self, processor: BCGProcessor) -> None:
        self.processor = processor

    def read_sample(self) -> Optional[WearableSample]:
        v = self.processor.vitals()
        if v is None or v["hr"] is None:
            return None
        return WearableSample(timestamp=datetime.now(), heart_rate=v["hr"], hrv=v["hrv"],
                              movement=v["movement"], age_seconds=0.0)


def accel_magnitude(ax, ay, az) -> List[float]:
    """Collapse a 3-axis accelerometer batch (e.g. an iPhone on the mattress, in g) to a 1-D
    signal for the BCG processor. The magnitude keeps motion from any orientation; the
    processor's detrend removes the ~1 g gravity baseline, leaving heartbeat + movement."""
    out = []
    for x, y, z in zip(ax, ay, az):
        try:
            out.append(math.sqrt(float(x) ** 2 + float(y) ** 2 + float(z) ** 2))
        except (TypeError, ValueError):
            continue
    return out


class BridgeWearableSource(RealtimeWearableSource):
    """Reads the fast-sensor sample the API wrote to the bridge and fuses it into the daemon with
    no direct coupling. MERGES two independent channels per-field (see ``bridge.read_fused_sensor``):
    the iPhone accelerometer's ``movement`` (``live_sensor``) and a dedicated BLE HR sensor's
    authoritative ``hr``/``hrv`` (``live_cardiac`` — e.g. a Polar Verity Sense). Each field is
    gated by its own freshness, so a lone phone, a lone strap, or both together all work."""

    def __init__(self, repo, max_age_s: float = 75.0) -> None:     # wearable.WEARABLE_MAX_AGE_S
        self.repo = repo
        self.max_age_s = max_age_s

    def read_sample(self) -> Optional[WearableSample]:
        try:
            from app import bridge
            s = bridge.read_fused_sensor(
                self.repo.conn, cardiac_max_age_s=self.max_age_s,
                movement_max_age_s=self.max_age_s, phone_hr_max_age_s=self.max_age_s)
        except Exception:
            return None
        if not s:
            return None
        # ``read_fused_sensor`` already dropped stale fields; carry the FRESHEST surviving age so
        # ``fuse_sample`` overlays (and stamps frame freshness from) real data.
        ages = [a for a in (s.get("hr_age_seconds"), s.get("hrv_age_seconds"),
                            s.get("movement_age_seconds")) if a is not None]
        if not ages:
            return None
        return WearableSample(timestamp=datetime.now(), heart_rate=s.get("hr"),
                              hrv=s.get("hrv"), movement=s.get("movement"),
                              respiratory_rate=s.get("respiratory_rate"),
                              respiratory_rate_conf=s.get("respiratory_rate_conf"),
                              respiratory_rate_source=s.get("respiratory_rate_source"),
                              age_seconds=min(ages), hr_source=s.get("hr_source"))

    def read_history(self, minutes: float = 45.0) -> dict:
        """DENSE trailing {"hr": [(t_s, bpm)], "activity": [(t_s, movement)]} from the ingest
        history, for the wearable sleep-stager (the per-tick frame is only ~1 sample/minute, which
        washes out the short-timescale HR variability staging depends on). Best-effort: returns
        empty series on any failure so the caller falls back to the frame buffer."""
        try:
            from app import bridge
            d = bridge.sensor_history_series(self.repo.conn, minutes=minutes)
            try:
                # Beat intervals for per-epoch HRV (autonomic rescoring): the last 10 minutes.
                d["rr"] = bridge.recent_rr_intervals(self.repo.conn, minutes=10.0)
            except Exception:
                d["rr"] = []
            return d
        except Exception:
            # Same SHAPE as bridge.sensor_history_series' own failure path -- callers read
            # ``activity_units`` to decide whether an absolute motion threshold is meaningful,
            # and a missing key vs an explicit None is an easy place for that to go wrong.
            return {"hr": [], "activity": [], "activity_units": None, "excluded": 0}


def synthesize_bcg(fs: float = 100.0, secs: float = 20.0, bpm: float = 60.0,
                   move_window=None) -> List[float]:
    """Fabricate a plausible BCG for tests/demo: peaky heartbeat + slow respiration + optional
    gross-movement burst over ``move_window`` = (start_s, end_s)."""
    f_beat = bpm / 60.0
    out: List[float] = []
    n = int(fs * secs)
    for i in range(n):
        t = i / fs
        beat = math.sin(2 * math.pi * f_beat * t) ** 7          # sharp heartbeat ballistic
        resp = 0.2 * math.sin(2 * math.pi * 0.25 * t)            # ~15 breaths/min
        noise = 0.02 * math.sin(2 * math.pi * 31 * t)
        s = beat + resp + noise
        if move_window and move_window[0] <= t <= move_window[1]:
            s += 3.0 * math.sin(2 * math.pi * 7 * t)             # large gross-motion artifact
        out.append(s)
    return out
