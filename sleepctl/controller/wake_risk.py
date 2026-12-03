"""Proactive wake-risk assessment — prevent awakenings before they happen.

Sleep maintenance is the user's #1 problem, so the controller doesn't just react to
awakenings; it watches for the PRECURSORS of one and pre-empts with a gentle cooling assist
while the sleeper is still asleep. Awakenings (especially for a hot sleeper) are usually
preceded by:

  - heart rate creeping up above the established sleep baseline (autonomic arousal)
  - movement / tossing increasing
  - the bed running warm relative to target (thermal load building) -- the dominant trigger
    for a hot sleeper
  - respiration becoming irregular
  - being in a vulnerable stage (light sleep / a cycle boundary)

Each contributes to a 0..1 risk score. A learned, per-user ``WakeProfile`` (built from the
history of when and at what temperature this person actually wakes) adds two more votes:
proximity to a recurring awakening time, and the bed running near the person's measured
"too warm to stay asleep" threshold. That is the ML-tuned part -- the precursors are general,
the thresholds and timing are learned from the individual.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional

from sleepctl.models import SensorFrame, SleepStage


def _mean(values) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return statistics.fmean(vals) if vals else None


#: Narrowest useful recurring-window half-width. Below this a window cannot reliably catch
#: anything at our sample rate, so the coverage budget stops shrinking and switches the signal
#: off instead -- see WakeProfile.effective_cluster_half_width.
MIN_CLUSTER_HALF_WIDTH_MIN = 5.0

@dataclass
class WakeProfile:
    """Per-user awakening phenotype. Starts from an EVIDENCE-BACKED preset and is refined by
    the ML from the user's own history (see ml/wake_profile.py).

    ``source`` is "preset" until enough personal data accrues, then "learned" (or "blended").
    """

    awakening_minutes: List[int] = field(default_factory=list)  # minutes-past-midnight clusters
    warm_temp_threshold_f: Optional[float] = None  # bed temp above which awakenings cluster
    cluster_window_min: int = 25                   # +/- window around each recurring time
    #: Total minutes of night the recurring windows may claim BETWEEN THEM. Each learned time
    #: would otherwise cover 2*cluster_window_min, and the times are learned from the user's own
    #: awakenings -- so waking more produces more windows, which tile the night until the signal
    #: is permanently on. Bounding the total keeps it discriminating; see
    #: effective_cluster_half_width.
    max_recurring_coverage_min: float = 180.0
    # Cycle/circadian vulnerability (evidence-based, personalised by lead-time learning):
    #   - awakenings cluster at NREM-REM cycle boundaries (~every 90 min)
    #   - the back half of the night is lighter and more wake-prone (sleep pressure spent)
    #   - the circadian core-temperature nadir/rise (~4-5 a.m.) is a hot-sleeper danger zone,
    #     compounded because thermoregulation is suspended in the REM that dominates late sleep
    cycle_len_min: int = 90
    cycle_boundary_window_min: int = 12
    back_half_after_cycle: int = 3        # extra vigilance after ~3 cycles
    circadian_window: tuple = (210, 330)  # 03:30-05:30 minutes-past-midnight (Tmin zone)
    source: str = "preset"

    @classmethod
    def evidence_default(cls) -> "WakeProfile":
        """Literature-based starting point used before personal data exists.

        No fixed personal clock-times yet (those are learned), but the cycle-boundary,
        back-half, and circadian-nadir vulnerabilities are seeded so prevention works from
        night one and is then tuned to the individual.
        """
        return cls(awakening_minutes=[], warm_temp_threshold_f=None, source="preset")

    def effective_cluster_half_width(self) -> float:
        """Half-width actually used around each recurring time, SHRUNK so the windows together
        cannot claim more than ``max_recurring_coverage_min`` of the night.

        Each learned time claims ``2 * cluster_window_min`` minutes (50 by default). The times
        are learned FROM the user's own awakenings, so someone who wakes often accumulates many
        of them -- and the windows then tile the night until the signal is permanently on and
        no longer discriminates. That is a feedback loop that degrades the feature precisely
        for the people who need it most.

        Measured on 2026-08-27: ``recurring_wake_window`` was present on 294 of 294 pre-empting
        ticks, and its +0.20 supplied the deciding margin on ~227 of them (only 67 would have
        reached the 0.5 threshold without it). A signal that is always on is not evidence.
        """
        n = len(self.awakening_minutes)
        if n <= 0:
            return float(self.cluster_window_min)
        budget = float(getattr(self, "max_recurring_coverage_min", 180.0))
        half = budget / (2.0 * n)
        # Below MIN_CLUSTER_HALF_WIDTH_MIN a window is too narrow to catch anything at our
        # sample rate, so shrinking further is pointless. If the budget cannot even afford every
        # window at that floor, the profile is claiming more distinct "recurring" times than a
        # night can hold -- it has stopped identifying moments and become a description of a
        # generally restless sleeper. An uninformative signal should contribute NOTHING rather
        # than contribute noise with a +0.20 attached, so it switches off entirely (0.0) and
        # `near_recurring_time` then never fires.
        if half < MIN_CLUSTER_HALF_WIDTH_MIN:
            return 0.0
        return min(float(self.cluster_window_min), half)

    def near_recurring_time(self, now: datetime) -> bool:
        m = now.hour * 60 + now.minute
        half = self.effective_cluster_half_width()
        if half <= 0.0:
            return False        # profile too diffuse to identify anything -- see above

        for c in self.awakening_minutes:
            d = min(abs(m - c), 1440 - abs(m - c))  # wrap around midnight
            if d <= half:
                return True
        return False

    def in_circadian_danger_zone(self, now: datetime) -> bool:
        m = now.hour * 60 + now.minute
        lo, hi = self.circadian_window
        return lo <= m <= hi

    def near_cycle_boundary(self, minutes_since_onset: Optional[float]) -> bool:
        if minutes_since_onset is None or minutes_since_onset < self.cycle_len_min - 20:
            return False
        phase = minutes_since_onset % self.cycle_len_min
        # close to the END of a cycle (boundary) from either side
        return phase <= self.cycle_boundary_window_min or \
            phase >= self.cycle_len_min - self.cycle_boundary_window_min

    def in_back_half(self, minutes_since_onset: Optional[float]) -> bool:
        return (minutes_since_onset is not None
                and minutes_since_onset >= self.back_half_after_cycle * self.cycle_len_min)

    def next_window_eta(self, now: datetime, minutes_since_onset: Optional[float]):
        """Minutes until the nearest UPCOMING vulnerable window, and its type, so the
        controller can start pre-cooling a learned lead-time ahead. Returns (eta, type) or
        (None, None)."""
        candidates = []
        # next NREM-REM cycle boundary
        if minutes_since_onset is not None and minutes_since_onset >= self.cycle_len_min - 30:
            phase = minutes_since_onset % self.cycle_len_min
            candidates.append((self.cycle_len_min - phase, "cycle_boundary"))
        # circadian core-temp nadir window onset
        m = now.hour * 60 + now.minute
        lo = self.circadian_window[0]
        eta_circ = (lo - m) % 1440
        if 0 < eta_circ <= 180:  # only when it's within ~3h ahead
            candidates.append((float(eta_circ), "circadian"))
        # next personal recurring wake time -- only while the recurring times still identify
        # moments. 2026-12-03: 22 "recurring" times, one every 30 min from 21:15 to 07:45, kept
        # a window under the ~18 min lead most of the night, so anticipatory pre-emption (which
        # needs no live evidence) ran on the clock alone. near_recurring_time already ignores a
        # profile that diffuse; the anticipation now does too.
        if self.effective_cluster_half_width() > 0.0:
            for c in self.awakening_minutes:
                eta = (c - m) % 1440
                if 0 < eta <= 120:
                    candidates.append((float(eta), "recurring"))
        if not candidates:
            return None, None
        eta, wtype = min(candidates, key=lambda x: x[0])
        return eta, wtype


@dataclass
class WakeRisk:
    score: float           # 0..1
    reasons: List[str]
    preempt: bool          # True -> apply a pre-emptive cooling assist now
    #: The score split into what the sleeper is DOING right now versus what the clock says.
    #: Published so saturation is visible per tick instead of only in a nightly rollup.
    evidence_score: float = 0.0
    context_score: float = 0.0
    anticipatory: bool = False


class WakeRiskAssessor:
    """Scores the live risk of an imminent awakening from precursor trends + the profile."""

    def __init__(self, cfg=None, profile: Optional[WakeProfile] = None,
                 lead_profile=None) -> None:
        t = getattr(cfg, "tunables", None)
        self.hr_creep = getattr(t, "wake_risk_hr_creep_bpm", 4.0)
        self.move_rise = getattr(t, "wake_risk_movement", 0.3)
        self.warm_margin_f = getattr(t, "wake_risk_warm_margin_f", 1.5)
        # config.bed_temp_comfort_signals: the Pod's bed reading is skin heat, not comfort.
        self.use_bed_temp = bool(getattr(t, "bed_temp_comfort_signals", False)) if t else False
        self.preempt_threshold = getattr(t, "wake_risk_preempt_threshold", 0.5)
        self.context_cap = getattr(t, "wake_risk_context_cap", 0.30)
        # Default to the evidence-backed presets until the ML supplies learned profiles.
        self.profile = profile or WakeProfile.evidence_default()
        self.lead_profile = lead_profile  # LeadTimeProfile (learned cooling lead times)

    def assess(
        self,
        frame: SensorFrame,
        recent: List[SensorFrame],
        now: datetime,
        target_temp_f: Optional[float] = None,
        sleep_hr_baseline: Optional[float] = None,
        minutes_since_onset: Optional[float] = None,
    ) -> WakeRisk:
        # EVIDENCE vs CONTEXT.
        #
        # The score used to be one flat sum, and the terms that fire most are the ones that
        # carry the least. Measured on 2026-08-29: `light_stage` fired on 99% of pre-empting
        # maintenance ticks, `circadian_nadir` and `back_half_of_night` on 42% each. Worse, the
        # arithmetic made timing SUFFICIENT on its own -- light 0.10 + cycle boundary 0.10 +
        # back half 0.08 + circadian nadir 0.12 + recurring window 0.20 = 0.60, against a
        # threshold of 0.5 -- while the two strongest evidence terms (`running_warm` 0.30 and
        # `near_personal_warm_threshold` 0.18) both need `bed_temp_f`, which is None on 100% of
        # samples on this account. So risk sat pinned high all night on the clock alone.
        #
        # Time of night is a MODULATOR of risk, not a source of it. Context is summed
        # separately and capped, so it can push a real signal over the line but can never clear
        # the threshold by itself.
        reasons: List[str] = []
        evidence = 0.0
        context = 0.0
        window = recent[-12:] if recent else []

        # 1) HR creeping above the sleep baseline (autonomic arousal precursor)
        base_hr = sleep_hr_baseline if sleep_hr_baseline is not None else _mean(
            [f.heart_rate for f in window[:-3]]) if len(window) > 4 else None
        if frame.heart_rate is not None and base_hr is not None:
            if frame.heart_rate >= base_hr + self.hr_creep:
                evidence += 0.28
                reasons.append("hr_creep")

        # 2) movement / restlessness rising
        if frame.movement is not None and frame.movement >= self.move_rise:
            evidence += 0.22
            reasons.append("restless")

        # 3) bed running warm vs target -- the dominant trigger for a hot sleeper
        bed_f = frame.bed_temp_f if self.use_bed_temp else None
        if bed_f is not None and target_temp_f is not None:
            if bed_f >= target_temp_f + self.warm_margin_f:
                evidence += 0.30
                reasons.append("running_warm")
        if (self.profile.warm_temp_threshold_f is not None
                and bed_f is not None
                and bed_f >= self.profile.warm_temp_threshold_f):
            evidence += 0.18
            reasons.append("near_personal_warm_threshold")

        # 4) respiration irregular vs its recent self
        rrs = [f.respiratory_rate for f in window if f.respiratory_rate is not None]
        if len(rrs) >= 4 and frame.respiratory_rate is not None:
            sd = statistics.pstdev(rrs)
            if sd > 1.5:
                evidence += 0.12
                reasons.append("resp_irregular")

        # 5) vulnerable stage (light sleep / cycle boundary)
        if frame.stage is SleepStage.LIGHT:
            context += 0.10
            reasons.append("light_stage")

        # 6) learned recurring awakening time approaching (personalised)
        if self.profile.near_recurring_time(now):
            context += 0.20
            reasons.append("recurring_wake_window")

        # 7) evidence-based structural vulnerabilities (seeded, then tuned per-user):
        #    cycle boundaries, the lighter back half, and the circadian core-temp nadir —
        #    where a hot sleeper, with REM-suspended thermoregulation, is most exposed.
        if self.profile.near_cycle_boundary(minutes_since_onset):
            context += 0.10
            reasons.append("cycle_boundary")
        if self.profile.in_back_half(minutes_since_onset):
            context += 0.08
            reasons.append("back_half_of_night")
        if self.profile.in_circadian_danger_zone(now):
            context += 0.12
            reasons.append("circadian_nadir")

        # 8) ANTICIPATORY pre-cool: if a vulnerable window is closer than the learned cooling
        #    lead-time, start cooling now so the bed is already cool when it arrives.
        anticipatory = False
        if self.lead_profile is not None:
            eta, wtype = self.profile.next_window_eta(now, minutes_since_onset)
            if eta is not None and eta <= self.lead_profile.lead_for(wtype):
                anticipatory = True
                context += 0.16
                reasons.append(f"anticipatory_{wtype}")

        capped_context = min(context, self.context_cap)
        score = min(1.0, evidence + capped_context)
        # Only pre-empt in non-deep sleep (never jolt deep sleep, which is protective) -- and
        # the threshold path now also requires at least SOME live evidence. Without that, the
        # capped context still could not reach 0.5 today, but the requirement is the point:
        # "it is 3 a.m. and you are in light sleep" is true most of the night and must never by
        # itself be read as an awakening brewing.
        #
        # The ANTICIPATORY pre-cool is deliberately exempt. Its whole purpose is to start
        # cooling BEFORE there is evidence, so that the bed has already arrived when a learned
        # vulnerable window does. Its duty cycle is bounded by the caller instead (see
        # AppConfig.preempt_duty_cycle_max), because a pre-cool that never stands down would
        # park the bed at the cool edge all night.
        preempt = (((score >= self.preempt_threshold and evidence > 0) or anticipatory)
                   and frame.stage is not SleepStage.DEEP)
        return WakeRisk(score=score, reasons=reasons, preempt=preempt,
                        evidence_score=round(evidence, 4),
                        context_score=round(capped_context, 4),
                        anticipatory=anticipatory)
