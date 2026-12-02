"""Tonight's ideal sleep architecture, anchored to SLEEP ONSET and truncated by the ALARM.

The question this answers: "I fell asleep at T_onset and my alarm is at T_wake -- what should
the night look like, minute by minute?" Three facts from the sleep literature shape the answer
(see docs/IDEAL_NIGHT.md for the sources):

1. Slow-wave (deep) sleep is HOMEOSTATIC. It is paid out at a rate set by how long you were
   awake, fastest in the first cycle and decaying across the night (Process S, Borbely 1982;
   Dijk 1990). It depends on time since onset, not on when the alarm will ring. A short night
   keeps almost all of its deep sleep.
2. REM is back-loaded and CIRCADIAN. The first REM period arrives about 70-100 min after onset,
   and REM periods lengthen across the night (Carskadon & Dement). An early alarm therefore cuts
   REM (and late light sleep) almost exclusively.
3. Cycles last about 90 min (70-120 between and within people), so the alarm decides how many
   complete cycles fit.

So the template is a function of minutes since onset, scaled to a FULL night (your sleep need),
and the alarm only decides where it stops. The previous trajectory stretched the curve over
whatever the night's length was estimated to be. When the plan ran at 18:00 (the alarm was
adopted from the app then), that estimate was about 13 hours, which put the "ideal" deep curve
far above physiology for a 7-hour night.

Pure functions, no I/O.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

#: First N3 usually appears 10-20 min after sleep onset.
DEEP_LATENCY_MIN = 15.0
#: Decay constant of the slow-wave payout. With a 15-min latency this puts about 75% of a full
#: night's deep sleep in the first 160 min (the first third) and about 80% in the first two
#: cycles, the textbook front-loading.
DEEP_TAU_MIN = 110.0
#: First REM period at the end of cycle 1.
REM_LATENCY_MIN = 75.0
#: Shape of the REM accrual after its latency (>1: periods lengthen across the night).
REM_SHAPE_Q = 1.4
CYCLE_MIN = 90.0


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


@dataclass(frozen=True)
class NightTemplate:
    """Ideal cumulative deep/REM minutes versus minutes since onset.

    ``need_min`` is a FULL night (your sleep need, or the recovery-extended target);
    ``deep_full_min`` / ``rem_full_min`` are what such a night should hold. ``available_min``
    is onset -> deadline when an alarm is set (None: open-ended, the night ends at need).
    """

    need_min: float
    deep_full_min: float
    rem_full_min: float
    available_min: Optional[float] = None
    cycle_min: float = CYCLE_MIN
    deep_latency_min: float = DEEP_LATENCY_MIN
    deep_tau_min: float = DEEP_TAU_MIN
    rem_latency_min: float = REM_LATENCY_MIN
    rem_q: float = REM_SHAPE_Q

    # -- the curves --------------------------------------------------------------------------
    def _deep_shape(self, m: float) -> float:
        span = max(1.0, self.need_min - self.deep_latency_min)
        x = _clamp(m - self.deep_latency_min, 0.0, span)
        tau = max(1.0, self.deep_tau_min)
        return (1.0 - math.exp(-x / tau)) / (1.0 - math.exp(-span / tau))

    def _rem_shape(self, m: float) -> float:
        span = max(1.0, self.need_min - self.rem_latency_min)
        x = _clamp((m - self.rem_latency_min) / span, 0.0, 1.0)
        return x ** max(0.1, self.rem_q)

    def deep_by(self, minutes_since_onset: float) -> float:
        """Ideal cumulative deep minutes by this point. Independent of the alarm."""
        return self.deep_full_min * self._deep_shape(max(0.0, minutes_since_onset))

    def rem_by(self, minutes_since_onset: float) -> float:
        """Ideal cumulative REM minutes by this point. Independent of the alarm."""
        return self.rem_full_min * self._rem_shape(max(0.0, minutes_since_onset))

    # -- what the alarm does to it ------------------------------------------------------------
    @property
    def night_min(self) -> float:
        """Minutes from onset to the end of tonight's sleep: the deadline, or the need."""
        if self.available_min is not None and self.available_min > 0:
            return float(self.available_min)
        return float(self.need_min)

    def frac(self, minutes_since_onset: float) -> float:
        return _clamp(max(0.0, minutes_since_onset) / max(1.0, self.night_min), 0.0, 1.0)

    def deep_reachable_min(self) -> float:
        """Deep a perfect night could still bank before the deadline."""
        return self.deep_by(self.night_min)

    def rem_reachable_min(self) -> float:
        return self.rem_by(self.night_min)

    def cycles(self) -> float:
        return round(self.night_min / max(1.0, self.cycle_min), 2)

    def summary(self) -> dict:
        """The night's ideal in one block (minutes rounded; no personal data beyond the plan)."""
        n = self.night_min
        full_deep = max(1e-9, self.deep_full_min)
        full_rem = max(1e-9, self.rem_full_min)
        return {
            "night_min": round(n),
            "need_min": round(self.need_min),
            "cycles": self.cycles(),
            "deep_ideal_min": round(self.deep_reachable_min(), 1),
            "rem_ideal_min": round(self.rem_reachable_min(), 1),
            # How much of a full night's deep/REM this night can hold: short nights keep their
            # deep and lose REM.
            "deep_kept_frac": round(self.deep_reachable_min() / full_deep, 3),
            "rem_kept_frac": round(self.rem_reachable_min() / full_rem, 3),
        }


def build_template(targets, need_min: Optional[float] = None,
                   available_min: Optional[float] = None,
                   cycle_min: float = CYCLE_MIN, **shape) -> NightTemplate:
    """Template from the night's targets (deep/REM ideal fractions of a FULL night)."""
    need = need_min or getattr(targets, "total_sleep_target_min", None) or 480.0
    need = max(60.0, float(need))
    deep_pct = float(getattr(targets, "deep_pct_ideal", 0.20) or 0.20)
    rem_pct = float(getattr(targets, "rem_pct_ideal", 0.22) or 0.22)
    avail = None
    if available_min is not None:
        try:
            avail = max(0.0, float(available_min))
        except (TypeError, ValueError):
            avail = None
    return NightTemplate(need_min=need, deep_full_min=deep_pct * need,
                         rem_full_min=rem_pct * need, available_min=avail,
                         cycle_min=float(cycle_min or CYCLE_MIN), **shape)


__all__ = ["NightTemplate", "build_template", "CYCLE_MIN", "DEEP_LATENCY_MIN", "DEEP_TAU_MIN",
           "REM_LATENCY_MIN", "REM_SHAPE_Q"]
