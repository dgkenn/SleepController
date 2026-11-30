"""The Pod's raw sensor stream, processed in real time on the controller computer.

A jailbroken Pod 3+ (free-sleep) keeps the sensor stream Eight Sleep's cloud would have uploaded:
``scripts/pod_raw_forwarder.py`` runs on the Pod, reads it (the Pod's local NATS ``raw.*``
subjects on current firmware, else the ``/persistent/*.RAW`` files) and posts one batch a second
to ``POST /api/pod/raw``. This turns those records into what the controller uses:

``piezo-dual``  two piezo channels per side at ``freq`` Hz (500 on a Pod 3): the
                ballistocardiogram. Here -> second-by-second MOVEMENT (the arousal precursor the
                per-minute vitals average away) and an experimental beat-to-beat heart rate/HRV
                from :class:`~sleepctl.adapters.bcg.BCGProcessor`. free-sleep's own per-minute
                vitals stay the heart-rate source of record until these are validated.
``bedTemp``     the cover's surface temperature per side (out/centre/in zones): the closed-loop
                feedback signal, available all the time instead of only inside a cloud session.
``frzTemp``     water temperature per side, ambient (room) and heatsink.
``capSense``    capacitance per side (presence); kept as the raw level, free-sleep decides presence.

Units: temperatures arrive as integers in hundredths of a degree C in free-sleep's decoded
samples (ambient ``2168`` = 21.68 C); this is inferred from those samples, not documented by
Eight Sleep, so values outside a plausible range are dropped rather than trusted.
"""

from __future__ import annotations

import math
import statistics
import time
from collections import deque
from typing import Optional

from sleepctl.adapters.bcg import BCGProcessor

TARGET_FS = 100.0                  # piezo is decimated to this before beat detection
MOVE_BASELINE_S = 300              # seconds of per-second RMS forming the "still" baseline


def _c_hundredths_to_f(v) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    c = x / 100.0 if abs(x) > 200 else x          # hundredths of a degree, or already degrees
    if not (-5.0 <= c <= 50.0):
        return None
    return round(c * 9.0 / 5.0 + 32.0, 2)


def _decimate(samples, factor: int):
    if factor <= 1:
        return [float(s) for s in samples]
    out = []
    for i in range(0, len(samples) - factor + 1, factor):
        chunk = samples[i:i + factor]
        out.append(sum(float(s) for s in chunk) / factor)
    return out


def _rms_highpass(x) -> Optional[float]:
    """RMS of first differences: insensitive to the channel's large DC offset and slow drift."""
    if len(x) < 3:
        return None
    d = [x[i] - x[i - 1] for i in range(1, len(x))]
    return math.sqrt(sum(v * v for v in d) / len(d))


class PodRawProcessor:
    """Per-side rolling state from the raw records; :meth:`state` is the latest summary."""

    def __init__(self, side: str = "right") -> None:
        self.side = side
        self.bcg = BCGProcessor(fs=TARGET_FS, window_s=30.0)
        self._rms = deque(maxlen=MOVE_BASELINE_S)
        self._st: dict = {}
        self._t: Optional[float] = None
        self.counts: dict = {}

    def ingest(self, records, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else now
        for r in records or []:
            if not isinstance(r, dict):
                continue
            kind = r.get("type")
            self.counts[kind] = self.counts.get(kind, 0) + 1
            if kind == "piezo-dual":
                self._piezo(r)
            elif kind == "bedTemp":
                side = r.get(self.side) or {}
                zones = [_c_hundredths_to_f(side.get(k)) for k in ("out", "cen", "in")]
                zones = [z for z in zones if z is not None]
                if zones:
                    self._st["bed_temp_f"] = round(sum(zones) / len(zones), 2)
                amb = _c_hundredths_to_f(r.get("amb"))
                if amb is not None:
                    self._st["ambient_f"] = amb
            elif kind == "frzTemp":
                w = _c_hundredths_to_f(r.get(self.side))
                if w is not None:
                    self._st["water_f"] = w
                amb = _c_hundredths_to_f(r.get("amb"))
                if amb is not None and "ambient_f" not in self._st:
                    self._st["ambient_f"] = amb
            elif kind in ("capSense", "capSense2"):
                side = r.get(self.side) or {}
                vals = [side.get(k) for k in ("out", "cen", "in")]
                vals = [float(v) for v in vals if isinstance(v, (int, float)) and math.isfinite(v)]
                if vals:
                    self._st["cap_level"] = round(sum(vals) / len(vals), 1)
            self._t = now
        return self.state(now)

    def _piezo(self, r: dict) -> None:
        ch = r.get(f"{self.side}1")
        if not isinstance(ch, list) or not ch:
            return
        try:
            fs = float(r.get("freq") or 500.0)
        except (TypeError, ValueError):
            fs = 500.0
        factor = max(1, int(round(fs / TARGET_FS)))
        x = [v for v in _decimate(ch, factor) if math.isfinite(v)]
        if not x:
            return
        rms = _rms_highpass(x)
        if rms is not None:
            self._rms.append(rms)
            base = statistics.median(self._rms) if len(self._rms) >= 30 else None
            if base and base > 0:
                # 0 = as still as this side's usual; 1 = four times its usual level or more
                self._st["movement"] = round(max(0.0, min(1.0, (rms / base - 1.0) / 3.0)), 3)
        self.bcg.ingest(x)
        v = self.bcg.vitals()
        if v:
            self._st["hr_bcg"] = v.get("hr")
            self._st["hrv_bcg"] = v.get("hrv")

    def state(self, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else now
        out = dict(self._st)
        out["age_s"] = round(now - self._t, 1) if self._t is not None else None
        out["side"] = self.side
        return out


__all__ = ["PodRawProcessor"]
