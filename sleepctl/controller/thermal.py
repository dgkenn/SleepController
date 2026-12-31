"""Thermal math: intent -> target °F -> device level, with safety limiting.

No device I/O here. The controller reasons in a personalized °F-like scale, then
this module enforces the conservative rules: small steps (<=max_step_f), a variability
cap over a short window, and a documented °F<->level calibration. Tailored for a HOT
sleeper via ``hot_sleeper_cool_bias_f``.
"""

from __future__ import annotations

from collections import deque
from typing import Callable, Optional

from sleepctl.config import AppConfig
from sleepctl.controller.calibration import (
    clamp_fahrenheit,
    fahrenheit_to_level,
    level_to_fahrenheit,
)
from sleepctl.models import NightObjective, ThermalIntent


# Calibration uses the REAL Eight Sleep non-linear lookup table (see calibration.py):
# 55-110 °F, level 0 ~= 81 °F. These thin wrappers let `calibrate` swap in a per-user
# refinement later without changing the controller.
def default_f_to_level(target_f: float) -> int:
    return fahrenheit_to_level(target_f)


def default_level_to_f(level: int) -> float:
    return level_to_fahrenheit(level)


class ThermalController:
    """Turns a ThermalIntent into a safe, calibrated device command."""

    def __init__(
        self,
        cfg: AppConfig,
        f_to_level: Optional[Callable[[float], int]] = None,
        profile=None,
    ) -> None:
        self.cfg = cfg
        #: Confidence scale on the deep-bias cool (set by the controller per tick; 1.0 = as before).
        self.deepen_scale = 1.0
        self._f_to_level = f_to_level or default_f_to_level
        # The learnable setpoint profile supplies the personalized effective targets +
        # blend weight; falls back to config defaults. The learning loop / ML updates it.
        self.profile = profile or cfg.default_setpoints()
        # recent commanded temps for the variability cap (short rolling window)
        self._recent_targets: deque[float] = deque(maxlen=8)
        # latency-awareness state: the response lag + the last material command's time/value
        self.response_lag_min: float = cfg.tunables.thermal_response_lag_min
        self._last_cmd_time = None
        self._last_cmd_water = None
        # Feed-forward environmental pre-compensation bias (°F), set from the overnight forecast.
        self.ambient_bias_f: float = 0.0
        # True once a MEASURED personal neutral is adopted (see set_measured_neutral): the
        # population hot-sleeper prior must not then be stacked on top of it.
        self.neutral_is_measured: bool = False
        self.measured_neutral_f: Optional[float] = None
        # Signed maintenance "settle" nudge (°F vs neutral) used by SETTLE_COOL; <0 cools, >0
        # warms. Learnable per phenotype (Raymann warming vs Fronczek cooling — see config).
        self.settle_nudge_f: float = cfg.tunables.maintenance_settle_nudge_f
        # Set by the controller for a tick of a COOL pre-empt (a sleeper running hot): the
        # settle goes to this temperature instead, past the never-cool rules below.
        self.preempt_cool_target_f: Optional[float] = None
        # Learnable onset warm-nudge (°F above neutral during induction). Personalized per-mode by
        # the onset learner from measured sleep-onset latency; bounded by the comfort cap.
        self.onset_warm_f: float = cfg.tunables.onset_warm_nudge_f
        # Learnable really-cold induction opener target (absolute °F). Seeded from the profile;
        # personalized by the cold-settle learner from measured sleep-onset latency.
        self.onset_cold_settle_f: float = getattr(
            self.profile, "onset_cold_settle_f", cfg.tunables.onset_cold_settle_temp_f)

    def set_onset_warm(self, warm_f: float) -> None:
        """Set the learned onset warm nudge, clamped to the comfort cap (never overheats)."""
        cap = self.cfg.tunables.onset_warm_comfort_cap_f
        self.onset_warm_f = max(0.0, min(cap, float(warm_f or 0.0)))

    def set_onset_cold_settle(self, cold_f: float) -> None:
        """Set the learned really-cold onset opener target, clamped to the cold-settle bounds so
        it stays genuinely cold but never unsafe."""
        from sleepctl.learning.onset_tuning import COLD_SETTLE_BOUNDS
        lo, hi = COLD_SETTLE_BOUNDS
        if cold_f is None:
            return
        self.onset_cold_settle_f = max(lo, min(hi, float(cold_f)))

    def set_response_lag(self, minutes: float) -> None:
        """Update the learned actuation latency the control loop anticipates."""
        if minutes and minutes > 0:
            self.response_lag_min = float(minutes)

    def set_measured_neutral(self, neutral_f: float) -> None:
        """Adopt a neutral MEASURED from this user (comfort sweep / observed night) and mark it
        as personal, which suppresses the population hot-sleeper cool bias (see ``target_for``).
        Keeps the profile and the flag in one place so they cannot drift apart."""
        self.profile.neutral_f = float(neutral_f)
        self.neutral_is_measured = True
        self.measured_neutral_f = float(neutral_f)

    def set_ambient_bias(self, bias_f: float) -> None:
        """Set the forecast-driven feed-forward bias, clamped to the configured cap."""
        cap = self.cfg.tunables.precomp_max_bias_f
        self.ambient_bias_f = max(-cap, min(cap, float(bias_f or 0.0)))

    def set_settle_nudge(self, nudge_f: float) -> None:
        """Set the learned signed maintenance settle nudge, clamped to the comfort cap."""
        cap = self.cfg.tunables.maintenance_settle_cap_f
        nudge = max(-cap, min(cap, float(nudge_f or 0.0)))
        if not bool(getattr(self.cfg.tunables, "settle_cooling_allowed", True)):
            nudge = max(0.0, nudge)      # a learner may not cool this user on a precursor
        self.settle_nudge_f = nudge

    # -- composite (effective) temperature ---------------------------------------
    # Effective comfort = a blend of what the COVERED body feels (the Pod's bed-surface
    # temperature, which already integrates body heat + water + room) and what EXPOSED
    # skin (head/face) feels (the room/ambient air). A cold head therefore calls for a
    # warmer bed to keep the blended comfort on target, and vice-versa.
    def composite_temp(
        self, bed_temp_f: Optional[float], ambient_temp_f: Optional[float]
    ) -> Optional[float]:
        """Measured effective temperature = a*bed + (1-a)*ambient (None if no bed temp)."""
        if bed_temp_f is None:
            return None
        if ambient_temp_f is None:
            return bed_temp_f  # no exposed-skin info -> just the bed surface
        a = self.profile.composite_bed_weight
        return a * bed_temp_f + (1.0 - a) * ambient_temp_f

    def required_water_open_loop(
        self, effective_target_f: float, ambient_temp_f: Optional[float]
    ) -> float:
        """Feedforward: invert the blend to get the bed/water target (no measured bed temp)."""
        if ambient_temp_f is None:
            return effective_target_f
        a = self.profile.composite_bed_weight
        return clamp_fahrenheit((effective_target_f - (1.0 - a) * ambient_temp_f) / a)

    # -- intent -> EFFECTIVE comfort target --------------------------------------
    def target_for(
        self,
        intent: ThermalIntent,
        objective: NightObjective,
        hot_sleeper: bool,
        last_target_f: Optional[float] = None,
        settle_nudge_f: Optional[float] = None,
    ) -> float:
        """Per-intent EFFECTIVE comfort target (the blended temperature we want felt).

        Reads the learnable ``profile`` so the learning loop / ML can tailor each target.
        """
        t = self.cfg.tunables
        p = self.profile
        # The hot-sleeper cool bias is a POPULATION prior for "this user runs warm". Once the
        # neutral has been measured FROM this user it is already baked in -- their comfortable
        # temperature is their comfortable temperature -- so adding the prior on top
        # double-counts and pushes the bed colder than anything they were ever observed to
        # tolerate. Measured: a calibrated neutral of 65.5 F plus the -1.5 prior plus a -1.48
        # weather bias resolved to 62.5 F, which is COLDER than the level that woke this user
        # three times in seven minutes.
        personal_neutral = bool(getattr(self, "neutral_is_measured", False))
        hot_bias = (t.hot_sleeper_cool_bias_f
                    if (hot_sleeper and not personal_neutral) else 0.0)
        bias = hot_bias + self.ambient_bias_f
        # The phase schedule (late-night warmth before the wake time) moves the neutral every
        # maintenance intent is measured from; the controller sets it each tick.
        phase = float(getattr(self, "phase_offset_f", 0.0) or 0.0)
        # ...and what is expected by the time the bed gets there (controller.look_ahead).
        neutral = p.neutral_f + bias + phase + float(getattr(self, "look_ahead_f", 0.0) or 0.0)

        if intent is ThermalIntent.WIND_DOWN:
            target = neutral - 1.0  # gentle, not aggressive
        elif intent is ThermalIntent.INDUCTION_COOL:
            # The settle after the warm opener. It was a fixed 2 F dip below neutral (68 F,
            # level -58, for a 70 F neutral): on 2026-12-03 that sat cold for 40 min twice while
            # the user lay awake calling the bed "ridiculously cold", against a night spent at
            # 71-72 F once asleep. The falling core temperature that deepens sleep comes from
            # the end of the warm opener, not from a bed colder than the one you sleep on, so
            # the settle now goes no colder than the sleeping neutral
            # (``induction_cool_dip_f``, default 0).
            dip = max(0.0, float(getattr(t, "induction_cool_dip_f", 0.0) or 0.0))
            target = neutral - dip
        elif intent is ThermalIntent.DEEP_BIAS_COOL:
            target = p.deep_bias_f + bias
            if not bool(getattr(t, "stage_label_actuation", True)):
                # Scheduled mode: deep bias only arrives as a trust-gated deepen maneuver, and
                # it is a nudge, not a jump to the label-era deep setpoint.
                drop = max(0.0, float(getattr(t, "steer_deepen_max_drop_f", 1.0) or 0.0))
                target = max(target, neutral - drop)
            # CONFIDENCE SCALING (controller._deepen_scale): with a stage probability vector the
            # cool is scaled by how sure the chain is of the stage it acts on. Only ever toward
            # neutral -- never colder than the unscaled target. 1.0 (the default, and whenever
            # no probabilities exist) leaves the target exactly as before.
            try:
                scale = float(getattr(self, "deepen_scale", 1.0))
            except (TypeError, ValueError):
                scale = 1.0
            if 0.0 <= scale < 1.0 and target < neutral:
                target = neutral - (neutral - target) * scale
        elif intent is ThermalIntent.REM_NEUTRAL:
            # Evidence (Eight Sleep Autopilot RCT, SLEEP 2024): warmth promotes REM. Apply
            # a SMALL warm offset above neutral -- kept gentle + slew-limited to protect the
            # user's sleep-maintenance priority (no abrupt change).
            target = neutral + p.rem_warm_offset_f
        elif intent is ThermalIntent.SETTLE_COOL and self.preempt_cool_target_f is not None:
            target = self.preempt_cool_target_f
        elif intent is ThermalIntent.SETTLE_COOL:
            # Gentle SIGNED settle nudge to pre-empt / recover from an awakening. Default
            # cools (settle_nudge_f<0, the hot-sleeper evidence default), but learnable to
            # warm if that better prevents this user's awakenings; slew-limited downstream so
            # it never jolts the sleeper.
            # An override is bounded by the SAME cap as the learned nudge (see set_settle_nudge).
            # Routing a deeper pre-emption around that cap would turn a safety bound into a
            # suggestion, and the bound is what keeps every settle inside the temperatures this
            # user has actually been observed to tolerate.
            if settle_nudge_f is None:
                nudge = self.settle_nudge_f
            else:
                cap = t.maintenance_settle_cap_f
                nudge = max(-cap, min(cap, float(settle_nudge_f)))
            if not bool(getattr(t, "settle_cooling_allowed", True)):
                nudge = max(0.0, nudge)   # 2026-09-20: a settle may not cool this user
            if not bool(getattr(t, "settle_cooling_allowed", True)) and nudge > 0:
                # A WARM RESCUE IS MEASURED FROM THE PERSONAL NEUTRAL, NOT FROM A COOLED ONE.
                # With cooling off, the settle is the answer to a cold awakening: warmth above
                # the temperature this user sleeps at. Anchoring it on neutral + bias let a warm-
                # forecast bias eat it -- at -1 F the +0.5 F rescue landed at 69.5 F, under the
                # 70.0 F bed it was meant to warm, and the never-cool hold below turned it into a
                # hold: the one tick the system knows the user woke, it did nothing. A negative
                # (cooling) ambient bias is ignored here; a positive (cold-night) one still
                # counts, as does the hot-sleeper prior, which only applies to an unmeasured
                # neutral. Not anchored on the last command, which would ratchet +nudge per
                # tick; a bed already warmer than this is held by resolve(), and the comfort
                # clamp and session bounds still bound the result downstream.
                # Rescue warmth and the late-phase warmth do not STACK: the larger one applies.
                # Neutral to +2 F is the supported night-time range; clearly warm late added
                # awakenings (Moyen 2024). docs/THERMAL_SCHEDULE.md.
                if getattr(self, "settle_additive", False):
                    # A PREDICTED awakening: the warmth adds to the phase schedule (it was
                    # swallowed by the late-night warmth before), bounded in total.
                    cap = float(getattr(t, "preempt_max_total_f", 2.5) or 0.0)
                    warm = min(cap, max(0.0, phase) + nudge) if cap > 0 else phase + nudge
                    # ...but late warmth you chose yourself is never cut back to that total
                    warm = max(warm, phase)
                else:
                    warm = max(phase, nudge)
                if phase < 0:
                    # You sleep this part of the night cooler than your neutral: a rescue is
                    # measured from there, not a jump back up to the neutral.
                    warm = phase + nudge
                target = p.neutral_f + hot_bias + max(0.0, self.ambient_bias_f) + warm
            else:
                target = neutral + nudge
        elif intent is ThermalIntent.ONSET_WARM:
            # Small WARM nudge to induce onset (cutaneous warming speeds sleep onset). Bounded
            # by the comfort cap so a hot sleeper is never overheated; the controller cools
            # again once asleep. The hot-sleeper cool bias is intentionally NOT applied here.
            nudge = min(self.onset_warm_f, t.onset_warm_comfort_cap_f)
            target = p.neutral_f + nudge
        elif intent is ThermalIntent.ONSET_COLD_SETTLE:
            # LEGACY intent, no longer part of the on-demand induction cascade (which now leads with
            # a warm nudge per the onset science — see induction.py). Retained only so any stored
            # decision/target referencing it still resolves. It's already cold, so the hot-sleeper
            # cool bias is intentionally NOT applied — only the forecast-driven ambient bias.
            target = self.onset_cold_settle_f + self.ambient_bias_f
        elif intent is ThermalIntent.WAKE_RAMP:
            # Warm toward wake (no cool bias). The ramp temperature is absolute (a config value or
            # the grogginess learner's 70-86 F), so it is floored at the temperature this user is
            # sleeping at plus a margin: a 74 F ramp under an 81 F neutral cooled the bed in the
            # last half hour before the alarm. Late warmth and a warming room bias count; a
            # cooling one does not, nor does the hot-sleeper prior.
            margin = max(0.0, float(getattr(t, "wake_ramp_min_above_neutral_f", 1.0) or 0.0))
            sleeping_at = p.neutral_f + max(0.0, self.ambient_bias_f) + max(0.0, phase)
            target = max(float(p.wake_ramp_f), sleeping_at + margin)
        elif intent is ThermalIntent.WAKE_COLD_SNAP:
            # Post-wake alerting cool. Deliberately an ABSOLUTE target rather than an offset from
            # neutral: its job is a cool-skin stimulus against sleep inertia, which shouldn't
            # shrink just because your comfort neutral is already low. The hot-sleeper bias is
            # NOT applied for the same reason it isn't to the warm maneuvers — it would double
            # down on a target that is already deliberately at one extreme. Slew/clamp downstream
            # still bound how fast it gets there.
            target = t.wake_cold_snap_f + self.ambient_bias_f
        elif intent is ThermalIntent.STABILIZE:
            target = last_target_f if last_target_f is not None else neutral
        else:  # NEUTRAL
            target = neutral

        # On short nights (DAMAGE_CONTROL) keep things calm: nudge toward neutral to
        # reduce thermal experimentation.
        if objective is NightObjective.DAMAGE_CONTROL and intent in (
            ThermalIntent.INDUCTION_COOL,
            ThermalIntent.DEEP_BIAS_COOL,
            ThermalIntent.ONSET_COLD_SETTLE,
        ):
            target = (target + neutral) / 2.0

        return clamp_fahrenheit(target)

    # -- safety limiting ---------------------------------------------------------
    def slew_limit(self, current_f: float, target_f: float) -> float:
        """Never move more than max_step_f per call (<=1-2°F steps)."""
        step = self.cfg.tunables.max_step_f
        if target_f > current_f + step:
            return current_f + step
        if target_f < current_f - step:
            return current_f - step
        return target_f

    def enforce_variability_cap(self, proposed_f: float) -> float:
        """Clamp so total swing within the recent window stays under the cap."""
        cap = self.cfg.tunables.variability_cap_f
        if not self._recent_targets:
            self._recent_targets.append(proposed_f)
            return proposed_f
        lo = min(self._recent_targets)
        hi = max(self._recent_targets)
        clamped = proposed_f
        if proposed_f > lo + cap:
            clamped = lo + cap
        elif proposed_f < hi - cap:
            clamped = hi - cap
        self._recent_targets.append(clamped)
        return clamped

    def note_override(self, final_f: float, now=None) -> None:
        """Sync internal bookkeeping when a caller overrides the ``resolve()`` output
        (e.g. a safety backstop forcing a safe-hold target).

        ``resolve()`` records its own proposal into ``_recent_targets``/``_last_cmd_water``
        for the variability cap + latency damping. If a caller substitutes a DIFFERENT final
        value without telling this controller, those internals silently desync from the real
        commanded trajectory. Patching only the newest entry isn't enough: ``_recent_targets``
        is a short window (maxlen=8) used verbatim as the variability-cap's [lo, hi] anchor, so
        older UN-overridden entries from before the override (e.g. a low pre-guardrail proposal)
        would still sit in the window and could clamp a later legitimate resolve() far below the
        override once the cap's swing budget is measured against that stale low. Reset the whole
        window to the override value instead, so "recent commanded history" honestly reflects
        the safe value going forward and the next tick's cap is anchored on reality, not a stale
        pre-override trajectory. Call this right after substituting an override."""
        self._recent_targets.clear()
        self._recent_targets.append(final_f)
        if now is not None:
            self._last_cmd_time = now
            self._last_cmd_water = final_f

    # -- conversion --------------------------------------------------------------
    def to_level(self, target_f: float) -> int:
        t = self.cfg.tunables
        level = self._f_to_level(target_f)
        return max(t.level_min, min(t.level_max, level))

    def resolve(
        self,
        intent: ThermalIntent,
        objective: NightObjective,
        hot_sleeper: bool,
        last_target_f: float,
        bed_temp_f: Optional[float] = None,
        ambient_temp_f: Optional[float] = None,
        now=None,
        settle_nudge_f: Optional[float] = None,
    ) -> tuple[float, int]:
        """Composite-feedback pipeline -> safe (water_target_f, device level).

        Drives the **effective** (blended) temperature to its per-intent target by nudging
        the commanded water temperature. Self-calibrates to body heat (via the measured bed
        temp) and exposed-skin ambient. Always bounded by slew + variability + device range.

        Latency-aware: a fresh closed-loop correction is DAMPED while the previous command is
        still taking effect (within ``response_lag_min``), because the measured error hasn't
        yet reflected the in-flight change. This prevents stacking corrections faster than the
        bed can respond -> no overshoot/oscillation.
        """
        t = self.cfg.tunables
        last = last_target_f if last_target_f is not None else t.neutral_temp_f

        if intent is ThermalIntent.STABILIZE:
            water = last                                   # hold the last command
        elif intent is ThermalIntent.WAKE_RAMP:
            water = self.target_for(intent, objective, hot_sleeper, last)  # direct warming
        else:
            eff_target = self.target_for(intent, objective, hot_sleeper, last, settle_nudge_f)
            # The closed loop is OFF by default (composite_feedback_enabled): the Pod's bed
            # temperature is read on the cover UNDER the sleeper, ~84 F with a body on it, while
            # every target here is a WATER temperature near a 70 F neutral. The error was
            # therefore always "too warm", so each tick walked the water down to whatever floor
            # stopped it: replaying 2026-12-01, the late-night warmth and the cold-awakening
            # rescue never reached the bed (held at the floor), and with no floor (induction) the
            # water ran to the 55 F device minimum. Targets are now driven directly.
            measured = (self.composite_temp(bed_temp_f, ambient_temp_f)
                        if bool(getattr(t, "composite_feedback_enabled", False)) else None)
            if measured is not None:
                # Closed loop on the composite: error in effective-comfort °F nudges water.
                error = eff_target - measured
                step = t.composite_feedback_gain * error
                step *= self._latency_damping(now, step)  # don't over-correct in-flight
                water = last + step
            else:
                # No measured bed temp -> the target IS the water (the room blend inversion is
                # opt-in, composite_open_loop_enabled: targets are learned as water temperatures).
                room = (ambient_temp_f
                        if bool(getattr(t, "composite_open_loop_enabled", False)) else None)
                water = self.required_water_open_loop(eff_target, room)

        # A COOLING SETTLE MUST NEVER WARM THE BED.
        #
        # The settle target is ABSOLUTE (neutral + nudge), not a nudge from where the bed
        # currently is, so from any colder starting point it resolves to a WARM command -- and
        # the commonest colder starting point is deep sleep. With this user's evidence-corrected
        # profile (neutral 69.0 F, deep bias 66.0 F, settle nudge -1.0 F) every pre-emption that
        # began in DEEP commanded the water ~2 F WARMER, at the precise moment it was trying to
        # prevent an awakening. Measured on 2026-08-29 and 2026-08-31: almost every pre-emption
        # episode that moved the bed at all moved it in the warm direction.
        nudge_now = (self.settle_nudge_f if settle_nudge_f is None else float(settle_nudge_f))
        cooling_allowed = bool(getattr(self.cfg.tunables, "settle_cooling_allowed", True))
        if not cooling_allowed:
            nudge_now = max(0.0, nudge_now)
        cool_preempt = self.preempt_cool_target_f is not None
        if intent is ThermalIntent.SETTLE_COOL and (nudge_now < 0 or cool_preempt):
            water = min(water, last)
        # ...AND, WITH COOLING OFF, A SETTLE MUST NEVER COOL IT.
        #
        # The settle is a move toward neutral(+warmth). From a bed held WARMER than that -- REM
        # warmth, or a target held since -- the same absolute target is a cooling command, and
        # it fired exactly when an awakening was predicted or detected: 2026-09-21 replayed on
        # the current profile cools 71.5 -> 70.0 F on every pre-empt that begins in REM. The
        # hold is capped at the REM-warm target so a settle cannot trap the induction's warm
        # opener into the night; the comfort clamp and release still bound it downstream.
        if (intent is ThermalIntent.SETTLE_COOL and not cooling_allowed and water < last
                and not cool_preempt):
            p = self.profile
            cap = p.neutral_f + max(float(p.rem_warm_offset_f or 0.0), nudge_now)
            water = max(water, min(last, cap))

        slewed = self.slew_limit(last, water)
        capped = self.enforce_variability_cap(slewed)
        final = clamp_fahrenheit(capped)
        # Remember a MATERIAL command so the next ticks can damp against its in-flight effect.
        if now is not None and abs(final - last) >= 0.25:
            self._last_cmd_time = now
            self._last_cmd_water = final
        return final, self.to_level(final)

    def _latency_damping(self, now, step: float) -> float:
        """Damping factor in [0,1] for a fresh closed-loop correction.

        Right after a material command the bed hasn't responded yet, so the measured error is
        stale and a full new correction would over-shoot. We scale the correction by
        ``elapsed / response_lag`` while inside the lag window (0 -> just commanded, 1 -> the
        effect has had time to land). Slew/variability still bound everything."""
        if now is None or self._last_cmd_time is None:
            return 1.0
        try:
            elapsed = (now - self._last_cmd_time).total_seconds() / 60.0
        except Exception:
            return 1.0
        lag = max(1.0, self.response_lag_min)
        return max(0.0, min(1.0, elapsed / lag))
