"""Personalization config for sleepctl.

Defaults are tailored to the target user: 5'9"/190 lb hot sleeper, back/side sleeper,
needs silence, primary problem is staying asleep (sleep maintenance), late-night worker
with variable early wake times. ``from_yaml`` lets these be overridden per deployment.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from typing import Optional


# Control-policy priority order: when signals conflict, earlier wins.
CONTROL_PRIORITY: list[str] = [
    "sleep_maintenance",
    "stage_confidence",
    "hrv_hr_trend",
    "sleep_opportunity",
    "deep_sleep",
    "sleep_efficiency",
    "room_temp",
    "secondary_context",
]


@dataclass
class UserProfile:
    height_in: int = 69
    weight_lb: int = 190
    hot_sleeper: bool = True
    positions: list[str] = field(default_factory=lambda: ["back", "side"])
    needs_silence: bool = True
    primary_issue: str = "sleep_maintenance"


@dataclass
class Benchmarks:
    total_sleep_min_target: int = 480
    deep_min_min: int = 90
    deep_min_ideal: int = 108
    rem_min_min: int = 90
    rem_min_ideal: int = 120
    sleep_efficiency_min: float = 0.85
    sleep_efficiency_ideal: float = 0.90
    wake_events_ideal: int = 1
    wake_events_max: int = 2
    onset_latency_min: int = 10
    onset_latency_max: int = 20
    hrv_target_ms: int = 70
    # Escalation thresholds from Eight Sleep's Autopilot RCT (SLEEP 2024): if the prior
    # night fell below these stage fractions, increase the temperature-offset magnitude.
    deep_pct_floor: float = 0.15  # deep sleep < 15% of the night
    rem_pct_floor: float = 0.20   # REM sleep  < 20% of the night


@dataclass
class Tunables:
    max_step_f: float = 2.0  # max temperature change per correction
    # How long each level write asks the Pod to HOLD it (the API's timeBased override). A
    # zero-second write is a plain currentLevel set, and the app's own schedule session
    # ("temperatureControl") supersedes those: 2026-09-20 01:03 the schedule took the bed from
    # 68F to 80F and held it 3.5 h while this controller wrote 68F forty-nine times. A timed
    # override is what the app itself uses to beat its schedule; the daemon renews it well
    # before it lapses (see _guard_pod keepalive).
    pod_write_duration_s: int = 7200
    min_hold_minutes: int = 20  # hold a change this long before re-evaluating in-night
    min_hold_nights: int = 3  # nights before judging an intervention across nights
    variability_cap_f: float = 3.0  # cap total thermal swing within a window
    wake_window_min: int = 30  # smart-wake window before required wake time
    # Smart window for an alarm set in the Eight Sleep app (or the dashboard without a pick): the
    # wake lands at the first light-sleep moment in [alarm - this, alarm]. The user asked for a
    # fixed 30 min (6:00 -> 5:30-6:00); the learned per-night window does not shrink it. Heavy
    # sleep debt still narrows it (WakeConfig.debt_window_shrink).
    smart_wake_window_min: int = 30
    #: At the wake moment the room's Hue lights run a sunrise: the dimmest warm light, fading
    #: to full daylight over this many minutes (the bridge runs the fade), then left on.
    wake_sunrise_min: float = 10.0
    #: Inside the window, light sleep alone waits for a sign of surfacing (a turn, P(wake) over
    #: the bar, awake) until the last ``wake_light_fallback_frac`` of the window; from there the
    #: first light minute wakes. Late-night sleep is labelled light ~90% of the time, so without
    #: this the wake was simply the window's first light minute. (WakeConfig, 2026-12-03.)
    wake_wait_for_surfacing: bool = True
    wake_light_fallback_frac: float = 0.4
    # ...and how long AFTER the required wake time the window stays open. Without this bound the
    # window never closed: `now >= required_wake - wake_window_min` is true for the rest of the
    # day, WAKE_WINDOW is written to hold "until the user leaves the bed", and a bed exit needs
    # a Pod presence reading this account never produces. See SleepStateMachine.transition.
    wake_window_close_min: float = 60.0
    # Post-wake circadian light dose: hold the dawn bulbs bright + the therapy lamp ON for this
    # many minutes AFTER you've surfaced, then stand them down. Dawn-simulation trials hold light
    # for ~20 min past wake to lock in alertness (Gabel 2014; SAD light-box dosing 30–60 min).
    post_wake_light_min: int = 20
    # Pressing "I'm awake" starts a bright-light dose on the therapy lamp (smart plug / Hue
    # therapy plug) for this long. 30 min at ~10,000 lux is the standard morning dose
    # (Terman & Terman 2005). Only inside the morning window below: bright light before the
    # core-temperature minimum shifts the body clock LATER, the opposite of the point, so an
    # "I'm awake" at 03:00 gives no light. Naps never get it.
    wake_light_dose_min: float = 30.0
    wake_light_earliest_hour: float = 4.5
    wake_light_latest_hour: float = 13.0
    # Active cool-snap on waking (OPT-IN): once you're CONFIRMED up, briefly run the bed cold to
    # kill residual sleepiness via a cool-skin alerting stimulus (Te Lindert & Van Someren 2018) —
    # the same lever that makes warm skin sleep-permissive, run in reverse. Plausibly well-suited
    # to a hot sleeper. OFF by default because it changes what the bed does around your alarm;
    # turning it on emits ThermalIntent.WAKE_COLD_SNAP during the post-wake phase, bounded by the
    # usual slew/clamp chain. Gated on CONFIRMED wake, so it can never cool you while asleep.
    wake_cold_snap_enabled: bool = False
    wake_cold_snap_f: float = 62.0   # post-wake cool target (absolute, not an offset from neutral)
    wake_cold_snap_min: int = 10     # how long to hold it after you surface
    induction_minutes_normal: int = 30
    induction_minutes_short: int = 15
    # On-demand onset induction: a small WARM nudge speeds sleep onset (cutaneous warming,
    # Raymann/Van Someren). Kept small + comfort-capped for a hot sleeper, then cooled once
    # asleep. ``onset_warm_nudge_f`` is °F above neutral; the cap bounds it.
    # Raised from 1.0 on user report that the cascade's warm peak was too mild. With the
    # learned neutral at 66.9 F the peak moves ~67.9 -> ~68.9 F. The comfort cap is lifted to 3.0
    # so the nudge is no longer pinned exactly AT its own ceiling, leaving the onset learner
    # headroom to explore further if a warmer peak keeps shortening latency.
    # Raised from 2.0/3.0 on direct user report that the go-to-sleep phase is not warm enough
    # ("we want it to get much warmer"), against a measured onset latency of 36.3 min versus a
    # 15 min target. With the corrected neutral of 69.0 F the warm peak moves ~71 F -> ~73 F.
    # The mechanism this is buying is cutaneous warming -> peripheral vasodilation -> core-temp
    # drop -> sleepiness (Raymann/Van Someren), and it is a BRIEF opener: the consolidate-cool
    # phase follows immediately, so this is not the temperature the night is spent at. That
    # matters for a hot sleeper whose own evidence records warm-end AWAKENINGS at 70-72 F --
    # those are maintenance temperatures, and induction is deliberately not clamped to the
    # comfort band for exactly this reason.
    onset_warm_nudge_f: float = 4.0
    onset_warm_comfort_cap_f: float = 6.0
    # 3-phase onset induction (cold settle -> brief warm pulse -> consolidate cool). The opener
    # drives the bed genuinely cold to shed a hot sleeper's heat and prime peripheral
    # vasoconstriction, so the brief warm pulse yields a stronger vasodilation contrast (core-temp
    # drop -> sleepiness); it then cools again to consolidate. Durations are minutes-in-bed; on a
    # short night (DAMAGE_CONTROL) both phases are compressed (see induction.py). The really-cold
    # target itself lives on the learnable SetpointProfile as ``onset_cold_settle_f``.
    # NOTE: `induction_cold_settle_min` is not read anywhere. The cascade in induction.py is
    # TWO phases (warm nudge -> consolidate cool), not the three this once described. Left in
    # place rather than deleted because the onset learner's stored rows reference the tunable
    # name, but it does not influence behaviour -- do not tune it expecting an effect.
    induction_cold_settle_min: int = 12
    induction_warm_pulse_min: int = 10
    # How far below the sleeping neutral the post-opener settle goes (F). 0 = settle AT the
    # temperature you sleep at; it was 2.0 (68 F for a 70 F neutral), which felt freezing.
    induction_cool_dip_f: float = 0.0
    #: In Auto, nothing while you fall asleep (bedtime curve, warm start, room bias) runs more
    #: than this above your learned temperature (water F); not above it at all after a cooler
    #: change by hand tonight or on the last 3 nights. A warmer change of yours still wins.
    #: 2026-12-23 the bedtime curve took the bed to +30 (90 F) against an 82 F neutral and was
    #: turned down three times in the next two hours.
    induction_max_over_neutral_f: float = 2.0
    onset_cold_settle_temp_f: float = 60.0  # really-cold opener target (seeds the profile)
    # Nap mode thresholds (literature-backed: Brooks & Lack 2006; Patterson 2023).
    nap_power_max_min: int = 25      # <= this -> power nap (stay light, avoid SWS, cap wake)
    nap_cycle_min_min: int = 60      # >= this (up to ~110) -> full-cycle nap, smart-wake light
    nap_cycle_target_min: int = 90   # one NREM-REM cycle
    nap_late_hour: int = 16          # naps starting at/after this hour can erode night sleep
    nap_inertia_buffer_min: int = 20 # advise this buffer before anything critical post-nap
    stale_data_seconds: int = 420  # ~7 min; refuse to act on data older than this
    wake_recovery_minutes: int = 20
    # Live telemetry cadence. The dashboard snapshot (sensor + device health) is refreshed
    # on a fast, decoupled tick so the UI never shows data older than this — independent of
    # the slower control-decision cadence. Kept under the Eight Sleep cloud's own ~30s
    # user-data update floor; polling faster catches each new cloud value sooner (the
    # diminishing-returns floor is the cloud itself — true sub-30s telemetry needs Tier 1
    # raw capture). The heavier device-data poll (water/online/priming) stays slower.
    live_telemetry_seconds: float = 15.0
    live_device_refresh_seconds: float = 60.0
    telemetry_stale_seconds: float = 30.0  # flag the snapshot if sensor data exceeds this age
    # Thermal-response health check: confirm the bed is ACTUALLY heating/cooling using the
    # Hub's own water-derived `device_level` (NOT cover-side bed temp, which tracks ambient).
    # Verified live: under max cool the device level fell ~5 levels/min; under heat it climbed
    # to +100. A flat device level while commanded to change => fault (low water/cover/hardware).
    thermal_at_target_margin: int = 8       # |target-device| <= this => at setpoint (healthy)
    thermal_response_window_min: int = 8     # window over which to judge progress toward target
    thermal_min_progress_levels: int = 5     # min level movement toward target to count responsive
    # Predictive awakening pre-emption: detect the slow pre-arousal DRIFT (trends over a short
    # window) before a full awakening, to buy lead time for a gentle SETTLE_COOL nudge.
    # Consecutive agreeing ticks before an ESTIMATED sleep stage is switched. Stages are
    # physiologically persistent (15-30 min bouts), so a label changing every 30 s tick is noise:
    # measured 2026-08-27, 233 flips over 686 maintenance ticks, 80% of them light<->deep from
    # ordinary beat-to-beat HR variation across the boundary. Each deep->light flip also fires a
    # `stage_regression` vote in the wake detector, so the churn manufactures wake evidence
    # (93 such flips that night). AWAKE is exempt -- see SleepController._hold_stage.
    # Randomized, blinded n-of-1 trial of CONTROLLER POLICIES (sleepctl/eval/trial.py). OFF by
    # default: it changes what the bed does on a schedule the user does not choose, so it is
    # opt-in. Turning it on is what makes a change to this system falsifiable rather than a
    # plausible story told over n=1 nights.
    controller_trial_enabled: bool = False
    trial_seed: str = "sleepctl-n-of-1"
    stage_hold_ticks: int = 2
    precursor_window_min: float = 4.0          # rolling window for trend fits
    precursor_hr_creep_slope: float = 0.6      # bpm/min rise => autonomic arousal building
    precursor_hrv_decay_slope: float = -0.8    # ms/min fall => sympathetic shift
    precursor_move_rise_slope: float = 0.02    # /min rise in micro-movement => restlessness
    precursor_bed_warm_slope: float = 0.15     # °F/min bed warming trend
    precursor_resp_cv_rise: float = 0.08       # breathing-rate CV => losing regularity
    precursor_preempt_threshold: float = 0.40  # combined score that triggers a pre-empt
    # Evidence (Busek 2005, PMID 16163654): a rise in HRV spectral energy is the EARLIEST,
    # strongest precursor of cortical arousal -> weight HRV decay highest, HR/movement next.
    precursor_w_hrv: float = 0.26
    precursor_w_hr: float = 0.18
    precursor_w_move: float = 0.20
    precursor_w_bed: float = 0.16
    precursor_w_resp: float = 0.10
    # Sleep-instability (CAP-rate proxy): density of micro-movement bursts in the window.
    # In unstable windows (Zucconi 1995, PMID 7797629) awakenings cluster, so pre-empt sooner.
    precursor_instability_move: float = 0.25   # movement above this = a burst
    precursor_instability_gain: float = 0.12   # lower the pre-empt threshold by up to this
    # Maintenance "settle" nudge: a SMALL, comfort-bounded thermal move at a vulnerable moment.
    # SIGNED + learnable per phenotype: cutaneous warming can suppress awakenings (Raymann 2008,
    # DOI 10.1093/brain/awm315) yet over-cooling drives alertness (Fronczek 2008,
    # DOI 10.1093/sleep/31.2.233) -> the controller learns the sign/magnitude that prevents
    # THIS user's awakenings. Default cool (hot sleeper), bounded by the cap.
    maintenance_settle_nudge_f: float = 0.0    # <0 cooler, >0 warmer (relative to neutral)
    # COOLING AS PREVENTION IS OFF until the temperature trial says otherwise. 2026-09-19: the
    # bed sat at the settle temperature (68.3F) and the user woke from COLD at 00:17 and 01:01,
    # then warmed it by hand to 80F. The controller's only prevention move was to cool further.
    # With this False the learned settle nudge is clamped at >= 0 and the pre-empt holds neutral.
    settle_cooling_allowed: bool = False
    # Hard floor on the water in MAINTENANCE / WAKE_RECOVERY: half a degree above the 68F that
    # woke this user cold, below the 69F their record calls their best sleep. Induction keeps
    # its short dip (they fell asleep through it); the floor is for the hours that follow.
    # 69.0 since 2026-09-21. Pooled over every recorded night, the awakening rate per
    # maintenance tick runs 5.7% at 68.0 F and 1.8% at 69.0 F -- three times worse one degree
    # down -- and the user's standing complaint is being woken COLD. Nothing at night goes
    # below the best temperature ever measured on them.
    maintenance_floor_f: float = 69.0
    #: Induction may dip this far below the night floor and no further (its closed loop on the
    #: bed SURFACE otherwise winds the water down to the device minimum; see
    #: SleepController._apply_session_bounds).
    induction_floor_drop_f: float = 2.0
    #: Minutes of a positively EMPTY bed after the wake time that end the night, whatever the
    #: wearable says (it usually stops streaming once the sleeper is up).
    morning_empty_end_min: float = 15.0
    # The bed must read empty this long before the state machine counts a bed exit around the
    # wake (a single dropped presence read is not someone getting up).
    bed_exit_morning_persist_min: float = 3.0
    #: How far above the measured NEUTRAL a maintenance target may be clamped to, when that is
    #: warmer than the comfort sweep's own warm edge.
    #:
    #: The sweep (2026-08-28) put the warm edge 0.5 F above neutral, and the comfort clamp
    #: applies in MAINTENANCE and WAKE_RECOVERY -- so no night-time target above 69.5 F has
    #: ever been reachable, by the learner, by the n-of-1 trial, or by the controller. That is
    #: why the evidence table has thousands of ticks at 68-69 F and a hundred above it: the
    #: clamp is the reason the warm side is unmeasured, and "we have no evidence up there" then
    #: reads as a reason not to go. Meanwhile the setpoint learner has been asking for 74.4 F
    #: every night, and on 2026-09-19 the user woke cold and set the bed to 80 F by hand.
    #: The cold side of the band stays exactly where the evidence put it.
    comfort_clamp_warm_allowance_f: float = 3.0
    #: The night-time neutral sits this far above the comfort sweep's reading (see
    #: sleepctl.learning.comfort_feedback). The sweep measured 69.0 F awake; asleep, the user
    #: keeps waking cold there, and the pooled record runs 2.4 awakenings per 100 maintenance
    #: ticks at 69 F against 0.7 at 70 F -- the lowest of any temperature with real exposure.
    #: The whole band moves with it (settle, REM, deep bias, clamp, trial arms), so 70 F is
    #: tonight's floor of normal operation rather than a single warmer target.
    comfort_neutral_offset_f: float = 1.0
    #: The morning review's temperature answer moves the anchor further, night by night:
    #: too cold +1.0, a bit cold +0.5, right 0, a bit warm -0.5, too warm -1.0. The total offset
    #: never goes below the measured neutral nor above it by more than ``comfort_feedback_max_f``.
    comfort_feedback_enabled: bool = True
    comfort_feedback_max_f: float = 4.0
    comfort_feedback_since: str = "2026-09-22"
    #: An awakening while the bed sits at or below neutral is answered with warmth, not a hold.
    #: This user's reported reason for waking is cold, and WAKE_RECOVERY resolved to SETTLE_COOL
    #: -- which, with settle cooling switched off, is exactly neutral. So the one moment the
    #: system knew they had woken, it did nothing at all about the stated cause.
    #: Cold-awakening response: this much above neutral while recovering (2026-12 thermal
    #: review: +2 F, Raymann 2008 skin warming re-initiates sleep; this user rescued himself at
    #: 80 F twice), and tonight's floor rises to neutral afterwards (controller COLD RESCUE).
    wake_recovery_warm_f: float = 2.0
    #: ...and a PREDICTED awakening gets the same answer. The pre-empt resolved to SETTLE_COOL,
    #: whose target is neutral: on 2026-09-21 the detector pre-empted on 310 of 1,241
    #: maintenance ticks, and every one that fired while the bed sat warmer than neutral (REM
    #: warmth, a held target) COOLED the bed -- by up to 1.5 F -- at the moment it believed an
    #: awakening was building, in a user whose awakenings are cold ones. A settle now never
    #: cools while cooling is off (see ThermalController.resolve), and a pre-empt warms by this.
    preempt_warm_f: float = 0.5
    #: Share of pre-empt EPISODES withheld at random (logged as maneuver "preempt", applied=0),
    #: so the ledger can measure whether pre-empting prevents the awakening. Capped at 0.5.
    preempt_withhold_frac: float = 0.3
    #: Read by getattr with these defaults and never declared, so not tunable (2026-12 audit):
    #: the hours a wearable-only bed entry may start a session, and a nap's onset grace.
    presence_entry_start_h: int = 19
    presence_entry_end_h: int = 5
    nap_onset_grace_min: float = 22.0
    #: WAKE PREVENTION (docs/WAKE_PREVENTION.md). Heart-rate and movement signs of an arousal
    #: lead it by seconds (Bonnet & Arand 1997; Sforza 2000) while the water takes ~15 min to
    #: reach the skin, so a one-tick blip is no reason to move the bed: an evidence-based
    #: pre-empt starts only when it voted on this many of the last ``preempt_sustain_window``
    #: maintenance ticks (sustained restlessness: a slow state the bed can still answer).
    #: Predicted windows (recurring personal wake times, anticipatory) are slow by nature and
    #: start at once, ``reach time + skin lag`` ahead.
    preempt_sustain_ticks: int = 3
    preempt_sustain_window: int = 5
    #: The warm dose is LEARNED per episode from this ladder (learning.prevention: Thompson
    #: sampling on "no awakening within the horizon" of acted episodes)...
    preempt_dose_ladder_f: list = field(default_factory=lambda: [0.5, 1.0, 1.5])
    #: ...and ADDS to the phase schedule (it used to be swallowed by the late warmth: the larger
    #: of the two applied), up to this far above neutral in total.
    preempt_max_total_f: float = 2.5
    #: The Pod 3 reports a bed temperature, but it is the COVER UNDER THE BODY (79-86 F all
    #: night: skin heat, not the water and not comfort). Read as comfort it made the wake-risk
    #: "running_warm" / "near_personal_warm_threshold" and the precursor "bed_warming" votes
    #: fire on nearly every tick of 2026-12-02, so pre-emption stayed on for 6.5 h and -- since
    #: a pre-empt warms this user -- held the bed ~1.2 F warmer all night. Off until a reading
    #: that means bed comfort exists (the closed loop ignores it for the same reason:
    #: composite_feedback_enabled).
    bed_temp_comfort_signals: bool = False
    # STAGE-LABEL ACTUATION OFF (2026-09-25 steering audit). The bed used to change target on
    # every deep/REM label change (deep bias, REM warmth, "deepen"). With deep scored 0-4% and
    # REM 33-47% on this band, that was a label-driven toggle between 70.0 and 70.5 F, 17-39
    # moves a night, and the deep-deficit gate was open on 100% of maintenance ticks. Labels are
    # still scored, logged and shadow-steered; the bed now follows a SCHEDULE (neutral plus the
    # late-phase warmth below), a settle when an awakening is predicted or detected, and a
    # drift back to the schedule after a quiet spell. True restores the old label mapping.
    stage_label_actuation: bool = False
    # Late-phase warmth: up to +0.5 F over the last 3 h before the wake time (the alarm, or the
    # habitual wake from recent nights when none is set), ramped over 30 min. Late awakenings ran
    # at twice the early rate (1.5 vs 0.8 per hour, 09-18..09-21), the back of the night is
    # REM-rich and cold-vulnerable, the user's awakenings are cold ones, and mild skin warming
    # reduced early-morning wakefulness in Raymann 2008. Bounded by the comfort clamp.
    #: Raised 0.5 -> 1.0 F (2026-12 thermal review): neutral to +1 F in the last third is the
    #: supported range (Raymann 2008); clearly warm late (Moyen 2024) added awakenings, so the
    #: comfort clamp's warm allowance still caps it.
    late_phase_warm_f: float = 1.0
    late_phase_before_wake_min: float = 180.0
    late_phase_ramp_min: float = 30.0
    # A manual temperature change from the phone is an instruction, not interference: hold the
    # user's level for this long, then resume control with the floor/ceiling it implied.
    user_override_hold_min: float = 60.0
    #: NIGHT COLD LIMIT. During a night, a setting more than ``night_cold_margin_f`` below the
    #: comfort range's cool edge (from any source: the Pod, the Eight Sleep app, ours; Auto or
    #: Manual) is honoured for ``night_cold_hold_min`` and then eased back to the cool edge.
    #: 2026-12-06 03:34-03:46 the Pod was stepped to max cold off a 97 F bed; Manual adopted it
    #: and held 56 F for two hours until the user woke cold at 05:47.
    night_cold_limit_enabled: bool = True
    night_cold_margin_f: float = 4.0
    night_cold_hold_min: float = 45.0
    # Outside a session the daemon leaves the bed alone: no writes, no guard. By day the bed is
    # the user's and the app's; the session's last level lapses with its override duration.
    idle_pod_writes: bool = False
    # ...and the DEEPER settle used while actively PRE-EMPTING an awakening, as opposed to
    # settling after one. The ordinary -1.0 F lands at 68.0 F against a measured band of
    # 67.0-69.5 F -- only 40% of the way to the cool edge, and small enough that 12 of 23
    # prevention failures showed NO measurable bed movement at all. This reaches the cool edge,
    # where the comfort clamp bounds it: 67.0 F is itself the evidence-backed floor, a full 3 F
    # above the 63-64 F water that is recorded as waking this user.
    # Bounded by maintenance_settle_cap_f like the learned nudge, so this saturates AT the
    # cap rather than routing around it: 69.0 - 2.0 = 67.0 F, the cool edge exactly.
    preempt_settle_nudge_f: float = -2.0
    maintenance_settle_cap_f: float = 2.0
    # Environmental pre-compensation: feed-forward bed bias from tonight's outdoor forecast so
    # the bed is ahead of an overnight heat soak (hot sleeper) instead of chasing it.
    precomp_hot_threshold_f: float = 62.0      # overnight mean outdoor above this => cool bias
    precomp_cold_threshold_f: float = 40.0     # below this => warm bias
    precomp_f_per_deg: float = 8.0             # °F outdoor per 1°F of bed bias
    precomp_max_bias_f: float = 2.0            # cap the feed-forward bias
    # Follow the BEDROOM, not just the forecast: when the Pod reports the room temperature, the
    # feed-forward bias comes from it (room colder than your usual -> bed warmer), by a slope
    # learned from your own comfort (sleepctl.learning.room_comfort), within the cap above.
    room_comfort_enabled: bool = True
    # THE THERMAL STRATEGY (sleepctl/learning/thermal_strategy.py, docs/THERMAL_STRATEGY.md):
    # last night's wrist temperature -> tonight's starting offset (warm-only until validated), the
    # room's TREND -> warmth ahead of a falling room, a colder room -> an earlier/stronger wake
    # warm-up and an earlier onset pre-warm, a fever night -> a wider warm side and no comfort
    # learning. Every term is bounded and 0 when its signal is missing; off = today's behaviour.
    thermal_strategy_enabled: bool = True
    # The closed loop on the measured bed SURFACE (sleepctl/controller/surface_loop.py) runs in
    # SHADOW mode: computed and logged every tick beside the real command, never actuated. True
    # adds its bounded correction to the bed (only after the shadow nights meet the criteria in
    # docs/THERMAL_STRATEGY.md).
    surface_loop_live: bool = False
    # STEADY HOLD (sleepctl/controller/steady_hold.py): when YOU set a level -- Manual mode, or
    # a change of yours being held in Auto -- the measured bed surface is held where that level
    # put it (slow, bounded corrections of the level; warmer with full authority, cooler with
    # half). LIVE by default; False = the level is held exactly as written, as before.
    surface_hold_live: bool = True
    # SIMPLE MODE (2026-12-05: "the temperature mechanism feels completely random"). The bed is
    # your learned temperature (comfort_revealed), a warm start at bedtime and a gentle rise
    # before the alarm. Autopilot's curve, pre-emption, steering, cold rescue, weather/room
    # adjustments, trials and the onset/wake explorers stop moving the bed (they keep recording);
    # a change you make holds until you change it again or the night ends. docs/SIMPLE_MODE.md.
    # Off in the library (the engine's tests exercise every system); the live daemon turns it ON
    # (run_daemon.py) unless the Settings toggle ``simple_control`` is false.
    simple_control: bool = False
    simple_bedtime_warm_f: float = 2.5
    simple_wake_warm_f: float = 2.0
    simple_min_f: float = 60.0
    simple_max_f: float = 95.0
    simple_hold_night_min: float = 720.0      # "until the night ends" for a change you make
    # "Snooze" on a ringing wake: bed vibration, lights and phone stop for this long, then
    # start again (1-30; the app can ask for another length).
    wake_snooze_min: int = 9
    # Accurate sleep-onset detection (asleep vs lying in bed awake). Onset is only declared
    # after a *persistent* run of multi-signal sleep evidence; onset is back-dated to its
    # start so latency reflects when you actually fell asleep.
    onset_persistence_min: int = 10     # sustained sleep required (clinical persistent-sleep)
    # 2, not 3: respiration is PAYWALLED on this account (0 of 17k samples ever carried one), so
    # `respiration_slowed` and `respiration_regular` can never fire -- 2 of the 7 signals, and the
    # code's own strongest sleep-vs-quiet-wake discriminators. That left only `asleep_stage` and
    # `stillness` dependable, so a 3-signal bar needed an intermittent third to hold for 10
    # UNBROKEN minutes and onset could never confirm (observed: a full night stuck in INDUCTION).
    # Compensated by the tighter stillness bar below. Revisit if RSA-derived respiration lands.
    onset_min_signals: int = 2          # of: asleep stage, HR drop, stillness, slowed resp, HRV rise
    # Onset must show EVIDENCE OF A TRANSITION, not merely a state compatible with sleep.
    # `asleep_stage` + `stillness` alone confirmed onset on a user lying awake and still for an
    # hour (2026-08-06, self-reported): quiet wakefulness and light sleep are near-identical on
    # HR/HRV/actigraphy medians, so only the CHANGE distinguishes them.
    onset_require_transition: bool = True
    onset_hr_drop_bpm: float = 3.0      # HR below awake-in-bed baseline
    onset_still_movement: float = 0.10  # movement at/under this = stillness (tightened from 0.15
                                        # to offset the lower onset_min_signals above)
    onset_movement_unreliable: float = 0.45  # above this, BCG HR/HRV/RR are untrustworthy
    onset_hrv_rise_frac: float = 0.08   # HRV this fraction above awake baseline
    onset_min_stage_conf: float = 0.4   # ignore low-confidence stage labels
    onset_resp_regular_cv: float = 0.06  # breathing-rate CV at/under this = regular (asleep)
    # ...and a VETO at/above this. Respiratory rate variability is the strongest wake/sleep
    # discriminator available without EEG -- RRV is greatest in wake and falls progressively with
    # sleep depth -- and it is the only signal that actually separated these states in this
    # user's own data. Measured 2026-08-06, awake-in-bed (self-reported) vs asleep:
    #
    #     heart rate            76.0  vs  73.0 bpm   (4% apart -- useless)
    #     actigraphy PIM        0.49  vs  0.42       (17% apart -- useless)
    #     respiration CV        0.236 vs  0.053      (4.5x apart)
    #
    # Wrist actigraphy's documented wake specificity is <=36%, so "still + the stager says light"
    # will always be satisfiable while awake. Irregular breathing is positive evidence AGAINST
    # sleep, so it vetoes onset outright rather than being outvoted. 0.15 sits in the empty gap
    # between the two measured populations.
    onset_resp_irregular_cv: float = 0.10
    # ...measured over this many respiration samples, NOT the 6-sample window used for the
    # positive `respiration_regular` vote. The timescale is the whole point: at 6 samples the
    # awake and asleep CV distributions OVERLAP (awake median 0.145 vs asleep 0.031 looks like a
    # 4.7x win, but individual windows are unreliable), because breathing looks locally smooth
    # even when awake. Separation only appears once the window is long enough to see the slow
    # drift. Swept on real data from 2026-08-06:
    #
    #     window   awake CV   asleep CV   separates?
    #        6       0.145      0.031     no (overlap)
    #       10       0.186      0.042     no (overlap)
    #       15       0.183      0.046     yes -- vetoes 83% of awake windows, 0% of asleep
    #       20       0.200      0.050     yes -- vetoes 100% of awake, 0% of asleep
    #
    # At ~63% respiration coverage 20 samples is roughly 30 min in bed, so the veto engages
    # after that -- which is precisely when the false onsets occurred (21 and 50 min in), while
    # leaving a genuinely fast onset free to confirm before it has data.
    onset_resp_cv_window: int = 20
    # A single non-qualifying sample used to reset the whole persistence run to zero. That makes
    # the 10-minute requirement mean "the 2-of-N test fires on EVERY sample without exception",
    # not "sleep held for 10 minutes" -- and the HR-derived signals are per-sample noisy, so with
    # ~2 samples/min the run essentially cannot survive. Measured on the night of 2026-08-27,
    # with ACC and PPI down and only HR available: 22 UNBROKEN minutes of LIGHT staging with HR
    # drifting 70->63, and the run was reset 6 times, reaching at most 4.0 min. Onset never
    # confirmed, so the controller never left INDUCTION and wake detection/prevention -- which
    # live in MAINTENANCE -- never armed at all.
    #
    # So a lapse is now TOLERATED rather than fatal, bounded by how long it lasts. Every
    # POSITIVE piece of wake evidence still resets the run outright: bed exit, gross movement,
    # respiratory irregularity, and an AWAKE stage label. This only forgives the absence of
    # evidence, never its contradiction.
    onset_break_tolerance_min: float = 3.0
    # The awake-in-bed HR reference when the stager never labels AWAKE: the median heart rate
    # over the first N minutes after bed entry (see SleepOnsetDetector._awake_baseline).
    onset_entry_ref_min: float = 5.0
    # Bounded fallback: this many continuous minutes scored asleep (no AWAKE, lapses under the
    # break tolerance) at a heart rate no higher than the awake-in-bed reference confirms onset
    # on its own. 0 disables.
    onset_stage_fallback_min: float = 30.0
    onset_stage_fallback_hr_margin_bpm: float = 2.0  # the run's median HR must sit this far under the awake reference
    # ...and a run that survives purely on that tolerance must not confirm. At least this many
    # samples within the run have to carry a TRANSITION signal (see TRANSITION_SIGNALS), so
    # confirmation still rests on evidence of an actual descent into sleep, sampled across the
    # whole run rather than demanded of every single tick.
    onset_min_transition_hits: int = 3
    # --- vitals-based sleep-stage estimate (external HR sensor, e.g. Polar Verity Sense) --------
    # When the Pod provides no sleep stage (staging unavailable/paywalled) but a fresh HR feed is
    # present, derive a COARSE stage (AWAKE/LIGHT/DEEP; never REM) from HR/HRV/movement so onset
    # detection + all maintenance-time steering can engage off the wearable alone. Only overrides a
    # stage that is UNKNOWN -- a real Pod stage always wins -- and its confidence is capped below a
    # Pod label so downstream trust stays appropriately soft. See sleepctl/controller/state_estimator.py.
    estimate_stage_from_vitals: bool = True
    est_stage_awake_movement: float = 0.25   # movement at/above this => AWAKE
    est_stage_awake_hr_delta: float = 6.0    # HR this far above the sleep baseline => AWAKE
    est_stage_deep_hr_delta: float = -3.0    # HR this far BELOW the sleep baseline => DEEP-eligible
    est_stage_deep_movement: float = 0.06    # movement at/under this (sustained) => DEEP-eligible
    est_stage_deep_sustain: int = 4          # consecutive quiescent frames required to call DEEP
    est_stage_max_conf: float = 0.5          # cap heuristic-estimate confidence below a real Pod stage
    # --- target stabilizer (trial arm C: hysteresis + minimum dwell) ---------------------------
    # Measured 2026-08-23/24: 46/53 and 31/36 consecutive thermal interventions were DIRECTION
    # REVERSALS, several inside the same minute. Cause is upstream -- the inferred stage flips
    # every 1-2 min (15-25 flips/h against a CV-validated ~1.1/h), each flip re-targets the bed,
    # and the bed hunts all night. The existing oscillation guardrail cannot see it: it ignores
    # reversals below guardrail_oscillation_min_delta_f (0.75F) and these were all sub-threshold,
    # so it flagged one of thirty-one.
    #
    # This damps the OUTPUT rather than the estimator, so it is testable as a controller policy
    # without touching staging (the two are validated separately -- physiological validity vs
    # control utility). A move must clear a deadband to happen at all, and a move that REVERSES
    # the last direction must additionally wait out a minimum dwell.
    target_stabilizer: bool = False          # arm C enables it; default off so B is unchanged
    stabilizer_deadband_f: float = 0.4       # ignore proposed moves smaller than this
    stabilizer_min_dwell_min: float = 12.0   # min minutes before REVERSING direction again
    # ...but NOT while pre-empting an awakening. A pre-emptive move is almost always a reversal
    # (the bed is drifting toward the cool edge, prevention wants to warm), so the dwell above
    # swallowed precisely the most time-critical moves: on 2026-08-27, 235 of 294 pre-empting
    # ticks resolved to HOLD and the prevention-timing check measured the pre-cool arriving at a
    # median 7.8 min against a median 4.6 min to the awakening. The dwell exists to damp ordinary
    # thermal hunting over many minutes; an imminent awakening is not that. The DEADBAND still
    # applies either way -- a move the bed cannot resolve is not worth making at any urgency.
    stabilizer_preempt_bypass: bool = True
    # --- wearable-inferred bed entry (Pod presence unavailable) --------------------------------
    # IDLE -> INDUCTION normally requires ``frame.presence is True``. On an account without an
    # Autopilot membership the Pod NEVER reports presence -- it is None forever -- so that gate can
    # never open and the controller can never start a night on its own. Measured 2026-08-22..25:
    # presence was None on 8831/8831 samples across four nights, and the only two nights that ran
    # at all were the two the user pressed "Help me fall asleep" by hand. The other two were spent
    # entirely in IDLE with the wearable streaming a completely normal night of physiology.
    # When enabled, sustained LIVE wearable physiology may stand in for Pod presence. Deliberately
    # strict, because a band left on a charger reporting a flat line previously produced a night's
    # worth of fake DEEP: HR must be plausible AND actually varying, for several consecutive ticks.
    # --- abandoned-session timeout -------------------------------------------------------------
    # The stale-data guard returns EARLY, before the state machine steps, so while it is active
    # the machine is FROZEN in whatever state it was in. A session whose physiology then never
    # comes back therefore persists indefinitely. Measured 2026-08-26: the wearable produced 25
    # HR samples at 19:00, the controller entered INDUCTION on them, the feed died, and it held
    # INDUCTION for ~10 hours -- commanding the bed all night on no evidence and reporting a
    # nonsense 634-minute sleep-onset latency. Entering a session got easier with wearable bed
    # entry, so leaving one cleanly matters more, not less. 0 disables.
    session_abandon_min: float = 60.0
    #: ...but with the no-signal curve on (curve_when_blind), a night needs no physiology: a
    #: session in the night window (from ``bedtime_ready_from_hour`` to ``abandon_night_end_hour``)
    #: is kept until ``curve_session_max_h`` after bed entry. 2026-12-09 the rule ended a
    #: heart-rate-less session at 00:20, 55 min after getting in, and the evening get-in hold put
    #: the sleeper on dial -2 (~76 F) for four hours.
    curve_session_max_h: float = 10.0
    abandon_night_end_hour: int = 10
    wearable_bed_entry: bool = True
    wearable_bed_entry_min_ticks: int = 5      # consecutive qualifying ticks before bed entry
    wearable_bed_entry_hr_lo: float = 30.0     # implausible below this => not a worn sensor
    wearable_bed_entry_hr_hi: float = 120.0    # implausible above this for lying down
    wearable_bed_entry_min_hr_range: float = 2.0  # HR must MOVE this much across the window

    # --- BED EXIT on wearable evidence (sleepctl/controller/bed_exit.py) -----------------
    # The mirror image of wearable bed ENTRY above, and it was missing entirely: `arousal.py`
    # can only reach OUT_OF_BED via `presence is False`, which on an account without an
    # Autopilot membership never happens. So sessions could start on wearable evidence but only
    # ever end on a deadline. Measured on the published nights: 2026-08-27 stayed in
    # induction/maintenance until 11:21 with 276 ticks above 95 bpm, and 2026-08-25 spent its
    # ENTIRE active span in daytime, last tick 18:37 -- hours of conditioning an empty bed, and
    # a morning of walking-around physiology folded into every statistic computed for the night.
    bed_exit_window_min: float = 10.0          # trailing window graded for "up and about"
    bed_exit_persist_min: float = 5.0          # evidence must hold this long before acting
    bed_exit_hr_only_persist_min: float = 15.0  # longer hold when heart rate is the only channel
    bed_exit_hr_excess_bpm: float = 18.0       # bpm above THIS night's lying baseline
    bed_exit_hr_ceiling: float = 95.0          # sustained above this is nobody asleep
    bed_exit_motion_threshold: float = 0.25    # movement index counted as "actually moving"
    bed_exit_active_fraction: float = 0.6      # share of the window moving => up, not turning
    bed_exit_ends_session: bool = True         # act on it, rather than only reporting it
    # Inside the WAKE WINDOW the deadline outranks the bed-exit rule, so a person who is up
    # before their alarm keeps the session alive until the window closes. 2026-09-20: up at
    # 04:25, working out at 130-150 bpm from 05:28, session open until 05:45. Evidence that
    # has held this long in the window is someone who has already woken, and ends it.
    bed_exit_wake_window_persist_min: float = 15.0
    # A bed exit in the MIDDLE of the night (a bathroom trip, a glass of water) PAUSES the night
    # instead of ending it: the session, sleep onset, hypnogram and alarm are kept, the bed holds
    # its temperature, and coming back resumes the same night (the time away is wake after sleep
    # onset). Ending it ran the morning close-out at 2 am on half a night -- summary, learners,
    # trial outcomes -- and opened a second "night" on return; Eight Sleep fragments its own
    # sessions the same way (2026-12-01: dropped at 00:08 while the sleeper never left the bed).
    # Away longer than this, or a wake window opening, ends the night as before. 0 = old rule.
    bed_exit_pause_max_min: float = 90.0
    # ...but BEFORE sleep onset (INDUCTION) a trip out of bed may last only this long: lying
    # down for a while in the evening and getting up again ends that session.
    induction_exit_pause_min: float = 10.0
    # AFTER THE WAKE-UP (the alarm; else the habitual wake; else from ``morning_from_hour`` until
    # the evening's ``presence_entry_start_h``) heart rate held ``bed_exit_hr_excess_bpm`` above
    # the night's own sleeping rate, with the stager calling the window awake, is someone up:
    # an ordinary morning is 70-90 bpm, under the 95 bpm lying ceiling, so without this rule a
    # morning with the Watch on and the Pod's presence unknown ended only on a deadline
    # (2026-12-11 ran to 12:12, 2026-12-13 to the window's close). Never applies before the
    # wake-up time, so it cannot end a night early.
    bed_exit_morning_hr_persist_min: float = 15.0
    # ...with the stager calling the window awake, or by at least this much whatever it says
    # (the HR-only stager follows a still morning up and calls a steady 80 bpm LIGHT).
    bed_exit_morning_sure_excess_bpm: float = 25.0
    morning_from_hour: int = 7
    # A session that has not reached sleep onset, opened by the wearable ("lying still"), ends
    # once the wearable has said "not lying still" (moving, >= the entry ceiling, or swinging)
    # continuously for this long, with the Pod not saying someone is on the bed. The evening
    # lie-down at 17:30 that never ended merged into the night. 0 disables.
    bed_exit_induction_up_min: float = 15.0
    # Entry is a different question: someone who just lay down still has a walked-up heart rate
    # but IS lying still, so stillness is the gate and the ceiling sits far below the 120 bpm
    # that let a morning of walking around open a brand-new "night" every day.
    bed_entry_max_active_fraction: float = 0.4
    bed_entry_hr_ceiling: float = 95.0
    bed_entry_max_hr_spread: float = 30.0     # max-min HR across the entry window; wider = moving about
    bed_entry_min_worn_ticks: int = 5         # HR-carrying ticks needed before entry can be judged

    # --- SETTLE RELEASE (sleepctl/controller/maintenance.py) ----------------------------
    # STABILIZE resolves to "hold the last target", so every settle nudge RATCHETS the bed
    # down and it never comes back. Measured 2026-09-18: the bed spent 828 of 949 maintenance
    # ticks (87%) at 68F while pre-emption was active on only 21% of them -- and pre-emption
    # moved the bed TWICE in 196 firings, because the bed was already sitting at the settle
    # temperature and had nothing left to give. Releasing back to the measured neutral after a
    # quiet spell both restores that headroom and stops the night being spent a degree below
    # the temperature this user's own record calls their best sleep.
    settle_release_enabled: bool = True
    settle_release_after_min: float = 20.0    # quiet minutes before the bed relaxes to neutral

    # --- HYPNOGRAM PLAUSIBILITY (sleepctl/controller/hypnogram.py) -----------------------
    # Stage hysteresis damps flapping BETWEEN sleep stages but exempts every transition through
    # AWAKE, in both directions -- deliberately, so a wake label is never delayed. A stage that
    # oscillates THROUGH awake therefore bypasses it entirely, which is what 2026-08-30 did for
    # hours: R A R A R A, ending at 69.0% REM and 0.4% deep, with the architecture accrual
    # reporting 336 min of REM so in-night steering defended a surplus that did not exist.
    # These constrain WHEN a stage is possible rather than how fast it may change, and they can
    # only ever reclassify REM/DEEP down to LIGHT -- never touch an AWAKE label.
    hypnogram_constraints: bool = True
    # First REM follows onset by ~70-110 min in a normal adult; this floor sits well below that
    # so a genuinely short-latency night is not rewritten.
    rem_earliest_min: float = 35.0
    # Slow-wave sleep begins sooner, but not two minutes after getting into bed (2026-08-31).
    deep_earliest_min: float = 8.0
    # Sleep resumes through LIGHT and descends from there; it does not resume in REM.
    reentry_light_min: float = 5.0
    # ...but only after an AWAKENING: AWAKE held at least this long (first to last awake tick).
    # A movement burst reads AWAKE for about three ticks (the 60 s actigraphy window), and
    # treating each one as an awakening relabelled 4,507 EEG-scored REM ticks on held-out
    # BIDSleep nights (scripts/eval_live_staging.py); 2 min lifts REM recall 0.37 -> 0.46.
    reentry_min_awake_min: float = 2.0
    # ...or AWAKE again within this many minutes of the last awake tick, however brief: that is
    # the 2026-08-30 R A R A oscillation the rule exists for. Costs 0.02 REM recall held out.
    reentry_recurrent_awake_min: float = 5.0
    # While the onset detector is still deliberating, a run of adopted sleep this long stands
    # in for onset (deep_earliest_min / rem_earliest_min then count from the run's start).
    # Waiting for the detector's confirmation erased 2,415 held-out ticks that both the EEG
    # and the stager called deep -- the front-loaded first-cycle N3. 0 = wait for the detector.
    provisional_onset_min: float = 10.0
    # A DEEP bout begins only after this many continuous minutes of LIGHT (see hypnogram.py).
    deep_reentry_light_min: float = 3.0
    # Learned wearable stager (sleepctl/ml/sleep_staging, trained on PhysioNet sleep-accel). Preferred
    # over the heuristic above when its weights are bundled and enough HR history exists; falls back
    # to the heuristic otherwise. Confidence capped below a real Pod stage (staging from a wrist HR
    # feed is genuinely coarse -- see the CV metrics in docs). HR-only by default so it works with the
    # Verity alone; the iPhone's motion keeps feeding the wake/arousal detectors separately.
    use_learned_stager: bool = True
    #: The live stager. "openvitals": the vendored OpenVitals model run on the night so far
    #: (ml.openvitals.live), personally re-tuned each morning against Apple's stages
    #: (learning.ov_calibration); it falls back to the learned stager below whenever it has no
    #: answer (under 20 min of night, no heart rate near now). "learned": the older stager only.
    #: Measured 2026-12-01 vs Apple: OpenVitals live 0.42 kappa, the learned stager 0.24.
    live_stager: str = "openvitals"
    #: The Pod's stage is 30-40 min late. True: it stops overriding the live estimator once
    #: that estimator has beaten it on this sleeper's own nights (learning.live_sources: five
    #: nights head to head, +0.05 kappa, half the nights won). False: the Pod's label always
    #: wins when its heart-rate sample is fresh, as before.
    pod_label_learned_order: bool = True
    # SleepECG (sleepctl.ml.oss_sidecar): a second live vote from heart-rate VARIABILITY when
    # beat intervals are flowing (the Verity's PPI). Blended into OpenVitals' posterior with
    # this weight; alone (nrem -> light) when OpenVitals has nothing. Needs .run/venv-oss.
    sleepecg_live_enabled: bool = True
    sleepecg_weight: float = 0.4
    # The sleeper's age and sex (0 female, 1 male) for SleepECG's classifier; None = unknown.
    user_age: "int | None" = None
    user_sex: "int | None" = None
    stager_min_hr_samples: int = 5           # need at least this many recent HR samples to trust it
    est_model_conf_cap: float = 0.7          # cap the learned model's stage confidence
    # Feed a movement signal into the stager's HR+motion variant. Kept OFF -- for a MEASURED
    # reason rather than the original unit-mismatch worry. Final CV, all 31 subjects / 25,663
    # epochs (an earlier read of this used a 5,711-epoch partial set and is superseded):
    #
    #                        4-class k   wake k   deep MAE   onset MAE
    #   HR only                 0.436     0.450     23.0m       5.4m
    #   HR + motion             0.455     0.516     26.5m       6.7m
    #   HR + motion scale-free  0.444     0.536     28.5m       5.3m
    #
    # On the full data motion DOES help staging (+0.019 kappa) and wake (+0.066) -- more than it
    # did on the partial set -- but it still degrades the two outputs the controller actually
    # consumes: realized deep minutes (23.0 -> 26.5 min error, the architecture steering's input)
    # and onset timing (5.4 -> 6.7 min). The decision therefore stands, but it is now a genuine
    # trade rather than a clear win, and is worth revisiting per-user.
    #
    # Motion buys wake detection (+0.077 kappa) but degrades precisely what the stager's output is
    # USED for: 4-class staging, realized deep minutes (which the architecture steering compares
    # against the ideal curve) and onset timing. And the controller does not need the stager for
    # wake anyway -- its arousal / wake-risk / precursor detectors already consume movement
    # directly, so that gain is largely redundant while the staging loss is not.
    # Note the scale-free variant BEAT absolute counts even though the Verity now supplies
    # unit-matched actigraphy, contradicting the assumption that matched units would win --
    # normalizing within the night evidently generalizes better across people.
    # Revisit per-user once enough of the user's own nights exist to evaluate on them directly.
    # Feed the wearable's motion to the learned stager. Was OFF because the model's activity
    # features are trained on actigraphy COUNTS while the only motion source was the iPhone's
    # 0..1 index -- a ~17x scale difference that would put the bundled (scale-sensitive)
    # hrmotion weights badly out of distribution.
    #
    # Both halves of that blocker are now resolved: the Polar PMD accelerometer supplies counts
    # in the training modality, and `_activity_series` refuses anything that is not
    # `activity_units == "counts"`, so a phone-only night silently falls back to HR-only exactly
    # as before. Measured in cross-validation, motion is worth wake_f1 0.450 -> 0.493 and
    # kappa 0.395 -> 0.417 -- and wake detection is the failure mode this system exists to fix.
    stager_use_motion: bool = True
    # Beat-interval HRV rescoring of REM vs deep (see controller.autonomic_rescoring): only a
    # low-confidence sleep label may be moved, and only on strong self-normalised evidence.
    autonomic_rescoring_enabled: bool = True
    # Deep calls from the beat-interval evidence only in this many minutes after onset (deep
    # is front-loaded; late in the night a vagal, still stretch is far more likely N2).
    autonomic_deep_window_min: float = 240.0
    autonomic_rescore_max_conf: float = 0.55
    # Let the interpretable (clock-free) heuristic upgrade a model "light" to DEEP when it has
    # positive physiological evidence -- sustained stillness plus HR below the trailing sleep
    # baseline. The learned stager's deep emission is suppressed by its own clock features after
    # the first ~100 min (measured: deep 0-2% live vs 0.60 CV recall; resetting only
    # minutes_since_onset moved max p_deep 0.008 -> 0.558), while the heuristic scored deep 17.7%
    # on the same night, inside the 15-20% literature range.
    #
    # OFF since the BIDSleep retrain: the stager now emits deep at about the EEG rate, and on
    # held-out BIDSleep nights replayed through the live path 7% of its upgrades were EEG deep
    # (58% light, 26% REM): deep precision 0.66 -> 0.57 and kappa -0.016 for +0.01 deep recall
    # (scripts/eval_live_staging.py, docs/LIVE_STAGING_EVAL.md).
    deep_corroboration: bool = False
    # --- staging chain additions (controller.stage_prior / deep_signature, 2026-12-15) ---
    # In a session after onset with no live heart rate and no fresh Pod stage, label the tick
    # from the prior hypnogram / the late-Eight-Sleep nowcast at confidence <= 0.35, flagged
    # weak: recorded and accrued, never steered by (the bed acts exactly as on UNKNOWN).
    stage_prior_fill: bool = True
    # Late Eight Sleep stages: backfill the night's architecture and nowcast the current stage
    # (fused with the live stager while its weight decays with the stage's age).
    stage_nowcast_enabled: bool = True
    stage_nowcast_weight: float = 1.0
    stage_nowcast_tau_min: float = 45.0
    # Label-shift correction of the live stager toward this sleeper's consensus deep/REM share
    # (adult norms until consensus nights exist), and modest context priors (+-30% max).
    stage_class_prior_correction: bool = True
    stage_context_priors: bool = True
    # Direct deep-sleep signature (stillness + HR at baseline + high RMSSD / regular breathing)
    # may upgrade LIGHT -> DEEP at 0.5; a flat heart rate with regular breathing doubts REM.
    deep_signature_enabled: bool = True
    # Probability gates on stage-driven steering (only when the chain carries probabilities):
    # deepen needs p(light) >= this and p(awake) < steer_max_awake_prob; defend needs
    # p(stage) >= this. The deep-bias cool is scaled by min(1, p / steer_prob_full).
    steer_min_stage_prob: float = 0.5
    steer_max_awake_prob: float = 0.3
    steer_prob_full: float = 0.7
    # Score the STORED night summary from non-causal staging (loop.restage.restage_night_offline:
    # the live window plus a 2.5 min lookahead) instead of the labels recorded live. OFF: on
    # held-out BIDSleep subjects it places stages better (4-class kappa +0.02, wake kappa +0.02,
    # deep and REM recall up) but calls more REM and deep, so per-night stage MINUTES -- what the
    # summary stores and the learners read -- get worse (REM error 45 -> 50 min/night).
    offline_night_staging: bool = False

    # Absolute-anchor wake test (see state_estimator._absolute_wake). Every other wake test is
    # relative to a TRAILING baseline, which a sustained HR elevation defeats -- the baseline just
    # rises with it. Against a labelled weightlifting session (band worn, HR to 168) the estimator
    # called it sleep 70.6% of the time, 17.6% of that DEEP, versus 17.7% deep during real sleep.
    # `resting + 25` separated them (67.1% of lifting caught, 2.3% of real sleep mislabelled).
    # OFF until the resting baseline is actually learned (it is None today) and the delta is
    # validated over several nights -- this drives the state machine and all thermal steering.
    est_stage_absolute_wake_enabled: bool = False
    est_stage_absolute_wake_delta_bpm: float = 25.0

    # Accelerometer wake evidence (see state_estimator._actigraphy_wake). Scored against HARD
    # labels -- the timestamps of messages typed during the night. Of 6 message-proven awakenings
    # in the 2026-08-04 sleep period the HR stager caught 2, labelling three of the misses REM
    # while the user was awake and typing. A single-minute PIM >= 5 test caught 6/6 while
    # flagging 9.8% of the period (38 min WASO vs the stager's 21.5). Requires wearable "counts"
    # units; the phone's 0..1 index is a ~17x different scale.
    #
    # ON. The 6 labels are positives only, so the 9.8%-of-night flagged rate is
    # plausible-WASO reasoning rather than a measured false-positive rate -- but leaving it off
    # is not the neutral choice it looks like. The in-night steerer consumes REM/deep ACCRUAL,
    # and the stager was crediting REM for time the user was demonstrably awake and typing; with
    # steering in its 'act' arm that mislabelled accrual actively drives thermal maneuvers. A
    # 6/6-vs-2/6 effect with a clear mechanism beats preserving a known-wrong baseline.
    # Re-evaluate against the first night's flagged rate: if WASO comes back implausibly high,
    # raise est_stage_actigraphy_wake_pim rather than disabling outright.
    # How far the device's actual heating level may drift from the commanded one before the
    # controller RE-SENDS it (see loop.cycle.pending_level). The controller used to command only
    # on a change of target, so any external driver -- here, an Eight Sleep bedtime schedule that
    # cannot be disabled without a subscription -- won permanently by simply outlasting us.
    # ~5 levels is about 1 degF, comfortably above normal tracking jitter.
    level_reassert_tolerance: int = 5

    est_stage_actigraphy_wake_enabled: bool = True
    # Restlessness ramp (accelerometer): bursts per 5 min at/above this multiple of the night's
    # own baseline density, with at least this many bursts, is a pre-arousal signal.
    precursor_ramp_ratio: float = 2.0
    precursor_ramp_min_bursts: float = 2.0
    precursor_w_ramp: float = 0.24
    # Smart wake: a movement cluster with the heart rate this far above the sleep baseline is a
    # surfacing moment the wake may use, whatever the stage label says.
    wake_liftable_hr_rise_bpm: float = 5.0
    # Accelerometer-derived breathing rate stands in for the beat-interval one when that is absent,
    # if its spectral concentration is at least this and the sample is at most this old.
    acc_resp_min_conc: float = 0.35
    acc_resp_max_age_s: float = 120.0
    est_stage_actigraphy_wake_pim: float = 5.0
    est_stage_actigraphy_wake_window_s: float = 60.0
    # The LABEL override alone (the wake detector's own motion witness keeps the values above).
    # Set only by the nightly replay (learning.motion_wake_tuning) after a held-out win.
    est_stage_motion_label_enabled: bool = True
    est_stage_motion_label_pim: Optional[float] = None   # None = est_stage_actigraphy_wake_pim
    # HARD clamp of the commanded target to the personal comfort band (from the comfort sweep /
    # repo.get_comfort_profile), applied only in MAINTENANCE/WAKE_RECOVERY. The guardrail only
    # WARNS about an out-of-band target and the sole hard clamp is the device's 55-110 F range,
    # which is meaningless when a real usable range spans ~2 F. Without sensed bed temperature
    # (paywalled) the thermal loop is open-loop, and one measured night drifted to the too-warm
    # edge for hours and then overshot to the too-cold edge -- awakenings at both ends. This is
    # the backstop for that. INDUCTION (deliberate cold opener) and WAKE_WINDOW (deliberate warm
    # ramp) are exempt by design.
    # Use OUTDOOR weather as the exposed-skin ambient in the composite inversion when the
    # bedroom sensor is unavailable. OFF: the inversion divides the ambient term by
    # composite_bed_weight, so it AMPLIFIES -- a measured night's 62.3->84.5 F forecast swing
    # moved commanded water ~7.4 F (~32 device levels) at a near-constant effective target, and
    # the sleeper woke at both the warm and cold ends. With ambient None the inversion returns
    # the effective target unchanged, which is the honest behaviour for an unknown term. Outdoor
    # weather still drives the separate, CAPPED feed-forward bias (precomp_max_bias_f).
    ambient_outdoor_fallback: bool = False
    comfort_clamp_enabled: bool = True
    # Slack allowed BEYOND the measured comfort edges before clamping. Now 0.0, because
    # `cool_edge_f` is defined as the COLDEST still-comfortable temperature and `warm_edge_f` as
    # the warmest -- so any margin pushes the commanded water outside the range the user actually
    # rated comfortable, in whichever direction it is applied. It is not a safety buffer; it is a
    # licence to leave the band.
    #
    # Measured on 2026-08-27: the band read 65.5-68.0 F, the 0.5 F margin turned that into
    # 65.0-68.5 F, and the commanded water then sat at exactly 65.0 F -- the widened floor, half
    # a degree BELOW the learned cool edge -- for two-thirds of the night, across all of that
    # night's awakenings, for a user whose stated reason for waking is the bed being too cold.
    # One level step on this device is about 0.5-1.0 F, so the margin was a whole step of slack.
    comfort_clamp_margin_f: float = 0.0
    # --- sustained-cold relief -----------------------------------------------------------------
    # The comfort clamp bounds how cold the bed may go at any INSTANT, but nothing bounded how
    # LONG it may sit there. Measured 2026-08-24: MAINTENANCE held 65-67F for four consecutive
    # hours (23:00-02:00), and the mean commanded target in the 20 min before an awakening was
    # 72.0F against 75.0F for the night overall -- i.e. awakenings were preceded by a colder bed.
    # The user independently reported waking in the middle of the night feeling far too cold.
    # There is prior form for this exact failure: live_daemon.py records a night that resolved to
    # 62.5F "on a night whose own data showed 63-64 F waking them".
    #
    # So: entering the coldest part of the band is fine and often therapeutic, but CAMPING there
    # is not. After ``cold_dwell_limit_min`` continuous minutes within ``cold_dwell_margin_f`` of
    # the band's cool edge, ease up one step, and keep easing at that cadence up to
    # ``cold_dwell_max_relief_f``. Relief is strictly one-directional -- it can only ever make a
    # too-cold bed warmer, never colder -- so the worst case is that it slightly under-cools a
    # night, not that it introduces a new way to be too cold.
    cold_dwell_relief_enabled: bool = True
    cold_dwell_limit_min: float = 75.0     # continuous minutes at the cold edge before easing
    cold_dwell_margin_f: float = 1.0       # "at the cold edge" = within this of cool_edge_f
    # ...but never more than this fraction of the measured comfort band. An absolute degree is
    # meaningless without knowing how wide the band is: 1.0 F is 40% of a 2.5 F band, which
    # classified every deliberate pre-emptive settle as camping at the edge and eased it back up.
    cold_dwell_margin_band_frac: float = 0.2
    cold_dwell_step_f: float = 0.75        # how much to ease per trigger
    cold_dwell_max_relief_f: float = 2.5   # total ceiling on accumulated relief
    hot_sleeper_cool_bias_f: float = -1.5
    # In-night architecture steering ("nudge me deeper"). A bounded, awakening-risk-VETOED
    # fast loop inside MAINTENANCE: when the realized deep curve is behind its front-loaded
    # ideal AND you're in light sleep AND wake-risk is low, drive the bed toward the deep
    # setpoint to bias you deeper (Autopilot RCT: cooler -> more deep). Slew/variability/clamp
    # still bound everything; it never fights an awakening. Asymmetric by design — see
    # docs/ARCHITECTURE_STEERING.md. The deepen maneuver is the workhorse and ON by default;
    # the back-third REM-unblock ("nudge lighter") is OFF until A/B proves it per person.
    inight_steering_enabled: bool = True
    steer_deepen_max_fraction: float = 0.6   # only deepen in the front ~60% of the night (SWS is
                                             # front-loaded; deep is barely steerable late)
    #: ...and only within this many cycles of ONSET: about 80% of a night's N3 falls in cycles
    #: 1-2 whatever the night's length (docs/IDEAL_NIGHT.md).
    steer_deepen_max_cycles: float = 2.0
    #: The deficit band. Night-to-night N3 varies by about 15 min, so a smaller gap is noise;
    #: a running maneuver continues until the deficit is under half of this (hysteresis).
    steer_deepen_min_deficit_min: float = 12.0
    #: The deficit verdict must hold this long before the bed acts (labels flicker epoch to
    #: epoch; the cool takes 5-15 min to reach the skin anyway).
    steer_deepen_persist_min: float = 10.0
    #: Deepening never takes the bed more than this far below the (phase-adjusted) neutral
    #: while stage-label actuation is off: the trust gate (validated staging) lets deepen act,
    #: not the full label-driven deep setpoint. This user's awakenings are cold ones.
    steer_deepen_max_drop_f: float = 1.0
    #: Cycle length for the ideal-night template (median adult cycle ~90-96 min).
    cycle_len_min: float = 90.0
    steer_response_horizon_min: float = 20.0   # window to score the maneuver's stage response
    steer_deep_front_p: float = 0.6          # deep cumulative-ideal exponent (<1 = front-loaded)
    steer_rem_back_q: float = 1.6            # REM cumulative-ideal exponent (>1 = back-loaded)
    steer_rem_unblock_enabled: bool = False  # the off-by-default "nudge lighter" REM-unblock
    # Reconciliation with the WAKE-UP trajectory: stop deepening this many minutes (on top of the
    # smart-wake window) before the deadline, so the steerer hands the bed cleanly to the wake-up
    # ramp and never drives you into deep sleep right before you need to surface (deep-sleep wake =
    # grogginess/inertia — Brooks & Lack 2006). Standoff = wake_window_min + this guard (~a cycle).
    steer_prewake_guard_min: float = 45.0
    alarm_vibration_enabled: bool = False  # silence during sleep: no audio alarms
    # Smart wake: heat + gentle VIBRATION at the optimal (light-sleep) moment. Vibration is
    # tactile, not audio, so "silence" is preserved. Audio is never used.
    wake_vibration_enabled: bool = True
    wake_vibration_power: int = 50  # 0-100; gentle default
    # Manual-override learning: how strongly the learned setpoint is anchored toward the
    # user's repeated manual temperature choices (revealed preference), per nightly update.
    manual_preference_gain: float = 0.5  # fraction of (manual_median - current) applied
    manual_preference_min_count: int = 3  # need this many manual overrides before anchoring
    # Target WATER temperatures on the real Eight Sleep 55-110 °F scale (level 0 ~= 81 °F).
    # For a hot sleeper these sit on the cool side: 70 °F -> level ~-49, 66 °F -> ~-68.
    neutral_temp_f: float = 70.0
    deep_bias_temp_f: float = 66.0
    wake_ramp_temp_f: float = 74.0
    #: The wake warm-up is never colder than this far above the temperature you are sleeping
    #: at (neutral + late warmth + any warming room bias). The ramp temperature above (and the
    #: one learned from grogginess, 70-86 F) is absolute: with a learned neutral of 81 F a
    #: 74 F "warm-up" was a 7 F COOL-down in the last half hour of the night (2026-12-05).
    wake_ramp_min_above_neutral_f: float = 1.0
    #: With no live heart rate for ``curve_blind_after_min`` (Watch off; the Pod's own vitals
    #: arrive late), follow the learned time-of-night curve -- onset assumed at your usual
    #: latency, then Autopilot's early/middle/late offsets -- instead of holding the last
    #: command (SleepController._curve_tick, docs/NO_SIGNAL_CURVE.md).
    curve_when_blind: bool = True
    #: NO-WATCH MODE (docs/NO_WATCH.md): the bed's own live feed (movement, breathing, presence)
    #: detects sleep onset and awakenings on a night with no heart rate. "auto": shadow (logging
    #: only) until the replay report on the box's own nights has beaten the assumed-onset
    #: baseline by its stated margin, then it acts by itself; "on": always acts; "off": never
    #: (the learned curve exactly as before). A runtime override: settings_kv ``no_watch_mode``.
    no_watch_mode: str = "auto"
    #: YOUR BEDTIME CURVE, on the Eight Sleep dial (2026-12-07: "-2 cold when I get into it,
    #: then approaches 3+ when trying to get me to sleep"). The bed is held at
    #: ``bedtime_get_in_dial`` in the evening until you get in (from ``bedtime_ready_from_hour``),
    #: stays there ``bedtime_cool_hold_min``, then rises over ``bedtime_ramp_min`` to
    #: ``bedtime_sleep_dial`` and holds it until you are asleep; then the night curve. Replaces
    #: the warm-opener/settle cascade while on (SleepController._bedtime_curve_target).
    #: Off in the library; the live daemon turns it on (run_daemon.py, Settings to turn off).
    #: Your explicit curve while you are awake is exempt from the variability cap (3 F per 8
    #: min, which would stretch -2 -> +3 to ~37 min); the 2 F/min slew still applies.
    bedtime_curve_enabled: bool = False
    bedtime_get_in_dial: float = -2.0
    bedtime_sleep_dial: float = 3.0
    bedtime_cool_hold_min: float = 3.0
    bedtime_ramp_min: float = 12.0
    bedtime_ready_from_hour: int = 20
    #: Nobody gets in: the bedtime wait is switched off this long after the planned bedtime
    #: (after the wait started when there is none), once the bed's live sensor has read empty
    #: for ``empty_bed_confirm_min``. 0 = never. docs/BED_CONTROL.md.
    empty_bed_off_hours: float = 3.0
    empty_bed_confirm_min: float = 30.0
    curve_blind_after_min: float = 10.0
    rem_warm_offset_f: float = 1.5  # small warm bias in REM (Autopilot RCT) above neutral
    level_min: int = -100
    level_max: int = 100
    # Composite (effective) temperature control. Effective comfort is a blend of the
    # COVERED body (bed surface temp) and EXPOSED skin (room/ambient air):
    #   effective = composite_bed_weight*bed + (1-composite_bed_weight)*ambient.
    # A proportional loop nudges the water temp to drive effective -> target.
    composite_bed_weight: float = 0.75   # ~25% of comfort attributed to exposed skin
    composite_feedback_gain: float = 0.6  # °F water step per °F effective error (slew-capped)
    #: Close the loop on the measured bed temperature? Off: that reading is the cover under a
    #: body (~84 F), not the water, so the loop always read "too warm" and pinned the water to
    #: the floor, cancelling every warm maneuver (ThermalController.resolve). Targets go
    #: straight to the water, bounded by slew, variability, comfort clamp and floors.
    composite_feedback_enabled: bool = False
    #: Convert the target through the room blend (water = (target - 0.25*room)/0.75) when the
    #: loop is open? Off: every target is already a WATER temperature (the neutral is learned
    #: from the water you chose and slept on), the room is compensated separately by the
    #: thermometer-calibrated room learner, and the input was the Pod's own room reading, which
    #: runs ~5 F high and does not follow the room. On, the inversion added (neutral-room)/3 F
    #: on top of the learned neutral -- and the extra was then learned back into it as
    #: "accepted" minutes, a ratchet. Room compensation lives in sleepctl/learning/room_comfort.
    composite_open_loop_enabled: bool = False
    # Actuation latency: minutes from a water-temp command until the bed meaningfully
    # responds. The control loop is latency-aware — it damps fresh corrections while the
    # previous command is still taking effect (prevents overshoot/oscillation), and
    # time-targeted ramps (wake) start this many minutes early. Learned per-user; this is
    # the default/floor.
    thermal_response_lag_min: float = 12.0
    # Outdoor weather is only an ambient FALLBACK when the Pod reports no bed/room temp.
    weather_enabled: bool = True
    weather_latitude: float = 42.3601   # Boston, MA
    weather_longitude: float = -71.0589
    # --- Arousal / awakening detection thresholds (see controller/arousal.py) -----------
    # Graded micro-arousal/awakening detector: HR surge, HRV drop, movement, and how many
    # consecutive elevated samples count as sustained (vs. a transient blip).
    arousal_hr_surge_bpm: float = 6.0     # HR above sleep baseline that counts as a surge
    arousal_hrv_drop_frac: float = 0.15   # fractional HRV drop vs baseline that counts as a drop
    arousal_movement: float = 0.4         # movement at/above this counts as arousal-level motion
    arousal_persistence_samples: int = 3  # consecutive elevated samples => sustained (not a blip)
    # --- Wake-risk pre-emption thresholds (see controller/wake_risk.py) ------------------
    # Multi-signal vote (shared with the arousal detector's WakeDetector) + the precursor score
    # that drives proactive settle-cool pre-emption.
    # 2, not 3. Validated against 10 movement-measured awakenings on a real night, with
    # RSA-derived respiration restoring the resp_variability signal that could never fire before:
    #   min_signals=3 -> recall  5/10, false-positive fraction 0.00
    #   min_signals=2 -> recall 10/10, false-positive fraction 0.16   <- chosen
    # Two of the seven wake signals remain structurally dead here (confidence_drop -- stage
    # confidence is pinned at est_model_conf_cap; stage_regression -- the HR stager rarely emits
    # deep/REM to regress FROM), so a 3-signal bar demanded nearly every LIVE signal at once.
    # Recall is the right thing to buy: this project treats awakenings as the #1 error signal, and
    # a missed one is silent -- it teaches the precursor/lead-time learners nothing and skips
    # pre-emption entirely -- whereas a false one only mis-scores a night.
    wake_min_signals: int = 2                # signals required for the multi-signal wake vote
    wake_risk_hr_creep_bpm: float = 4.0      # HR above baseline that counts as "creeping up"
    wake_risk_movement: float = 0.3          # movement at/above this counts as restlessness
    wake_risk_warm_margin_f: float = 1.5     # bed this far above target counts as "running warm"
    wake_risk_preempt_threshold: float = 0.5  # combined risk score that triggers a pre-empt
    # The most that pure TIMING may contribute to the risk score. Time of night modulates risk;
    # it does not create it. Without this cap the clock terms summed to 0.60 against a 0.5
    # threshold -- light 0.10 + cycle boundary 0.10 + back half 0.08 + circadian nadir 0.12 +
    # recurring window 0.20 -- so risk was pinned high all night with no evidence at all, while
    # the two strongest evidence terms both need a bed temperature this account never reports.
    wake_risk_context_cap: float = 0.30
    # Share of maintenance ticks the evidence-free ANTICIPATORY pre-cool may claim before it
    # stands down. It reached 72% on 2026-08-30, which is not a run-up to a vulnerable window,
    # it is the whole night -- and an always-on pre-cool now parks the bed at the cool edge.
    # Evidence-backed pre-emption is never rate-limited by this.
    preempt_duty_cycle_max: float = 0.35
    # --- Data-quality gate (do-no-harm on untrustworthy frames) --------------------------
    # Below this score, confidence is down-weighted and the decision is biased toward HOLD
    # (see ``sleepctl.controller.data_quality`` + ``SleepController.decide``).
    data_quality_hold_score: float = 0.5     # below this: force a conservative HOLD
    data_quality_downweight_score: float = 0.8  # below this: scale confidence by the score
    # --- Decision guardrail (trajectory-level invariant monitor) -------------------------
    # Backstop over the recent decision/frame TRAJECTORY, not any single sub-module. See
    # ``sleepctl.controller.guardrail``. Findings are {code, severity}; CRITICAL forces HOLD.
    guardrail_window_min: float = 20.0        # recent-history window the guardrail inspects
    # (a) aggressive cooling while HR is rising above the sleep baseline (possible arousal-drive).
    # This is a BACKSTOP, so its bar is deliberately set above the primary ArousalDetector's own
    # hr_surge threshold (6.0 bpm, see arousal.py) -- it should only fire on a clearer, more
    # sustained signal than the routine arousal path already handles, to stay rare/conservative.
    guardrail_hr_rise_bpm: float = 8.0        # HR this far above sleep baseline = "rising"
    guardrail_cool_run_count: int = 5         # this many consecutive COOLER actions = "sustained"
    # (b) target outside the personal comfort band (from repo.get_comfort_profile)
    guardrail_comfort_margin_f: float = 2.0   # allowed slack beyond the learned edges
    # (c) thermal oscillation: rapid target reversals over a short window. Deliberately set
    # ABOVE what normal maintenance settle-cool/deep-bias/REM-neutral cycling produces (verified
    # against the "normal" full-night scenario) so this only catches genuine hunting/flapping.
    guardrail_oscillation_window_min: float = 30.0
    guardrail_oscillation_reversals: int = 5  # this many direction reversals in the window = flap
    guardrail_oscillation_min_delta_f: float = 1.5  # ignore reversals smaller than this
    # (d) sustained commanded-vs-device divergence (reuses thermal_health if available)
    guardrail_stall_ticks: int = 3            # consecutive "stalled" ThermalHealth reads to flag
    # --- Calendar-driven shift planning ---------------------------------------------------
    # For a DAY (or evening) shift picked up from the work calendar, how long before the shift
    # start to set the auto-wake alarm — time to get up, ready, and out the door. Night shifts
    # don't get a morning alarm at all (the daytime-sleep/banking plan handles those instead).
    shift_prep_buffer_min: int = 90
    # --- 3AM WAKE targeted analysis: personal recurring-wake-window pre-emption -----------
    # Gated, OPTIONAL pre-emption keyed off ``sleepctl.analysis.wake_patterns.
    # wake_analysis_report``'s recurring-window findings (clock-time bins where THIS user
    # disproportionately wakes, learned from their own logged history). Conservative by
    # design: it only ever ADDS one more vote to the existing settle-cool pre-emption union
    # (wake-risk OR precursor-drift OR micro-arousal) in ``SleepController.decide`` -- never
    # replaces those signals -- and it stays completely silent (log-only, no thermal effect)
    # until BOTH the minimum-nights and confidence gates clear. Whatever nudge it does apply
    # still runs through the same slew-limit / variability-cap / 55-110°F clamp as every other
    # thermal move (see ``ThermalController``), plus its own small dedicated cap below.
    wake_window_preempt_enabled: bool = True
    wake_window_preempt_min_nights: int = 10          # nights of monitored data required in-window
    wake_window_preempt_confidence_min: float = 0.55  # cluster confidence required to act
    wake_window_preempt_lead_min: float = 20.0        # start smoothing this long before the window
    wake_window_preempt_max_f: float = 0.5            # hard cap on the extra pre-emptive nudge


@dataclass
class MLConfig:
    """Gates + hyperparameters for the self-learning module (conservative defaults)."""

    min_nights: int = 14          # data-sufficiency gate before ML may act
    conf_min: float = 0.35        # minimum model confidence to act at all
    base_margin: float = 0.5      # reward improvement required (scaled by 1/confidence)
    lookahead_nights: int = 2     # K-night reward attribution for delayed effects
    ridge_lambda: float = 1.0
    retrain_window_nights: int = 60


@dataclass
class EfficacyTrialConfig:
    """Gates for the randomized efficacy MICRO-trials (sleepctl.ml.efficacy_trial): on a capped
    fraction of ELIGIBLE (normal, full-length) nights, randomize active-vs-sham control to
    measure the controller's true causal effect. On by default but deliberately conservative --
    a low sham fraction, a real minimum-nights bar before a verdict is reported, and an
    auto-stop guardrail that kills sham assignment the moment it's trending worse."""

    enabled: bool = True             # on by default -- conservative caps below keep it safe
    sham_fraction: float = 0.2       # target share of ELIGIBLE nights run as 'sham'; hard-capped
                                     # at sleepctl.ml.efficacy_trial.MAX_SHAM_FRACTION (0.25)
    min_nights_before_verdict: int = 10  # per-arm nights required before analyze_trials asserts
                                         # a significant effect either way
    auto_stop_min_n: int = 6         # per-arm nights required before the auto-stop guardrail
                                     # is even allowed to evaluate (never acts on a hunch)
    auto_stop_threshold: float = 1.0  # sham mean wake_events must exceed active mean by at
                                      # least this many events/night to trip the guardrail


@dataclass
class ThermalTrialConfig:
    """Gates for the n-of-1 THERMAL DOSE-RESPONSE trial (sleepctl.ml.thermal_trial): on a
    capped, block-balanced fraction of ELIGIBLE (normal, full-length) nights, randomize the
    MAINTENANCE-phase neutral setpoint across ``offset_ladder_f`` -- a small ladder of °F
    offsets around the learned neutral -- to find which offset minimizes THIS user's
    wake_events (the #1 complaint: staying asleep). Deliberately includes mild WARMING
    arms (+0.4, +0.8) alongside cooling ones: Raymann et al. 2008 (Brain,
    DOI 10.1093/brain/awm315) found a +0.4 C skin-temperature rise SUPPRESSED nocturnal
    wakefulness, the opposite of this controller's default cool bias -- we don't know this
    user's personal dose-response, so the trial has to be able to test both directions.

    ON since 2026-09-20 (see ``enabled``), and it STANDS DOWN while Autopilot is on
    (learning.autopilot learns per phase and adopts what works; this trial's recorded nights
    seed it). Unlike the efficacy micro-trial (which only toggles active/sham CONTROL), it
    changes the temperature the bed runs at overnight.
    """

    # ON since 2026-09-20, at the user's explicit request. The question it answers is the one
    # the whole system turns on: the controller's only prevention move is to COOL, and nobody
    # knows whether cooling prevents this user's awakenings or causes them. Observation cannot
    # answer it -- the controller warms BECAUSE you woke, so rate-by-temperature is
    # reverse-causal -- and two real nights are not enough for anything else. A randomized
    # offset, comfort-clamped and block-balanced, answers it in about two weeks.
    # Revocable from the dashboard without a deploy: settings_kv "thermal_trial" overrides this.
    enabled: bool = True
    # Maintenance-offset ladder (°F, relative to the learned neutral_f). 0.0 (or
    # ``control_offset_f``) is the current policy / control arm. Offsets are clamped to
    # +/-``comfort_band_f`` before use -- see sleepctl.ml.thermal_trial._clamped_ladder.
    # Re-centred WARM on 2026-09-20: the user woke from cold at 68F, so arms below -0.4 would
    # test a dose already known to wake them. The question left is how much warmer helps.
    # Re-centred UP on 2026-09-21: every arm at or above neutral. Below neutral is not an open
    # question -- 68 F measures three times the awakening rate of 69 F and woke this user twice
    # -- so the trial spends its nights on the side nothing has ever been able to reach.
    offset_ladder_f: list = field(default_factory=lambda: [0.0, 0.5, 1.0, 1.5, 2.0])
    control_offset_f: float = 0.0      # the "do nothing different" arm -- today's real policy
    comfort_band_f: float = 2.0        # hard comfort clamp on any offset, regardless of ladder
    # Target share of ELIGIBLE nights that run a NON-control offset (the rest run control).
    # Hard-capped at sleepctl.ml.thermal_trial.MAX_EXPERIMENTAL_FRACTION (0.6) -- a dose-response
    # ladder has several experimental arms (unlike the single-arm efficacy sham), so a larger
    # cap is defensible, but the trial must still not dominate the schedule.
    experimental_fraction: float = 0.5
    min_nights_before_verdict: int = 8  # per-arm nights required before analyze_dose_response
                                        # will name a winner (never trusts a 3-night difference)
    auto_stop_min_n: int = 6           # per-arm nights required before auto-stop may evaluate
    auto_stop_threshold: float = 1.0   # an arm's mean wake_events must exceed control's by at
                                       # least this many events/night to be auto-suspended


@dataclass
class AppConfig:
    profile: UserProfile = field(default_factory=UserProfile)
    benchmarks: Benchmarks = field(default_factory=Benchmarks)
    tunables: Tunables = field(default_factory=Tunables)
    ml: MLConfig = field(default_factory=MLConfig)
    efficacy_trial: EfficacyTrialConfig = field(default_factory=EfficacyTrialConfig)
    thermal_trial: ThermalTrialConfig = field(default_factory=ThermalTrialConfig)

    @classmethod
    def default(cls) -> "AppConfig":
        return cls()

    def default_setpoints(self):
        """Build the starting (learnable) SetpointProfile from these tunables."""
        from sleepctl.models import SetpointProfile

        t = self.tunables
        return SetpointProfile(
            neutral_f=t.neutral_temp_f,
            deep_bias_f=t.deep_bias_temp_f,
            rem_warm_offset_f=t.rem_warm_offset_f,
            wake_ramp_f=t.wake_ramp_temp_f,
            composite_bed_weight=t.composite_bed_weight,
            onset_cold_settle_f=t.onset_cold_settle_temp_f,
            version=0,
            source="default",
        )

    @classmethod
    def from_yaml(cls, path) -> "AppConfig":
        """Load overrides from a YAML file; missing file -> defaults.

        YAML may contain top-level keys ``profile``, ``benchmarks``, ``tunables``,
        ``ml``, ``efficacy_trial``, ``thermal_trial``, each a mapping of field -> value.
        Unknown keys are ignored.
        """
        import os

        cfg = cls.default()
        if not path or not os.path.exists(path):
            return cfg
        import yaml  # imported lazily so the module loads without PyYAML

        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}

        for section_name, section_obj in (
            ("profile", cfg.profile),
            ("benchmarks", cfg.benchmarks),
            ("tunables", cfg.tunables),
            ("ml", cfg.ml),
            ("efficacy_trial", cfg.efficacy_trial),
            ("thermal_trial", cfg.thermal_trial),
        ):
            overrides = data.get(section_name) or {}
            if not is_dataclass(section_obj):
                continue
            valid = {f.name for f in fields(section_obj)}
            for key, value in overrides.items():
                if key in valid:
                    setattr(section_obj, key, value)
        return cfg
