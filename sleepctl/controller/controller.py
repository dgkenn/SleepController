"""SleepController — the Decide step of Sense/Decide/Act/Learn.

Given the freshest sensor frame + schedule context + recent history, it advances the
state machine, picks a thermal intent via the matching routine, resolves a safe target
temperature/level, and returns a fully-explained ``Decision``. It never performs device
I/O or persistence — the runtime loop acts on the returned Decision.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Optional

from sleepctl.config import AppConfig
from sleepctl.controller.architecture import ArchitectureSteering
from sleepctl.controller.data_quality import DataQuality, assess_data_quality
from sleepctl.controller.guardrail import DecisionGuardrail, GuardrailAssessment
from sleepctl.controller.induction import InductionRoutine
from sleepctl.controller.maintenance import MaintenanceRoutine, WakeRecoveryRoutine
from sleepctl.controller.arousal import ArousalDetector, ArousalLevel
from sleepctl.controller.bed_exit import BedExitDetector
from sleepctl.controller.hypnogram import (HypnogramConstraint, architecture_plausible,
                                           constrain)
from sleepctl.controller.precursor import PrecursorDetector
from sleepctl.controller.sleep_onset import SleepOnsetDetector
from sleepctl.controller.smart_wake import SmartWakeRoutine
from sleepctl.controller.state_estimator import estimate_sleep_stage
from sleepctl.ml import personal_stager
from sleepctl.controller.state_machine import SleepStateMachine
from sleepctl.controller.wake_risk import WakeRiskAssessor
from sleepctl.controller.thermal import ThermalController
from sleepctl.controller.thermal_latency import ThermalLatencyModel
from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit
from sleepctl.controller.wake_detection import WakeDetector
from sleepctl.models import (
    ContextRecord,
    ControllerState,
    CorrectionAction,
    Decision,
    NightObjective,
    SensorFrame,
    SleepStage,
    ThermalIntent,
)


#: Enough of a night to judge a duty cycle by. Before this the ratio is dominated by whichever
#: way the first few ticks happened to go, and rate-limiting on that would silence the pre-cool
#: exactly when the most night is left to protect.
MIN_TICKS_FOR_DUTY_CYCLE = 60
#: How long after a pre-empt episode starts a wake still counts as "followed it" when the steer
#: ledger resolves the episode (acted vs withheld).
#: A pre-empt's outcome window: did an awakening follow within this long? 45 min, not 15: the
#: water takes ~15 min to reach the skin, so a 15 min horizon scored the dose before it arrived.
PREEMPT_EVENT_HORIZON_MIN = 45.0


def _episode_draw(now) -> float:
    """A uniform [0, 1) draw keyed to the minute a pre-empt episode starts."""
    import hashlib
    key = now.strftime("%Y-%m-%dT%H:%M") if hasattr(now, "strftime") else str(now)
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") / 2.0 ** 64

#: A gap this long between architecture accruals means a different night. Comfortably
#: longer than any within-night sensor dropout, comfortably shorter than a day.
ARCHITECTURE_GAP_RESET_MIN = 180.0


class SleepController:
    def __init__(self, cfg: AppConfig, setpoints=None) -> None:
        self.cfg = cfg
        self.sm = SleepStateMachine(cfg)
        self.wake_detector = WakeDetector()
        self.onset_detector = SleepOnsetDetector(cfg)
        self.arousal_detector = ArousalDetector(cfg)
        # The counterpart to `_wearable_bed_entry`: on an account where presence is
        # permanently None, nothing could ever END a session on evidence.
        self.bed_exit_detector = BedExitDetector()
        # Structural plausibility on the hypnogram -- see controller/hypnogram.py.
        self.hypnogram = HypnogramConstraint()
        # Staging chain additions (controller.stage_prior, controller.deep_signature): late
        # Eight Sleep stages, the live stager's own class shares, the deep signature, and the
        # personal staging profile (learning.personal_staging; the daemon sets it).
        from sleepctl.controller.deep_signature import DeepSignature
        from sleepctl.controller.stage_prior import PodStageHistory, ShareTracker
        self.pod_stages = PodStageHistory()
        self.stage_shares = ShareTracker()
        self.deep_sig = DeepSignature()
        self.personal_staging = None
        self._stage_weak = False
        self._stage_probs = None
        self._stage_refine = None
        self._stage_ledger: dict = {}
        self._ledger_start = None
        self._stage_context = None
        self.last_backfill = None
        self.last_steer_gate = None
        self.last_bed_exit = None
        self.last_bed_entry_block = None
        self.bed_exit_events: list = []
        #: mid-night bed exits that paused the night: [{"start", "end"?, "min"?}] (see
        #: AppConfig.bed_exit_pause_max_min); ``_away_since`` is set while one is open
        self.night_pauses: list = []
        self._away_since: Optional[datetime] = None
        self._recovered_physio_at = None
        self._preempt_ticks_maint = 0
        self._maint_ticks = 0
        self.last_preempt_duty = 0.0
        self.last_preempt_duty_capped = False
        self.precursor_detector = PrecursorDetector(cfg)
        # Proactive sleep-maintenance: a learned WakeProfile can be attached by the loop.
        self.wake_risk_assessor = WakeRiskAssessor(cfg)
        self.induction = InductionRoutine(cfg)
        self.maintenance = MaintenanceRoutine(cfg)
        self.wake_recovery = WakeRecoveryRoutine(cfg)
        self.smart_wake = SmartWakeRoutine(cfg)
        # In-night architecture steering ("nudge me deeper"): compares the realized deep/REM curve
        # to tonight's personalized ideal and biases the bed deeper when behind + risk is low.
        self.steering = ArchitectureSteering(cfg)
        # Tonight's personalized ideal architecture (set by the daemon from the SleepPlan); the
        # steerer targets these. None -> steering holds (no target to chase).
        self.night_targets = None
        # When the bed was last pushed below neutral by a settle / awakening, so the release
        # above knows how long it has been quiet. None until the first one tonight.
        self._last_settle_at = None
        self._settle_release = False
        # Tonight's user-implied bounds (note_user_override) -- None until the phone is used.
        self.session_floor_f = None
        self.session_ceiling_f = None
        self.user_overrides: list = []
        self.last_hand: Optional[dict] = None
        self._bounds_clamped = False
        # No-live-signal curve (_curve_tick): set by the daemon from the mornings' data.
        self.assumed_onset_latency_min: Optional[float] = None
        self.curve_active = False
        self.curve_events: list = []
        self.onset_assumed = False
        self._last_live_at: Optional[datetime] = None
        # No-Watch mode (no_watch.py): the bed's own live feed, one epoch a minute.
        self._init_no_watch()
        self.est_sleep_min: Optional[float] = None
        # Accrued time-in-stage since onset (the realized architecture so far).
        self._arch_deep_min = 0.0
        self._arch_rem_min = 0.0
        self._arch_light_min = 0.0
        self._arch_last_ts: Optional[datetime] = None
        self._deepen_active = False         # edge-trigger for steer-event logging
        self._deficit_since: Optional[datetime] = None   # persistence clock for a new deficit
        #: Trust gate for acting on stage labels (set nightly by the daemon from the morning
        #: Apple / Eight Sleep comparison; see wearable_consensus.staging_trust).
        self.labels_trusted = False
        #: ...and decision by decision (learning.steer_skill.trust): {"awake"|"deep"|"rem":
        #: True | False | None}. None or missing: ``labels_trusted`` decides.
        self.decision_trust: dict = {}
        #: how often a stated stage probability has been right (learning.steer_skill)
        self.stage_calibration: dict = {}
        #: tonight's experiment is the deepen maneuver, tossed per episode, not per night
        self.steer_per_moment = False
        self._deepen_act = True
        from sleepctl.controller.look_ahead import LookAhead
        self.look_ahead = LookAhead()
        #: The Pod's lagged stage no longer overrides the live estimator (set nightly by the
        #: daemon from the measured head-to-head; learning.live_sources.pod_policy).
        self.pod_label_demoted = False
        self.pod_label_reason = None
        #: Set by the daemon while it is NOT writing the controller's levels to the bed (manual
        #: mode, pause, dry run): maneuvers are still judged but logged as not applied.
        self.actuation_suspended = False
        self.labels_trust_reason: Optional[str] = None
        self.last_steer = None              # last SteerDecision (telemetry)
        self.pending_steer_event = None     # consumed + logged by the cycle
        self.pending_preempt_event = None   # consumed + logged by the cycle (maneuver "preempt")
        # Which way the hand has been going lately (learning.hand_changes; set by the daemon).
        self.recent_cooler_hand = False     # a cooler change tonight or in the last 3 nights
        self.running_hot = False            # ...often enough that pre-emption may not warm
        # False on a night another experiment has (learning.night_arbiter): always act.
        self.preempt_withhold_on = True
        self._preempt_episode = None        # tonight's current pre-empt episode: {"act": bool}
        self.last_preempt_withheld = False
        self._preempt_rng = None            # tests may inject an object with .random()
        # Deepening-response policy: whether to ACTUATE the deepen nudge tonight. On control
        # ('observe') nights this is False — the steerer still judges + logs a SHADOW event (the
        # n-of-1 control arm) but doesn't cool. Set nightly by the daemon from the learner.
        self.steer_actuate = True
        # Measured thermal effect-latency from the in-bed self-test (minutes for a cool/heat
        # command to fully land). None until the self-test runs. Floors the deepening-response
        # horizon (don't judge "did it deepen?" before the cool has taken effect) and lengthens the
        # wake warm-up runway so the bed is actually warm by the wake time.
        self.measured_cool_lag_min: Optional[float] = None
        self.measured_heat_lag_min: Optional[float] = None
        # Reach-time (traverse) model built from measured rates/lags; feeds the induction cascade's
        # phase sizing and (widening-only) the wake warm-up runway. None until the daemon supplies it.
        self.induction_latency: Optional[ThermalLatencyModel] = None
        # Measured resting-physiology baseline (quiet-and-awake in bed): {hr, hrv, rr, movement}.
        # Anchors the arousal/wake-risk baselines early in the night (see _sleep_baseline).
        self.resting_baseline: Optional[dict] = None
        # Multi-signal, escalating, inertia-minimizing wake orchestrator (uses the calibrated
        # sleep/wake classifier + the fused fast movement; never oversleeps the deadline).
        from sleepctl.controller.sleep_wake import SleepWakeClassifier
        from sleepctl.controller.wake_orchestrator import WakeConfig, WakeOrchestrator
        self.wake_orch = WakeOrchestrator(WakeConfig.from_tunables(cfg.tunables),
                                          classifier=SleepWakeClassifier(cfg))
        self.last_wake_action = None        # exposed for telemetry/dashboard
        self.wake_debt_min = 0.0            # cumulative sleep debt -> debt-adaptive wake strategy
        # The learnable setpoint profile (updated nightly by the learning loop / ML).
        self.thermal = ThermalController(cfg, profile=setpoints)

        self._bed_entry_time: Optional[datetime] = None
        #: Bed entry recovered from persisted data after a restart (see restore_bed_entry).
        #: Consumed the first time bed entry is established, then cleared.
        self._recovered_bed_entry: Optional[datetime] = None
        #: True when `_bed_entry_time` came from a recovered/restored anchor rather than a live
        #: IDLE tick -- the session-start re-stamp (see decide) must keep those.
        self._bed_entry_recovered = False
        #: The smart-wake window chosen for tonight (set_wake_window). None = the tunable. Every
        #: consumer -- state machine, orchestrator, alarm spec, steering standoff -- reads it
        #: through ``effective_wake_window_min`` so they cannot disagree about when it opens.
        self.wake_window_min: Optional[int] = None
        #: Wall-clock time of the previous decide() tick, to detect the clock running BACKWARDS
        #: (DST fall-back on a naive local clock) -- see ``_absorb_clock_step``.
        self._last_decide_at: Optional[datetime] = None
        self._sleep_onset_time: Optional[datetime] = None  # accurate fall-asleep time
        # The onset cascade (cold-settle -> warm pulse -> cool) runs on a clock that starts when
        # INDUCTION begins -- NOT bed-entry. Pressing "help me fall asleep" after lying awake a
        # while must restart the cascade at phase 1, so we track induction entry separately.
        self._induction_entered_at: Optional[datetime] = None
        self._induction_restart = False  # set by set_session('induce') -> restart the cascade
        self._last_target_f: float = cfg.tunables.neutral_temp_f
        # Session mode: "night" | "induce" | "nap_power" | "nap_cycle". Power naps keep the bed
        # light so slow-wave sleep (and its grogginess on waking) doesn't set in.
        self.session_mode = "night"
        self.session_keep_light = False
        self.last_wake_event = None
        self.last_onset_event = None
        self.last_arousal = None          # last ArousalAssessment
        self._stage_estimated = False     # was frame.stage derived from vitals this tick (no Pod stage)
        self._stage_held = None           # stage hysteresis: currently adopted estimate
        self._stage_pending = None        # candidate stage awaiting persistence
        self._stage_pending_n = 0
        self._stage_hold_suppressed = 0   # ticks whose stage flip the hysteresis absorbed
        #: Set by the randomized controller trial (arm B off / arm C on). None = trial inactive.
        self.trial_stabilizer_enabled = None
        # "sensor" | "model" | "model+deep" | "heuristic" (which supplied the stage).
        # "model+deep" = the learned stager said light, but the clock-free heuristic had
        # positive physiological evidence for DEEP and upgraded it (see state_estimator).
        self._stage_source = "sensor"
        self.last_cycle_state = {}        # ultradian trajectory estimate (see wake_orch.cycle_state)
        self.last_wake_risk = None        # last WakeRisk
        self.last_precursor = None        # last PrecursorAssessment (leading-edge drift)
        self.last_precursor_profile = None  # learned personalized awakening-precursor trajectory
        # 3AM WAKE targeted analysis: an OPTIONAL, gated pre-emption keyed off the personal
        # recurring-wake-window report (sleepctl.analysis.wake_patterns.wake_analysis_report's
        # ``recurring_windows``). None until a caller attaches one via ``set_wake_window_report``
        # (do-no-harm by construction -- see ``should_preempt_window``: a missing/empty report,
        # a disabled gate, or thin/low-confidence evidence all resolve to "no effect").
        self.wake_window_report = None
        self.last_wake_window_preempt = None  # last should_preempt_window() result, for telemetry
        self._arousal_started: Optional[datetime] = None  # for re-settling latency
        self.last_resettle_latency_min: Optional[float] = None
        self._anticipatory_active = False
        self.pending_precool_event = None  # consumed + logged by the cycle
        self.should_wake = False
        self.pending_wake_alarm = None  # WakeAlarmSpec to program (vibration + heat), once
        # Data-quality gate (Feature #6): last frame's trust assessment, exposed for
        # runtime_state/telemetry. Never raises confidence — only down-weights it and can
        # force a HOLD on untrustworthy data (see ``_apply_data_quality_gate``).
        self.last_data_quality: Optional[DataQuality] = None
        # Decision guardrail (Feature #8): a top-level invariant monitor over the recent
        # decision/frame TRAJECTORY (do-no-harm backstop, not a second controller). Recent
        # decisions are tracked here (bounded) so the guardrail can see the trajectory without
        # requiring every caller (offline runtime + live daemons) to thread history through.
        self.guardrail = DecisionGuardrail(cfg)
        self.last_guardrail: Optional[GuardrailAssessment] = None
        self._recent_decisions: list = []
        # Optional context the caller may attach for the guardrail (both fully optional —
        # absence just means those specific guardrail checks are skipped):
        #   comfort_profile: dict from repo.get_comfort_profile() -- {"cool_edge_f", "warm_edge_f", ...}
        #   thermal_health: a ThermalHealth-like object/namespace with a ``.state`` attribute
        self.comfort_profile: Optional[dict] = None
        self.thermal_health_status = None

    def _objective(self, context: Optional[ContextRecord]) -> NightObjective:
        if context is None:
            return NightObjective.OPTIMIZE
        nt = (context.night_type or "").lower()
        if nt in ("recovery", "off", "off_day", "rest"):
            return NightObjective.RECOVERY
        if nt in ("work", "constrained", "short") or context.is_short_sleep_day:
            return NightObjective.DAMAGE_CONTROL
        return NightObjective.OPTIMIZE

    def _cold_dwell_relief(self, target_f: float, now, cfg):
        """Ease the bed up if it has been camped at the cold edge of the comfort band.

        Returns ``(eased_value, reason)`` when relief applies, else ``(None, None)``.

        The comfort clamp answers "how cold may the bed be right now"; this answers "for how
        long". Four straight hours at 65-67F preceded the awakenings measured on 2026-08-24, and
        no existing check could see it because every individual reading was inside the band.

        Needs a measured cool edge to have something to be "at the edge of" -- with no comfort
        profile loaded there is no principled floor to reason about, so this stays inert rather
        than inventing one from a population default.
        """
        try:
            if not isinstance(self.comfort_profile, dict):
                return None, None
            cool_edge = self.comfort_profile.get("cool_edge_f")
            if cool_edge is None:
                return None, None
            # THE MARGIN HAS TO BE SMALL RELATIVE TO THE BAND, not an absolute degree.
            #
            # This was written when the maintenance settle was -1.0 F, which lands at 68.0 F and
            # never approached the 67.0 F cool edge -- so a 1.0 F margin cost nothing. Once the
            # pre-emptive settle was deepened to target the cool edge deliberately, that same
            # margin swallowed the entire intended operating range: with a measured band of
            # 67.0-69.5 F, "within 1 F of the edge" is 40% of the whole band, so every pre-empt
            # was immediately classified as camping and eased back up.
            #
            # Measured: the bed did not once go below 68.0 F on 2026-09-01 or 2026-09-04, on
            # either side of the settle fix -- the floor was this test, not the settle.
            margin = float(getattr(cfg.tunables, "cold_dwell_margin_f", 1.0))
            warm_edge = self.comfort_profile.get("warm_edge_f")
            if warm_edge is not None:
                band = max(0.5, float(warm_edge) - float(cool_edge))
                frac = float(getattr(cfg.tunables, "cold_dwell_margin_band_frac", 0.2))
                margin = min(margin, band * frac)
            limit = float(getattr(cfg.tunables, "cold_dwell_limit_min", 75.0))
            step = float(getattr(cfg.tunables, "cold_dwell_step_f", 0.75))
            cap = float(getattr(cfg.tunables, "cold_dwell_max_relief_f", 2.5))

            at_edge = target_f <= (float(cool_edge) + margin)
            if not at_edge:
                # left the cold edge -- the clock and the accumulated relief both reset, so a
                # later cold stretch starts from scratch rather than inheriting old credit.
                self._cold_since = None
                self._cold_relief_f = 0.0
                return None, None

            if getattr(self, "_cold_since", None) is None:
                self._cold_since = now
                return None, None

            held_min = (now - self._cold_since).total_seconds() / 60.0
            if held_min < 0:
                # Backward clock step (see _absorb_clock_step): restart the dwell clock at now
                # rather than let a negative dwell hold relief off for the length of the step.
                self._cold_since = now
                held_min = 0.0
            if held_min < limit:
                return None, None

            # Relief is a SUSTAINED offset, not a one-tick nudge. ``resolve`` recomputes the raw
            # target from scratch every tick and knows nothing about this, so granting once and
            # resetting would produce a single warm tick surrounded by cold ones -- the bed would
            # spend the night right back at the edge. Deriving the offset from total dwell time
            # instead makes it monotonic and stable: it holds as long as the cold stretch does,
            # steps up once per dwell period, and is capped.
            earned = int(held_min // limit) * step
            relief = min(earned, cap)
            if relief <= 0:
                return None, None
            self._cold_relief_f = relief
            return (target_f + relief,
                    f"cold-dwell relief +{relief:.2f}F after {held_min:.0f} min at the cold edge "
                    f"(cool_edge {float(cool_edge):.1f}F, cap {cap:.2f}F)")
        except Exception:
            return None, None

    def restore_bed_entry(self, ts: Optional[datetime]) -> None:
        """Seed the bed-entry anchor from persisted data, for use after a daemon restart.

        Only takes effect while bed entry has not yet been established this process, and never
        overrides an anchor already set -- so a live session is untouched and this can be called
        unconditionally at start-up.
        """
        if ts is None or self._bed_entry_time is not None:
            return
        self._recovered_bed_entry = ts

    #: A recovered bed entry older than this is not tonight's, whatever else it looks like.
    RECOVERED_BED_ENTRY_MAX_AGE_H = 14.0

    def _usable_recovered_bed_entry(self, now: datetime) -> Optional[datetime]:
        """The bed entry recovered at start-up, if it still describes THIS session.

        2026-09-21: the daemon restarted at 08:51 for a deploy. Under the noon cutoff that is
        still the night of the 20th, so recovery found that night's first running sample --
        20:51 the evening before -- and held it. The session then ended, and at 22:50 the NEXT
        night's bed entry consumed the held value. Onset was reported 1,562 minutes after bed
        entry, and worse, the stager's minutes-since-start feature read ~1,500 minutes all
        night: a clock 26 hours fast, on a model that leans on that clock to place deep sleep.
        That night scored 3% deep.
        """
        ts = getattr(self, "_recovered_bed_entry", None)
        if ts is None:
            return None
        try:
            age_h = (now - ts).total_seconds() / 3600.0
        except Exception:
            return None
        if age_h < 0 or age_h > self.RECOVERED_BED_ENTRY_MAX_AGE_H:
            return None
        return ts

    def restore_session_state(self, state: Optional[str], onset_ts: Optional[datetime],
                              architecture: Optional[dict] = None) -> None:
        """Resume a night that was already past sleep onset when the daemon restarted.

        The daemon's session restore re-arms the SESSION (so the night is not dropped to IDLE),
        but it re-arms it as a fresh induction: the state machine re-enters INDUCTION, the onset
        detector starts from zero, and the onset thermal cascade (a +2 F warm opener) runs again
        -- on someone who may have been asleep for hours. Observed 2026-09-07 21:55: a deploy
        restart mid-induction cost two minutes of IDLE and a second warm opener; the same
        restart at 01:00 would have warmed a sleeping user out of MAINTENANCE.

        Only fills a gap: no effect once this process has established its own onset, and only
        from IDLE/INDUCTION. ``state`` is the last persisted controller state; anything past
        onset resumes as MAINTENANCE and the state machine re-derives WAKE_WINDOW from the
        deadline on its own."""
        if state not in ("maintenance", "wake_recovery", "wake_window") or onset_ts is None:
            return
        if self._sleep_onset_time is not None or self.sm.state not in (
                ControllerState.IDLE, ControllerState.INDUCTION, ControllerState.CALIBRATION):
            return
        self._sleep_onset_time = onset_ts
        # ...and the bed entry that onset belongs to. Leaving it unset let the first tick's
        # bed-entry block stamp `now` and, as it does for a fresh entry, clear the onset it had
        # just been handed: a restart at 02:00 resumed MAINTENANCE with no onset at all, so the
        # hypnogram constraint demoted every DEEP/REM estimate as "before sleep onset" for the
        # rest of the night. A recovered entry is used when it describes this session;
        # otherwise the onset itself is the best lower bound on the bed-entry clock.
        if self._bed_entry_time is None:
            self._bed_entry_time = self._usable_recovered_bed_entry(onset_ts) or onset_ts
            self._recovered_bed_entry = None
            self._bed_entry_recovered = True
        self.onset_detector.mark_confirmed(onset_ts)
        self.last_onset_event = self.onset_detector._confirmed
        self.sm.state = ControllerState.MAINTENANCE
        self.sm.reason = "session resumed after daemon restart (onset already confirmed)"
        self._induction_restart = False
        self._induction_entered_at = None
        if architecture:
            self._arch_deep_min = float(architecture.get("deep_min") or 0.0)
            self._arch_rem_min = float(architecture.get("rem_min") or 0.0)
            self._arch_light_min = float(architecture.get("light_min") or 0.0)
        self._restored_session = {"state": state, "onset": onset_ts.isoformat()}

    def restore_last_physio(self, ts: Optional[datetime]) -> None:
        """Seed the abandoned-session clock from persisted data, for use after a daemon restart.

        ``session_abandon_min`` ends a session that has had no physiology for an hour, but the
        clock it measures against lives in this process. This box auto-deploys and restarts the
        daemon by design, so on a day with frequent deploys the hour could never elapse -- and
        2026-08-25 sat in WAKE_RECOVERY from 12:00 to 18:37 with zero heart rate and zero
        movement, 786 ticks of commanding the bed for nobody.

        Like ``restore_bed_entry``, this only ever fills a gap: it is consumed on the first tick
        that finds no physiology and is discarded the moment a real reading arrives.
        """
        if ts is None or getattr(self, "_last_physio_at", None) is not None:
            return
        self._recovered_physio_at = ts

    # ------------------------------------------------------------ staging chain additions
    #: Stage sources from the prior hypnogram / a stale nowcast with no live physiology.
    WEAK_STAGE_SOURCES = ("prior", "nowcast", "quiet")

    def set_personal_staging(self, profile) -> None:
        """The personal staging profile (``learning.personal_staging``): transition matrix,
        cycle length, deep/REM shares, which of personal / population is in use."""
        self.personal_staging = dict(profile) if profile else None

    def _staging_profile(self) -> dict:
        return self.personal_staging or {}

    def _target_shares(self, now, minutes_since_onset, cfg) -> dict:
        """This sleeper's sleep-stage shares (consensus, shrunk; adult norms without), nudged
        by tonight's context when ``stage_context_priors`` is on."""
        from sleepctl.controller.stage_prior import NORM_SHARES, context_multipliers
        shares = dict(self._staging_profile().get("shares") or NORM_SHARES)
        if getattr(cfg.tunables, "stage_context_priors", True):
            ctx = getattr(self, "_stage_context", None)
            mult = context_multipliers(
                now=now, minutes_since_onset=minutes_since_onset,
                sleep_debt_min=getattr(self, "wake_debt_min", 0.0),
                caffeine=getattr(ctx, "caffeine", None), alcohol=getattr(ctx, "alcohol", None),
                bed_temp_f=getattr(self, "_stage_bed_temp_f", None))
            shares = {c: float(shares.get(c, 0.0)) * mult.get(c, 1.0) for c in shares}
            tot = sum(shares.values()) or 1.0
            shares = {c: v / tot for c, v in shares.items()}
        return shares

    def _ingest_pod_stages(self, frame, now, cfg) -> None:
        """Eight Sleep's (late) stage segments -> tonight's history; new ones backfill the
        accrued architecture. Never raises."""
        if not getattr(cfg.tunables, "stage_nowcast_enabled", True):
            return
        segs = getattr(frame, "pod_stage_segments", None)
        if not segs:
            return
        try:
            new = self.pod_stages.ingest(segs, self._sleep_onset_time)
            if new:
                self._backfill_architecture(new, now)
        except Exception:
            pass

    def _ledger_note(self, now, stage, dt) -> None:
        """Per-minute record of what the accrual credited, so a late Eight Sleep stage can
        REPLACE it (``_backfill_architecture``) rather than be added on top."""
        key = {SleepStage.DEEP: "deep", SleepStage.REM: "rem",
               SleepStage.LIGHT: "light"}.get(stage)
        if key is None:
            return
        m = int(now.timestamp() // 60)
        if self._ledger_start is None:
            self._ledger_start = now - timedelta(minutes=dt)
        cell = self._stage_ledger.setdefault(m, {})
        cell[key] = cell.get(key, 0.0) + dt
        if len(self._stage_ledger) > 1200:
            for k in sorted(self._stage_ledger)[:len(self._stage_ledger) - 1200]:
                self._stage_ledger.pop(k, None)

    def _backfill_architecture(self, new_segments, now) -> None:
        """Rewrite the accrued deep/REM/light minutes with Eight Sleep's stages where they now
        exist. Only minutes this process accrued itself (after ``_ledger_start``, after onset,
        up to now) are rewritten, so a restored total is never double-counted."""
        onset = self._sleep_onset_time
        if onset is None or self._ledger_start is None or not new_segments:
            return
        lo = max(min(a for a, _, _ in new_segments), onset, self._ledger_start)
        hi = min(max(b for _, b, _ in new_segments), now)
        if hi <= lo:
            return
        buckets = {"deep": "_arch_deep_min", "rem": "_arch_rem_min", "light": "_arch_light_min"}
        delta = {"deep": 0.0, "rem": 0.0, "light": 0.0}
        m0, m1 = int(lo.timestamp() // 60), int(hi.timestamp() // 60)
        segs = [(a.timestamp(), b.timestamp(), st) for a, b, st in self.pod_stages.segments
                if b > lo and a < hi]
        lo_u, hi_u = lo.timestamp(), hi.timestamp()
        for m in range(m0, m1 + 1):
            a_m, b_m = max(m * 60.0, lo_u), min((m + 1) * 60.0, hi_u)
            if b_m <= a_m:
                continue
            cov = {}
            for a, b, st in segs:
                ov = min(b, b_m) - max(a, a_m)
                if ov > 0:
                    cov[st] = cov.get(st, 0.0) + ov / 60.0
            if not cov:
                continue
            old = self._stage_ledger.get(m, {})
            for k, v in old.items():
                delta[k] = delta.get(k, 0.0) - v
            newcell = {k: v for k, v in cov.items() if k in buckets}
            for k, v in newcell.items():
                delta[k] += v
            self._stage_ledger[m] = newcell
        for k, attr in buckets.items():
            if delta[k]:
                setattr(self, attr, max(0.0, float(getattr(self, attr, 0.0)) + delta[k]))
        self.last_backfill = {"at": now.isoformat(timespec="seconds"),
                              "segments": len(new_segments),
                              "deep_delta_min": round(delta["deep"], 1),
                              "rem_delta_min": round(delta["rem"], 1),
                              "light_delta_min": round(delta["light"], 1)}

    def _refine_estimate(self, est, frame, now, mso, cfg):
        """The live estimate with probabilities: label-shift toward this sleeper's shares,
        then fused with the late-Eight-Sleep nowcast. Returns ``(est, probs)``; the label only
        changes among SLEEP stages, and only when it was the stager's own argmax (an override
        -- autonomic, evidence -- is never re-decided here); AWAKE is never touched."""
        from sleepctl.controller import stage_prior as sp
        probs = sp.probs_of(est)
        if not probs:
            return est, None
        t = cfg.tunables
        stage, conf, src = est[0], est[1], est[2]
        raw = dict(probs)
        if mso is None:
            # Before onset nothing is re-decided (the onset detector reads these labels).
            return sp.Est(stage, conf, src, raw), raw
        self.stage_shares.observe(raw)
        refined = dict(raw)
        notes = []
        if getattr(t, "stage_class_prior_correction", True):
            target = self._target_shares(now, mso, cfg)
            model = self.stage_shares.share() or self._staging_profile().get("ours_share")
            if model:
                shifted = sp.prior_shift(refined, target, model)
                if shifted != refined:
                    refined = shifted
                    notes.append("prior_shift")
        nc = None
        if getattr(t, "stage_nowcast_enabled", True) and self.pod_stages.segments:
            prof = self._staging_profile()
            nc = sp.nowcast(self.pod_stages, now, self._sleep_onset_time,
                            cycle_min=float(prof.get("cycle_min") or sp.CYCLE_MIN),
                            shares=prof.get("shares"),
                            trans=prof.get("trans") if prof.get("in_use") == "personal" else None)
            if nc is not None:
                w = float(getattr(t, "stage_nowcast_weight", 1.0)) * math.exp(
                    -nc[1] / max(1.0, float(getattr(t, "stage_nowcast_tau_min", 45.0))))
                refined = sp.fuse(refined, nc[0], w)
                notes.append("nowcast")
        self._stage_refine = {"raw": {k: round(v, 3) for k, v in raw.items()},
                              "nowcast_age_min": None if nc is None else round(nc[1], 1),
                              "notes": notes}
        key = sp.stage_key(stage)
        if key in sp.SLEEP_CLASSES and key == sp.argmax(raw, sp.SLEEP_CLASSES):
            new_key = sp.argmax(refined, sp.SLEEP_CLASSES)
            if new_key != key:
                # ``source`` keeps the estimator's name (fixed vocabulary); the relabel is
                # recorded in the stage telemetry instead.
                cap = float(getattr(t, "est_model_conf_cap", 0.7))
                self._stage_refine["relabelled"] = f"{key}->{new_key}"
                return (sp.Est(sp.key_stage(new_key), round(min(refined[new_key], cap), 3),
                               src, refined), refined)
        return sp.Est(stage, conf, src, refined), refined

    def _fill_weak_stage(self, frame, now, cfg) -> bool:
        """NEVER UNKNOWN IN SESSION. After onset, in bed, in MAINTENANCE or the wake window,
        a tick with no stage at all (no live heart rate, no fresh Pod stage) is labelled from
        the late-Eight-Sleep nowcast or, without one, the prior hypnogram -- adjusted by
        whatever physiology exists (movement, breathing, the Pod's breathing rate and
        toss-and-turn) and tonight's context. Confidence <= 0.35 and ``stage_weak``: it is
        recorded and accrued, and every actuation path reads it as UNKNOWN, exactly as before.
        Before onset, out of bed and in wake recovery it stays UNKNOWN."""
        if frame.stage is not SleepStage.UNKNOWN or getattr(frame, "stage_weak", False):
            return False
        if not getattr(cfg.tunables, "stage_prior_fill", True):
            return False
        onset = self._sleep_onset_time
        if (onset is None or now < onset or frame.presence is False
                or self.sm.state not in (ControllerState.MAINTENANCE,
                                         ControllerState.WAKE_WINDOW)):
            return False
        try:
            from sleepctl.controller import stage_prior as sp
            mso = (now - onset).total_seconds() / 60.0
            prof = self._staging_profile()
            cyc = float(prof.get("cycle_min") or sp.CYCLE_MIN)
            shares = self._target_shares(now, mso, cfg)
            src, nc = "prior", None
            if getattr(cfg.tunables, "stage_nowcast_enabled", True) and self.pod_stages.segments:
                nc = sp.nowcast(self.pod_stages, now, onset, cycle_min=cyc, shares=shares,
                                trans=prof.get("trans") if prof.get("in_use") == "personal" else None)
            # Breathing, movement and the phone, read by a model that has beaten the clock on
            # this sleeper's held-out nights (ml.personal_stager.quiet_model). Still weak.
            quiet = personal_stager.quiet_probs(frame, cfg)
            if quiet:
                p, src = quiet, "quiet"
            elif nc is not None:
                p, src = nc[0], "nowcast"
            else:
                anchor, k = self.pod_stages.cycle_anchor(onset)
                anchor = anchor or onset
                p = sp.cycle_prior((now - anchor).total_seconds() / 60.0, cycle_index0=k,
                                   cycle_min=cyc, shares=shares)
                if getattr(cfg.tunables, "stage_context_priors", True):
                    ctx = getattr(self, "_stage_context", None)
                    p = sp.apply_multipliers(p, sp.context_multipliers(
                        now=now, minutes_since_onset=mso,
                        sleep_debt_min=getattr(self, "wake_debt_min", 0.0),
                        caffeine=getattr(ctx, "caffeine", None),
                        alcohol=getattr(ctx, "alcohol", None), bed_temp_f=frame.bed_temp_f))
            br = getattr(self, "_breathing", None) or {}
            cv = None
            try:
                if br.get("cv") is not None and abs(now.timestamp() - float(br.get("t"))) <= 180:
                    cv = float(br["cv"])
            except Exception:
                cv = None
            from sleepctl.controller.deep_signature import _resp_sd
            sonar_restless = False
            try:
                from sleepctl.signals import sonar_motion
                sonar_restless = sonar_motion.restless(
                    getattr(self, "_sonar_movement", None), now.timestamp()) is True
            except Exception:
                sonar_restless = False
            if src != "quiet":                     # that model has already read these
                p = sp.weak_evidence(
                    p, movement=frame.movement, breath_cv=cv,
                    resp_sd=_resp_sd(frame, getattr(self, "_recent_frames", None)),
                    tnt=getattr(frame, "pod_tnt", None),
                    awake_movement=float(cfg.tunables.est_stage_awake_movement),
                    sonar_restless=sonar_restless)
            key = "awake" if (src in ("nowcast", "quiet") and p.get("awake", 0.0) >= 0.5) \
                else sp.argmax(p, sp.SLEEP_CLASSES)
            stage = sp.key_stage(key)
            conf = round(min(sp.WEAK_CONF_CAP, p.get(key, 0.0)), 3)
        except Exception:
            return False
        frame.stage, frame.stage_confidence = stage, conf
        frame.stage_source = src
        frame.stage_weak = True
        frame.stage_probs = p
        self._stage_probs = p
        self._stage_source = src
        self._stage_estimated = True
        self._stage_weak = True
        try:
            self.hypnogram.observe(stage, now, cfg)
        except Exception:
            pass
        return True

    def _weak_masked(self, frame):
        """The frame actuation reads: a weak (prior / nowcast) stage reads as UNKNOWN, so the
        bed, the steering and the wake orchestrator behave exactly as they did with none."""
        if not getattr(frame, "stage_weak", False):
            return frame
        import copy
        f = copy.copy(frame)
        f.stage, f.stage_confidence = SleepStage.UNKNOWN, None
        return f

    def _maintenance_frame(self, frame, cfg):
        """Maintenance's stage-driven intents (label mode: DEEP -> deep-bias cool, REM -> REM
        warm) need ``p(stage) >= steer_min_stage_prob`` when probabilities exist; below it the
        stage reads UNKNOWN (hold). Without probabilities: unchanged."""
        f = self._weak_masked(frame)
        p = getattr(frame, "stage_probs", None)
        if f is not frame or not p or frame.stage not in (SleepStage.DEEP, SleepStage.REM):
            return f
        from sleepctl.controller.stage_prior import stage_key
        if p.get(stage_key(frame.stage), 0.0) >= float(getattr(cfg.tunables, "steer_min_stage_prob", 0.5)):
            return frame
        import copy
        g = copy.copy(frame)
        g.stage, g.stage_confidence = SleepStage.UNKNOWN, None
        return g

    def _steer_probs(self, frame) -> Optional[dict]:
        """The stage probabilities a move is gated and sized by: what the stager said, read as
        how often it has been right (unchanged until that is known)."""
        p = getattr(frame, "stage_probs", None)
        if not p or not self.stage_calibration:
            return p
        from sleepctl.learning.steer_skill import calibrate
        return calibrate(p, self.stage_calibration) or p

    def _trusted(self, question: str) -> bool:
        """Is the stager good enough for THIS question (awake / deep / rem)?"""
        t = (self.decision_trust or {}).get(question)
        return bool(getattr(self, "labels_trusted", False)) if t is None else bool(t)

    def _look_ahead_tick(self, now, frame, cfg, required_wake, *, disturbed: bool,
                         deepening: bool = False) -> float:
        """What the bed should add now for where the night is heading (controller.look_ahead).
        0 on a nap, and whenever anything here fails."""
        try:
            if (self._sleep_onset_time is None or self.session_keep_light
                    or getattr(self, "session_mode", "night") in ("nap_power", "nap_cycle")):
                return 0.0
            t, prof = cfg.tunables, self._staging_profile()
            mso = max(0.0, (now - self._sleep_onset_time).total_seconds() / 60.0)
            anchor, k = self.pod_stages.cycle_anchor(self._sleep_onset_time)
            since = max(0.0, (now - (anchor or self._sleep_onset_time)).total_seconds() / 60.0)
            cyc = float(prof.get("cycle_min") or 90.0)
            wake = self._phase_wake(now, required_wake)
            hand = self._latest_hand() or {}
            weak = bool(getattr(frame, "stage_weak", False))
            return self.look_ahead.step(
                now, probs=None if weak else self._steer_probs(frame),
                stage=frame.stage.value if frame.stage is not None and not weak else None,
                anchor_min=since, cycle_index=k, cycle_min=cyc,
                shares=self._target_shares(now, mso, cfg), trans=prof.get("trans"),
                lead_min=self._prevention_lead_min(cfg),
                min_to_wake=(wake - now).total_seconds() / 60.0 if wake is not None else None,
                standoff_min=self.steering.prewake_standoff_min(self.effective_wake_window_min()),
                hand_at=datetime.fromisoformat(hand["at"]) if hand.get("at") else None,
                hand_warmer=hand.get("warmer"), running_hot=self._hot_now(),
                disturbed=disturbed, deepening=deepening, suspended=self._not_ours(cfg))
        except Exception as exc:
            self.look_ahead_error = repr(exc)[:160]
            return 0.0

    def _latest_hand(self) -> Optional[dict]:
        """Tonight's latest change by hand. ``user_overrides`` cannot say: the morning drops the
        cooler ones from it, and the look-ahead must still never go against them."""
        return (getattr(self, "last_hand", None)
                or (getattr(self, "user_overrides", None) or [None])[-1])

    def _not_ours(self, cfg) -> bool:
        """Manual / View, or simple mode: the bed is not this layer's to move."""
        return bool(getattr(self, "actuation_suspended", False)
                    or getattr(cfg.tunables, "simple_control", False))

    def _shield_deep(self, now, frame, target_f: float, cfg) -> bool:
        """Should this tick's planned change wait until deep sleep is over?"""
        try:
            p = (self._steer_probs(frame) or {}).get("deep", 0.0)
            weak = bool(getattr(frame, "stage_weak", False))
            hand = self._latest_hand() or {}
            last = self._last_target_f
            if last is None:
                return False
            # what is held must itself be inside tonight's bounds
            inside = abs(self._apply_session_bounds(
                self.sm.state, last, self.thermal.to_level(last))[0] - last) < 1e-6
            return self.look_ahead.hold(
                now, p_deep=p, move_f=target_f - last,
                stage=None if weak or not inside or frame.stage is None else frame.stage.value,
                disturbed=bool(getattr(self, "_preempt_cool", False))
                or self.sm.state is not ControllerState.MAINTENANCE,
                hand_at=datetime.fromisoformat(hand["at"]) if hand.get("at") else None,
                suspended=self._not_ours(cfg))
        except Exception as exc:
            self.look_ahead_error = repr(exc)[:160]
            return False

    def _gate_steer_by_probs(self, steer, frame, cfg):
        """Stage-driven maneuvers need the stage they rely on to be probable. Only ever turns a
        maneuver into ``hold``; without probabilities (or on a weak stage, which already reads
        UNKNOWN as before) the verdict is returned unchanged."""
        p = self._steer_probs(frame)
        if not p or getattr(frame, "stage_weak", False) or steer is None:
            return steer
        t = cfg.tunables
        thr = float(getattr(t, "steer_min_stage_prob", 0.5))
        need = {"deepen": "light", "rem_warm": "light", "defend_deep": "deep",
                "defend_rem": "rem"}.get(steer.maneuver)
        if need is None:
            return steer
        pv = float(p.get(need, 0.0))
        awake = float(p.get("awake", 0.0))
        blocked = pv < thr or (steer.maneuver == "deepen"
                               and awake >= float(getattr(t, "steer_max_awake_prob", 0.3)))
        self.last_steer_gate = {"maneuver": steer.maneuver, "p": round(pv, 3),
                                "p_awake": round(awake, 3), "passed": not blocked}
        # A cool that lands after the deep-sleep window has closed only disturbs REM.
        ahead = self.look_ahead.forecast_p if steer.maneuver == "deepen" else None
        if not blocked and ahead and ahead["rem"] + ahead["awake"] > 0.5:
            from dataclasses import replace
            return replace(steer, maneuver="hold",
                           reason="deepen withheld: REM or awake expected when the cool arrives")
        if not blocked:
            return steer
        from dataclasses import replace
        return replace(steer, maneuver="hold",
                       reason=f"{steer.maneuver} withheld: p({need}) {pv:.2f} < {thr:.2f}"
                       if pv < thr else f"{steer.maneuver} withheld: p(awake) {awake:.2f}")

    def _deepen_scale(self, frame, deepen, cfg) -> float:
        """Magnitude of the deep-bias cool by confidence: min(1, p / steer_prob_full) of the
        stage it acts on (light for an actuated deepen, deep for label-mode deep). 1.0 without
        probabilities -- exactly as before -- and never above 1. Once the percentages are known
        to be honest (``stage_calibration``) the step follows them more closely: half at 60%,
        all of it at 90% (look_ahead.step_share)."""
        p = self._steer_probs(frame)
        if not p or getattr(frame, "stage_weak", False):
            return 1.0
        full = max(1e-3, float(getattr(cfg.tunables, "steer_prob_full", 0.7)))
        if deepen:
            v = p.get("light", 0.0)
        elif frame.stage is SleepStage.DEEP:
            v = p.get("deep", 0.0)
        else:
            return 1.0
        if self.stage_calibration:
            from sleepctl.controller.look_ahead import step_share
            return step_share(v)
        return max(0.0, min(1.0, float(v) / full))

    def _safe_staging_summary(self):
        try:
            return self.staging_chain_summary()
        except Exception:
            return None

    def staging_chain_summary(self) -> dict:
        """Per-tick staging telemetry (no stage minutes or times beyond this tick)."""
        prof = self._staging_profile()
        p = self._stage_probs
        return {
            "probs": {k: round(v, 3) for k, v in p.items()} if p else None,
            "weak": bool(self._stage_weak),
            "refine": self._stage_refine,
            "pod_history": self.pod_stages.summary(getattr(self, "_last_tick_now", None)),
            "backfill": self.last_backfill,
            "deep_signature": self.deep_sig.summary(),
            "transitions": prof.get("in_use", "population"),
            "transitions_nights": prof.get("n_nights", 0),
            "steer_gate": self.last_steer_gate,
            "pod_label_demoted": bool(getattr(self, "pod_label_demoted", False)),
            "deepen_scale": round(float(getattr(self.thermal, "deepen_scale", 1.0)), 3),
        }

    def _hold_stage(self, est, cfg):
        """Hysteresis on the ESTIMATED stage: a new sleep stage must persist before it is adopted.

        Sleep stages are physiologically persistent -- a real bout runs 15-30 minutes -- so a
        label that changes every 30-second tick is measurement noise, not physiology. Measured on
        2026-08-27: 233 stage flips across 686 maintenance ticks with a median bout of 2 ticks,
        and 187 of those flips (80%) were light<->deep oscillation driven by ordinary beat-to-beat
        HR variation across the boundary. The daemon ticks about every 30 s while the Pod frame
        refreshes every ~60 s, so consecutive ticks re-score the same physiology and land on
        different sides of it.

        This costs more than a messy hypnogram. Every deep->light flip fires a
        ``stage_regression`` vote in the wake detector, so the flapping manufactures wake
        evidence: 93 such flips on that night.

        AWAKE is deliberately EXEMPT. Wake detection has to stay responsive -- delaying an awake
        label to smooth the chart would trade the one thing this system exists to catch for
        cosmetics. Only transitions among the sleep stages are damped.
        """
        try:
            n = int(getattr(cfg.tunables, "stage_hold_ticks", 2))
        except Exception:
            n = 2
        stage, conf, source = est
        held_now = getattr(self, "_stage_held", None)
        # Any transition involving AWAKE is immediate, in BOTH directions. Exempting only the
        # ENTRY made AWAKE sticky -- easy to enter, slow to leave -- which inflated the awake
        # label count on the 2026-08-27 sequence from 30 to 53 and would have inflated WASO and
        # the wake-event count with it. Waking must be responsive; so must going back to sleep.
        if n <= 1 or stage is SleepStage.AWAKE or held_now is SleepStage.AWAKE:
            self._stage_held = stage
            self._stage_pending = None
            self._stage_pending_n = 0
            return est
        held = getattr(self, "_stage_held", None)
        if held is None or stage is held:
            self._stage_held = stage
            self._stage_pending = None
            self._stage_pending_n = 0
            return est
        # A DIFFERENT sleep stage: count consecutive agreement before switching.
        if getattr(self, "_stage_pending", None) is stage:
            self._stage_pending_n = getattr(self, "_stage_pending_n", 0) + 1
        else:
            self._stage_pending = stage
            self._stage_pending_n = 1
        if self._stage_pending_n >= n:
            self._stage_held = stage
            self._stage_pending = None
            self._stage_pending_n = 0
            return est
        # Not yet persistent -- keep the held stage. The suppression is surfaced on its own
        # field rather than by decorating `stage_source`, which is a fixed vocabulary other code
        # and tests match against; smuggling a suffix into it would break that contract.
        self._stage_hold_suppressed += 1
        return (held, conf, source)

    def _stabilize_target(self, proposed_f: float, now, cfg, preempting: bool = False):
        """Should this proposed target be HELD instead of commanded? (arm C)

        Returns ``(held_value, reason)`` when the move is suppressed, else ``(None, None)``.
        Two rules, in order:

          1. **Deadband** -- a proposed move smaller than ``stabilizer_deadband_f`` is noise, not
             a decision. Suppressing it costs nothing thermally (the bed cannot resolve it) and
             removes most of the churn.
          2. **Minimum dwell on reversals** -- a move that flips the last direction must wait
             ``stabilizer_min_dwell_min`` since the last committed move. Same-direction moves are
             never delayed, so a genuine ramp still runs at full speed; only oscillation is
             damped. This is the rule that targets the measured failure (31 of 36 interventions
             reversing, several within one minute).

        **The dwell does not apply while PRE-EMPTING.** A pre-emptive move is almost always a
        reversal -- the bed is drifting toward the cool edge and prevention wants to warm -- so
        the dwell silently swallowed exactly the moves that were most time-critical. Measured on
        2026-08-27: 235 of 294 pre-empting ticks resolved to HOLD, and the system's own
        prevention-timing check reported the pre-cool arriving at a median 7.8 min against a
        median 4.6 min to the awakening. The awakening was beating the dwell clock.

        The dwell exists to damp ORDINARY thermal hunting, which is a comfort/wear concern on a
        timescale of many minutes. An imminent awakening is not that. The deadband still applies
        in both cases, because a move the bed cannot physically resolve is not worth making
        whatever the urgency.
        """
        try:
            # Trial arm B runs with the stabilizer OFF; arm C runs with it on. None means the
            # controller trial is not active and production behaviour applies.
            if getattr(self, "trial_stabilizer_enabled", None) is False:
                return None, None
            deadband = float(getattr(cfg.tunables, "stabilizer_deadband_f", 0.4))
            dwell = float(getattr(cfg.tunables, "stabilizer_min_dwell_min", 12.0))
            last = self._last_target_f
            delta = proposed_f - last
            if abs(delta) < deadband:
                return last, f"stabilizer: held (move {delta:+.2f}F under {deadband}F deadband)"
            if preempting and getattr(cfg.tunables, "stabilizer_preempt_bypass", True):
                return None, None
            direction = 1 if delta > 0 else -1
            last_dir = getattr(self, "_stab_last_dir", 0)
            last_move_at = getattr(self, "_stab_last_move_at", None)
            if last_dir and direction != last_dir and last_move_at is not None:
                since_min = (now - last_move_at).total_seconds() / 60.0
                if since_min < dwell:
                    return last, (f"stabilizer: held (reversal {since_min:.1f} min into a "
                                  f"{dwell:.0f} min dwell)")
            return None, None
        except Exception:
            return None, None

    def _note_target_move(self, target_f: float, now) -> None:
        """Record a COMMITTED move so the stabilizer's dwell clock reflects real changes only."""
        try:
            delta = target_f - self._last_target_f
            if abs(delta) <= 1e-9:
                return
            self._stab_last_dir = 1 if delta > 0 else -1
            self._stab_last_move_at = now
        except Exception:
            pass

    def _should_release_settle(self, now, cfg) -> bool:
        """Has it been quiet long enough to let the bed drift back to neutral?

        Only in MAINTENANCE, only when nothing is brewing, and only while the bed is actually
        BELOW neutral -- releasing is about undoing an accumulated settle, never about warming
        the sleeper past the temperature their own record calls best.
        """
        try:
            t = cfg.tunables
            if not bool(getattr(t, "settle_release_enabled", True)):
                return False
            scheduled = not bool(getattr(t, "stage_label_actuation", True))
            last = getattr(self, "_last_settle_at", None)
            if last is None:
                # Scheduled steering: with no settle to hold, the bed follows the schedule.
                return scheduled and self._off_schedule()
            quiet_min = (now - last).total_seconds() / 60.0
            if quiet_min < 0:
                # An anchor in the future (a backward clock step the caller did not route
                # through decide) re-anchors here: zero quiet time, never a negative clock
                # that holds the settle for as long as the step was.
                self._last_settle_at = now
                quiet_min = 0.0
            if quiet_min < float(getattr(t, "settle_release_after_min", 20.0)):
                return False
            if scheduled:
                # Back to the schedule from EITHER side after a quiet spell: holding a warm
                # settle indefinitely made the night's level depend on how often the detector
                # false-fired, and blurred the dose the thermal trial thinks it delivered.
                return self._off_schedule()
            neutral = self.thermal.profile.neutral_f + getattr(self.thermal, "ambient_bias_f", 0.0)
            return float(self._last_target_f) < neutral - 0.05
        except Exception:
            return False

    def _off_schedule(self) -> bool:
        """Is the bed's last target away from the scheduled neutral (neutral + bias + phase +
        look-ahead)?"""
        try:
            sched = (self.thermal.profile.neutral_f
                     + getattr(self.thermal, "ambient_bias_f", 0.0)
                     + float(getattr(self.thermal, "look_ahead_f", 0.0) or 0.0)
                     + float(getattr(self.thermal, "phase_offset_f", 0.0) or 0.0))
            return self._last_target_f is None or abs(float(self._last_target_f) - sched) > 0.05
        except Exception:
            return False

    #: Habitual wake (minutes after midnight) for nights with no alarm: the phase schedule's
    #: anchor only -- it never arms an alarm. Set by the daemon from recent nights.
    habitual_wake_min_of_day: Optional[float] = None

    #: Autopilot's offsets for tonight ({"early", "middle", "late"} -> °F from neutral), set by
    #: the daemon from ``learning.autopilot.plan``. None: the fixed late-phase warmth below.
    autopilot_offsets: Optional[dict] = None
    autopilot_leads: Optional[dict] = None

    def _phase_offset_f(self, now: datetime, required_wake, cfg) -> float:
        """The phase schedule's offset for this tick: Autopilot's learned per-phase offsets when
        it is on, else the fixed late-phase warmth (0 outside the last
        ``late_phase_before_wake_min``)."""
        t = cfg.tunables
        peak = float(getattr(t, "late_phase_warm_f", 0.0) or 0.0)
        if self._sleep_onset_time is None:
            return 0.0
        if self.autopilot_offsets:
            wake = self._phase_wake(now, required_wake)
            try:
                since = (now - self._sleep_onset_time).total_seconds() / 60.0
                to_wake = (wake - now).total_seconds() / 60.0 if wake is not None else None
            except TypeError:
                return 0.0
            if to_wake is not None and to_wake < 0:
                to_wake = 0.0     # sleeping in is still the morning, not the middle of the night
            from sleepctl.learning.autopilot import offset_at, transition_leads
            # Each phase change starts early enough for the bed (measured heat/cool rate and
            # lag) and the skin behind it to arrive by the boundary.
            leads = transition_leads(
                self.autopilot_offsets, float(self.thermal.profile.neutral_f),
                self.induction_latency,
                float(getattr(t, "thermal_response_lag_min", 12.0) or 0.0))
            self.autopilot_leads = leads
            self._maybe_begin_morning(now, to_wake, leads)
            return offset_at(self.autopilot_offsets, max(0.0, since), to_wake, leads)
        if peak <= 0:
            return 0.0
        wake = self._phase_wake(now, required_wake)
        if wake is None:
            return 0.0
        try:
            mins_to_wake = (wake - now).total_seconds() / 60.0
        except TypeError:
            return 0.0
        start = float(getattr(t, "late_phase_before_wake_min", 180.0))
        if mins_to_wake > start or mins_to_wake < 0:
            return 0.0
        ramp = max(1.0, float(getattr(t, "late_phase_ramp_min", 30.0)))
        return round(peak * min(1.0, (start - mins_to_wake) / ramp), 3)

    #: The bedtime temperature you choose (daemon, from learning.comfort_revealed), or None.
    learned_bedtime_f: Optional[float] = None
    #: When tonight's evening bounds gave way to the morning's warmth (None: not yet).
    morning_begun_at: Optional[datetime] = None
    #: The ceiling it is climbing from (None: there was none, or it is gone).
    morning_from_f: Optional[float] = None
    #: A cooler change of yours holds as tonight's ceiling at least this long.
    MORNING_AFTER_COOLER_MIN = 120.0

    def _maybe_begin_morning(self, now: datetime, to_wake: Optional[float], leads: dict) -> None:
        """Cooling the bed at bedtime says nothing about the morning, when this sleeper warms it
        (12-25 to 12-29: 66-70 F around 22:00, 85-94 F by 07:00). Its ceiling held all night and
        blocked the learned morning warmth: it ends once, when the late phase's warm-up starts,
        and not within two hours of the change. One made after that holds as before."""
        try:
            from sleepctl.learning.autopilot import LATE_MIN, RAMP_MIN_PER_F, ramp_min
            if self.morning_begun_at is not None:
                # The ceiling lets go gradually, at the pace of the warm-up itself: lifted at
                # once, the bed climbed 6 F in 10 minutes under a sleeper.
                if self.morning_from_f is not None:
                    gone = (now - self.morning_begun_at).total_seconds() / 60.0
                    c = self.morning_from_f + max(0.0, gone) / RAMP_MIN_PER_F
                    if c >= self._morning_goal_f():
                        self.session_ceiling_f = self.morning_from_f = None
                    else:
                        self.session_ceiling_f = c
                return
            if to_wake is None:
                return
            o = self.autopilot_offsets or {}
            mid, late = float(o.get("middle", 0.0)), float(o.get("late", 0.0))
            if late < mid + 1.0:
                return
            if self.session_ceiling_f is not None:
                mid = min(mid, self.session_ceiling_f - float(self.thermal.profile.neutral_f))
            if to_wake > LATE_MIN + float(leads.get("middle_late", 0.0)) + ramp_min(mid, late):
                return
            last = (getattr(self, "user_overrides", None) or [None])[-1]
            if last and not last.get("warmer") and last.get("at"):
                gone = (now - datetime.fromisoformat(str(last["at"]))).total_seconds() / 60.0
                if gone < self.MORNING_AFTER_COOLER_MIN:
                    return
            self.morning_begun_at = now
            self.morning_from_f = self.session_ceiling_f
            self._cool_chain = None
            self.user_overrides = [x for x in getattr(self, "user_overrides", [])
                                   if x.get("warmer")]
        except Exception:
            return

    def _morning_goal_f(self) -> float:
        o = self.autopilot_offsets or {}
        return float(self.thermal.profile.neutral_f) + max(0.0, float(o.get("late", 0.0)))

    def _phase_wake(self, now: datetime, required_wake):
        """The wake the phase schedule counts back from: the alarm, else the habitual wake when
        it belongs to this sleep (after onset, within 14 h of it)."""
        if required_wake is not None:
            return required_wake
        if self.habitual_wake_min_of_day is None or self._sleep_onset_time is None:
            return None
        m = float(self.habitual_wake_min_of_day)
        cand = now.replace(hour=int(m // 60) % 24, minute=int(m % 60), second=0, microsecond=0)
        try:
            if cand <= self._sleep_onset_time:      # (one already past stays: you are sleeping in)
                cand += timedelta(days=1)
            if not (self._sleep_onset_time < cand <= self._sleep_onset_time + timedelta(hours=14)):
                return None
        except TypeError:
            return None
        return cand

    def _wearable_bed_entry(self, frame, recent, cfg) -> bool:
        """Can sustained LIVE wearable physiology stand in for an unavailable Pod presence?

        Only ever consulted for the IDLE -> INDUCTION edge, and only when the Pod has NOT
        positively reported presence either way. See ``AppConfig.wearable_bed_entry``: on an
        account with no Autopilot membership presence is None forever, so the normal
        ``presence is True`` gate can never open and the controller can never start a night on
        its own -- two of four measured nights were spent entirely in IDLE with the wearable
        streaming a full, normal night of physiology.

        Strict on purpose. A band left on a charger reporting a flat line previously produced a
        whole morning of fake DEEP (2026-08-04), so a frozen or implausible reading must not
        qualify: the HR has to be in a plausible worn range AND actually MOVING across the
        window. A stale/flat feed has zero range and is rejected.
        """
        try:
            t = cfg.tunables
            if not getattr(t, "wearable_bed_entry", True):
                return False
            # Never contradict the Pod: this fills in for UNKNOWN presence only.
            if frame.presence is not None:
                return False
            if getattr(frame, "wearable_off_arm", None):
                self.last_bed_entry_block = "wearable reports it is off the arm"
                return False
            hold = getattr(self, "_bed_entry_hold_until", None)
            ts = getattr(frame, "timestamp", None)
            if hold is not None and ts is not None:
                try:
                    if ts.replace(tzinfo=None) < hold:
                        self.last_bed_entry_block = "the user ended the session"
                        return False
                except Exception:
                    pass
            need = int(getattr(t, "wearable_bed_entry_min_ticks", 5))
            lo = float(getattr(t, "wearable_bed_entry_hr_lo", 30.0))
            hi = float(getattr(t, "wearable_bed_entry_hr_hi", 120.0))
            min_range = float(getattr(t, "wearable_bed_entry_min_hr_range", 2.0))

            window = [f for f in (list(recent or []) + [frame])][-need:]
            if len(window) < need:
                return False
            hrs = [f.heart_rate for f in window if getattr(f, "heart_rate", None) is not None]
            if len(hrs) < need:
                return False
            if not all(lo <= h <= hi for h in hrs):
                return False
            # A live worn sensor varies beat to beat; a frozen/stale reading does not.
            if (max(hrs) - min(hrs)) < min_range:
                return False
            # ...and a worn sensor on someone WALKING AROUND also varies beat to beat, at a
            # heart rate the 120 bpm ceiling above happily admits. That is how 2026-08-27 opened
            # a brand-new "night" at about 06:00 and ran induction/maintenance until 11:21 with
            # a median heart rate of 102-122 bpm by local hour. Someone getting into bed is
            # LYING STILL, whatever their heart rate is doing on the way down.
            # Tolerate a controller built without __init__ (the pure-helper style used by the
            # bed-entry tests): a missing detector must fall back to a fresh one, never to the
            # broad `except` below, which would silently answer "not in bed" for every caller.
            detector = getattr(self, "bed_exit_detector", None) or BedExitDetector()
            blocked = detector.blocks_entry(frame, recent, cfg)
            if blocked:
                self.last_bed_entry_block = blocked
                return False
            self.last_bed_entry_block = None
            return True
        except Exception:
            return False

    def decide(
        self,
        frame: SensorFrame,
        context: Optional[ContextRecord],
        recent: list[SensorFrame],
        now: datetime,
        baselines=None,
    ) -> Decision:
        cfg = self.cfg
        objective = self._objective(context)
        # Per-tick staging state (controller.stage_prior); reset before any early return.
        self._stage_estimated = False
        self._stage_weak = False
        self._stage_probs = None
        self._stage_refine = None
        self._stage_context = context
        self._recent_frames = recent
        self._last_tick_now = now
        self._stage_bed_temp_f = frame.bed_temp_f
        self.last_steer_gate = None
        # Eight Sleep's late stages: into tonight's history, and backfilled into the
        # architecture the steering reads (fails soft: nothing changes without them). At the
        # top of the tick: the no-heart-rate paths return early and need it most.
        self._ingest_pod_stages(frame, now, cfg)
        try:
            frame.stage_probs = None
            frame.stage_weak = False
        except Exception:
            pass
        try:
            self.thermal.deepen_scale = 1.0
        except Exception:
            pass
        required_wake = context.required_wake_time if context else None
        current_f = frame.bed_temp_f if frame.bed_temp_f is not None else self._last_target_f
        self._absorb_clock_step(now)
        wake_window_min = self.effective_wake_window_min()

        # --- stale-data guard: never act on stale/low-confidence data -----------
        # THE WAKE DEADLINE OUTRANKS EVERY DATA-QUALITY HOLD.
        #
        # Both holds below return EARLY, before ``self.sm.transition`` runs -- so while either is
        # active the state machine is frozen and MAINTENANCE can never become WAKE_WINDOW. That
        # silently disables the alarm. Observed 2026-08-06: the wearable dropped at 00:01, every
        # tick from then on held with "data quality low (missing_vitals:heart_rate,hrv,
        # respiratory_rate)", and the armed 08:30 wake never fired at all -- the user woke on
        # their own at 08:58. It cost nothing on a day off; on a workday it is a missed alarm
        # with no warning.
        #
        # A deadline is a CLOCK, not a physiological inference. It needs no sensor to be correct,
        # and refusing to honour it is not "do no harm" -- oversleeping is the harm. So once the
        # smart-wake window has opened we let the tick fall through to the normal path, which
        # runs the state machine and the wake orchestrator. Data quality still governs the
        # THERMAL decisions inside that path (the orchestrator falls back to a stage-less,
        # deadline-guaranteed wake when the feed is stale); it just no longer suppresses the
        # transition itself.
        wake_window_open = False
        if required_wake is not None:
            lead_min = wake_window_min
            # Bounded at BOTH ends, for the same reason the state machine's own window is (see
            # SleepStateMachine.transition). Every safety rule below stands down while this flag
            # is set -- the stale-data guard, the data-quality hold, the abandoned-session
            # timeout, the bed-exit check -- so an open-ended window disables the controller's
            # entire safety layer for the rest of the day.
            close_min = float(getattr(cfg.tunables, "wake_window_close_min", 60.0))
            wake_window_open = (required_wake - timedelta(minutes=lead_min)
                                <= now <= required_wake + timedelta(minutes=close_min))

        # --- abandoned-session timeout --------------------------------------------------------
        # Must run BEFORE the stale guard below, which returns early and freezes the state
        # machine -- that freeze is exactly what let a session outlive its physiology for ~10
        # hours on 2026-08-26 (see AppConfig.session_abandon_min). A session that cannot progress
        # (onset needs staging, staging needs a feed) and has no evidence anyone is in bed should
        # end, not persist. Never fires inside the wake window (the deadline outranks every
        # data-quality rule) and never contradicts a Pod that positively reports presence.
        # `_last_physio_at` is process-local, and this box auto-deploys and restarts the daemon
        # by design -- so without a recovered value every restart resets the abandon clock to
        # zero and a session that has been dead for hours looks a minute old. That is the same
        # failure already fixed for `_bed_entry_time` (see `restore_bed_entry`), and it is why
        # `restore_last_physio` exists: on a development day with frequent deploys the 60-minute
        # timeout can never elapse.
        if frame.heart_rate is not None:
            self._last_physio_at = now
            self._recovered_physio_at = None
        elif getattr(self, "_last_physio_at", None) is None:
            # First tick of this process with no physiology in hand: fall back to the persisted
            # value if the caller supplied one, and only to `now` if it did not.
            self._last_physio_at = self._recovered_physio_at or now
            self._recovered_physio_at = None
        abandon_min = float(getattr(cfg.tunables, "session_abandon_min", 60.0) or 0.0)
        # AN ARMED ALARM KEEPS THE SESSION ALIVE. IDLE has no path to WAKE_WINDOW -- the state
        # machine only enters the window from INDUCTION/MAINTENANCE/WAKE_RECOVERY -- so ending
        # the session here throws the alarm away with it. That is 2026-08-06 over again by a
        # different route: the wearable dropped at 00:01, the abandon rule ended the session at
        # 01:00, and nothing fired for the 08:30 wake. The deadline is a clock and needs no
        # sensor; the session is held until the window has had its chance to close. Bounded to
        # a deadline within one plausible night, so a wake armed for tomorrow cannot pin a
        # dead afternoon session open for a day (the 2026-08-26 failure this rule exists for).
        deadline_pending = False
        if required_wake is not None:
            close_min = float(getattr(cfg.tunables, "wake_window_close_min", 60.0))
            to_deadline_h = (required_wake - now).total_seconds() / 3600.0
            deadline_pending = (to_deadline_h <= self.ABANDON_DEFER_MAX_H
                                and now <= required_wake + timedelta(minutes=close_min))
        if (abandon_min > 0
                and self.sm.state is not ControllerState.IDLE
                and not wake_window_open
                and not deadline_pending
                and frame.presence is not True
                and frame.heart_rate is None):
            gap_min = max(0.0, (now - self._last_physio_at).total_seconds() / 60.0)
            if gap_min >= abandon_min and not self._blind_night_keeps_session(now, cfg):
                # The FULL session reset, not a partial one: this used to set IDLE before
                # `state_before` was captured below, so the IDLE-transition reset never ran and
                # the wake orchestrator's "confirmed up" carried into the next night.
                self._reset_bed_session(f"session abandoned: no physiology for {gap_min:.0f} min")

        # --- BED EXIT on wearable evidence -----------------------------------------------
        # The abandon rule above only fires when the physiology STOPS. It cannot see the other
        # way a session outlives the night: the band is still worn, still streaming, and the
        # person wearing it is making breakfast. `arousal.py` grades that OUT_OF_BED, but only
        # from `presence is False`, which on this account is never. So this is the only thing
        # in the system that can end a session because the sleeper got up.
        try:
            # Feed the lying baseline only from ticks we believe are ASLEEP, so the ticks being
            # judged can never raise the bar they are judged against.
            #
            # ...and only BEFORE the wake-up time. The baseline is the night's lying rate; a
            # morning the stager mislabels as LIGHT (it judges against a trailing rate that
            # follows the morning up) would otherwise raise it to the very rate it is judging
            # within the hour, and the morning rule below could never fire.
            after_wake = (self.sm.state is not ControllerState.IDLE
                          and self._past_wake(now, required_wake))
            if (self.sm.state is ControllerState.MAINTENANCE and not after_wake
                    and frame.stage not in (SleepStage.AWAKE, SleepStage.UNKNOWN)):
                self.bed_exit_detector.observe_sleeping(frame.heart_rate)
            bed_exit = self.bed_exit_detector.assess(frame, recent, cfg, now,
                                                     after_wake=after_wake)
            # NOT LYING DOWN, BEFORE SLEEP ONSET. A session opened on the wearable's "lying
            # still" (an evening lie-down) must also be able to end on its "not lying still":
            # there is no sleeping baseline yet, so nothing above can see someone who got up
            # and is walking about at 80 bpm. Only for a session the system opened itself
            # ("night"; an explicit "help me fall asleep" or nap is the user's call), and only
            # while the Pod cannot say: a Pod reading someone on the bed outranks it, and a Pod
            # reading it empty is the mid-night pause's evidence (and the Watch is not fused
            # then), so the clock restarts whenever the Pod has an answer.
            up_min = float(getattr(cfg.tunables, "bed_exit_induction_up_min", 15.0) or 0.0)
            if (self.sm.state is ControllerState.INDUCTION and frame.presence is None
                    and str(getattr(self, "session_mode", "night") or "night") == "night"):
                held_up = self.bed_exit_detector.up_before_sleep(frame, recent, cfg, now)
                if (up_min > 0 and held_up is not None and held_up >= up_min
                        and not bed_exit.out_of_bed):
                    bed_exit.out_of_bed = True
                    bed_exit.held_min = held_up
                    bed_exit.reasons = list(bed_exit.reasons or []) + [
                        f"not lying down for {held_up:.0f} min before sleep onset"]
                    bed_exit.confidence = max(float(bed_exit.confidence or 0.0), 0.8)
            else:
                self.bed_exit_detector._up_since = None
            # The band saying it is on its charger / off the arm outranks any inference from
            # the physiology it is no longer measuring. 2026-09-19 05:07 the band reported
            # "in charger"; the session stayed in MAINTENANCE, steering blind, for an hour.
            off_arm = bool(getattr(frame, "wearable_off_arm", None))
            if off_arm and not bed_exit.out_of_bed:
                try:
                    bed_exit.out_of_bed = True
                    bed_exit.reasons = list(getattr(bed_exit, "reasons", []) or []) + [
                        "wearable reports it is off the arm (charger / not worn)"]
                    bed_exit.confidence = max(float(getattr(bed_exit, "confidence", 0.0) or 0.0), 0.9)
                except Exception:
                    pass
            self.last_bed_exit = bed_exit
            # The wake deadline outranks the bed-exit rule -- except for evidence that has held
            # a long time inside the window. 2026-09-20: up at 04:25, working out at 130-150
            # bpm from 05:28, and the session ran to the window's close at 05:45 with the
            # bed commanded for nobody. Someone whose heart rate has said "up" for a quarter
            # of an hour in the wake window has woken; the alarm has nothing left to do.
            # ...and a band ON ITS CHARGER outranks the window outright: it is not an
            # inference about the sleeper, it is the sensor saying it is no longer on them.
            # 2026-09-21 05:28 the band went on the charger and the session ran on in
            # WAKE_RECOVERY to the window's close, which also held back the day's deploy
            # (auto-update defers while a night is running) -- so the accelerometer fix that
            # night had been waiting for could not land.
            ww_hold = float(getattr(cfg.tunables, "bed_exit_wake_window_persist_min", 15.0))
            held_long = (off_arm
                         or (getattr(bed_exit, "held_min", None) is not None
                             and float(bed_exit.held_min) >= ww_hold))
            if (bed_exit.out_of_bed
                    and bool(getattr(cfg.tunables, "bed_exit_ends_session", True))
                    and self.sm.state is not ControllerState.IDLE
                    # A Pod that positively reports presence outranks an inference drawn from
                    # a wristband.
                    and (not wake_window_open or held_long)
                    and frame.presence is not True
                    # a mid-night exit pauses the night instead (below)
                    and not (self._may_pause_night(now, required_wake, wake_window_open)
                             and not off_arm)):
                self._reset_bed_session("bed exit: " + ", ".join(bed_exit.reasons)
                                        if bed_exit.reasons else "bed exit")
                self.bed_exit_events.append({
                    "ts": now.isoformat(), **bed_exit.to_dict()})
                if after_wake:
                    self._hold_wearable_reentry(now)
        except Exception:
            # A detector fault must never take the control loop down with it.
            pass

        # --- MORNING: the bed is empty after the wake time -> the night is over -------------
        # The bed-exit rule above needs wearable evidence, and the stale-data hold below fires
        # once the Watch stops streaming -- so on 2026-12-02 the session sat in WAKE_RECOVERY
        # at 08:40, 90 min after the user got up, still holding a manual 80 F and with the
        # morning rollup unrun. A Pod that positively reads the bed EMPTY for
        # ``morning_empty_end_min`` after the wake time ends it.
        #
        # "After the wake time" used to mean "after an ARMED ALARM's time", so a morning with no
        # alarm had no empty-bed exit at all: the mid-night pause only ends a pause it already
        # opened, and it opens none after 07:00 without an alarm, the state machine's own exit
        # needs a deadline too -- and while the Pod reads empty the Watch is not fused (see
        # LiveDaemon._read_frame), so the wearable rules see no heart rate either. The session
        # then lasted until the abandon timer, an hour after the Watch went quiet. A nap ends
        # when you get up, whatever its deadline says.
        try:
            if (self.sm.state is not ControllerState.IDLE and frame.presence is False
                    and self._empty_bed_ends_session(now, required_wake)):
                since = getattr(self, "_morning_empty_since", None)
                if since is None or since > now:
                    self._morning_empty_since = since = now
                need = float(getattr(cfg.tunables, "morning_empty_end_min", 15.0) or 15.0)
                if (now - since).total_seconds() / 60.0 >= need:
                    self._morning_empty_since = None
                    nap = str(getattr(self, "session_mode", "night") or "").startswith("nap")
                    self._reset_bed_session("bed empty after the nap" if nap
                                            else "bed empty after the wake time")
                    self._hold_wearable_reentry(now)
            else:
                self._morning_empty_since = None
        except Exception:
            self._morning_empty_since = None

        # --- MID-NIGHT BED EXIT: pause the night, keep everything, resume on return ----------
        paused = self._track_night_pause(frame, now, required_wake, wake_window_open)
        if paused is not None:
            level = self.thermal.to_level(self._last_target_f)
            decision = self._build(
                now, self.sm.state, objective, ThermalIntent.STABILIZE,
                self._last_target_f, level, CorrectionAction.HOLD,
                f"out of bed {paused:.0f} min: night paused, bed held", 0.3, frame,
                wake_signals=[],
            )
            self._record_decision(decision)
            return decision

        # --- NO LIVE HEART RATE: run the learned curve instead of freezing ---------------------
        # Without a live heart rate (Watch off; the Pod's own vitals arrive late or not at all)
        # both holds below fire on every tick: the warm start never ended, the late-night warmth
        # never came, and onset waited for data (2026-12-05: 1 h 43 min in "falling asleep").
        curve = self._curve_tick(frame, now, required_wake, wake_window_open, objective, cfg)
        if curve is not None:
            return curve

        if frame.is_stale(cfg.tunables.stale_data_seconds) and not wake_window_open:
            self._stage_source = "sensor"
            self._apply_marker(frame, now)
            level = self.thermal.to_level(self._last_target_f)
            decision = self._build(
                now, self.sm.state, objective, ThermalIntent.STABILIZE,
                self._last_target_f, level, CorrectionAction.HOLD,
                "data stale; holding last command", 0.3, frame,
                wake_signals=[],
            )
            self._record_decision(decision)
            return decision

        # --- data-quality gate: extends the stale-data guard with a graded trust score ----
        # (Feature #6). The hard stale-guard above already refused to act on data older than
        # ``stale_data_seconds``; this catches everything ELSE that makes a frame untrustworthy
        # (borderline staleness, high movement, missing vitals, uncertain presence, low stage
        # confidence) and, when bad enough, forces the same conservative HOLD — do no harm on
        # data we don't trust, never act aggressively on it.
        data_quality = assess_data_quality(frame, cfg, now)
        self.last_data_quality = data_quality
        # Confirmed bed-exit (presence is False, not just unknown) is high-confidence, actionable
        # information -- not untrustworthy data -- and the state machine MUST still be allowed to
        # transition to IDLE on it (that transition is itself the safe/neutral outcome). Gating
        # here on presence would instead FREEZE the state machine mid-WAKE/MAINTENANCE, which is
        # the opposite of do-no-harm. So the hard early-hold only applies while still in bed
        # (or presence is unknown); the score/reasons are still computed + surfaced either way.
        if (data_quality.score < cfg.tunables.data_quality_hold_score
                and frame.presence is not False and not wake_window_open):
            # OBSERVE before holding. Holding the thermal COMMAND on low-trust data is correct
            # (do no harm); refusing to even look for an awakening is not -- and this early
            # return used to skip arousal detection entirely.
            #
            # The failure was self-inflicting: the dominant data-quality penalty is high
            # movement, and high movement IS the awakening signal. So every real awakening
            # pushed the score under the hold threshold and made the controller blind to the
            # very event it was reacting to. Measured on a real night: 8 disruptions with
            # movement up to 1.00 and HR 74->97, and `wake_events` logged ZERO -- while
            # replaying the same frames through WakeDetector fired 4 events. Nothing learned
            # from those awakenings, and `wake_causation`/precursor training saw an empty night.
            #
            # Detection here is READ-ONLY: no pre-emption, no thermal change, no state
            # transition -- purely so the event is graded and logged.
            if self.sm.state in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY):
                try:
                    hr_base, hrv_base = self._sleep_baseline(recent)
                    arousal = self.arousal_detector.assess(
                        frame, recent, now, hr_base, hrv_base)
                    self.last_arousal = arousal
                    self.last_wake_event = arousal.wake_event
                except Exception:
                    pass  # observation must never break the do-no-harm hold
            self._stage_source = "sensor"
            self._apply_marker(frame, now)
            level = self.thermal.to_level(self._last_target_f)
            reason = (f"data quality low (score={data_quality.score:.2f}"
                     f"{', ' + data_quality.top_reason if data_quality.top_reason else ''}); "
                     "holding last command")
            decision = self._build(
                now, self.sm.state, objective, ThermalIntent.STABILIZE,
                self._last_target_f, level, CorrectionAction.HOLD,
                reason, round(0.3 * data_quality.score, 2), frame,
                wake_signals=(self.last_wake_event.signals if self.last_wake_event else []),
                data_quality=data_quality,
            )
            self._record_decision(decision)
            return decision

        # --- graded arousal detection (maintenance: detect + grade disturbances) -
        sleep_hr_base, sleep_hrv_base = self._sleep_baseline(recent)

        # --- vitals-based stage estimate (external HR sensor, e.g. Polar Verity Sense) ----------
        # When the Pod gives no sleep stage (UNKNOWN) but we DO have a fresh HR feed, derive a
        # coarse stage from HR/HRV/movement and overlay it here, at ONE point, so onset detection,
        # the state machine, architecture accrual and every downstream module see a usable stage
        # and can steer off the wearable alone. A real Pod stage (anything other than UNKNOWN)
        # always wins; the estimate carries a capped, sub-Pod confidence.
        self._stage_estimated = False
        self._stage_source = "sensor"
        # Require EITHER an open session (not IDLE) OR positive presence. ``presence`` is unknown
        # (None) for long stretches on this Pod, so `presence is not False` alone let the
        # estimator keep scoring all day with the user out of bed and the band sitting still on a
        # charger: a flat HR with no motion reads as "sustained quiescence below baseline", i.e.
        # DEEP. Measured on 2026-08-04: 281 of the 296 DEEP samples filed under that night_date
        # fell between 07:00 and 11:58 the MORNING AFTER, versus 15 during the actual night --
        # fake deep sleep that pollutes every night_date-keyed rollup, learner and report.
        #
        # Both arms are needed. `presence is True` alone would drop the Verity-only case, where
        # presence goes None for long mid-night stretches and staging must continue. `not IDLE`
        # alone would drop the bed-entry tick: this overlay runs BEFORE the state machine steps,
        # so on the first in-bed tick the machine is still IDLE. Together they block only the
        # daytime case -- IDLE with no positive presence -- and the machine leaves IDLE purely on
        # `presence is True`, never on stage, so onset detection is untouched either way.
        # THE POD'S LABEL IS LATE. What arrives as the Pod's stage is the newest run of a
        # hypnogram Eight Sleep is still writing, 30-40 min behind. Once the live estimator
        # has beaten that label head to head on this sleeper's own nights (the daemon sets
        # ``pod_label_demoted`` from learning.live_sources), it no longer wins the tick: the
        # estimator answers, fused with the Pod's history through the nowcast, which weighs
        # it by its age. If the estimator has nothing this tick, the Pod's label is kept.
        pod_held = None
        # A personal stager that passed its held-out gate against these very labels leads too.
        demoted = (getattr(self, "pod_label_demoted", False)
                   and getattr(cfg.tunables, "pod_label_learned_order", True))
        personal = personal_stager.leads_live(cfg)
        if ((demoted or personal)
                and cfg.tunables.estimate_stage_from_vitals
                and frame.stage is not SleepStage.UNKNOWN
                and not getattr(frame, "stage_source", None)):
            pod_held = (frame.stage, frame.stage_confidence)
            frame.stage, frame.stage_confidence = SleepStage.UNKNOWN, None
        if (cfg.tunables.estimate_stage_from_vitals
                and frame.stage is SleepStage.UNKNOWN
                and frame.presence is not False
                and (self.sm.state is not ControllerState.IDLE or frame.presence is True)):
            mss = ((now - self._bed_entry_time).total_seconds() / 60.0
                   if self._bed_entry_time is not None else None)
            mso = ((now - self._sleep_onset_time).total_seconds() / 60.0
                   if self._sleep_onset_time is not None else None)
            # The night's planned length, for the stager's clock normalisation: bed entry to
            # the required wake time, when both are known and it is a plausible night.
            planned = None
            if self._bed_entry_time is not None and required_wake is not None:
                try:
                    planned = (required_wake - self._bed_entry_time).total_seconds() / 60.0
                except Exception:
                    planned = None
                if planned is not None and not (120.0 <= planned <= 840.0):
                    planned = None
            est = estimate_sleep_stage(
                frame, sleep_hr_base, recent, cfg,
                minutes_since_start=mss, minutes_since_onset=mso,
                planned_night_min=planned,
                # MEASURED resting HR (not the trailing pool) -- the absolute wake anchor. None
                # until the resting baseline is learned, which disables that test on its own.
                resting_hr=(self.resting_baseline or {}).get("hr"))
            # Only the personal model was to take the Pod's place: anything else does not.
            if (pod_held is not None and not demoted and est is not None
                    and not str(est[2]).startswith("personal")):
                est = None
            if est is not None:
                # Probabilities, the class-prior correction and the late-Eight-Sleep nowcast
                # (controller.stage_prior). Fails soft to the stager's own label.
                probs = None
                try:
                    est, probs = self._refine_estimate(est, frame, now, mso, cfg)
                except Exception:
                    probs = None
                # The phone and the Watch: a pickup or talking is awake, snoring is asleep,
                # regular wrist / sonar breathing is NREM (controller.stage_evidence).
                try:
                    from sleepctl.controller.stage_evidence import adjust as _evidence
                    est = _evidence(est, getattr(self, "_night_events", None),
                                    getattr(self, "_breathing", None), now,
                                    sonar_movement=getattr(self, "_sonar_movement", None))
                except Exception:
                    pass
                # Structural constraints FIRST, then hysteresis -- so the damping operates on
                # labels that are physiologically possible rather than smoothing impossible
                # ones into a confident, impossible average.
                # The direct deep signature / REM doubt (controller.deep_signature).
                if getattr(cfg.tunables, "deep_signature_enabled", True):
                    try:
                        sig = self.deep_sig.assess(frame, recent, cfg, sleep_hr_base,
                                                   sleep_hrv_base, getattr(self, "_breathing", None),
                                                   now_unix=now.timestamp(),
                                                   sonar=getattr(self, "_sonar_movement", None))
                        est = self.deep_sig.apply(est, sig)
                    except Exception:
                        pass
                est = constrain(est, now, cfg, self.hypnogram, self._sleep_onset_time)
                est = self._hold_stage(est, cfg)
                frame.stage, frame.stage_confidence, self._stage_source = est[0], est[1], est[2]
                try:
                    from sleepctl.controller.stage_prior import reconcile as _reconcile
                    self._stage_probs = _reconcile(probs, frame.stage, frame.stage_confidence)
                    frame.stage_probs = self._stage_probs
                except Exception:
                    self._stage_probs = None
                # Carried on the frame so the wake voter can tell a label the accelerometer
                # produced from independent stager evidence (WakeDetector._votes).
                frame.stage_source = self._stage_source
                self._stage_estimated = True
                self.hypnogram.observe(frame.stage, now, cfg)
                # THE BED-EXIT DETECTOR'S LYING BASELINE, from the stage this tick actually has.
                # The feed in the bed-exit block above reads the frame BEFORE this overlay, when
                # a frame whose stage comes from the vitals (the Pod's own is UNKNOWN -- most
                # ticks on this Pod, whose trends run 30-40 min behind) is still UNKNOWN, so
                # it fed nothing: a whole night staged asleep built no baseline at all, and
                # without one the orthostatic rule never runs. That is most of why 2026-12-14
                # judged 2281 ticks with not one carrying evidence. One tick late is harmless;
                # a real Pod stage still feeds it up there (this overlay never runs then).
                try:
                    if (self.sm.state is ControllerState.MAINTENANCE
                            and frame.stage not in (SleepStage.AWAKE, SleepStage.UNKNOWN)
                            and not self._past_wake(now, required_wake)):
                        self.bed_exit_detector.observe_sleeping(frame.heart_rate)
                except Exception:
                    pass

        if pod_held is not None and not self._stage_estimated:
            frame.stage, frame.stage_confidence = pod_held

        self._apply_marker(frame, now)

        arousal = None
        wake_detected = False
        self._preempt_cool = False
        if self.sm.state is not ControllerState.MAINTENANCE:
            self._preempt_episode = None      # a pre-empt episode lives inside maintenance
        if self.sm.state in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY):
            arousal = self.arousal_detector.assess(
                frame, recent, now, sleep_hr_base, sleep_hrv_base)
            self.last_arousal = arousal
            wake_detected = arousal.is_awakening
            wake_event = arousal.wake_event
            # THE PHONE IN HAND. The nightstand phone reports being picked up: whoever lifted it
            # is awake, whatever the wearable (or its absence) says -- seen at once, not after
            # the HR/motion voters build up a run.
            if (not wake_detected and self.sm.state is ControllerState.MAINTENANCE
                    and self._night_event_within(now, ("pickup",), self.PICKUP_AWAKE_S)):
                wake_detected = True
                self._pickup_wake = True
            # A HAND ON THE DIAL. Turning the temperature in the night is a declared awakening
            # (note_manual_awakening), whatever the detector's voters say.
            ma = getattr(self, "_manual_awake", None)
            if ma is not None:
                age = (now - ma["at"]).total_seconds()
                if 0 <= age <= self.MANUAL_AWAKE_S:
                    wake_detected = True
                    self._manual_wake_cause = ma["cause"]
                elif age > self.MANUAL_AWAKE_S:
                    self._manual_awake = None
            # Proactive prevention: in maintenance, watch for wake PRECURSORS and pre-empt
            # with a gentle cooling assist before a disturbance becomes an awakening.
            if self.sm.state is ControllerState.MAINTENANCE and not wake_detected:
                mins_since_onset = (
                    (now - self._sleep_onset_time).total_seconds() / 60.0
                    if self._sleep_onset_time is not None else None)
                risk = self.wake_risk_assessor.assess(
                    frame, recent, now, target_temp_f=self._last_target_f,
                    sleep_hr_baseline=sleep_hr_base,
                    minutes_since_onset=mins_since_onset)
                self.last_wake_risk = risk
                # Leading-edge: detect the slow pre-arousal drift (HR creep, HRV decay,
                # building restlessness, bed warming) over a short window — earlier than the
                # point-in-time wake-risk score.
                precursor = self.precursor_detector.detect(
                    frame, recent, now, sleep_hr_base, sleep_hrv_base)
                self.last_precursor = precursor
                # Pre-empt on rising risk OR a leading-edge precursor OR a micro-arousal.
                evidence_backed = (
                    (risk.preempt and getattr(risk, "evidence_score", 0.0) > 0)
                    or precursor.should_preempt
                    or (arousal.level is ArousalLevel.MICRO
                        and frame.stage is not SleepStage.DEEP))
                raw_vote = risk.preempt or precursor.should_preempt or (
                    arousal.level is ArousalLevel.MICRO and frame.stage is not SleepStage.DEEP)
                # SUSTAIN: arousal signs lead an awakening by seconds, the bed by ~15 min, so an
                # evidence-only episode starts when the vote held on most recent ticks.
                # Anticipatory (predicted-window) votes are slow by nature and pass at once.
                votes = getattr(self, "_preempt_votes", None)
                if votes is None:
                    votes = self._preempt_votes = []
                votes.append(bool(raw_vote))
                win = max(1, int(getattr(cfg.tunables, "preempt_sustain_window", 5) or 1))
                del votes[:-win]
                need = max(1, int(getattr(cfg.tunables, "preempt_sustain_ticks", 1) or 1))
                anticipatory = any(r.startswith("anticipatory_") for r in (risk.reasons or []))
                in_episode = getattr(self, "_preempt_episode", None) is not None
                sustained = sum(votes) >= need
                self._preempt_cool = bool(raw_vote) and (sustained or anticipatory or in_episode)
                if not self._preempt_cool and raw_vote:
                    evidence_backed = False
                # DUTY CYCLE on the evidence-free ANTICIPATORY pre-cool.
                #
                # The pre-cool is meant to start cooling before a learned vulnerable window
                # arrives. Measured on 2026-08-30 it claimed 72% of pre-empting maintenance
                # ticks, which is not a run-up to anything -- it is the whole night. That was
                # tolerable while a pre-empt barely moved the bed; now that the settle actually
                # reaches the cool edge, an always-on pre-cool would park the bed at 67 F all
                # night, and this user's own record puts awakenings at the cold end too.
                #
                # Evidence-backed pre-empts are never rate-limited. Only the anticipatory-only
                # case stands down, and only once it has already had more than its share.
                self._preempt_ticks_maint = getattr(self, "_preempt_ticks_maint", 0)
                self._maint_ticks = getattr(self, "_maint_ticks", 0) + 1
                duty_max = float(getattr(cfg.tunables, "preempt_duty_cycle_max", 0.35) or 0.0)
                self.last_preempt_duty = (self._preempt_ticks_maint / self._maint_ticks
                                          if self._maint_ticks else 0.0)
                self.last_preempt_duty_capped = False
                if (duty_max > 0 and self._preempt_cool and not evidence_backed
                        and self._maint_ticks >= MIN_TICKS_FOR_DUTY_CYCLE
                        and self.last_preempt_duty > duty_max):
                    self._preempt_cool = False
                    self.last_preempt_duty_capped = True
                if self._preempt_cool:
                    self._preempt_ticks_maint += 1
                # 3AM WAKE targeted analysis: a fourth, purely ADDITIVE vote -- a HIGH-CONFIDENCE
                # personal recurring wake window (see sleepctl.analysis.wake_patterns) approaching
                # on the clock. Gated (enabled flag + min-nights + confidence) inside
                # ``should_preempt_window``; resolves to None (no effect, telemetry-only) whenever
                # no report is attached or the evidence hasn't cleared the bar yet.
                from sleepctl.analysis.wake_patterns import should_preempt_window
                self.last_wake_window_preempt = should_preempt_window(
                    self.wake_window_report, now, cfg, lead_min=self._prevention_lead_min(cfg))
                self._preempt_cool = self._preempt_cool or bool(self.last_wake_window_preempt)
                # PER-EPISODE RANDOMISATION (2026-09-25). Whether a pre-empt prevents the
                # awakening it fires for has never been measured: every episode acted, so there
                # was no comparison. Each episode (the run of ticks from when pre-emption first
                # fires until it stops) is now assigned ONCE: acted, or withheld with probability
                # ``preempt_withhold_frac``. Both kinds are logged to the steer ledger as maneuver
                # "preempt" (applied 1/0), whose resolver records whether a wake followed within
                # the horizon -- the between-arm difference is the pre-empt's actual effect.
                raw_preempt = self._preempt_cool
                self.last_preempt_withheld = False
                if raw_preempt:
                    ep = getattr(self, "_preempt_episode", None)
                    if ep is None:
                        randomised = bool(getattr(self, "preempt_withhold_on", True))
                        frac = max(0.0, min(0.5, float(
                            getattr(cfg.tunables, "preempt_withhold_frac", 0.0) or 0.0)))
                        frac = frac if randomised else 0.0
                        # Drawn from the episode's start minute, not a free-running RNG: effectively
                        # random across real nights, yet a replay or backtest of the same night
                        # reproduces the same assignment.
                        draw = (self._preempt_rng.random() if self._preempt_rng is not None
                                else _episode_draw(now))
                        act = draw >= frac
                        dose = self._episode_dose(now, cfg)
                        # The direction is fixed for the whole episode. A sleeper running hot
                        # is never warmed: the same dose cools, with its own record.
                        direction = "cool" if self._hot_now() else "warm"
                        if direction == "cool" and dose is None:
                            dose = max(0.0, float(getattr(cfg.tunables, "preempt_warm_f",
                                                          0.5) or 0.0))
                        ep = self._preempt_episode = {"act": act, "dose": dose,
                                                      "direction": direction,
                                                      "anchor": self._last_target_f}
                        suspended = bool(getattr(self, "actuation_suspended", False))
                        # An episode raised by a heat sign for a sleeper pre-emption may only warm
                        # is answered with a HOLD (dose 0, _preempt_nudge_f): logging it as an
                        # acted dose would teach the dose policy from warmth never delivered.
                        heat = {"running_warm", "near_personal_warm_threshold", "bed_warming"}
                        why = set(getattr(getattr(self, "last_wake_risk", None), "reasons",
                                          None) or []) | set(getattr(getattr(
                                              self, "last_precursor", None), "reasons", None) or [])
                        if (why & heat and direction == "warm" and not bool(getattr(
                                cfg.tunables, "settle_cooling_allowed", True))):
                            ep["heat_hold"] = True
                        elif suspended:
                            # Manual/View: the bed is not the controller's to move, so this is
                            # neither an acted episode nor a randomised control. Logged as
                            # "held", 19 such on 2026-12-03 (17 "caused a wake") polluted the
                            # comparison the dose policy learns from.
                            ep["unlogged"] = True
                        else:
                            self.pending_preempt_event = {
                                "ts": now, "applied": 1 if act else 0,
                                "stage_before": frame.stage.value if frame.stage else None,
                                "frac_of_night": 0.0, "horizon_min": PREEMPT_EVENT_HORIZON_MIN,
                                "evidence_backed": bool(evidence_backed), "dose_f": dose,
                                "direction": direction, "randomised": 1 if randomised else 0}
                    if not ep["act"]:
                        self._preempt_cool = False
                        self.last_preempt_withheld = True
                else:
                    self._preempt_episode = None
                # Edge-trigger a pre-cool efficacy event when anticipatory cooling first
                # fires for a window (so the lead-time learner can later score prevention).
                anticip = next((r for r in risk.reasons if r.startswith("anticipatory_")), None)
                if anticip and not self._anticipatory_active:
                    wtype = anticip[len("anticipatory_"):]
                    eta, _ = self.wake_risk_assessor.profile.next_window_eta(
                        now, mins_since_onset)
                    lead = (self.wake_risk_assessor.lead_profile.lead_for(wtype)
                            if self.wake_risk_assessor.lead_profile else None)
                    self.pending_precool_event = {
                        "ts": now, "window_type": wtype,
                        "lead_used_min": lead if lead is not None else 0.0,
                        "eta_min": eta if eta is not None else 0.0,
                    }
                self._anticipatory_active = bool(anticip)
        else:
            wake_event = None
        self.last_wake_event = wake_event

        # WHY did they wake? A sound on the nightstand just before (noise spike, snore, cough,
        # talking) makes it a NOISE awakening: the warm rescue still runs, but it is not read as a
        # cold one (tonight's floor stays), and the learners drop it (night_events.drop_explained).
        if wake_detected and self._arousal_started is None:
            from sleepctl.learning.night_events import SOUND_KINDS, CAUSE_LOOKBACK_S
            if self._night_event_within(now, SOUND_KINDS, CAUSE_LOOKBACK_S):
                cause = "noise"
            elif self._night_event_within(now, ("breath_pause",), CAUSE_LOOKBACK_S):
                cause = "breathing"          # an airway arousal, not the bed's temperature
            elif getattr(self, "_manual_wake_cause", None):
                cause = self._manual_wake_cause   # they changed the temperature: too_cold / too_warm
            elif getattr(self, "_pickup_wake", False):
                cause = "phone"
            else:
                cause = "unexplained"
            self.last_wake_cause = cause
            self.wake_causes = (getattr(self, "wake_causes", []) + [
                {"ts": now.isoformat(timespec="seconds"), "cause": cause}])[-50:]
        if not wake_detected:
            self._pickup_wake = False
            self._manual_wake_cause = None

        # Re-settling latency: time from an awakening to physiology re-stabilising.
        if wake_detected and self._arousal_started is None:
            self._arousal_started = now
        elif (not wake_detected and self._arousal_started is not None
              and self.sm.state is ControllerState.MAINTENANCE):
            self.last_resettle_latency_min = (
                now - self._arousal_started).total_seconds() / 60.0
            self._arousal_started = None

        # --- accurate sleep-onset detection (asleep vs lying in bed awake) -------
        # `presence is not False` (NOT truthiness): UNKNOWN presence must still register bed
        # entry, matching the convention used for wearable fusion. presence is None whenever the
        # Pod's presence can't be read -- permanently so on an account without an Autopilot
        # membership -- and `if frame.presence:` treated that None as "not in bed", so
        # _bed_entry_time was never set. That silently starved the stager of its
        # `minutes_since_start` feature (and left onset latency unanchored).
        #
        # Measured cost: with no time context the model cannot tell hour 5 from hour 1, and REM
        # is back-loaded, so it predicted REM in 0% of epochs -- against a documented CV recall
        # of 0.545. Replaying one real night with the time features restored: light 96%->64%,
        # rem 0%->27%, deep 0%->3%. The whole hypnogram had collapsed onto "light".
        if self._bed_entry_time is None and frame.presence is not False:
            # Prefer a RECOVERED bed entry over stamping `now`. This value is process-local, and
            # this system auto-deploys and restarts the daemon by design -- so a restart mid-night
            # would otherwise re-anchor bed entry to the restart moment. Measured on 2026-08-27:
            # all three sleep onsets reported a latency of ~1.0 min (one exactly 0.0) against a
            # rollup-computed SOL of 36.3 min, because each followed a restart.
            #
            # The damage is not just a wrong latency. `minutes_since_start` is a stager feature,
            # and losing it is what the comment above measures at REM 27% -> 0% with the whole
            # hypnogram collapsing onto LIGHT. A restart was silently degrading the staging for
            # the rest of the night.
            recovered = self._usable_recovered_bed_entry(now)
            self._bed_entry_time = recovered or now
            self._bed_entry_recovered = recovered is not None
            self._recovered_bed_entry = None
            # A fresh bed entry restarts onset tracking -- but only for a session that has not
            # reached onset yet. From MAINTENANCE onward the onset is a fact about this night
            # (e.g. one restored after a restart, see restore_session_state) and wiping it
            # would reclassify the rest of the night as "before sleep onset".
            if self.sm.state in (ControllerState.IDLE, ControllerState.INDUCTION,
                                 ControllerState.CALIBRATION):
                self.onset_detector.reset()
                self._sleep_onset_time = None
        onset_confirmed = None
        if self._sleep_onset_time is None and self.sm.state in (
            ControllerState.INDUCTION, ControllerState.IDLE, ControllerState.CALIBRATION,
        ):
            onset_event = self.onset_detector.evaluate(
                frame, recent, now, bed_entry_time=self._bed_entry_time)
            if onset_event is not None:
                self._sleep_onset_time = onset_event.timestamp
                self.last_onset_event = onset_event
            onset_confirmed = onset_event is not None

        # --- advance state machine ---------------------------------------------
        state_before = self.sm.state
        state = self.sm.transition(frame, now, wake_detected, required_wake,
                                   onset_confirmed=onset_confirmed,
                                   wearable_bed_entry=self._wearable_bed_entry(frame, recent, cfg),
                                   wake_window_min=wake_window_min)

        # --- the session STARTS here, so bed entry is stamped here -----------------------------
        # The block above stamps bed entry on any IDLE tick that clears the data-quality gate,
        # and with the band worn all day the first such tick is the first idle tick of the
        # morning. The stamp then sat there until the evening's bed entry: the 2026-09-25 audit
        # replay opened its session at 22:50 with a 09:00 anchor, and the stager's
        # minutes-since-start read 832 on the first in-bed tick -- a clock fourteen hours fast on a model that uses it to
        # place deep sleep and REM. So a stamp older than a few minutes is replaced on the
        # IDLE/CALIBRATION -> session edge. An anchor recovered across a restart is kept: it
        # was never an idle-tick stamp, and re-anchoring it is the failure restore_bed_entry
        # exists to prevent.
        if (state_before in (ControllerState.IDLE, ControllerState.CALIBRATION)
                and state not in (ControllerState.IDLE, ControllerState.CALIBRATION)):
            stamp = self._bed_entry_time
            stale = (stamp is None
                     or (not self._bed_entry_recovered
                         and (now - stamp) > timedelta(minutes=self.BED_ENTRY_RESTAMP_MIN)))
            if stale:
                recovered = self._usable_recovered_bed_entry(now)
                self._bed_entry_time = recovered or now
                self._bed_entry_recovered = recovered is not None
                self._recovered_bed_entry = None
                if self._sleep_onset_time is None or self._sleep_onset_time < self._bed_entry_time:
                    self.onset_detector.reset()
                    self._sleep_onset_time = None

        # A session started without the edge above ("help me fall asleep") stamps here.
        if self._bed_entry_time is None and state is ControllerState.INDUCTION:
            self._stamp_fresh_bed_entry(now)

        minutes_in_bed = (
            (now - self._bed_entry_time).total_seconds() / 60.0
            if self._bed_entry_time
            else 0.0
        )

        # --- never UNKNOWN in session: the weak prior / nowcast stage (recorded, not steered)
        self._fill_weak_stage(frame, now, cfg)

        # --- accrue the realized architecture (drives in-night steering) -------
        if self._sleep_onset_time is not None and frame.presence is not False:
            self._accrue_architecture(now, frame.stage)
            # Feed the ultradian cycle predictor ALL night, not just inside WAKE_WINDOW (where
            # wake_orch.evaluate runs). It learns this night's deep-bout length from observed stage
            # transitions and its confidence grows with them, so observing only during the wake
            # window left it with an empty history, a generic bout estimate and pinned-low
            # confidence -- i.e. an uninformed trajectory prediction exactly when it matters.
            self.wake_orch.observe_stage(now, self._weak_masked(frame).stage)
        self.last_cycle_state = self.wake_orch.cycle_state(now, self._weak_masked(frame).stage)

        # --- pick thermal intent per state -------------------------------------
        self.thermal.look_ahead_f = 0.0       # only asleep (set again below)
        self.should_wake = False
        self.last_wake_action = None      # only set inside WAKE_WINDOW (drives lights/therapy)
        if state in (ControllerState.IDLE, ControllerState.CALIBRATION):
            # Night ended: reset onset tracking and the realized architecture for the next one.
            #
            # This used to require `presence is False`, which on an account with no Autopilot
            # membership NEVER happens -- the same gate that left the system with no bed-exit
            # path at all. The consequence here is quieter and worse: `_arch_rem_min` and
            # `_arch_deep_min` are what IN-NIGHT STEERING reads, and without a reset they
            # accumulate across days. Measured on 2026-08-31, the steerer believed 402.4 min of
            # REM in an 8.3-hour night; the night's own stage record and the nightly rollup both
            # say ~70. It was steering by a number six times too large, which is how it came to
            # "defend" a 300-minute REM surplus that did not exist.
            #
            # Reaching IDLE at all is the end of a session, whatever the Pod will or will not
            # say about presence, so that is the condition.
            # ...on the TRANSITION into IDLE, not on every idle tick. Bed entry is stamped
            # while still IDLE (onset detection runs from IDLE/INDUCTION/CALIBRATION), so
            # clearing it unconditionally here would wipe the anchor a moment after it was set --
            # including one recovered across a restart.
            if state_before is not ControllerState.IDLE:
                self._reset_session_state()
            self.thermal.phase_offset_f = 0.0
            intent = ThermalIntent.NEUTRAL
            self._induction_entered_at = None  # left induction -> next entry restarts the cascade
        elif state is ControllerState.INDUCTION:
            self.thermal.phase_offset_f = 0.0     # the phase schedule is a maintenance anchor
            # Start (or restart, on a fresh "help me fall asleep" press) the cascade clock so
            # phase 1 (cold settle) always begins NOW, regardless of how long you've been in bed.
            if self._induction_restart or self._induction_entered_at is None:
                self._induction_entered_at = now
                self._induction_restart = False
            induction_minutes = (now - self._induction_entered_at).total_seconds() / 60.0
            # Refresh the cascade's phase target levels from tonight's live thermal targets so the
            # reach-aware warm-pulse sizing uses the actual cold/warm/consolidate levels.
            self._sync_induction_phase_levels(objective)
            intent = self.induction.step(frame, objective, induction_minutes)
        elif state is ControllerState.MAINTENANCE:
            # In-night architecture steering: compare the realized deep/REM curve to tonight's
            # personalized ideal and, when behind on deep + light + wake-risk LOW, nudge deeper —
            # reconciled with the wake-up trajectory (stands down near the deadline).
            deepen = self._evaluate_steering(now, frame, wake_detected, minutes_in_bed,
                                             required_wake)
            preempting = bool(getattr(self, "_preempt_cool", False))
            if preempting or wake_detected:
                self._last_settle_at = now
            self.thermal.phase_offset_f = self._phase_offset_f(now, required_wake, cfg)
            self.thermal.look_ahead_f = self._look_ahead_tick(
                now, frame, cfg, required_wake, disturbed=preempting or wake_detected,
                deepening=deepen)
            self._settle_release = self._should_release_settle(now, cfg)
            try:
                self.thermal.deepen_scale = self._deepen_scale(frame, deepen, cfg)
            except Exception:
                self.thermal.deepen_scale = 1.0
            intent = self.maintenance.step(self._maintenance_frame(frame, cfg), objective,
                                           preempt_cool=preempting,
                                           keep_light=self.session_keep_light, deepen=deepen,
                                           release=self._settle_release)
        elif state is ControllerState.WAKE_RECOVERY:
            self.thermal.phase_offset_f = self._phase_offset_f(now, required_wake, cfg)
            self.thermal.look_ahead_f = self._look_ahead_tick(now, frame, cfg, required_wake,
                                                              disturbed=True)
            self._deepen_active = False     # an awakening breaks any active deepen maneuver
            self._deficit_since = None
            # Recovery IS a settle, so the quiet clock restarts here too -- otherwise the bed
            # would release the moment recovery handed back to maintenance.
            self._last_settle_at = now
            self._settle_release = False
            intent = self.wake_recovery.step(frame)
            # COLD RESCUE. Recovery resolves to SETTLE_COOL, and with settle cooling switched
            # off that is exactly neutral -- so the one moment the system knows this user has
            # woken, it did nothing about the cause they actually report. Answer an awakening
            # with warmth while the bed is at or below neutral.
            # A bed already warmer than that is held, not cooled (ThermalController.resolve).
            self._recovery_warm = 0.0
            if not bool(getattr(cfg.tunables, "settle_cooling_allowed", True)):
                self._recovery_warm = max(
                    0.0, float(getattr(cfg.tunables, "wake_recovery_warm_f", 0.0) or 0.0))
                # ...and the rest of THIS night stays at neutral or above. An awakening on a
                # bed at or below neutral is read as a cold one (this user's are), and cold
                # mostly breaks the REM-rich back of the night, when thermoregulation is weak
                # (Okamoto-Mizuno 2012; Raymann 2008). docs/THERMAL_SCHEDULE.md.
                # ...unless a sound woke them: then the bed was not the cause. And not when they
                # woke too WARM and turned the bed down themselves: warming that awakening, or
                # raising tonight's floor for it, would undo the very change they made.
                if getattr(self, "last_wake_cause", None) == "too_warm" or self._hand_cooled():
                    self._recovery_warm = 0.0
                elif getattr(self, "last_wake_cause", None) not in self.NOT_COLD_CAUSES:
                    self._note_cold_awakening()
        elif state is ControllerState.WAKE_WINDOW:
            # Multi-signal orchestrator: fuse the calibrated P(wake) with stage to catch a real
            # light-sleep moment early, run the thermal dawn, escalate vibration silently, and
            # guarantee the deadline. Falls back to stage-only when data is stale.
            stale = (frame.data_age_seconds is not None
                     and frame.data_age_seconds > self.cfg.tunables.telemetry_stale_seconds)
            action = self.wake_orch.evaluate(
                now, self._weak_masked(frame), recent, required_wake,
                hr_base=sleep_hr_base, hrv_base=sleep_hrv_base, data_stale=stale,
                debt_min=self.wake_debt_min, window_min=wake_window_min,
                fixed_window=self.wake_window_explicit)
            self.last_wake_action = action
            intent, self.should_wake = action.thermal_intent, action.should_wake
            # Program the device's native vibration+heat smart alarm as the hardware backstop.
            # Its strength is the ARMED WAKE's own (``wake_vibration_power``, set by the daemon
            # from the wake it armed): 0 means no buzz at all -- the usual-wake guess is "warm-up
            # only" and used to get the tunable's strength anyway -- and a restart mid-escalation
            # must not rewrite the deadline at the orchestrator's full 100. Unknown (None) keeps
            # the old behaviour: the tunable, raised by the orchestrator's escalation.
            wake_power = getattr(self, "wake_vibration_power", None)
            if callable(wake_power):                 # the daemon hands over a live lookup
                try:
                    wake_power = wake_power()
                except Exception:
                    wake_power = None
            self.pending_wake_alarm = self.smart_wake.alarm_spec(
                now, required_wake, window_min=wake_window_min, vibration_power=wake_power)
            if (self.pending_wake_alarm is not None and action.vibration_power
                    and wake_power is None):
                self.pending_wake_alarm.vibration_power = action.vibration_power
        else:
            intent = ThermalIntent.NEUTRAL

        # --- composite temperature inputs --------------------------------------
        # Exposed-skin ambient = bedroom air. There is deliberately NO outdoor-weather fallback
        # here any more.
        #
        # The composite model inverts as water = (effective - (1-a)*ambient)/a, so with the
        # default a=0.75 the ambient term is DIVIDED by 0.75 -- it amplifies. Outdoor air is a
        # poor proxy for bedroom air (a house does not track the sky), and on a measured night
        # the forecast ran 62.3 -> 84.5 F while the effective target barely moved: that 22 F
        # swing alone moves the commanded water ~7.4 F, i.e. ~32 device levels. The bed drifted
        # -37 -> -80 and the sleeper woke at BOTH ends. Feeding an unmeasured, amplified,
        # wrong-location number into an open-loop inversion is worse than not compensating at
        # all: with ambient None the inversion returns the effective target unchanged, which is
        # the honest behaviour when the exposed-skin term is genuinely unknown.
        #
        # Outdoor weather still drives the SEPARATE feed-forward bias
        # (``ThermalController.set_ambient_bias``), which is explicitly capped by
        # ``precomp_max_bias_f`` -- bounded pre-compensation is fine; an unbounded amplified
        # divisor is not.
        ambient_temp_f = frame.room_temp_f
        if ambient_temp_f is None and getattr(cfg.tunables, "ambient_outdoor_fallback", False):
            ambient_temp_f = context.outdoor_temp_f if context is not None else None
        # Covered-body signal = the Pod's measured bed-surface temperature.
        bed_temp_f = frame.bed_temp_f

        # --- resolve safe target + level (composite feedback) ------------------
        # The water command is nudged so the blended effective temperature hits target;
        # slew is anchored to the last command so the device never jumps > max_step_f.
        # While PRE-EMPTING, settle deeper than the ordinary post-awakening nudge -- see
        # AppConfig.preempt_settle_nudge_f. The comfort clamp downstream still bounds it to the
        # measured band, so "deeper" can never mean "colder than this user tolerates".
        settle_nudge = self._preempt_nudge_f(cfg) if getattr(self, "_preempt_cool", False) else None
        recovery_warm = float(getattr(self, "_recovery_warm", 0.0) or 0.0)
        if recovery_warm > 0.0 and state is ControllerState.WAKE_RECOVERY:
            settle_nudge = max(settle_nudge or 0.0, recovery_warm)
        # A pre-empt's warmth ADDS to the phase schedule (a rescue after an awakening does not:
        # the larger applies, docs/THERMAL_SCHEDULE.md).
        self.thermal.preempt_cool_target_f = (
            self._preempt_cool_target()
            if getattr(self, "_preempt_cool", False) and state is ControllerState.MAINTENANCE
            else None)
        self.thermal.settle_additive = bool(
            getattr(self, "_preempt_cool", False)
            and self.thermal.preempt_cool_target_f is None
            and not (recovery_warm > 0.0 and state is ControllerState.WAKE_RECOVERY))
        target_f, level = self.thermal.resolve(
            intent, objective, cfg.profile.hot_sleeper, self._last_target_f,
            bed_temp_f, ambient_temp_f, now=now, settle_nudge_f=settle_nudge,
        )
        self._settle_nudge_used = settle_nudge
        # FLOORS. The maintenance floor (config) and the floor/ceiling the user's own hand on
        # the phone implied tonight (note_user_override) both outrank every intent above: a
        # bed that woke this user cold may not be commanded there again.
        target_f, level = self._apply_session_bounds(state, target_f, level, intent=intent)
        target_f, level = self._ease_morning(state, target_f, level, now)

        # --- correction action vs current bed temp -----------------------------
        action = self._action_for(current_f, target_f)
        reason = self._reason(state, intent, wake_event)
        if not wake_detected:
            confidence = 0.9
        else:
            arousal_conf = arousal.confidence if arousal is not None else 0.6
            confidence = min(0.9, arousal_conf + 0.3)
        # The Pod senses HR/HRV/RR via ballistocardiography, which needs stillness, so
        # discount confidence when there is significant movement (biometrics less reliable).
        confidence *= self._biometric_reliability(frame)
        # Data-quality gate (Feature #6): a borderline-trustworthy frame (above the hard HOLD
        # floor but below the downweight floor) further discounts confidence proportionally —
        # extends the movement-only discount above with the fuller multi-signal picture.
        if data_quality.score < cfg.tunables.data_quality_downweight_score:
            confidence *= data_quality.score
            if data_quality.top_reason:
                reason += f" [data_quality={data_quality.score:.2f}:{data_quality.top_reason}]"

        # --- decision guardrail (Feature #8): trajectory-level do-no-harm backstop --------
        # Runs over the recent decision/frame history (not this tick's sub-modules) looking for
        # invariant violations a single-tick check would miss. A CRITICAL finding overrides to a
        # SAFE HOLD (revert toward the last-good target, no aggressive move); non-critical
        # findings are just surfaced for visibility.
        guardrail = self.guardrail.evaluate(
            recent, self._recent_decisions, target_f, now,
            sleep_hr_baseline=sleep_hr_base,
            comfort_profile=self.comfort_profile,
            thermal_health=self.thermal_health_status,
        )
        self.last_guardrail = guardrail
        if guardrail.critical:
            # The LEARNED neutral, not cfg.tunables.neutral_temp_f. That tunable is the
            # population default (70.0 F) and is exactly the anchor the comfort sweep exists to
            # replace -- reverting a critical guardrail toward it would drag the bed to the
            # temperature the user's own calibration says is too warm, i.e. the "safe" hold would
            # walk into the failure mode. Falls back to the tunable when no profile is loaded.
            safe_f = getattr(getattr(self.thermal, "profile", None), "neutral_f", None)
            if safe_f is None:
                safe_f = cfg.tunables.neutral_temp_f
            # Revert toward neutral gently — never jump further than the normal max step.
            step = cfg.tunables.max_step_f
            if safe_f > self._last_target_f:
                target_f = min(safe_f, self._last_target_f + step)
            elif safe_f < self._last_target_f:
                target_f = max(safe_f, self._last_target_f - step)
            else:
                target_f = self._last_target_f
            level = self.thermal.to_level(target_f)
            # Label the action from the actual step taken (toward neutral), not unconditionally
            # HOLD -- this keeps _recent_decisions truthful for the guardrail's own
            # _check_driving_arousal streak logic and any other trajectory-level analysis.
            action = self._action_for(self._last_target_f, target_f)
            codes = ",".join(f.code for f in guardrail.findings if f.severity == "critical")
            reason = f"guardrail critical ({codes}); safe hold toward neutral"
            confidence = min(confidence, 0.3)
            # Keep the thermal controller's internal bookkeeping (variability-cap window +
            # latency-damping anchor) in sync with this override, so next tick's resolve()
            # doesn't fight stale un-overridden history (see ThermalController.note_override).
            self.thermal.note_override(target_f, now=now)

        # --- personal comfort CLAMP: a hard bound, not just a warning ---------------------
        # The guardrail above only FLAGS an out-of-band target ("never picks a target itself"),
        # and the only hard clamp in the stack is the device's 55-110 F range -- useless here,
        # because a real usable range spans ~2 F (levels -80..-37 on one measured night). So
        # nothing physically stopped an open-loop drift, and one did happen: the bed ran to the
        # too-warm edge for hours (awakenings every ~20 min), then overshot to the too-cold edge
        # (three more awakenings within 7 min).
        #
        # With NO sensed bed temperature (paywalled) the thermal loop is open-loop by
        # construction, so a bound on the commanded target is the only backstop available.
        # Applied ONLY in the long sleep-holding states: INDUCTION owns a deliberately cold
        # opener and WAKE_WINDOW a deliberately warm ramp, and clamping those would break
        # designed behaviour rather than protect sleep.
        clamped_from = None
        if (getattr(cfg.tunables, "comfort_clamp_enabled", True)
                and state in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY)
                and isinstance(self.comfort_profile, dict)):
            lo_edge = self.comfort_profile.get("cool_edge_f")
            hi_edge = self.comfort_profile.get("warm_edge_f")
            margin = getattr(cfg.tunables, "comfort_clamp_margin_f", 0.5)
            if lo_edge is not None and hi_edge is not None and hi_edge >= lo_edge:
                lo, hi = float(lo_edge) - margin, float(hi_edge) + margin
                # The warm side of the sweep is the one bound the evidence cannot speak to,
                # because this clamp is what stopped anything warmer ever being commanded.
                # Let the measured neutral plus an allowance open it; the cold side is
                # untouched, being the side that is actually measured (and that woke them).
                allow = float(getattr(cfg.tunables, "comfort_clamp_warm_allowance_f", 0.0) or 0.0)
                neutral_f = getattr(self.thermal, "measured_neutral_f", None)
                if allow > 0 and neutral_f is not None:
                    hi = max(hi, float(neutral_f) + allow)
                # A fever night (learning.thermal_strategy) widens the WARM side only: fever
                # chills want warmth. 0 on every other night.
                hi += max(0.0, float(getattr(self, "comfort_warm_widen_f", 0.0) or 0.0))
                bounded = max(lo, min(hi, target_f))
                if abs(bounded - target_f) > 1e-9:
                    clamped_from, target_f = target_f, bounded
                    level = self.thermal.to_level(target_f)
                    action = self._action_for(self._last_target_f, target_f)
                    reason = (f"{reason}; clamped to personal comfort band "
                              f"{lo:.1f}-{hi:.1f}F (was {clamped_from:.1f}F)")
                    # Keep the thermal controller's slew/variability bookkeeping consistent with
                    # the value actually commanded, exactly as the guardrail override does.
                    self.thermal.note_override(target_f, now=now)

        # --- target stabilizer (trial arm C) --------------------------------------------------
        # Damps thermal hunting: a move must clear a deadband, and a move that REVERSES the last
        # direction must also wait out a minimum dwell. See AppConfig.target_stabilizer.
        #
        # Runs LAST but deliberately yields to both safety layers above -- it is skipped entirely
        # when a critical guardrail forced a safe hold or the comfort clamp bounded the target.
        # Holding a stale value over either of those would convert a damping policy into a way of
        # ignoring the guardrail, which is the opposite of what it is for. Confined to the long
        # holding states for the same reason the comfort clamp is: INDUCTION owns a deliberately
        # cold opener and WAKE_WINDOW a warm ramp, and damping those would break designed
        # behaviour rather than protect sleep.
        moved_before = None
        if (getattr(cfg.tunables, "target_stabilizer", False)
                and state in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY)
                and not (guardrail is not None and guardrail.critical)
                and clamped_from is None):
            held, why = self._stabilize_target(
                target_f, now, cfg, preempting=bool(getattr(self, "_preempt_cool", False)))
            if held is not None:
                target_f = held
                level = self.thermal.to_level(target_f)
                action = self._action_for(self._last_target_f, target_f)
                reason = f"{reason}; {why}"
                self.thermal.note_override(target_f, now=now)
            else:
                moved_before = (getattr(self, "_stab_last_dir", 0),
                                getattr(self, "_stab_last_move_at", None))
                self._note_target_move(target_f, now)

        # --- a planned change waits for lighter sleep (controller.look_ahead) ------------------
        if (state in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY)
                and not (guardrail is not None and guardrail.critical) and clamped_from is None
                and self._shield_deep(now, frame, target_f, cfg)):
            target_f = self._last_target_f
            level = self.thermal.to_level(target_f)
            action = self._action_for(target_f, target_f)
            reason = f"{reason}; waiting until deep sleep is over"
            if moved_before is not None:       # a change that waited did not happen
                self._stab_last_dir, self._stab_last_move_at = moved_before
            self.thermal.note_override(target_f, now=now)

        # --- sustained-cold relief (safety property, applies to EVERY arm) ---------------------
        # Runs last, after the stabilizer, and deliberately outranks it: a damping policy must not
        # be able to hold the bed parked at the cold edge, which is the exact harm this prevents.
        # One-directional (warmer only) and capped, so the worst case is slight under-cooling.
        if (getattr(cfg.tunables, "cold_dwell_relief_enabled", True)
                and state in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY)):
            eased, why = self._cold_dwell_relief(target_f, now, cfg)
            if eased is not None and eased > target_f:
                target_f = eased
                level = self.thermal.to_level(target_f)
                action = self._action_for(self._last_target_f, target_f)
                reason = f"{reason}; {why}"
                self.thermal.note_override(target_f, now=now)
        else:
            self._cold_since = None

        # YOUR BEDTIME CURVE: cool when you get in, warming while you fall asleep.
        bed_curve = self._bedtime_curve_target(state, now, cfg)
        if bed_curve is not None:
            # Slew-limited like every command (the evening hold primes the start, so on the
            # real bed the first tick is already at the get-in level).
            new_f, why = bed_curve
            prev = self._last_target_f
            new_f = self._bedtime_slew(prev, new_f, cfg)
            target_f = round(new_f, 2)
            level = self.thermal.to_level(target_f)
            action = self._action_for(prev if prev is not None else target_f, target_f)
            reason = f"bedtime curve: {why}"
            self.thermal.note_override(target_f, now=now)

        # SIMPLE MODE (``simple_control``): the bed is your temperature, a warm start at bedtime
        # and a gentle rise before the alarm -- nothing else moves it. Every other input above
        # still runs (so the learners keep their records) but is overruled here.
        simple = self._simple_target(state, intent, now, required_wake, cfg)
        if simple is not None:
            new_f, why = simple
            prev = self._last_target_f
            step = float(getattr(cfg.tunables, "max_step_f", 2.0) or 2.0)
            if prev is not None:
                new_f = max(prev - step, min(prev + step, new_f))
            target_f = round(new_f, 2)
            level = self.thermal.to_level(target_f)
            action = self._action_for(prev if prev is not None else target_f, target_f)
            reason = f"simple: {why}"
            self.thermal.note_override(target_f, now=now)

        self._last_target_f = target_f
        decision = self._build(
            now, state, objective, intent, target_f, level, action, reason,
            confidence, frame,
            wake_signals=wake_event.signals if wake_event else [],
            minutes_in_bed=minutes_in_bed,
            ambient_temp_f=ambient_temp_f,
            data_quality=data_quality,
            guardrail=guardrail,
        )
        self._record_decision(decision)
        return decision

    # -- helpers -----------------------------------------------------------------
    @staticmethod
    def _round_opt(value, ndigits: int = 2):
        return round(value, ndigits) if value is not None else None

    def _may_pause_night(self, now: datetime, required_wake, wake_window_open: bool) -> bool:
        """Is a bed exit right now a mid-night trip (pause) rather than the end of the night?"""
        max_min = float(getattr(self.cfg.tunables, "bed_exit_pause_max_min", 0.0) or 0.0)
        if max_min <= 0 or wake_window_open or self.sm.state is ControllerState.IDLE:
            return False
        if self.sm.state is ControllerState.INDUCTION:
            # Not asleep yet: up for longer than a quick trip is not "the night, paused" -- the
            # night has not started. 2026-12-03 19:17 lay down, 19:41 got up for the evening,
            # and the session sat paused in INDUCTION until 21:11, conditioning an empty bed.
            max_min = min(max_min, float(getattr(self.cfg.tunables,
                                                 "induction_exit_pause_min", 10.0) or 0.0))
            if max_min <= 0:
                return False
        if str(getattr(self, "session_mode", "night") or "night").startswith("nap"):
            return False                     # a nap ends when you get up
        if self._away_since is not None and (now - self._away_since).total_seconds() / 60.0 > max_min:
            return False                     # away too long: that was the end of the night
        if required_wake is not None:
            return now < required_wake
        return self.sm._night_entry_hour(now) or now.hour < self._morning_from_hour()

    def _morning_from_hour(self) -> int:
        try:
            return int(getattr(self.cfg.tunables, "morning_from_hour", 7))
        except (TypeError, ValueError):
            return 7

    def _past_wake(self, now: datetime, required_wake) -> bool:
        """Has this session's wake-up time passed?

        The armed alarm when there is one (a nap's deadline stands in for it). Without one, the
        habitual wake once it belongs to this sleep (``_phase_wake``); failing that, the
        daytime hours -- from ``morning_from_hour`` until the evening's
        ``presence_entry_start_h``, the same daytime in which a mid-night pause is not offered.
        Gates the rules that may only end a session once the night is over, so it is
        deliberately late rather than early."""
        if required_wake is not None:
            return now >= required_wake
        try:
            hw = self._phase_wake(now, None)
        except Exception:
            hw = None
        if hw is not None and now >= hw:
            return True
        return (not self.sm._night_entry_hour(now)) and now.hour >= self._morning_from_hour()

    def _empty_bed_ends_session(self, now: datetime, required_wake) -> bool:
        """Does a bed that has read EMPTY for ``morning_empty_end_min`` end this session now?

        A nap: yes (a nap ends when you get up). A session with an armed wake: once the wake
        time has passed (before it, the mid-night pause handles a trip out of bed). With no
        alarm: in the daytime hours, where the pause is not offered either -- before this, a
        morning with no alarm had no empty-bed exit at all. Never during the night hours, so
        it cannot overrule the mid-night pause."""
        if str(getattr(self, "session_mode", "night") or "night").startswith("nap"):
            return True
        if required_wake is not None:
            return now >= required_wake
        return (not self.sm._night_entry_hour(now)) and now.hour >= self._morning_from_hour()

    def _hold_wearable_reentry(self, now: datetime) -> None:
        """The session just ended because its sleeper got up in the morning: keep the WEARABLE
        from opening a new one straight away. Someone sitting still at breakfast with the Watch
        on looks exactly like someone lying down (still, under 95 bpm) -- and since the Pod's
        lagging presence now reads unknown rather than empty for the first hour, that is when
        wearable bed entry is allowed to look. The same hold "I'm awake" sets. The Pod saying
        someone is on the bed is not held (it is hour-gated on its own), and an explicit
        "help me fall asleep" or nap clears it (set_session)."""
        try:
            until = now + timedelta(minutes=self.ENDED_BY_USER_ENTRY_HOLD_MIN)
            cur = getattr(self, "_bed_entry_hold_until", None)
            if cur is None or cur < until:
                self._bed_entry_hold_until = until
        except Exception:
            pass

    def _track_night_pause(self, frame, now: datetime, required_wake,
                           wake_window_open: bool) -> Optional[float]:
        """Open, hold or close a mid-night pause. Returns the minutes away while the night is
        paused (the caller holds the bed), else None. Away = the bed reads empty, or the
        wearable's bed-exit evidence without the bed saying someone is there."""
        be = self.last_bed_exit
        away = (frame.presence is False) or (
            bool(getattr(be, "out_of_bed", False)) and frame.presence is not True)
        if self._away_since is not None and not away:
            mins = (now - self._away_since).total_seconds() / 60.0
            if self.night_pauses and "end" not in self.night_pauses[-1]:
                self.night_pauses[-1].update({"end": now.isoformat(), "min": round(mins, 1)})
            self._away_since = None
            return None
        if not away or self.sm.state is ControllerState.IDLE:
            return None
        if not self._may_pause_night(now, required_wake, wake_window_open):
            if self._away_since is not None:
                # Paused too long, or the wake window opened: the night is over.
                start = self._away_since
                self._reset_bed_session(
                    f"out of bed since {start:%H:%M}: night ended")
                self.bed_exit_events.append({"ts": now.isoformat(), "paused_since": start.isoformat()})
                if self._past_wake(now, required_wake):
                    self._hold_wearable_reentry(now)
            return None
        if self._away_since is None:
            self._away_since = now
            self.night_pauses.append({"start": now.isoformat()})
        return (now - self._away_since).total_seconds() / 60.0

    def _reset_bed_session(self, reason: str) -> None:
        """IDLE, and forget everything that belonged to the bed session that just ended."""
        self.sm.state = ControllerState.IDLE
        self.sm.reason = reason
        self._reset_session_state()

    def _reset_session_state(self) -> None:
        """Forget everything that belonged to the session that just ended -- ONE list for every
        way a session ends (the state machine reaching IDLE, a bed exit, the abandon rule, the
        user pressing End).

        There used to be three lists. The bed-exit and abandon paths set IDLE themselves, before
        decide() captured `state_before`, so the IDLE-transition reset never ran for them and
        each carried its own partial copy. The one they both missed was the wake orchestrator.
        In the 2026-09-25 audit replay the alarm was confirmed at 06:50, the band went on the
        charger at 06:53 (bed exit -> IDLE), and the next night's alarm opened already
        "confirmed up -- alarm stood down", reporting should_wake from the first tick of the
        window without ever vibrating.
        The ordinary IDLE transition, in turn, missed the bed-exit detector, whose lying-HR
        baseline (52 bpm) then judged the next evening's settling-in (72 bpm) as an orthostatic
        rise and ended that session before it began.
        """
        self.look_ahead.reset()
        self.thermal.look_ahead_f = 0.0
        self._bed_entry_time = None
        self._bed_entry_recovered = False
        self._recovered_bed_entry = None     # the session it described is over
        # the pre-empt sustain votes and episode belong to the session too: night 2's first
        # vote fired a pre-empt on night 1's leftovers (2026-12-04 break test)
        self._preempt_votes = []
        self._preempt_episode = None
        self._away_since = None
        self._sleep_onset_time = None
        self.wake_causes = []
        self.last_wake_cause = None
        self._manual_awake = None
        self._manual_wake_cause = None
        self._marker_at = None
        self._curve_awake_until = None
        self.onset_assumed = False
        self.curve_active = False
        self.curve_events = []
        self._reset_no_watch()
        self._last_live_at = None
        self._cold_since = None
        self._cold_relief_f = 0.0
        self._last_settle_at = None
        self._settle_release = False
        self._arousal_started = None
        self._reset_architecture()
        self._reset_session_bounds()
        self._preempt_ticks_maint = 0
        self._maint_ticks = 0
        # Stage hysteresis: last night's held stage must not gate tonight's first estimate.
        self._stage_held = None
        self._stage_pending = None
        self._stage_pending_n = 0
        self._stage_hold_suppressed = 0
        for part in ("onset_detector", "wake_orch", "bed_exit_detector", "hypnogram",
                     "pod_stages", "stage_shares", "deep_sig"):
            try:
                getattr(self, part).reset()
            except Exception:
                pass
        try:
            self.sm._asleep_streak = 0
            self.sm._stable_streak = 0
            self.sm._recovery_started = None
        except Exception:
            pass

    #: An idle-tick bed-entry stamp older than this is replaced when the session starts.
    BED_ENTRY_RESTAMP_MIN = 10.0

    #: The abandon rule defers to an armed alarm only when the deadline is within one plausible
    #: night (the stager's own planned-night bound is 840 min).
    ABANDON_DEFER_MAX_H = 14.0

    #: A nap's wake window is at most this long. The night's 30-minute window is sized to find
    #: a light-sleep moment in a 90-minute cycle; applied to a 20-minute power nap it opened
    #: twelve minutes in -- before the sleeper had even reached onset -- and woke them there.
    NAP_WAKE_WINDOW_MAX_MIN = 5.0

    #: A phone pickup this recent means awake now.
    PICKUP_AWAKE_S = 90.0

    #: A temperature change by hand this recent means awake now (note_manual_awakening).
    MANUAL_AWAKE_S = 90.0

    #: How long a declared awakening holds the live stage label at awake.
    MARKER_AWAKE_S = 120.0

    def note_marker(self, at) -> None:
        """The sleeper marked themselves awake at ``at`` (any ``marker_vs_stage`` source)."""
        self._marker_at = at

    def _apply_marker(self, frame, now) -> None:
        """A DECLARED awakening (``note_marker``) is the label for its window, whatever any
        stager says. "+marker" on the source keeps it out of every score of the stagers."""
        marked = getattr(self, "_marker_at", None)
        if marked is None or (self.sm.state is ControllerState.IDLE and frame.presence is not True):
            return
        if not -30.0 <= (now - marked).total_seconds() <= self.MARKER_AWAKE_S:
            return
        self._stage_source = f"{self._stage_source}+marker"
        frame.stage, frame.stage_confidence = SleepStage.AWAKE, 0.95
        frame.stage_source = self._stage_source

    def note_manual_awakening(self, now, warmer: bool) -> bool:
        """The sleeper changed the bed's temperature by hand in the night: they were awake.

        A declared awakening, not an inference -- whoever turns a dial is awake -- and one that
        says why: a warmer change is a cold awakening ("too_cold"), a cooler one a warm one
        ("too_warm"). The next tick counts it as an awakening with that cause (wake_causes, the
        sample's wake_event, the morning "why"); the comfort learners already read the change
        itself (``user_override_adopted``). Only once asleep: a change while falling asleep is
        not an awakening. Returns True when it was counted."""
        return self.note_declared_awakening(now, "too_cold" if warmer else "too_warm")

    #: Causes a sleeper can declare (the Watch's "Why are you awake?"), besides the dial's
    #: too_cold / too_warm. None of them is a cold awakening (see the wake-recovery warmth).
    DECLARED_CAUSES = ("too_cold", "too_warm", "noise", "bathroom", "mind", "unexplained")
    NOT_COLD_CAUSES = ("noise", "breathing", "too_warm", "bathroom", "mind")

    def note_declared_awakening(self, now, cause: str) -> bool:
        """The sleeper SAID they are awake (a tap on the Watch, a hand on the dial), and why.
        Counted at the next tick as an awakening with that cause, whatever the detector's voters
        say. Only once asleep. Returns True when it was counted."""
        if self.sm.state not in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY,
                                 ControllerState.WAKE_WINDOW):
            return False
        if cause not in self.DECLARED_CAUSES:
            cause = "unexplained"
        self._manual_awake = {"at": now, "cause": cause}
        return True

    def note_breathing(self, breathing) -> None:
        """The latest breathing window from the wrist or the phone's sonar
        (``biosignals.recent_breathing``: rate_bpm, cv, t), set by the daemon every tick."""
        self._breathing = dict(breathing) if breathing else None

    def _sonar_movement_payload(self, now) -> Optional[dict]:
        mv = getattr(self, "_sonar_movement", None)
        if not mv:
            return None
        try:
            from sleepctl.signals import sonar_motion
            t = now.timestamp()
            if not sonar_motion.fresh(mv, t):
                return None
            return {"source": mv.get("source"), "confidence": mv.get("confidence"),
                    "index": mv.get("index"), "still_s": mv.get("still_s"),
                    "body_seen": mv.get("body_seen"),
                    "restless": sonar_motion.restless(mv, t),
                    "still": sonar_motion.still(mv, t)}
        except Exception:
            return None

    def note_sonar_movement(self, movement) -> None:
        """Body movement from the nightstand phone's sonar echo
        (``biosignals.recent_sonar_movement``), set by the daemon every tick -- to a reading
        ONLY while no worn wrist band is sending movement counts, else to None. A
        low-confidence staging input: it can doubt or allow DEEP (``stage_evidence``,
        ``deep_signature``, the weak-stage prior) and is logged for the personal stager. It is
        never written to the frame, so wake detection, bed-exit and every actuation rule that
        reads ``frame.movement`` / the actigraphy history see exactly what they saw before."""
        try:
            ok = isinstance(movement, dict) and movement.get("source") == "phone_sonar"
            self._sonar_movement = dict(movement) if ok else None
        except Exception:
            self._sonar_movement = None

    def note_night_events(self, events) -> None:
        """The nightstand phone's recent events (``night_events.recent``: dicts with a naive
        local ``ts`` and a ``kind``), set by the daemon every tick."""
        self._night_events = list(events or [])

    def _night_event_within(self, now, kinds, seconds: float) -> bool:
        """Did one of ``kinds`` happen in the last ``seconds`` (or up to 30 s "after" now,
        for clock skew between the phone and this box)?"""
        for e in getattr(self, "_night_events", None) or []:
            try:
                if e.get("kind") not in kinds:
                    continue
                dt = (now - e["ts"]).total_seconds()
            except Exception:
                continue
            if -30.0 <= dt <= float(seconds):
                return True
        return False

    def _blind_night_keeps_session(self, now, cfg) -> bool:
        """Does the no-signal curve keep this heart-rate-less session alive? Only at night
        (``bedtime_ready_from_hour`` .. ``abandon_night_end_hour``) and for at most
        ``curve_session_max_h`` from bed entry, so a session opened by a stray reading in the
        afternoon still ends (the 2026-08-26 failure the abandon rule exists for)."""
        t = cfg.tunables
        if not bool(getattr(t, "curve_when_blind", True)):
            return False
        start = int(getattr(t, "bedtime_ready_from_hour", 20) or 20)
        end = int(getattr(t, "abandon_night_end_hour", 10) or 10)

        def _night(ts):
            return ts.hour >= start or ts.hour < end
        entry = getattr(self, "_bed_entry_time", None)
        # the session must have STARTED at night (a 19:00 stray reading is not a night), and
        # its start must be known; it is kept only while it is still night
        if entry is None or not _night(now) or not _night(entry):
            return False
        try:
            return (now - entry) < timedelta(hours=float(getattr(t, "curve_session_max_h",
                                                                  10.0) or 0.0))
        except TypeError:
            return False

    def _clear_stale_bed_entry(self, now) -> None:
        """Drop a bed-entry stamp left over from an earlier session (older than
        ``BED_ENTRY_RESTAMP_MIN``), and an onset from before now with it."""
        stamp = getattr(self, "_bed_entry_time", None)
        try:
            stale = stamp is not None and (now - stamp) > timedelta(
                minutes=self.BED_ENTRY_RESTAMP_MIN)
        except TypeError:
            stale = True
        if not stale:
            return
        self._bed_entry_time = None
        self._bed_entry_recovered = False
        onset = getattr(self, "_sleep_onset_time", None)
        try:
            old_onset = onset is not None and onset < now
        except TypeError:
            old_onset = True
        if old_onset:
            self.onset_detector.reset()
            self._sleep_onset_time = None
            self.onset_assumed = False

    def _stamp_fresh_bed_entry(self, now) -> None:
        """A session with no (or only a leftover) bed entry: stamp it -- the entry recovered
        across a restart when it still describes this session, else ``now``."""
        self._clear_stale_bed_entry(now)
        if getattr(self, "_bed_entry_time", None) is not None:
            return
        recovered = self._usable_recovered_bed_entry(now)
        self._bed_entry_time = recovered or now
        self._bed_entry_recovered = recovered is not None
        self._recovered_bed_entry = None

    #: A bed entry older than this cannot belong to a night still falling asleep.
    CURVE_MAX_ENTRY_AGE_H = 6.0

    #: Onset assumed this long after bed entry on a night with no live signal, until the daemon
    #: sets the learned value (median measured latency, from the mornings' sleep data).
    CURVE_DEFAULT_LATENCY_MIN = 20.0

    def _live_hr(self, frame, cfg) -> bool:
        """A heart rate fresh enough to steer by (any source: Watch, Verity, the Pod)."""
        return (getattr(frame, "heart_rate", None) is not None
                and not frame.is_stale(cfg.tunables.stale_data_seconds))

    def _curve_tick(self, frame, now, required_wake, wake_window_open, objective, cfg):
        """The no-live-signal program (``curve_when_blind``): a decision, or None to carry on.

        Live heart rate steers the night (onset detection, pre-emption, deepening, rescue).
        Without one for ``curve_blind_after_min`` the night follows the learned time-of-night
        curve instead of holding the last command:

        * bedtime: the warm start (your temperature + the learned onset warmth) until the
          assumed onset, bed entry + ``assumed_onset_latency_min`` (your median measured
          latency from the mornings' data);
        * asleep: your temperature + Autopilot's learned offset for the phase of the night
          (early / middle / late), or the fixed late warmth with Autopilot off;
        * the wake window runs as on any night (it already bypasses the data holds).

        Reactive steering needs live data and so stands down. Floors, tonight's bounds, the
        comfort band and the slew limit all still apply. Live data coming back hands control
        back the next tick; an onset assumed meanwhile stands, so the phases stay put. The
        morning scoring of the curve (sleepctl/learning/autopilot.py) uses the assumed onset to
        know which offset ran when, and the mornings' sleep data for the awakenings.
        """
        t = cfg.tunables
        state = self.sm.state
        if self._live_hr(frame, cfg):
            self._last_live_at = now
            if getattr(self, "curve_active", False):
                self.curve_active = False
                self.curve_events.append({"ts": now.isoformat(), "event": "live_signal_back"})
            return None
        if (not bool(getattr(t, "curve_when_blind", True)) or wake_window_open
                or frame.presence is False
                or getattr(self, "session_mode", "night") in ("nap_power", "nap_cycle")
                or state not in (ControllerState.INDUCTION, ControllerState.MAINTENANCE,
                                 ControllerState.WAKE_RECOVERY)):
            return None
        entry = getattr(self, "_bed_entry_time", None)
        if state is ControllerState.INDUCTION:
            try:
                too_old = entry is None or (now - entry) > timedelta(hours=self.CURVE_MAX_ENTRY_AGE_H)
            except TypeError:
                too_old = True
            if too_old:
                # still falling asleep, so this stamp is a leftover: the session starts now
                self._stamp_fresh_bed_entry(now)
                entry = self._bed_entry_time
        if entry is None:
            return None
        last_live = getattr(self, "_last_live_at", None)
        try:
            anchor = entry if last_live is None or last_live < entry else last_live
            blind_min = (now - anchor).total_seconds() / 60.0
        except TypeError:
            return None
        if blind_min < float(getattr(t, "curve_blind_after_min", 10.0) or 0.0):
            # Not blind long enough to assume anything -- but the bedtime curve is a clock and
            # needs no data: run it rather than let the stale-data hold freeze the bed.
            if state is ControllerState.INDUCTION:
                bc = self._bedtime_curve_target(state, now, cfg)
                if bc is not None:
                    prev = self._last_target_f
                    target_f = round(self._bedtime_slew(prev, bc[0], cfg), 2)
                    self.thermal.note_override(target_f, now=now)
                    self._last_target_f = target_f
                    decision = self._build(
                        now, state, objective, ThermalIntent.ONSET_WARM, target_f,
                        self.thermal.to_level(target_f),
                        self._action_for(prev if prev is not None else target_f, target_f),
                        f"bedtime curve: {bc[1]}", 0.5, frame, wake_signals=[])
                    self._record_decision(decision)
                    return decision
            return None
        if not getattr(self, "curve_active", False):
            self.curve_active = True
            self.curve_events.append({"ts": now.isoformat(), "event": "curve_started",
                                      "blind_min": round(blind_min, 1)})

        latency = float(getattr(self, "assumed_onset_latency_min", None)
                        or self.CURVE_DEFAULT_LATENCY_MIN)
        onset_at = entry + timedelta(minutes=latency)
        leave, stamp, seen = now >= onset_at, onset_at, None
        if state is ControllerState.INDUCTION:
            leave, stamp, seen = self._no_watch_onset(entry, onset_at, now)
        if state is ControllerState.INDUCTION and leave:
            if self._sleep_onset_time is None:
                self._sleep_onset_time = stamp
                self.onset_assumed = True
                self.onset_source = "bed_sensors" if seen else "assumed"
                self.curve_events.append({
                    "ts": now.isoformat(),
                    "event": "onset_bed_sensors" if seen else "onset_assumed",
                    "onset": stamp.isoformat(), "latency_min": round(latency, 1)})
            self.sm.state = ControllerState.MAINTENANCE
            self.sm.reason = ((f"sleep seen by the bed's own sensors (still, steady breathing "
                               f"since {stamp:%H:%M})") if seen else
                              f"sleep assumed {latency:.0f} min after getting into bed "
                              "(your usual; no live signal)")
            state = ControllerState.MAINTENANCE

        bed_curve = self._bedtime_curve_target(state, now, cfg)
        if state is ControllerState.INDUCTION and bed_curve is not None:
            f, why = bed_curve
            prev = self._last_target_f
            target_f = round(self._bedtime_slew(prev, f, cfg), 2)
            self.thermal.note_override(target_f, now=now)
            self._last_target_f = target_f
            decision = self._build(
                now, state, objective, ThermalIntent.ONSET_WARM, target_f,
                self.thermal.to_level(target_f),
                self._action_for(prev if prev is not None else target_f, target_f),
                f"no live heart rate for {blind_min:.0f} min: bedtime curve: {why} "
                f"(asleep assumed at {onset_at:%H:%M})", 0.5, frame, wake_signals=[])
            self._record_decision(decision)
            return decision
        if state is ControllerState.INDUCTION:
            intent = ThermalIntent.ONSET_WARM
            self.thermal.phase_offset_f = self.thermal.look_ahead_f = 0.0
            why = f"warm start until your usual sleep time ({onset_at:%H:%M})"
        else:
            intent = ThermalIntent.NEUTRAL
            self.thermal.phase_offset_f = self._phase_offset_f(now, required_wake, cfg)
            # what you usually ask for around now needs no heart rate
            self.thermal.look_ahead_f = self._look_ahead_tick(
                now, frame, cfg, required_wake,
                disturbed=bool(self._night_event_within(now, ("pickup",), self.PICKUP_AWAKE_S)))
            # The phone picked up with no heart rate to see it: an awakening all the same. Same
            # answer as a detected one (COLD RESCUE warmth for WAKE_RECOVERY's 20 min), and the
            # same cause bookkeeping.
            self._no_watch_awakening(now, t)
            if self._night_event_within(now, ("pickup",), self.PICKUP_AWAKE_S):
                until = getattr(self, "_curve_awake_until", None)
                if until is None or now > until:
                    from sleepctl.learning.night_events import SOUND_KINDS, CAUSE_LOOKBACK_S
                    cause = ("noise" if self._night_event_within(now, SOUND_KINDS,
                                                                CAUSE_LOOKBACK_S) else "phone")
                    self.last_wake_cause = cause
                    self.wake_causes = (getattr(self, "wake_causes", []) + [
                        {"ts": now.isoformat(timespec="seconds"), "cause": cause}])[-50:]
                self._curve_awake_until = now + timedelta(
                    minutes=float(getattr(t, "wake_recovery_minutes", 20) or 20))
            until = getattr(self, "_curve_awake_until", None)
            if (until is not None and now <= until and not self._hand_cooled()
                    and not bool(getattr(t, "settle_cooling_allowed", True))):
                warm = float(getattr(t, "wake_recovery_warm_f", 0.0) or 0.0)
                phase_f = self.thermal.phase_offset_f
                self.thermal.phase_offset_f = (phase_f + warm if phase_f < 0
                                               else max(phase_f, warm))
            off = self.thermal.phase_offset_f
            phase = ""
            if self.autopilot_offsets and self._sleep_onset_time is not None:
                try:
                    from sleepctl.learning.autopilot import phase_at
                    wake = self._phase_wake(now, required_wake)
                    since = (now - self._sleep_onset_time).total_seconds() / 60.0
                    to_wake = (wake - now).total_seconds() / 60.0 if wake is not None else None
                    phase = phase_at(max(0.0, since), None if to_wake is None
                                     else max(0.0, to_wake)) + " "
                except Exception:
                    phase = ""
            why = f"{phase}phase of your learned curve ({off:+.1f}F)"
            if getattr(self, "onset_source", None) == "bed_sensors":
                why += " (sleep seen by the bed's own sensors)"
        self.thermal.settle_additive = False
        self.thermal.preempt_cool_target_f = None
        target_f, level = self.thermal.resolve(
            intent, objective, cfg.profile.hot_sleeper, self._last_target_f, None, None, now=now)
        target_f, level = self._apply_session_bounds(state, target_f, level, intent=intent)
        target_f, level = self._ease_morning(state, target_f, level, now)
        if (state is not ControllerState.INDUCTION
                and getattr(t, "comfort_clamp_enabled", True)
                and isinstance(self.comfort_profile, dict)):
            lo_e = self.comfort_profile.get("cool_edge_f")
            hi_e = self.comfort_profile.get("warm_edge_f")
            if lo_e is not None and hi_e is not None and float(hi_e) >= float(lo_e):
                m = float(getattr(t, "comfort_clamp_margin_f", 0.5) or 0.0)
                widen = max(0.0, float(getattr(self, "comfort_warm_widen_f", 0.0) or 0.0))
                b = max(float(lo_e) - m, min(float(hi_e) + m + widen, target_f))
                if abs(b - target_f) > 1e-9:
                    target_f, level = b, self.thermal.to_level(b)
                    self.thermal.note_override(target_f, now=now)
        prev = self._last_target_f
        self._last_target_f = target_f
        decision = self._build(
            now, state, objective, intent, target_f, level,
            self._action_for(prev if prev is not None else target_f, target_f),
            f"no live heart rate for {blind_min:.0f} min: {why}", 0.5, frame, wake_signals=[])
        self._record_decision(decision)
        return decision

    # ------------------------------------------------------------------ no-Watch mode
    def _init_no_watch(self) -> None:
        from sleepctl.controller.no_watch import NoWatchDetector
        self.no_watch = NoWatchDetector()
        self.no_watch_acting = {"onset": False, "awake": False}
        self.no_watch_shared = False
        self.onset_source: Optional[str] = None
        self._reset_no_watch()

    def _reset_no_watch(self) -> None:
        self.onset_source = None
        self._nw_logged: set = set()
        self._nw_shadow: dict = {"onset": None, "awakenings": 0}
        self._nw_handled_at: Optional[datetime] = None
        self._nw_delayed = False

    def note_pod_live(self, epoch, shared: bool = False, acting: Optional[dict] = None) -> None:
        """One minute of the bed's own live feed (``no_watch.Epoch``; None = no live feed), set by
        the daemon every tick. ``shared``: the other side of the bed has its own person (the
        movement covers the whole bed). ``acting``: which parts may change what the bed does
        (``no_watch.acting``); left alone when None. Nothing here touches a frame."""
        try:
            if epoch is not None:
                self.no_watch.add(epoch)
            self.no_watch_shared = bool(shared)
            if isinstance(acting, dict):
                self.no_watch_acting = {"onset": bool(acting.get("onset")),
                                        "awake": bool(acting.get("awake"))}
        except Exception:
            pass

    def _no_watch_onset(self, entry, onset_at, now):
        """``(leave_induction, onset_stamp, seen_by_bed)`` for a night with no heart rate. With no
        feed, a stale one, no clear evidence, or acting switched off, exactly the assumed onset
        (leave at ``onset_at``). Shadow: what it WOULD have done is logged once."""
        from sleepctl.controller.no_watch import onset_decision
        default = (now >= onset_at, onset_at, False)
        try:
            call = self.no_watch.onset_call(entry, onset_at, now, shared=self.no_watch_shared)
            acting = bool(self.no_watch_acting.get("onset"))
            if call.status != "unknown":
                key = (entry, call.status)
                if key not in self._nw_logged:
                    self._nw_logged.add(key)
                    info = {"ts": now.isoformat(), "event": "no_watch_shadow_onset",
                            "status": call.status, "assumed": onset_at.isoformat(),
                            "at": call.at.isoformat() if call.at else None,
                            "confirmed_at": (call.confirmed_at.isoformat()
                                             if call.confirmed_at else None),
                            "acting": acting}
                    self.curve_events.append(info)
                    self._nw_shadow["onset"] = info
            if not acting:
                return default
            leave, stamp, seen, self._nw_delayed = onset_decision(
                call, onset_at, now, self._nw_delayed)
            return leave, stamp, seen
        except Exception:
            return default

    def _no_watch_awakening(self, now, t) -> None:
        """An awakening the bed's own feed saw (a sustained burst, or out of the bed and back):
        the same warm rescue as a phone pickup when acting, else logged only. Never on a shared
        bed (no_watch.awakenings). Each event is handled once."""
        try:
            onset = self._sleep_onset_time
            for a in self.no_watch.awakenings(onset, shared=self.no_watch_shared):
                if a.detected_at > now or (self._nw_handled_at is not None
                                           and a.detected_at <= self._nw_handled_at):
                    continue
                self._nw_handled_at = a.detected_at
                acting = bool(self.no_watch_acting.get("awake"))
                self._nw_shadow["awakenings"] = int(self._nw_shadow.get("awakenings", 0)) + 1
                self.curve_events.append({
                    "ts": now.isoformat(), "event": "no_watch_shadow_awakening",
                    "at": a.ts.isoformat(), "kind": a.kind, "acting": acting})
                if not acting:
                    continue
                self.last_wake_cause = "unexplained"
                self.wake_causes = (getattr(self, "wake_causes", []) + [
                    {"ts": now.isoformat(timespec="seconds"), "cause": "unexplained",
                     "via": "bed_sensors", "kind": a.kind}])[-50:]
                self._curve_awake_until = now + timedelta(
                    minutes=float(getattr(t, "wake_recovery_minutes", 20) or 20))
        except Exception:
            pass

    def no_watch_status(self) -> dict:
        d = self.no_watch
        return {"acting": dict(self.no_watch_acting), "shared": bool(self.no_watch_shared),
                "last_epoch": d.last_ts.isoformat(timespec="seconds") if d.last_ts else None,
                "onset_source": self.onset_source,
                "shadow": {"onset": self._nw_shadow.get("onset"),
                           "awakenings": self._nw_shadow.get("awakenings", 0)}}

    def _bedtime_slew(self, prev, f, cfg):
        """The bedtime curve's own limit: the 2 F/min slew. It is exempt from the variability
        cap (your explicit curve while awake), so the cap's window is refilled with it."""
        step = float(getattr(cfg.tunables, "max_step_f", 2.0) or 2.0)
        out = f if prev is None else max(prev - step, min(prev + step, f))
        try:
            self.thermal._recent_targets.clear()
            self.thermal._recent_targets.append(out)
        except Exception:
            pass
        return out

    def _bedtime_curve_target(self, state, now, cfg, warm_offset_f=None, ramp_speedup=None):
        """Your bedtime curve while falling asleep (INDUCTION), or None (off, another state, a
        nap, simple mode). Minutes from getting into bed (or a "help me fall asleep" press):
        hold ``bedtime_get_in_dial`` for ``bedtime_cool_hold_min``, rise linearly over
        ``bedtime_ramp_min`` to ``bedtime_sleep_dial``, hold it until onset. Dials are the
        Eight Sleep dial (level / 10)."""
        t = cfg.tunables
        if (state is not ControllerState.INDUCTION
                or not bool(getattr(t, "bedtime_curve_enabled", False))
                or bool(getattr(t, "simple_control", False))
                or getattr(self, "session_mode", "night") in ("nap_power", "nap_cycle")):
            return None
        start = getattr(self, "_induction_entered_at", None) or getattr(self, "_bed_entry_time",
                                                                         None)
        if start is None:
            return None
        from sleepctl.controller.calibration import level_to_fahrenheit
        lo_d = float(getattr(t, "bedtime_get_in_dial", -2.0))
        hi_d = float(getattr(t, "bedtime_sleep_dial", 3.0))
        lo_f = float(level_to_fahrenheit(int(round(max(-10.0, min(10.0, lo_d)) * 10))))
        hi_f = float(level_to_fahrenheit(int(round(max(-10.0, min(10.0, hi_d)) * 10))))
        try:
            mins = max(0.0, (now - start).total_seconds() / 60.0)
        except TypeError:
            return None
        hold = max(0.0, float(getattr(t, "bedtime_cool_hold_min", 3.0) or 0.0))
        ramp = max(0.0, float(getattr(t, "bedtime_ramp_min", 12.0) or 0.0))
        # The thermal strategy's version of the curve (learning.thermal_strategy; only the
        # daemon asks for it, on the way to the bed -- the controller's own call leaves both 0,
        # exactly as before): a warm-only offset on the whole curve (last night's cold wrist),
        # and in a cold room the warm-up toward the sleep dial runs sooner. The curve rises, so
        # a shorter hold and ramp are warmer at every minute; never applied to a falling curve.
        warm = max(0.0, float(warm_offset_f or 0.0))
        speed = min(0.5, max(0.0, float(ramp_speedup or 0.0)))
        if speed > 0 and hi_f >= lo_f:
            hold *= (1.0 - speed)
            ramp *= (1.0 - speed)
        lo_f += warm
        hi_f += warm
        goal = f"warming toward {hi_d:+.0f} to help you fall asleep"
        done = f"holding {hi_d:+.0f} until you are asleep"
        learned = self.learned_bedtime_f
        if learned is not None and float(learned) < hi_f:
            hi_f = float(learned)
            goal = f"going to {hi_f:.0f}F, the temperature you choose at bedtime"
            done = f"holding {hi_f:.0f}F, the temperature you choose at bedtime"
        if mins < hold:
            return lo_f, f"getting in at {lo_d:+.0f}"
        if ramp > 0 and mins < hold + ramp:
            frac = (mins - hold) / ramp
            f = lo_f + frac * (hi_f - lo_f)
            return f, goal
        return hi_f, done

    def _simple_target(self, state, intent, now, required_wake, cfg):
        """Simple mode's whole control law, or None when it does not apply (off, idle, a nap).

        * bedtime (INDUCTION, warm-opener phase): your temperature + ``simple_bedtime_warm_f``;
        * asleep (INDUCTION settle, MAINTENANCE, WAKE_RECOVERY): your temperature, flat;
        * WAKE_WINDOW: rising linearly to your temperature + ``simple_wake_warm_f`` at the alarm.
        Bounded to ``simple_min_f``..``simple_max_f``."""
        t = cfg.tunables
        if not bool(getattr(t, "simple_control", False)):
            return None
        if getattr(self, "session_mode", "night") in ("nap_power", "nap_cycle"):
            return None                       # naps keep their own (short, light) program
        n = float(self.thermal.profile.neutral_f)
        if state is ControllerState.INDUCTION:
            if intent is ThermalIntent.ONSET_WARM:
                f, why = n + float(getattr(t, "simple_bedtime_warm_f", 2.5)), "bedtime warm start"
            else:
                f, why = n, "your temperature"
        elif state in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY):
            f, why = n, "your temperature"
        elif state is ControllerState.WAKE_WINDOW:
            warm = float(getattr(t, "simple_wake_warm_f", 2.0))
            window = self.effective_wake_window_min()
            frac = 1.0
            if required_wake is not None:
                try:
                    left = (required_wake - now).total_seconds() / 60.0
                    frac = max(0.0, min(1.0, 1.0 - left / window))
                except TypeError:
                    frac = 1.0
            f, why = n + warm * frac, f"rising for the alarm (+{warm * frac:.1f}F)"
        else:
            return None
        lo = float(getattr(t, "simple_min_f", 60.0))
        hi = float(getattr(t, "simple_max_f", 95.0))
        return max(lo, min(hi, f)), why

    def effective_wake_window_min(self) -> float:
        """Tonight's smart-wake window in minutes: the chosen one (set_wake_window) or the
        tunable, capped at ``NAP_WAKE_WINDOW_MAX_MIN`` for a nap session."""
        chosen = getattr(self, "wake_window_min", None)
        if chosen is None:
            chosen = getattr(self.cfg.tunables, "wake_window_min", 30) or 30
        window = float(chosen)
        if getattr(self, "session_mode", "night") in ("nap_power", "nap_cycle"):
            window = min(window, self.NAP_WAKE_WINDOW_MAX_MIN)
        return max(1.0, window)

    def _absorb_clock_step(self, now: datetime) -> None:
        """Keep elapsed-time clocks honest when the wall clock runs BACKWARDS.

        The daemon ticks on naive local time, so the DST fall-back (2026-11-01 02:00 EDT ->
        01:00 EST) replays an hour. Every "how long since X" in the controller then went
        negative for that hour: in the audit replay of that night an awakening at 01:56 held
        WAKE_RECOVERY for 80 real minutes
        (its 20-minute clock could not elapse until 01:56 came round again), and the settle
        release, the cold-dwell relief and the abandon rule all stalled with it. A backward
        step shifts each running anchor by the same amount, so the durations they measure
        carry straight across it. Timestamps that are REPORTED (bed entry, onset) are left as
        recorded.
        """
        last = getattr(self, "_last_decide_at", None)
        self._last_decide_at = now
        if last is None:
            return
        try:
            step = now - last
        except Exception:
            return
        if step >= timedelta(0):
            return
        for name in ("_last_settle_at", "_cold_since", "_arousal_started", "_last_physio_at",
                     "_induction_entered_at", "_stab_last_move_at"):
            ts = getattr(self, name, None)
            if ts is not None:
                try:
                    setattr(self, name, ts + step)
                except Exception:
                    pass
        try:
            if self.sm._recovery_started is not None:
                self.sm._recovery_started = self.sm._recovery_started + step
        except Exception:
            pass

    #: After the user ends a session by hand, a wearable "bed entry" may not reopen one for this
    #: long: someone lying still in bed after pressing "I'm awake" looks exactly like someone
    #: getting into bed.
    ENDED_BY_USER_ENTRY_HOLD_MIN = 240.0

    def end_bed_session(self, reason: str, now: Optional[datetime] = None) -> None:
        """The user ended the session ("I'm awake", End, a nap reaching its deadline).

        ``set_session("night")`` alone only relabelled the session: the state machine stayed in
        INDUCTION/MAINTENANCE and kept driving the bed -- after "I'm awake" it went on writing the
        Pod, and after a nap it carried on as a night session with no deadline. This is the same
        reset a bed exit performs, plus a hold on wearable bed entry so the session cannot
        reopen itself while the user is still lying there."""
        self._reset_bed_session(reason)
        self.set_session("night", keep_light=False)
        now = now or datetime.now()
        self._bed_entry_hold_until = now + timedelta(minutes=self.ENDED_BY_USER_ENTRY_HOLD_MIN)
        # ...and the Pod's presence too: "I'm awake" at 04:30 while still lying there reopened a
        # night at once and wrote the cold opener (2026-12-04 break test). Getting off the bed
        # lifts it (state_machine).
        self.sm.presence_entry_hold_until = self._bed_entry_hold_until

    def set_session(self, mode: str, keep_light: Optional[bool] = None) -> None:
        """Select the session mode ('night' | 'induce' | 'nap_power' | 'nap_cycle'). Power
        naps keep the bed light so slow-wave sleep doesn't set in."""
        self.session_mode = mode or "night"
        if keep_light is None:
            keep_light = mode in ("nap_power",)
        self.session_keep_light = bool(keep_light)
        # "Help me fall asleep" / nap modes FORCE an induction session immediately. The user
        # explicitly asked to be put to sleep NOW, so we must not wait for cloud PRESENCE to flip
        # True -- on Eight Sleep presence is derived from a sleep SESSION, which only opens
        # retroactively AFTER onset, so a presence-gated induction would never fire pre-sleep
        # (the exact bug: session_mode='induce' but state stuck IDLE). Jump straight into
        # INDUCTION from IDLE/CALIBRATION so the onset thermal cascade runs open-loop right away;
        # confirmed onset (once physiology arrives) then hands off to MAINTENANCE as usual.
        if self.session_mode in ("induce", "nap_power", "nap_cycle"):
            self._bed_entry_hold_until = None   # an explicit start outranks the hold
            self.sm.presence_entry_hold_until = None
            # Tonight's bounds belong to tonight: a manual change from an earlier session or
            # from the day must not carry a floor or ceiling into this one.
            self.session_floor_f = None
            self.session_ceiling_f = None
            self._cool_chain = None
            self.user_overrides = []
            self.last_hand = None
            # Restart the onset cascade clock so cold-settle begins NOW on every press, even if
            # already in INDUCTION or lying awake in bed for a while.
            self._induction_restart = True
            if self.sm.state in (ControllerState.IDLE, ControllerState.CALIBRATION):
                self.sm.state = ControllerState.INDUCTION
                self.sm.reason = "induction forced on user request (help me fall asleep)"
                # The session starts now. This path skips the IDLE -> session edge in decide()
                # that stamps bed entry, so 2026-12-07 21:29 the night ran from the PREVIOUS
                # night's entry (21:37 the day before) and the no-signal curve assumed sleep at
                # 22:22 of that day, one minute after getting in. A leftover stamp is cleared
                # here; the next tick stamps the entry (a recovered one first, after a restart).
                self._clear_stale_bed_entry(datetime.now())

    @property
    def sleep_onset_time(self) -> Optional[datetime]:
        """The measured, confirmed sleep-onset timestamp for the current bed session (None until
        onset is confirmed by ``SleepOnsetDetector``). This is what on-demand nap/induce sessions
        must anchor their dosing to — NOT the moment the user pressed the button — since sleep
        inertia is governed by time actually ASLEEP, not time in bed (see ``sleepctl.controller.
        nap``)."""
        return self._sleep_onset_time

    def update_nap_keep_light(self, keep_light: bool) -> None:
        """Adjust the active session's keep-light policy WITHOUT re-forcing the onset cascade
        (unlike ``set_session``). Used when a nap is RE-PLANNED after onset is already confirmed
        (see ``sleepctl.controller.nap.replan_on_onset``) — onset has already happened, so
        restarting the induction cascade here would be wrong; only whether maintenance keeps the
        bed light (avoids driving deep cooling) needs to change."""
        self.session_keep_light = bool(keep_light)

    def preemption_summary(self) -> dict:
        """Live predictive-pre-emption state for the dashboard: is the controller actively
        heading off an awakening, and which signals (point-in-time risk + leading-edge drift)
        drove it."""
        risk = self.last_wake_risk
        pre = self.last_precursor
        preempting = bool(getattr(self, "_preempt_cool", False))
        return {
            "preempting": preempting,
            "intent": "settle_cool" if preempting else None,
            "settle_released": bool(getattr(self, "_settle_release", False)),
            "wake_risk": round(risk.score, 3) if risk else None,
            # Split out so a saturated score is visible per tick: a risk of 0.58 built from
            # 0.28 of evidence plus 0.30 of clock is a different fact from 0.58 of pure clock,
            # and the flat number could not tell them apart.
            "wake_risk_evidence": (round(getattr(risk, "evidence_score", 0.0), 3)
                                   if risk else None),
            "wake_risk_context": (round(getattr(risk, "context_score", 0.0), 3)
                                  if risk else None),
            "risk_reasons": list(risk.reasons) if risk else [],
            "precursor_score": round(pre.score, 3) if pre else None,
            "precursor_reasons": list(pre.reasons) if pre else [],
            "precursor_signals": pre.signals if pre else {},
            # 3AM WAKE targeted analysis: whether a personal recurring wake window is the (or
            # part of the) reason we're pre-empting right now -- None when no gated window fired.
            "wake_window_preempt": self.last_wake_window_preempt,
        }

    def data_quality_summary(self) -> dict:
        """Live data-quality-gate state for the dashboard: current trust score + top reason,
        and whether it's currently forcing/would force a conservative HOLD."""
        dq = self.last_data_quality
        if dq is None:
            return {"score": None, "reasons": [], "top_reason": None, "gating": False}
        gating = dq.score < self.cfg.tunables.data_quality_hold_score
        return {
            "score": round(dq.score, 3),
            "reasons": list(dq.reasons),
            "top_reason": dq.top_reason,
            "gating": gating,
        }

    def guardrail_summary(self) -> dict:
        """Live decision-guardrail state for the dashboard: any current findings and whether a
        CRITICAL one is forcing a safe hold this tick."""
        gr = self.last_guardrail
        if gr is None:
            return {"triggered": False, "critical": False, "findings": []}
        return gr.to_dict()

    def set_comfort_profile(self, profile: Optional[dict]) -> None:
        """Attach the learned personal comfort band (``repo.get_comfort_profile()``) so the
        guardrail can flag a target outside it. Optional — absence just skips that check."""
        self.comfort_profile = profile or None

    def set_thermal_health_status(self, status) -> None:
        """Attach the latest ``ThermalHealth`` (device-responsiveness) reading so the guardrail
        can fold sustained commanded-vs-device divergence into its trajectory checks. Optional —
        absence just skips that check (the dedicated ThermalResponseMonitor still runs
        independently wherever it's already wired)."""
        self.thermal_health_status = status

    def _record_decision(self, decision: Decision, max_history: int = 60) -> None:
        """Keep a bounded trailing window of decisions so the guardrail can see the recent
        TRAJECTORY (oscillation, sustained cooling runs) without every caller threading decision
        history through ``decide()``."""
        self._recent_decisions.append(decision)
        if len(self._recent_decisions) > max_history:
            self._recent_decisions = self._recent_decisions[-max_history:]

    def set_night_targets(self, targets, est_sleep_min: Optional[float] = None) -> None:
        """Hand the controller tonight's PERSONALIZED ideal architecture (from the SleepPlan) so the
        in-night steerer can chase the same deep/REM curve the dashboard shows and the policy
        learns. ``est_sleep_min`` is the expected sleep duration the trajectory is scaled to."""
        self.night_targets = targets
        if est_sleep_min is not None:
            self.est_sleep_min = float(est_sleep_min)

    def available_sleep_min(self, required_wake=None) -> Optional[float]:
        """Minutes from detected sleep ONSET to the wake deadline: the length of tonight's ideal
        night. None when either end is unknown (the plan's estimate stands in).

        This replaces the plan's estimate as soon as onset is known. The plan is made when the
        alarm is set, which for an alarm adopted from the Eight Sleep app is early evening, so
        its "bedtime -> alarm" window could be 13 hours."""
        onset = self._sleep_onset_time
        if onset is None or required_wake is None:
            return None
        try:
            mins = (required_wake - onset).total_seconds() / 60.0
        except TypeError:
            return None
        return mins if 0.0 < mins <= 16 * 60 else None

    def ideal_night(self, required_wake=None) -> Optional[dict]:
        """Tonight's ideal architecture from onset to the deadline (dashboard/telemetry)."""
        if self.night_targets is None:
            return None
        avail = self.available_sleep_min(required_wake)
        if avail is None:
            avail = self.est_sleep_min
        try:
            return self.steering.build_template(self.night_targets, available_min=avail).summary()
        except Exception:
            return None

    def _evaluate_steering(self, now, frame, wake_detected, minutes_in_bed,
                           required_wake=None) -> bool:
        """Run the in-night steerer (MAINTENANCE only). Returns True to nudge deeper this tick.

        This is where the three in-night thermal maneuvers RECONCILE, by a strict precedence:
          1. wake-PREVENTION wins — ``risk_low`` requires no detected awakening AND no active
             pre-empt (which folds in rising wake-risk, the leading-edge precursor, and a
             micro-arousal), so the steerer never fights a brewing disturbance (maintenance first);
          2. wake-UP handoff — within the pre-wake standoff of the deadline the steerer stands
             down so the smart-wake ramp owns the bed (no deepening into sleep inertia);
          3. then the favorable-state controller acts: ACQUIRE deeper when behind, or DEFEND the
             deep/REM state you're already in.
        """
        cfg = self.cfg
        if self.night_targets is None or not cfg.tunables.inight_steering_enabled \
                or self.session_keep_light:
            self._deepen_active = False
            return False
        # Refuse to steer by an architecture that cannot be true. The steerer's inputs are the
        # accrued deep/REM minutes, and on 2026-08-30 those read 336 min of REM against 2 min of
        # deep -- so it concluded a 216-minute REM surplus and spent the night defending it.
        # Standing down is the correct response to a bad measurement; acting on it is not.
        ok, why = architecture_plausible(self._arch_deep_min, self._arch_rem_min,
                                         getattr(self, "_arch_light_min", 0.0))
        self.last_architecture_implausible = None if ok else why
        if not ok:
            self._deepen_active = False
            return False
        mso = ((now - self._sleep_onset_time).total_seconds() / 60.0
               if self._sleep_onset_time is not None else minutes_in_bed)
        est = self.est_sleep_min or getattr(self.night_targets, "total_sleep_target_min", 0) or 0.0
        risk_low = (not wake_detected) and (not getattr(self, "_preempt_cool", False))
        mins_to_wake = ((required_wake - now).total_seconds() / 60.0
                        if required_wake is not None else None)
        self._last_required_wake = required_wake
        steer = self.steering.evaluate(
            minutes_since_onset=mso, est_sleep_min=est,
            deep_min_so_far=self._arch_deep_min, rem_min_so_far=self._arch_rem_min,
            current_stage=self._weak_masked(frame).stage, targets=self.night_targets,
            risk_low=risk_low,
            minutes_to_wake=mins_to_wake, wake_window_min=self.effective_wake_window_min(),
            available_min=self.available_sleep_min(required_wake),
            latched=bool(self._deepen_active))
        steer = self._gate_steer_by_probs(steer, frame, cfg)
        self.last_steer = steer
        # PERSISTENCE: a fresh deficit verdict has to hold for ``steer_deepen_persist_min``
        # before it becomes a maneuver. Once latched, the evaluator's hysteresis keeps it.
        if steer.deepen and not self._deepen_active:
            if self._deficit_since is None or now < self._deficit_since:
                self._deficit_since = now
            held = (now - self._deficit_since).total_seconds() / 60.0
            deepen = held >= float(getattr(cfg.tunables, "steer_deepen_persist_min", 0.0) or 0.0)
        else:
            deepen = steer.deepen
            if not steer.deepen:
                self._deficit_since = None
        # n-of-1 control: ACTUATE only on 'act' nights; on 'observe'/disabled nights the steerer
        # still judges + logs a SHADOW event (applied=0) but does NOT cool — that's the control arm
        # the deepening-response learner compares against (does cooling beat the natural base rate?).
        # Acting on a stage label also needs labels worth acting on: either the label mapping is
        # on by hand, or the TRUST GATE is open (our stager has agreed with the Apple/Eight Sleep
        # consensus over enough recent nights; set by the daemon from the morning comparison).
        # Otherwise every deepen verdict is a shadow event (applied=0), and the ledger says so.
        labels_ok = (bool(getattr(cfg.tunables, "stage_label_actuation", True))
                     or self._trusted("deep"))
        # ...and only when the daemon is actually writing the bed (not in manual mode): on
        # 2026-12-01 a manual night logged 25 pre-empts as applied while the bed never moved.
        # On the deepen experiment's own night each episode is tossed, so the nudged and the
        # left-alone moments come from the same nights (steer_per_moment).
        if deepen and not self._deepen_active:
            from sleepctl.controller.look_ahead import _draw
            self._deepen_act = not self.steer_per_moment or _draw(now, "deepen") >= 0.5
        actuate = (deepen and self.steer_actuate and self._deepen_act and labels_ok
                   and not bool(getattr(self, "actuation_suspended", False)))
        # Edge-trigger the steer-event ledger when the deepen VERDICT first starts (either arm), so
        # the learner scores stage response + any awakening for both actuated and control nights.
        # (Not in Manual/View: the bed is not ours to steer, so there is no shadow arm either.)
        if deepen and not self._deepen_active and not bool(
                getattr(self, "actuation_suspended", False)):
            self.pending_steer_event = {
                "ts": now,
                "maneuver": steer.maneuver,
                "stage_before": frame.stage.value if frame.stage is not None else None,
                "deep_deficit_min": round(steer.deep_deficit_min, 2),
                "frac_of_night": round(steer.frac_of_night, 3),
                "horizon_min": self._steer_horizon_min(),
                "applied": 1 if actuate else 0,
            }
        self._deepen_active = deepen
        return actuate

    def set_precursor_profile(self, profile) -> None:
        """Apply the learned, personalized awakening-precursor trajectory to the precursor detector,
        so pre-emption triggers on the drift pattern that actually precedes YOUR awakenings."""
        self.last_precursor_profile = profile
        try:
            self.precursor_detector.personalize(profile)
        except Exception:
            pass

    def set_wake_window_report(self, recurring_windows) -> None:
        """Attach the personal recurring-wake-window report (the ``recurring_windows`` list from
        ``sleepctl.analysis.wake_patterns.wake_analysis_report``) so maintenance can preemptively
        smooth the bed a little before a HIGH-CONFIDENCE recurring wake window. Purely additive to
        the existing wake-risk/precursor/micro-arousal pre-empt union; a no-op (log-only) below
        the configured nights/confidence gate -- see ``should_preempt_window``."""
        self.wake_window_report = recurring_windows

    def set_resting_baseline(self, baseline: Optional[dict]) -> None:
        """Apply the in-bed resting-physiology baseline (used as the early-night HR/HRV anchor)."""
        self.resting_baseline = baseline or None

    def set_measured_thermal(self, cool_lag_min, heat_lag_min) -> None:
        """Apply the in-bed self-test's measured cool/heat effect-latency (minutes-to-settle):
        floors the deepening horizon (cool) and widens the wake warm-up runway (heat)."""
        self.measured_cool_lag_min = cool_lag_min
        self.measured_heat_lag_min = heat_lag_min
        self.wake_orch.set_warm_lead(self.warm_lead_min())

    def _steer_horizon_min(self) -> float:
        """Deepening-response scoring horizon, floored at the measured cool-lag (+2 min) so the
        learner never judges 'did cooling deepen me?' before the cool has actually landed."""
        base = self.cfg.tunables.steer_response_horizon_min
        if self.measured_cool_lag_min:
            return round(max(base, self.measured_cool_lag_min + 2.0), 1)
        return base

    def set_induction_latency(self, model: Optional[ThermalLatencyModel]) -> None:
        """Attach the reach-time model (built by the daemon from the repo) so the induction cascade
        sizes its warm-pulse phase to the bed's real warm-from-cold speed. None-safe; also refreshes
        the wake warm-up lead in case the model widens it (never shortens — see ``warm_lead_min``)."""
        self.induction_latency = model
        try:
            self.induction.set_latency(model)
        except Exception:
            pass
        try:
            self.wake_orch.set_warm_lead(self.warm_lead_min())
        except Exception:
            pass

    def _sync_induction_phase_levels(self, objective) -> None:
        """Compute the device levels of the warm-first onset phases from tonight's live thermal
        targets and hand them to the induction routine so its reach-aware pulse sizing is grounded
        in the real targets. The warm-first cascade starts near the consolidate/neutral level (not a
        cold floor), so that level is the reach baseline. Defensive: never raises."""
        try:
            hot = self.cfg.profile.hot_sleeper
            warm_f = self.thermal.target_for(ThermalIntent.ONSET_WARM, objective, hot)
            cool_f = self.thermal.target_for(ThermalIntent.INDUCTION_COOL, objective, hot)
            self.induction.set_phase_levels(
                fahrenheit_to_level(cool_f),   # reach baseline: warm-first starts near cool/neutral
                fahrenheit_to_level(warm_f),
                fahrenheit_to_level(cool_f),
            )
        except Exception:
            pass

    def warm_lead_min(self) -> Optional[float]:
        """How many minutes before the wake deadline the warming ramp should begin so the bed is
        actually warm by then — the measured heat-lag (+2 min margin), or None if uncalibrated.
        Consumed by the wake orchestrator to widen a too-short warm-up runway.

        Widening-only reach-awareness: when a latency model AND the current + wake-target levels are
        available, the traverse term can only ENLARGE the runway (``max`` with the lag-based value),
        never shrink it — so we never wake the user late, only start warming earlier for a big gap."""
        base: Optional[float] = None
        if self.measured_heat_lag_min:
            base = round(self.measured_heat_lag_min + 2.0, 1)
        reach = self._wake_reach_lead()
        if base is None and reach is None:
            return None
        return round(max(base or 0.0, reach or 0.0), 1)

    def _wake_reach_lead(self) -> Optional[float]:
        """Reach-based wake warm-up lead (current level -> wake-ramp target) if both the latency
        model and the levels are available; else None so ``warm_lead_min`` keeps today's value."""
        model = self.induction_latency
        if model is None:
            return None
        try:
            cur_f = self._last_target_f
            if cur_f is None:
                return None
            hot = self.cfg.profile.hot_sleeper
            wake_f = self.thermal.target_for(
                ThermalIntent.WAKE_RAMP, NightObjective.OPTIMIZE, hot)
            cur_level = fahrenheit_to_level(cur_f)
            wake_level = fahrenheit_to_level(wake_f)
            # Only a WARMING gap needs a longer runway; a cool/no-op gap returns 0 and is ignored.
            if wake_level <= cur_level:
                return None
            return round(model.lead_minutes(cur_level, wake_level), 1)
        except Exception:
            return None

    def set_steer_policy(self, actuate: bool, per_moment: bool = False) -> None:
        """Set whether tonight ACTUATES the deepen nudge (learned do-no-harm gate + the n-of-1
        control schedule). False = a control/observe night: judge + shadow-log, but don't cool.
        ``per_moment``: a coin per episode decides instead, half of them left alone."""
        self.steer_actuate = bool(actuate)
        self.steer_per_moment = bool(per_moment)

    def set_look_ahead(self, policy: Optional[dict], randomise: bool = False) -> None:
        """What the bed may steer by tonight (``learning.steer_skill.policy``): a status per
        look-ahead move, trust per question, and how honest the percentages are. None: watch
        only, trust as the older gate has it."""
        policy = policy or {}
        self.look_ahead.policy = policy.get("moves") or {}
        self.look_ahead.randomise = bool(randomise)
        self.decision_trust = {q: v.get("trusted") for q, v in (policy.get("trust") or {}).items()}
        self.stage_calibration = policy.get("calibration") or {}
        self.wake_detector.trust_awake = bool(self.decision_trust.get("awake"))

    #: Cooler changes this close together, each from the last one's temperature, are one chain.
    COOL_CHAIN_GAP_MIN = 120.0

    def note_user_override(self, prior_target_f: float, warmer: bool, level: int | None = None,
                           now: Optional[datetime] = None) -> None:
        """The user changed the bed by hand. Treat it as an instruction and as evidence.

        2026-09-20 01:03: the bed was at 68.3F, the user woke cold and set 80F by hand. That
        move says "68 is too cold for me tonight"; it does not say "80 is right". So a WARMER
        change raises tonight's floor to at least a degree above what they fled and halfway to
        what they chose.

        A COOLER change lowers tonight's ceiling HALFWAY between the temperature the first change
        of the chain fled and the coldest one chosen in it, at least a degree under what was
        fled and never under the maintenance floor. Until 2026-12-23 the ceiling stopped at the
        comfort band's cool edge: with a band learned too warm (80 F), four deliberate cooler
        changes down to 64.6 F counted for nothing once their hour was up, and the heat woke the
        sleeper again. Halfway also keeps 2026-12-06 fixed (six cooler steps off a 97 F bed
        walked a ceiling of "a degree under the last one" to 58 F): it now lands near 77 F.

        The latest hand wins: a cooler change drops a floor above the new ceiling and never
        leaves one above the temperature just chosen (90 F by mistake, put right to 72 F three
        minutes later, left a floor of 79.7 F that warmed the bed again when the hour was up); a
        warmer one lifts a ceiling under the new floor. Cleared when the session ends."""
        self.morning_from_f = None          # a new choice ends the easing of the last one
        from sleepctl.controller.calibration import level_to_fahrenheit
        try:
            prior = float(prior_target_f)
        except Exception:
            return
        # A look-ahead move you turned back must not count against you: bounds are drawn from the
        # temperature the bed would have had without it, never less in your direction.
        ahead = float(getattr(self.thermal, "look_ahead_f", 0.0) or 0.0)
        if (ahead < 0) if warmer else (ahead > 0):
            prior -= ahead
        now = now or datetime.now()
        chosen = None
        if level is not None:
            try:
                chosen = float(level_to_fahrenheit(int(level)))
            except Exception:
                chosen = None
        if warmer:
            new_floor = prior + 1.0
            # ...and at least HALFWAY to what they chose: 2026-12-03 the user went from ~70 F
            # to 76.5 F; a floor of 71 F let the bed fall straight back to cold after the hold.
            if chosen is not None and chosen > prior:
                new_floor = max(new_floor, prior + 0.5 * (chosen - prior))
            # ...but never above the warm edge of the comfort range: 2026-12-05 a burst of
            # accidental taps to 99 F put the floor at 96.8 F.
            warm_edge = (getattr(self, "comfort_profile", None) or {}).get("warm_edge_f")
            if warm_edge is not None:
                new_floor = min(new_floor, float(warm_edge))
            cur = getattr(self, "session_floor_f", None)
            self.session_floor_f = new_floor if cur is None else max(cur, new_floor)
            self._cool_chain = None
            ceiling = getattr(self, "session_ceiling_f", None)
            if ceiling is not None and ceiling < self.session_floor_f:
                self.session_ceiling_f = max(self.session_floor_f, chosen or 0.0)
        else:
            if chosen is None or chosen > prior - 1.0:
                chosen = prior - 1.0
            chain = getattr(self, "_cool_chain", None)
            fled, coldest = prior, chosen
            # The same chain only while the bed is still where the last change left it (or
            # colder): once it has been warmed again, what is fled now is a new temperature.
            if chain:
                try:
                    age = (now - datetime.fromisoformat(chain["at"])).total_seconds() / 60.0
                    if age <= self.COOL_CHAIN_GAP_MIN and prior <= float(chain["last_f"]) + 1.0:
                        fled, coldest = float(chain["fled_f"]), min(float(chain["coldest_f"]),
                                                                    chosen)
                except Exception:
                    pass
            self._cool_chain = {"fled_f": fled, "coldest_f": coldest, "last_f": chosen,
                                "at": now.isoformat()}
            low = float(getattr(self.cfg.tunables, "maintenance_floor_f", 0.0) or 0.0)
            new_ceiling = max(low, min(fled - 1.0, (fled + coldest) / 2.0))
            cur = getattr(self, "session_ceiling_f", None)
            self.session_ceiling_f = new_ceiling if cur is None else min(cur, new_ceiling)
            floor = getattr(self, "session_floor_f", None)
            if floor is not None and floor > self.session_ceiling_f:
                self.session_floor_f = None
            elif floor is not None:
                self.session_floor_f = min(floor, chosen)
        self.user_overrides = (getattr(self, "user_overrides", []) + [{
            "prior_target_f": prior, "warmer": bool(warmer), "level": level,
            "at": now.isoformat(),
            "floor_f": getattr(self, "session_floor_f", None),
            "ceiling_f": getattr(self, "session_ceiling_f", None)}])[-50:]
        self.last_hand = {"at": now.isoformat(), "warmer": bool(warmer)}

    def _hand_cooled(self) -> bool:
        """Was the latest change by hand tonight a cooler one?"""
        o = getattr(self, "user_overrides", None)
        return bool(o) and not o[-1].get("warmer")

    def induction_cap_f(self) -> Optional[float]:
        """The warmest Auto may make the bed while you fall asleep, or None (nothing to cap
        against). The learned temperature plus ``induction_max_over_neutral_f``, with no margin
        after a recent cooler change; never above tonight's ceiling. A warmer change by your own
        hand tonight raises it to what you chose."""
        cap = None
        last = (getattr(self, "user_overrides", None) or [None])[-1]
        if self.thermal.neutral_is_measured:
            margin = max(0.0, float(getattr(self.cfg.tunables,
                                            "induction_max_over_neutral_f", 2.0)))
            if self.recent_cooler_hand or self._hand_cooled():
                margin = 0.0
            cap = float(self.thermal.profile.neutral_f) + margin
            if last and last.get("warmer") and last.get("level") is not None:
                cap = max(cap, level_to_fahrenheit(int(last["level"])))
        ceiling = getattr(self, "session_ceiling_f", None)
        if ceiling is not None:
            cap = float(ceiling) if cap is None else min(cap, float(ceiling))
        return cap

    def _hot_now(self) -> bool:
        """Has the hand been going towards cold? A change tonight speaks for itself; before one,
        the recent nights (learning.hand_changes)."""
        o = getattr(self, "user_overrides", None)
        return (not o[-1].get("warmer")) if o else bool(getattr(self, "running_hot", False))

    def _preempt_cool_target(self) -> Optional[float]:
        """The target of a COOL pre-empt episode: its dose under where the bed was when the
        episode started (not under the last command, which would walk the bed down)."""
        ep = getattr(self, "_preempt_episode", None) or {}
        if ep.get("direction") != "cool" or ep.get("anchor") is None:
            return None
        return float(ep["anchor"]) - float(ep.get("dose") or 0.0)

    def ceiling_in_force(self, state, intent=None) -> Optional[float]:
        """Tonight's ceiling where it binds: asleep, and the wake window before its warm ramp
        (which then starts from the ceiling and is exempt)."""
        cap = getattr(self, "session_ceiling_f", None)
        if cap is None:
            return None
        if state in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY):
            return float(cap)
        if (state is ControllerState.WAKE_WINDOW and intent is ThermalIntent.NEUTRAL
                and not bool(getattr(self.cfg.tunables, "simple_control", False))):
            return float(cap)
        return None

    def bounds_state(self) -> Optional[dict]:
        """Tonight's hand-made bounds, for the daemon to keep across a restart."""
        floor = getattr(self, "session_floor_f", None)
        ceiling = getattr(self, "session_ceiling_f", None)
        overrides = getattr(self, "user_overrides", [])
        begun = self.morning_begun_at
        if floor is None and ceiling is None and not overrides and begun is None:
            return None
        return {"floor_f": floor, "ceiling_f": ceiling,
                "morning_begun_at": begun.isoformat() if begun else None,
                "morning_from_f": self.morning_from_f,
                "chain": getattr(self, "_cool_chain", None), "overrides": list(overrides),
                "last_hand": self._latest_hand()}

    def restore_bounds(self, saved: dict) -> None:
        self.session_floor_f = saved.get("floor_f")
        self.session_ceiling_f = saved.get("ceiling_f")
        begun = saved.get("morning_begun_at")
        self.morning_begun_at = datetime.fromisoformat(begun) if begun else None
        self.morning_from_f = saved.get("morning_from_f")
        self._cool_chain = saved.get("chain")
        self.user_overrides = list(saved.get("overrides") or [])
        self.last_hand = saved.get("last_hand")

    def _note_cold_awakening(self) -> None:
        """An awakening on a bed at or below neutral counts as a cold one: tonight's floor rises
        to neutral for the rest of the night (COLD RESCUE; docs/THERMAL_SCHEDULE.md). Never
        when the latest change by hand was a cooler one: that sleeper is not cold."""
        if self._hand_cooled():
            return
        try:
            # (measured from where you sleep now: early in the night that can be under neutral)
            neutral = (float(self.thermal.profile.neutral_f)
                       + min(0.0, float(getattr(self.thermal, "phase_offset_f", 0.0) or 0.0)))
            last = self._last_target_f
            if (float(getattr(self, "_recovery_warm", 0.0) or 0.0) > 0.0 and last is not None
                    and float(last) <= neutral + 0.05):
                cur = getattr(self, "session_floor_f", None)
                self.session_floor_f = neutral if cur is None else max(cur, neutral)
        except Exception:
            pass

    #: The bed holds still through deep sleep and REM while the morning's curve climbs; it then
    #: makes up the difference no faster than a degree in this many minutes.
    MORNING_CATCH_UP_MIN_PER_F = 3.0

    def _ease_morning(self, state, target_f: float, level: int, now: datetime):
        """Asleep toward morning, Auto never warms faster than that (8 F in 20 minutes happened).
        Waking, a rescue and a floor you set by hand are not slowed."""
        try:
            before, self._eased_at = getattr(self, "_eased_at", None), now
            last = self._last_target_f
            if (state is not ControllerState.MAINTENANCE or self.morning_begun_at is None
                    or last is None or before is None or target_f <= float(last)):
                return target_f, level
            hand = (getattr(self, "user_overrides", None) or [None])[-1]
            if hand and hand.get("at") and now - datetime.fromisoformat(
                    str(hand["at"])) < timedelta(minutes=75):
                return target_f, level
            minutes = max(0.0, min(5.0, (now - before).total_seconds() / 60.0))
            most = max(float(last) + minutes / self.MORNING_CATCH_UP_MIN_PER_F,
                       float(getattr(self, "session_floor_f", None) or 0.0))
            if target_f <= most:
                return target_f, level
            self.thermal.note_override(most, now=now)
            return most, self.thermal.to_level(most)
        except Exception:
            return target_f, level

    def _apply_session_bounds(self, state, target_f: float, level: int, intent=None):
        """Clamp a resolved target to the maintenance floor and tonight's user-implied bounds.

        WAKE_WINDOW gets the FLOORS too. It was exempt as a whole, on the reasoning that the
        window owns a deliberately warm ramp -- but the window opens 30 minutes before the
        deadline and spends its first stretch on NEUTRAL (the ramp starts at the dawn lead),
        and NEUTRAL is neutral + ambient bias. On a warm-forecast night (bias -2 F against a
        70 F neutral) that commanded 68 F to a sleeper in their last REM cycle, a degree under
        the maintenance floor and at the temperature that woke this user cold on 2026-09-19.
        The warm ramp is never below a floor, so flooring costs it nothing; the ceiling is not
        applied there (it would blunt the ramp), and the opt-in post-wake WAKE_COLD_SNAP is
        exempt because a cool stimulus after confirmed wake is its whole purpose."""
        try:
            in_window = state is ControllerState.WAKE_WINDOW
            if state is ControllerState.INDUCTION:
                # The induction cascade is closed-loop on the bed's SURFACE temperature, which a
                # body keeps near 30 C whatever the water does -- so a cool phase never "arrives"
                # and the command slides colder every tick. Replaying 2026-12-01 with onset never
                # confirmed walked the water to 55 F (the device minimum) and held it there until
                # the alarm. Induction keeps a short dip below the night floor and no more.
                lo = (float(getattr(self.cfg.tunables, "maintenance_floor_f", 0.0) or 0.0)
                      - float(getattr(self.cfg.tunables, "induction_floor_drop_f", 2.0) or 0.0))
                if lo > 0 and target_f < lo:
                    self._bounds_clamped = True
                    return lo, self.thermal.to_level(lo)
                return target_f, level
            if in_window:
                if intent is ThermalIntent.WAKE_COLD_SNAP:
                    return target_f, level
            elif state not in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY):
                return target_f, level
            lo = float(getattr(self.cfg.tunables, "maintenance_floor_f", 0.0) or 0.0)
            sf = getattr(self, "session_floor_f", None)
            if sf is not None:
                sf = float(sf)
                # Never above the comfort range's warm edge, whatever set it (a floor restored
                # from before that rule, or raised by a burst of taps): 2026-12-05 11:06 a
                # 96.8 F floor from accidental taps drove the wake window to 97 F.
                warm_edge = (getattr(self, "comfort_profile", None) or {}).get("warm_edge_f")
                if warm_edge is not None:
                    sf = min(sf, float(warm_edge))
                lo = max(lo, sf)
            hi = None if in_window else getattr(self, "session_ceiling_f", None)
            new = target_f
            if lo and new < lo:
                new = lo
            if hi is not None and new > float(hi):
                new = float(hi)
            if abs(new - target_f) < 1e-9:
                return target_f, level
            self._bounds_clamped = True
            return new, self.thermal.to_level(new)
        except Exception:
            return target_f, level

    def _reset_session_bounds(self) -> None:
        """Clear tonight's user-implied floor/ceiling. Only a session ending does this -- NOT an
        architecture reset, which also fires on a long accrual gap mid-session and, before the
        DST fix below, on the 2026-11-01 fall-back: the floor a user set by hand after waking
        cold (note_user_override) vanished at 02:00 with the night still running."""
        self.session_floor_f = None
        self.session_ceiling_f = None
        self.morning_begun_at = self.morning_from_f = None
        self._cool_chain = None
        self.user_overrides = []
        self.last_hand = None

    def _reset_architecture(self) -> None:
        self._arch_deep_min = self._arch_rem_min = self._arch_light_min = 0.0
        self._arch_last_ts = None
        self._stage_ledger = {}
        self._ledger_start = None
        self._deepen_active = False
        self._deficit_since = None
        self.last_steer = None

    def _accrue_architecture(self, now: datetime, stage) -> None:
        """Accumulate realized time-in-stage since onset (the night's unfolding architecture).
        Ignores gaps/jumps so a stale tick can't inflate a bucket.

        A LONG GAP ENDS THE NIGHT, here, unconditionally. The reset on entering IDLE is the
        intended path, but it lives in the intent block and several guards return from the tick
        before reaching it -- the stale-data guard in particular, which fires on every tick of a
        day with no wearable. So on 2026-09-04 the accumulator still carried 2026-09-01's totals
        across three idle days: deep read 57.9 min, which is 30.3 from the earlier night plus
        27.6 from this one, and REM read 97.9 against a rollup that scored ZERO REM.

        Doing it here catches every path, because this is the one place that sees the gap.
        """
        if self._arch_last_ts is not None:
            gap = (now - self._arch_last_ts).total_seconds() / 60.0
            if gap < 0:
                # The clock ran BACKWARDS -- the DST fall-back on the daemon's naive local
                # clock (2026-11-01 01:59:30 EDT -> 01:00 EST). That is not a different night;
                # treating it as one zeroed 60 min of deep and 40 of REM at 02:00 and left the
                # steerer chasing a deficit that did not exist. Skip this step and re-anchor.
                self._arch_last_ts = now
                return
            if gap > ARCHITECTURE_GAP_RESET_MIN:
                self._reset_architecture()
        if self._arch_last_ts is not None and stage is not None:
            dt = (now - self._arch_last_ts).total_seconds() / 60.0
            if 0.0 < dt <= 10.0:
                if stage is SleepStage.DEEP:
                    self._arch_deep_min += dt
                elif stage is SleepStage.REM:
                    self._arch_rem_min += dt
                elif stage is SleepStage.LIGHT:
                    self._arch_light_min += dt
                self._ledger_note(now, stage, dt)
        self._arch_last_ts = now

    def steering_summary(self) -> dict:
        """Live in-night steering state for the dashboard: are we actively nudging deeper, and how
        far off the ideal deep/REM curve are we right now."""
        s = self.last_steer
        maneuver = s.maneuver if s else "hold"
        verdict_deepen = bool(self._deepen_active)
        return {
            "active": verdict_deepen and self.steer_actuate,     # actually nudging deeper (acquire)
            "observing": verdict_deepen and not self.steer_actuate,  # control night: judging, not cooling
            "defending": maneuver in ("defend_deep", "defend_rem"),  # holding a favorable state
            "maneuver": maneuver,
            "deep_deficit_min": round(s.deep_deficit_min, 1) if s else None,
            "rem_deficit_min": round(s.rem_deficit_min, 1) if s else None,
            "frac_of_night": round(s.frac_of_night, 3) if s else None,
            "deep_min_so_far": round(self._arch_deep_min, 1),
            "rem_min_so_far": round(self._arch_rem_min, 1),
            "reason": s.reason if s else None,
            "ideal_night": self.ideal_night(getattr(self, "_last_required_wake", None)),
            "labels_trusted": bool(getattr(self, "labels_trusted", False)),
            "trust": dict(self.decision_trust),
            "labels_trust_reason": getattr(self, "labels_trust_reason", None),
        }

    def set_settle_nudge(self, nudge_f: float) -> None:
        """Apply the learned signed maintenance settle nudge to the thermal controller."""
        self.thermal.set_settle_nudge(nudge_f)

    def set_onset_warm(self, warm_f: float) -> None:
        """Apply tonight's learned (per-mode, explored) onset warm nudge to the induction phase."""
        self.thermal.set_onset_warm(warm_f)

    def set_onset_cold_settle(self, cold_f: float) -> None:
        """Apply tonight's learned (per-mode, explored) really-cold onset opener target."""
        self.thermal.set_onset_cold_settle(cold_f)

    def set_warm_pulse_arm(self, on: bool) -> None:
        """Arm/disarm tonight's brief onset warm pulse (the induction A/B toggle)."""
        self.induction.set_warm_pulse_arm(on)

    #: The window was picked by the user (the app's window, or the Eight Sleep app's smart
    #: minutes): honoured exactly. An Auto window may still narrow with sleep debt.
    wake_window_explicit: bool = False

    def set_wake_window(self, minutes: int, explicit: Optional[bool] = None) -> None:
        """The time selector sets the per-night smart-wake window ceiling (choose_wake_window).

        Stored on the controller, not only on the orchestrator. It used to set just
        ``wake_orch.cfg.window_min``, while the state machine (which decides when WAKE_WINDOW
        starts), the native alarm spec and the steering standoff all read
        ``tunables.wake_window_min``. A 45-minute pick therefore opened the window at T-30, and a
        15-minute pick entered WAKE_WINDOW at T-30 with the orchestrator idling for fifteen
        minutes while the stale-data guard -- which read the orchestrator's 15 -- held the
        machine frozen in between. Every consumer now reads ``effective_wake_window_min``."""
        self.wake_window_min = max(1, int(minutes))
        self.wake_orch.cfg.window_min = self.wake_window_min
        if explicit is not None:
            self.wake_window_explicit = bool(explicit)

    def set_dawn_light(self, enabled: bool) -> None:
        """Tell the orchestrator a smart-bulb sunrise is wired up, so it actually computes a
        ramping ``light_level`` through the dawn window (otherwise it stays 0 and only the
        therapy plug — which keys off ``should_wake`` — would fire). The daemon calls this when a
        Hue dawn driver with sunrise targets is configured."""
        self.wake_orch.cfg.light_enabled = bool(enabled)

    def set_wake_ramp_f(self, wake_f: float) -> None:
        """Apply the learned per-person thermal wake maneuver (the WAKE_RAMP target temperature)."""
        from dataclasses import replace
        self.thermal.profile = replace(self.thermal.profile, wake_ramp_f=float(wake_f))

    #: A deep-bias anchor must sit at least this far BELOW neutral, or "deepen" warms.
    DEEP_BIAS_MIN_BELOW_NEUTRAL_F = 0.0
    #: A learned deep bias that is not credibly below neutral is replaced by this offset (the
    #: config default relationship, 70 -> 66 F); the comfort clamp still bounds the result.
    # 0.0 since 2026-09-20: deep-sleep cooling put this user at 68F, and 68F woke them cold.
    # The temperature trial decides whether any cooling helps; until then deep holds neutral.
    DEEP_BIAS_DEFAULT_BELOW_NEUTRAL_F = 0.0
    #: No deepen may cool more than this below neutral, learned or not. This user's own nights
    #: (2026-08-27..09-07, 4,800 maintenance ticks): awakenings per tick ran 9.6% at 65 F,
    #: 6.5% at 66, 3.6% at 67, 3.0% at 68 and 1.3% at 69 -- the deepen dose is tested at one
    #: degree, and two is the ceiling the n-of-1 learner may ever earn.
    DEEP_BIAS_MAX_BELOW_NEUTRAL_F = 2.0

    def set_setpoints(self, profile, keep_measured_neutral: bool = True) -> None:
        """Swap the active SetpointProfile for the night (e.g. an experiment arm applied on top
        of the learned setpoint). No-op on None so callers can pass through safely.

        The MEASURED neutral wins. The daemon adopts the comfort sweep's neutral first and then
        applies the learned setpoint profile, which carries its own ``neutral_f`` -- one the
        policy learners have been nudging for weeks against the OLD, superseded band. Applied
        whole, it silently replaced 69.0 F with a warmer learned value, and on 2026-09-07 every
        maintenance intent resolved at or above the 69.5 F comfort ceiling: settle-cool landed
        on 69.5 unclamped, deep-bias and REM targets were clamped down to it, and 482 ticks
        never moved the water. A learned profile may still shape the offsets around neutral;
        it may not move the anchor a measurement set. ``keep_measured_neutral=False`` is for the
        one caller that shifts neutral on purpose (the thermal dose trial).

        The deep-bias anchor is bounded below neutral for the same reason: a "deepen" that
        resolves warmer than neutral is not a deepen."""
        if profile is None:
            return
        from dataclasses import replace as _replace
        measured = getattr(self.thermal, "measured_neutral_f", None)
        if keep_measured_neutral and measured is not None and self.thermal.neutral_is_measured:
            if abs(float(profile.neutral_f) - float(measured)) > 1e-9:
                self.last_setpoint_override = {
                    "learned_neutral_f": float(profile.neutral_f), "kept_neutral_f": float(measured)}
            profile = _replace(profile, neutral_f=float(measured))
        cap = float(profile.neutral_f) - self.DEEP_BIAS_MIN_BELOW_NEUTRAL_F
        floor_f = float(profile.neutral_f) - self.DEEP_BIAS_MAX_BELOW_NEUTRAL_F
        if profile.deep_bias_f < floor_f:
            ov = dict(getattr(self, "last_setpoint_override", None) or {})
            ov.update({"learned_deep_bias_f": float(profile.deep_bias_f), "kept_deep_bias_f": floor_f})
            self.last_setpoint_override = ov
            profile = _replace(profile, deep_bias_f=floor_f)
        if profile.deep_bias_f > cap:
            # 2026-09-08: the learned deep bias read 72.5 F against a 69.0 F neutral. A value
            # that close to (or above) neutral is not a measurement of anything; fall back to
            # the default offset rather than a token half degree.
            fixed = float(profile.neutral_f) - self.DEEP_BIAS_DEFAULT_BELOW_NEUTRAL_F
            ov = dict(getattr(self, "last_setpoint_override", None) or {})
            ov.update({"learned_deep_bias_f": float(profile.deep_bias_f), "kept_deep_bias_f": fixed})
            self.last_setpoint_override = ov
            profile = _replace(profile, deep_bias_f=fixed)
        self.thermal.profile = profile

    #: A pre-emptive settle always cools at least this much, so it still acts...
    PREEMPT_NUDGE_MIN_F = -0.5

    def _preempt_nudge_f(self, cfg) -> float:
        """The pre-emptive settle's cooling dose: the LEARNED settle nudge (tuned on this user's
        own re-settle outcomes), bounded between the configured pre-empt dose (the coldest it
        may go) and half a degree (so it still acts). The fixed -2 F used to override the
        learner outright; on this user's nights the water it landed on (67 F) carried three
        times the per-tick awakening rate of 69 F."""
        ep = getattr(self, "_preempt_episode", None) or {}
        if ep.get("direction") == "cool":
            return -float(ep.get("dose") or 0.0)
        if not bool(getattr(cfg.tunables, "settle_cooling_allowed", True)):
            # Pre-emption may not COOL this user: 68F woke them (2026-09-19), and their
            # awakenings are cold ones. The pre-empt warms instead: by this episode's learned
            # dose (learning.prevention), else the configured one.
            ep = getattr(self, "_preempt_episode", None) or {}
            # A pre-empt raised by a HEAT sign must not answer with warmth: hold instead. The
            # choice is made ONCE, at the episode's start, and kept for the whole episode, so
            # what is delivered always matches what the ledger logged (an acted episode logged
            # at +0.5 F was dropping to 0 when a heat sign appeared mid-way; a heat-held one,
            # logged as nothing, went on to warm -- 2026-12-04 break test).
            if ep:
                if ep.get("heat_hold"):
                    return 0.0
                if ep.get("dose") is not None:
                    return max(0.0, float(ep["dose"]))
            else:
                heat = {"running_warm", "near_personal_warm_threshold", "bed_warming"}
                reasons = set(getattr(getattr(self, "last_wake_risk", None), "reasons",
                                      None) or [])
                reasons |= set(getattr(getattr(self, "last_precursor", None), "reasons",
                                       None) or [])
                if reasons & heat:
                    return 0.0
            return max(0.0, float(getattr(cfg.tunables, "preempt_warm_f", 0.0) or 0.0))
        coldest = float(getattr(cfg.tunables, "preempt_settle_nudge_f", -2.0))
        learned = getattr(self.thermal, "settle_nudge_f", None)
        if learned is None:
            return coldest
        return max(coldest, min(self.PREEMPT_NUDGE_MIN_F, float(learned)))

    #: Per-dose Beta posteriors of "no awakening within the horizon" for ACTED pre-empts, set
    #: by the daemon from learning.prevention each night. None: the configured dose.
    preempt_dose_policy: Optional[dict] = None

    def _episode_dose(self, now, cfg) -> Optional[float]:
        """This episode's warm dose: a Thompson draw over the ladder, seeded by the episode's
        start minute (a replay of the night draws the same dose)."""
        pol = self.preempt_dose_policy
        if not pol:
            return None
        import random as _random
        rng = _random.Random(int(_episode_draw(now) * 2 ** 31))
        best, best_draw = None, -1.0
        for dose in sorted(pol):
            a, b = pol[dose]
            d = rng.betavariate(max(0.01, float(a)), max(0.01, float(b)))
            if d > best_draw:
                best, best_draw = float(dose), d
        return best

    def _prevention_lead_min(self, cfg) -> float:
        """How long before a predicted window the warmth must start to be FELT by it: the bed's
        reach time for the dose (measured heat rate and lag) plus the water-to-skin lag."""
        skin = float(getattr(cfg.tunables, "thermal_response_lag_min", 12.0) or 0.0)
        dose = float(getattr(cfg.tunables, "preempt_warm_f", 0.5) or 0.5)
        reach = 3.0
        lat = getattr(self, "induction_latency", None)
        if lat is not None:
            try:
                n = float(self.thermal.profile.neutral_f) + float(
                    getattr(self.thermal, "phase_offset_f", 0.0) or 0.0)
                reach = float(lat.minutes_to_reach_f(n, n + dose))
            except Exception:
                reach = 3.0
        return round(reach + skin + 3.0, 1)

    def thermal_profile_summary(self) -> dict:
        p = getattr(self.thermal, "profile", None)
        if p is None:
            return {}
        return {
            "maintenance_floor_f": getattr(self.cfg.tunables, "maintenance_floor_f", None),
            "session_floor_f": getattr(self, "session_floor_f", None),
            "session_ceiling_f": getattr(self, "session_ceiling_f", None),
            "user_overrides": len(getattr(self, "user_overrides", []) or []),
            "neutral_f": round(float(p.neutral_f), 2),
            "deep_bias_f": round(float(p.deep_bias_f), 2),
            "rem_warm_offset_f": round(float(p.rem_warm_offset_f), 2),
            "wake_ramp_f": round(float(p.wake_ramp_f), 2),
            "source": getattr(p, "source", None), "version": getattr(p, "version", None),
            "neutral_is_measured": bool(getattr(self.thermal, "neutral_is_measured", False)),
            "settle_nudge_f": round(float(getattr(self.thermal, "settle_nudge_f", 0.0) or 0.0), 2),
            "ambient_bias_f": round(float(getattr(self.thermal, "ambient_bias_f", 0.0) or 0.0), 2),
            "override": getattr(self, "last_setpoint_override", None),
        }

    def set_wake_profile(self, profile=None, lead_profile=None) -> None:
        """Attach the learned per-user awakening phenotype + cooling lead-times to the
        wake-risk assessor (proactive sleep maintenance)."""
        if profile is not None:
            self.wake_risk_assessor.profile = profile
        if lead_profile is not None:
            self.wake_risk_assessor.lead_profile = lead_profile
            # Make the whole thermal loop latency-aware with the learned actuation lag.
            self.thermal.set_response_lag(lead_profile.response_lag_min)

    def _sleep_baseline(self, recent: list) -> tuple:
        """Recent settled-sleep HR/HRV baselines (from asleep, low-motion frames) so the
        arousal + wake-risk detectors measure surges/creep against the right reference. Before
        enough asleep frames exist (early night / night one), fall back to the measured RESTING
        baseline so the detectors are anchored to YOUR numbers from tick one instead of the
        population defaults."""
        asleep = [f for f in (recent or [])
                  if f.stage in (SleepStage.LIGHT, SleepStage.DEEP, SleepStage.REM)
                  and (f.movement is None or f.movement < 0.2)]
        pool = asleep[-15:] if asleep else (recent[-10:] if recent else [])
        hrs = [f.heart_rate for f in pool if f.heart_rate is not None]
        hrvs = [f.hrv for f in pool if f.hrv is not None]
        import statistics as _st
        hr = _st.fmean(hrs) if hrs else None
        hrv = _st.fmean(hrvs) if hrvs else None
        rb = self.resting_baseline
        if rb:
            # Asleep HR sits a touch below quiet-wakeful resting HR; nudge the fallback down a bit.
            if hr is None and rb.get("hr") is not None:
                hr = rb["hr"] - 2.0
            if hrv is None and rb.get("hrv") is not None:
                hrv = rb["hrv"]
        return hr, hrv

    @staticmethod
    def _biometric_reliability(frame: SensorFrame) -> float:
        """1.0 when still; lower when moving (ballistocardiography needs stillness)."""
        if frame.movement is None:
            return 1.0
        # movement ~0 -> 1.0; movement >= 0.5 -> ~0.6 floor. Linear in between.
        return max(0.6, 1.0 - 0.8 * min(frame.movement, 0.5))

    def _action_for(self, current_f: float, target_f: float) -> CorrectionAction:
        delta = target_f - current_f
        if abs(delta) < 0.5:
            return CorrectionAction.HOLD
        return CorrectionAction.WARMER if delta > 0 else CorrectionAction.COOLER

    def _reason(self, state, intent, wake_event) -> str:
        if wake_event is not None:
            return f"{state.value}: awakening ({','.join(wake_event.signals)}); stabilizing"
        base = f"{state.value} -> {intent.value}"
        if self.sm.reason:
            base += f" ({self.sm.reason})"
        return base

    def _build(
        self, now, state, objective, intent, target_f, level, action, reason,
        confidence, frame, wake_signals, minutes_in_bed: float = 0.0,
        ambient_temp_f=None, data_quality: Optional[DataQuality] = None,
        guardrail: Optional[GuardrailAssessment] = None,
    ) -> Decision:
        # Data-quality gate (Feature #6) + decision guardrail (Feature #8): surfaced on every
        # Decision (and, from there, in runtime_state) so the score/findings are visible even
        # when they didn't change the outcome this tick.
        # TONIGHT'S CEILING IS THE LAST WORD (ceiling_in_force): applied here because every
        # path -- clamps, holds, the guardrail, the blind curve -- ends in a Decision, and
        # several of them warm after _apply_session_bounds (the comfort band's cool edge).
        cap = self.ceiling_in_force(state, intent)
        why_cap = "tonight's ceiling"
        if state is ControllerState.INDUCTION:
            cap, why_cap = self.induction_cap_f(), "the bedtime limit"
        if cap is not None and target_f > cap + 1e-9:
            prev = (self._recent_decisions[-1].target_temp_f
                    if self._recent_decisions else target_f)
            reason = f"{reason}; held at {why_cap} {cap:.1f}F (was {target_f:.1f}F)"
            target_f, level = cap, self.thermal.to_level(cap)
            action = self._action_for(prev, cap)
            self._last_target_f = cap
            self.thermal.note_override(cap, now=now)
        dq = data_quality or self.last_data_quality
        gr = guardrail or self.last_guardrail
        # NEVER UNKNOWN IN SESSION, on the early-return paths too (the no-heart-rate curve, the
        # data holds): every decision that reaches here has already been made, so the weak
        # stage is recorded (and accrued, once per tick) without touching it.
        try:
            if self._fill_weak_stage(frame, now, self.cfg):
                if (self._sleep_onset_time is not None and frame.presence is not False
                        and self._arch_last_ts != now):
                    self._accrue_architecture(now, frame.stage)
        except Exception:
            pass
        log_payload = {
            "stage": frame.stage.value if frame.stage is not None else None,
            "stage_confidence": frame.stage_confidence,
            # Where the sleep stage steering the controller came from this tick:
            #   "sensor"    => a real Pod/device sleep stage
            #   "model"     => the learned wearable stager (HR -> stage; PhysioNet-trained)
            #   "heuristic" => the interpretable HR/HRV/movement fallback
            "stage_source": self._stage_source if self._stage_estimated else "sensor",
            # The setpoint profile the thermal targets were computed from THIS tick, and the
            # onset detector's working state while onset is still pending. Both are the
            # questions the 2026-09-07 night could not answer from its own record: which neutral
            # every intent was anchored to, and why a 2-hour induction never qualified.
            "thermal_profile": self.thermal_profile_summary(),
            "onset": (self.onset_detector.status()
                      if (self._sleep_onset_time is None and self.sm.state in (
                          ControllerState.INDUCTION, ControllerState.CALIBRATION)) else None),
            # WHAT THE WEARABLE ACTUALLY FED THIS TICK. "Streaming" at the ingest end says nothing
            # about whether the controller consumed it: the dense series only reaches the stager
            # through the daemon's read_history hook, and the accelerometer only counts when its
            # units are "counts". Recording the inputs per tick is what lets a pipeline view say
            # "landed but unused" instead of "fine".
            "wearable_inputs": {
                "hr_history_n": len(frame.hr_history or []) if getattr(frame, "hr_history", None) else 0,
                "activity_history_n": (len(frame.activity_history or [])
                                       if getattr(frame, "activity_history", None) else 0),
                "activity_units": getattr(frame, "activity_units", None),
                # Beat intervals reaching the estimator. Without this the autonomic rescorer
                # (REM vs deep from RMSSD / LF-HF) could be starved and nothing would say so:
                # HR, HRV and movement all look healthy while it silently never runs.
                "rr_history_n": (len(frame.rr_history or [])
                                 if getattr(frame, "rr_history", None) else 0),
            },
            # The phone's sonar standing in for wrist movement (None while the wrist measures
            # it, or no sonar): a labelled, low-confidence staging input, never frame.movement.
            "sonar_movement": self._sonar_movement_payload(now),
            # How many estimated-stage flips the hysteresis has absorbed so far this session --
            # the churn stays measurable instead of being silently smoothed away.
            "stage_flips_suppressed": self._stage_hold_suppressed,
            # Ultradian trajectory: in_light / minutes_to_next_light / typical_deep_bout_min /
            # confidence, accumulated across the whole night (see wake_orch.observe_stage).
            "cycle": self.last_cycle_state or None,
            "heart_rate": frame.heart_rate,
            "hrv": frame.hrv,
            "respiratory_rate": frame.respiratory_rate,
            "respiratory_rate_conf": getattr(frame, "respiratory_rate_conf", None),
            "stage_autonomic": getattr(frame, "stage_autonomic", None),
            "respiratory_rate_source": getattr(frame, "respiratory_rate_source", None),
            "movement": frame.movement,
            "bed_temp_f": frame.bed_temp_f,
            "room_temp_f": frame.room_temp_f,
            "ambient_temp_f": ambient_temp_f,
            "composite_temp_f": self._round_opt(
                self.thermal.composite_temp(frame.bed_temp_f, ambient_temp_f)
            ),
            "effective_target_f": round(
                self.thermal.target_for(intent, objective, self.cfg.profile.hot_sleeper,
                                        self._last_target_f,
                                        getattr(self, "_settle_nudge_used", None)), 2
            ),
            "data_age_seconds": frame.data_age_seconds,
            "wake_signals": wake_signals,
            # Whether PRE-EMPTION was engaged on this tick, and what drove it. Without this the
            # only way to tell if awakening prevention actually fired was to re-run the night
            # through the controller offline and inspect `_preempt_cool` -- the `interventions`
            # ledger records a narrower class of correction, so a pre-emptive nudge that resolved
            # to a small or held command left no trace anywhere. "Did prevention run?" is the
            # single most important question this system has to answer about itself.
            "preemption": self.preemption_summary(),
            "steering": self.steering_summary(),
            "should_wake": self.should_wake,
            "wake_action": self.last_wake_action.to_dict() if self.last_wake_action else None,
            "minutes_in_bed": round(minutes_in_bed, 1),
            "data_quality": dq.to_dict() if dq is not None else None,
            "guardrail": gr.to_dict() if gr is not None else None,
            # Published every tick, not just when it fires: the interesting question is how
            # close the detector runs to its threshold on ordinary restless nights, and that is
            # unanswerable from events alone.
            "bed_exit": (self.last_bed_exit.to_dict()
                         if getattr(self, "last_bed_exit", None) is not None else None),
            "bed_entry_blocked": getattr(self, "last_bed_entry_block", None),
            "architecture_implausible": getattr(self, "last_architecture_implausible", None),
            "preempt_duty": {
                "duty": round(float(getattr(self, "last_preempt_duty", 0.0)), 3),
                "capped": bool(getattr(self, "last_preempt_duty_capped", False)),
                "maintenance_ticks": int(getattr(self, "_maint_ticks", 0)),
            },
            "hypnogram": (self.hypnogram.summary()
                          if getattr(self, "hypnogram", None) is not None else None),
            "stage_chain": self._safe_staging_summary(),
            "look_ahead": self.look_ahead.summary(),
        }
        return Decision(
            timestamp=now,
            state=state,
            objective=objective,
            thermal_intent=intent,
            target_temp_f=round(target_f, 2),
            target_level=level,
            action=action,
            reason=reason,
            confidence=round(confidence, 2),
            log_payload=log_payload,
        )
