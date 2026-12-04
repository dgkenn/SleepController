"""Smart wake: wake during light sleep inside a window, with heat + gentle vibration.

Wakes the user at the OPTIMAL point in the sleep cycle — a LIGHT/AWAKE stage inside the
wake window before the required time — using a warming thermal ramp PLUS a gentle vibration
alarm (audio stays OFF, so "silence" is preserved: vibration is tactile, not noise). If no
light-sleep moment occurs, it falls back to firing at the hard deadline. The Pod's native
smart alarm (``set_alarm_direct`` with ``smart_light_sleep``) is programmed for the window so
the device fires precisely during light sleep; this routine drives the complementary ramp.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sleepctl.config import AppConfig
from sleepctl.models import SensorFrame, SleepStage, ThermalIntent


@dataclass
class WakeAlarmSpec:
    """A vibration+thermal wake alarm for the runtime/daemon to program on the device."""

    time: datetime          # required wake time (deadline)
    window_min: int         # smart window before `time` to fire during light sleep
    vibration_power: int    # 0 = off; gentle default from config
    thermal_level: int      # warm wake ramp target level
    audio: bool = False     # always off (silence preserved)


class SmartWakeRoutine:
    #: The alarm spec is still offered this long after the deadline (see ``alarm_spec``).
    ALARM_LATE_GRACE_MIN = 10.0

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    def _window_min(self, window_min: Optional[float]) -> float:
        # The controller passes tonight's chosen window (set_wake_window, capped for a nap);
        # the tunable is only the default. Reading the tunable alone programmed the Pod's
        # native alarm with a 30-minute window on a night the user picked 15 or 45.
        return float(window_min if window_min is not None else self.cfg.tunables.wake_window_min)

    def in_window(self, now: datetime, required_wake_time: Optional[datetime],
                  window_min: Optional[float] = None) -> bool:
        if required_wake_time is None:
            return False
        window = timedelta(minutes=self._window_min(window_min))
        return (required_wake_time - window) <= now <= required_wake_time

    def alarm_spec(
        self, now: datetime, required_wake_time: Optional[datetime],
        window_min: Optional[float] = None, vibration_power: Optional[int] = None,
    ) -> Optional[WakeAlarmSpec]:
        """Program a vibration+thermal smart alarm once the wake window is reached.

        ``vibration_power``: the armed wake's own strength (0 = never a buzz: the usual-wake
        guess, a vibration-off app alarm, a dashboard wake at 0). Only when the caller does not
        know it does the tunable default apply -- a "warm-up only" wake used to get the
        tunable's 50 written into the Pod's deadline alarm and buzzed anyway."""
        t = self.cfg.tunables
        if required_wake_time is None:
            return None
        # Still offered for a few minutes past the deadline: a restart just after it starts
        # with nothing written, and free-sleep's alarm lives only in the process (it fires a
        # late alarm within its grace). The cloud client never writes a passed deadline.
        late = timedelta(minutes=self.ALARM_LATE_GRACE_MIN)
        if not (self.in_window(now, required_wake_time, window_min)
                or required_wake_time < now <= required_wake_time + late):
            return None
        if not t.wake_vibration_enabled:
            power = 0
        elif vibration_power is not None:
            try:
                power = max(0, min(100, int(vibration_power)))
            except (TypeError, ValueError):
                power = t.wake_vibration_power
        else:
            power = t.wake_vibration_power
        return WakeAlarmSpec(
            time=required_wake_time,
            window_min=int(round(self._window_min(window_min))),
            vibration_power=power,
            thermal_level=t.level_max,  # warm; thermal.to_level clamps the actual ramp
        )

    def step(
        self,
        frame: SensorFrame,
        now: datetime,
        required_wake_time: Optional[datetime],
    ) -> tuple[ThermalIntent, bool]:
        """Return (thermal_intent, should_wake)."""
        if required_wake_time is None:
            return ThermalIntent.WAKE_RAMP, False

        # Hard deadline: wake regardless of stage.
        if now >= required_wake_time:
            return ThermalIntent.WAKE_RAMP, True

        # Inside the window: wake on a favorable (light/awake) stage.
        if self.in_window(now, required_wake_time):
            if frame.stage in (SleepStage.LIGHT, SleepStage.AWAKE):
                return ThermalIntent.WAKE_RAMP, True
            # Deep/REM: keep ramping gently but wait for a lighter stage.
            return ThermalIntent.WAKE_RAMP, False

        return ThermalIntent.WAKE_RAMP, False
