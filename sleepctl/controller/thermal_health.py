"""Thermal-response health check — is the bed ACTUALLY heating/cooling?

Lesson learned live (Pod 2 Pro, cover bypassed into a bucket): the cover-side ``bed_temp_f``
is NOT a usable measure of whether the thermoelectric unit is working. In a hot room it
tracked ambient air — it *rose* while the bed was commanded to MAX COOL. Pure artifact.

The trustworthy signal is the Hub's own water-temp-derived **device level**
(``currentDeviceLevel`` / ``heating_level``, on the -100..100 scale). When the element is
working it ramps toward the commanded ``target_level`` (verified: ~5 levels/min cooling, all
the way to +100 on heat); when it is not (low water, cover disengaged, hardware fault) it
sits flat despite the command. This monitor watches that relationship and reports health,
deliberately ignoring ``bed_temp_f``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional


@dataclass
class ThermalHealth:
    state: str            # "ok" | "ramping" | "stalled" | "unknown"
    responding: bool      # bed is tracking the command (or already at setpoint)
    reason: str
    device_level: Optional[int] = None
    target_level: Optional[int] = None
    gap: Optional[int] = None  # target - device

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "responding": self.responding,
            "reason": self.reason,
            "device_level": self.device_level,
            "target_level": self.target_level,
            "gap": self.gap,
        }


class ThermalResponseMonitor:
    """Records (target_level, device_level) over time and judges whether the bed responds."""

    def __init__(self, cfg) -> None:
        t = cfg.tunables
        self.at_target_margin = t.thermal_at_target_margin
        self.window_min = t.thermal_response_window_min
        self.min_progress = t.thermal_min_progress_levels
        # Measured device-level ramp rates from the in-bed self-test (levels/min, positive
        # magnitudes). When set, the stall test expects progress proportional to YOUR bed's
        # real speed instead of a flat floor — sharper true-stall detection, fewer false alarms
        # on a legitimately slow bed.
        self._cool_rate: Optional[float] = None
        self._heat_rate: Optional[float] = None
        # keep enough history to cover the window at a ~1-2 min cadence
        self._samples: deque[tuple[datetime, int, int]] = deque(maxlen=240)

    def set_measured_rates(self, cool_levels_per_min, heat_levels_per_min) -> None:
        """Feed the self-test's measured ramp rates (levels/min). Cool is stored as a positive
        magnitude; either may be None."""
        self._cool_rate = abs(cool_levels_per_min) if cool_levels_per_min else None
        self._heat_rate = abs(heat_levels_per_min) if heat_levels_per_min else None

    def record(self, now: datetime, target_level, device_level) -> None:
        if target_level is None or device_level is None:
            return
        self._samples.append((now, int(target_level), int(device_level)))

    def status(self, now: Optional[datetime] = None) -> ThermalHealth:
        if not self._samples:
            return ThermalHealth("unknown", True, "no device-level samples yet")
        last_ts, target, device = self._samples[-1]
        now = now or last_ts
        gap = target - device

        # Within margin of the setpoint: the bed is where it was told to be — healthy, and
        # there's no active command to verify.
        if abs(gap) <= self.at_target_margin:
            return ThermalHealth("ok", True, "at setpoint", device, target, gap)

        # Actively commanded away from the current level: did the device level make real
        # progress toward the target over the response window?
        #
        # The window must be trimmed to samples recorded under THIS target, not just this time
        # range. A settle/precool/induction command replacing an older, easier target is a
        # RESET of what "progress" means -- comparing the new target against device movement
        # that happened while chasing the old one is comparing against the wrong reference
        # point entirely. Observed live 2026-08-24: five separate false "moved the WRONG WAY"
        # verdicts overnight, each one immediately after a fresh, colder target replaced an
        # older one the bed had been correctly (if slowly) approaching -- the bed had drifted a
        # few levels toward the OLD setpoint between commands, which reads as "away" from the
        # NEW one purely because the reference sample predates the command that set it. Each
        # false alarm cleared within one window once enough post-change samples accumulated,
        # which is the signature of a stale reference, not a real fault.
        same_target = []
        for s in reversed(self._samples):
            if s[1] != target:
                break
            same_target.append(s)
        same_target.reverse()
        cutoff = now - timedelta(minutes=self.window_min)
        window = [s for s in same_target if s[0] >= cutoff]
        if len(window) < 2 or (window[-1][0] - window[0][0]).total_seconds() < self.window_min * 30:
            return ThermalHealth("unknown", True, "not enough history in window",
                                 device, target, gap)

        first_dev = window[0][2]
        # progress = movement of the device level in the commanded direction: toward the target
        # from where the window STARTED. Judged from the current gap, a colder bed that warmed up
        # to its target and a little past it read as "commanded to cool, moved the wrong way"
        # (2026-12-23: -39 -> -11, target -20).
        start_gap = target - first_dev
        if abs(start_gap) > self.at_target_margin:
            gap_to_close = start_gap
        else:
            gap_to_close = gap                  # it started there: any move now is a drift
        progress = (device - first_dev) if gap_to_close > 0 else (first_dev - device)

        # Expected progress from the MEASURED rate (if calibrated): rate * elapsed window,
        # capped by the remaining gap, and we only demand a fraction of it. This raises the bar
        # for a fast-measured bed (catches a real stall) and lowers it for a slow one (avoids a
        # false alarm), while never dropping below the static floor.
        elapsed_min = (window[-1][0] - window[0][0]).total_seconds() / 60.0
        rate = self._heat_rate if gap_to_close > 0 else self._cool_rate
        threshold = self.min_progress
        expected = None
        if rate:
            expected = min(abs(gap_to_close), rate * elapsed_min)
            threshold = max(self.min_progress, 0.3 * expected)

        verb = "warming" if gap_to_close > 0 else "cooling"
        if progress >= threshold:
            return ThermalHealth("ramping", True,
                                 f"{verb}: device level {first_dev} -> {device} toward {target}",
                                 device, target, gap)

        # SLOW IS NOT STALLED. Any movement in the commanded direction proves the loop works --
        # the pump runs, the water moves, the cover is connected -- so reporting it as a stall and
        # advising a Hub power-cycle and a hose inspection sends the user to fix hardware that is
        # demonstrably fine. Observed 2026-08-05 23:18: the device was cooling -49 -> -52 while
        # actively commanded to -82, and the battery still failed with "not responding".
        #
        # ``min_progress`` is a static 5-levels floor that only becomes rate-aware once the on-bed
        # self-test has measured THIS bed (``expected`` above). Until that calibration exists, a
        # bed that simply ramps slower than the guess is indistinguishable from a broken one --
        # so the honest report is "slower than expected", not a hardware fault.
        expect_txt = f"; expected ~{expected:.0f}" if expected is not None else ""
        if progress > 0:
            return ThermalHealth("ramping", True,
                                 f"{verb} slower than expected: device level {first_dev} -> "
                                 f"{device} toward {target} over {self.window_min} min"
                                 f"{expect_txt} — run the on-bed self-test to calibrate this "
                                 f"bed's real rate",
                                 device, target, gap)

        # Moving AWAY from the commanded level is a different failure from sitting still, and it
        # deserves a different message -- but NOT a confident cause. It was tempting to blame the
        # account's un-disableable Eight Sleep schedule; checking the telemetry showed that
        # schedule mirroring our target exactly all night (-72/-72, -81/-81), i.e. honoring the
        # override rather than fighting it. Naming it here would have sent the user to change a
        # setting that was not the problem.
        #
        # Report the OBSERVATION precisely and list the candidates in likelihood order. Hoses and
        # water level explain a bed that sits still; they do not explain one that reverses.
        if progress < 0:
            return ThermalHealth("stalled", False,
                                 f"commanded to {'warm' if gap_to_close > 0 else 'cool'} "
                                 f"but device level moved the WRONG WAY ({first_dev} -> {device}, target {target}) "
                                 f"— the loop runs but is not following us: check whether the "
                                 f"side is powered on, whether commands are reaching the device, "
                                 f"and whether a schedule/Autopilot holds a different setpoint",
                                 device, target, gap)

        return ThermalHealth("stalled", False,
                             f"commanded to {'warm' if gap_to_close > 0 else 'cool'} but device level did "
                             f"not move at all ({first_dev} -> {device} over "
                             f"{self.window_min} min{expect_txt}) — check water level, cover "
                             f"connection, or hardware",
                             device, target, gap)
