"""Async dashboard control daemon for the REAL Eight Sleep Pod (or the offline simulator).

This is the live counterpart of the synchronous, simulator-only ``DashboardDaemon``. It is
client-agnostic: it drives either the real async ``EightSleepClient`` (pyEight) or the
``SimulatedLiveClient`` (offline testing), bridging the async device I/O to the sync
``ControlCycle``. It owns the device, applies the dashboard's command queue to it, and writes
the ``runtime_state`` snapshot the API/SSE reads — so the iPhone app controls and observes the
actual bed.

Safety: ``dry_run=True`` makes it read-only (decisions logged, **zero** device writes). The
controller's slew / variability / 55–110 °F clamps still bound every command, and Emergency
Stop (the ``stop`` command) hard-offs the side via ``turn_off_side()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import sys
import time
import json
from datetime import datetime, timedelta, timezone
from typing import Optional


#: If the event loop makes no progress for this long, every thread's stack is written to
#: stdout (.run\daemon.log, whose tail the health snapshot publishes). 2026-09-25 13:31 the daemon wedged
#: during startup right after the comfort-anchor log line and nothing said where; the watchdog
#: restarts a wedged loop, but only a stack says what to fix.
WEDGE_DUMP_S = 240


def _arm_wedge_dump(seconds: int = WEDGE_DUMP_S) -> None:
    try:
        import faulthandler
        faulthandler.cancel_dump_traceback_later()
        # stdout is daemon.log, whose tail every health snapshot publishes -- including one built
        # by an older build after a rollback, which does not publish daemon.err.
        sys.stdout.flush()
        faulthandler.dump_traceback_later(seconds, repeat=True, file=sys.stdout)
    except Exception:
        try:
            faulthandler.dump_traceback_later(seconds, repeat=True, file=sys.stderr)
        except Exception:
            pass


_arm_wedge_dump()     # covers start-up (profile loading runs before the loop)


def _write_daemon_heartbeat() -> None:
    """Touch .run/daemon.heartbeat so the watchdog can detect daemon liveness by a FILE it
    reads directly (mtime), instead of an unreliable process/command-line query that flaps in the
    scheduled-task context and spuriously restarts a healthy daemon."""
    try:
        db = os.environ.get("SLEEPCTL_DB", "")
        root = os.path.dirname(db) if db else os.getcwd()
        run = os.path.join(root, ".run")
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "daemon.heartbeat"), "w") as fh:
            fh.write(datetime.now().isoformat())
    except Exception:
        pass

from sleepctl.config import AppConfig
from sleepctl.controller.controller import SleepController
from sleepctl.controller.thermal_health import ThermalResponseMonitor
from sleepctl.diagnostics_blackbox import BlackBoxRecorder
from sleepctl.loop.cycle import ControlCycle
from sleepctl.precompensation import compute_precompensation
from sleepctl.loop.nightly import NightlyUpdater
from sleepctl.models import ContextRecord, ControllerState
from sleepctl.storage.backup import maybe_run_backup

import command_spec as cs
from app_hold import AppHoldMixin
from auto_limit import AutoLimitMixin
from bed_prep import BedPrepMixin
from off_owed import OffOwedMixin
from bed_rest import BedRestMixin
from app import bridge

TEMP_MIN_F, TEMP_MAX_F = cs.TEMP_MIN_F, cs.TEMP_MAX_F


def _classify_tick_error(exc: BaseException) -> tuple[str, str]:
    """(category, severity) for a tick exception: cloud-flavored errors (RequestError/504/
    timeout — the common transient Eight Sleep API hiccups) are downgraded to a 'cloud'/'warn'
    event; everything else is a plain 'error'/'error' event."""
    msg = repr(exc)
    if any(s in msg for s in ("RequestError", "504", "timeout", "Timeout")):
        return "cloud", "warn"
    return "error", "error"


# Cap on the rolling recent-tick-error window persisted into runtime_state.extra (see
# LiveDashboardDaemon._recent_errors) -- generous relative to health_monitor's 3-error
# "repeated_cloud_errors" threshold, just bounding memory/row size during a very long outage.
_MAX_RECENT_ERRORS = 20


def _parse_wake_dt(wake_time):
    """'HH:MM' -> the next datetime it occurs, or None if malformed (so a bad UI command degrades
    gracefully instead of crashing the command loop)."""
    try:
        hh, mm = (int(x) for x in str(wake_time).split(":"))
        if not (0 <= hh < 24 and 0 <= mm < 60):
            return None
        now = datetime.now()
        wake = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return wake + timedelta(days=1) if wake <= now else wake
    except Exception:
        return None


class LiveDashboardDaemon(AppHoldMixin, AutoLimitMixin, BedPrepMixin, BedRestMixin,
                          OffOwedMixin):
    @property
    def dry_run(self) -> bool:
        return self._dry_run

    @dry_run.setter
    def dry_run(self, value) -> None:
        """Dry-run is enforced twice: by every write call site here, and by the client itself,
        which refuses any write while ``read_only`` is set. The second makes a hand-over between
        two controllers (home PC and cloud) safe even if one write path forgets the first."""
        self._dry_run = bool(value)
        client = getattr(self, "client", None)
        if client is not None and hasattr(client, "read_only"):
            try:
                client.read_only = self._dry_run
            except Exception:
                pass

    def __init__(self, cfg: AppConfig, client, repo, dry_run: bool = False,
                 verbose: bool = True, weather=None, wearable=None) -> None:
        self.cfg = cfg
        self.client = client
        self.repo = repo
        self.dry_run = dry_run          # also makes the client read-only (see the property)
        self.verbose = verbose
        # Optional separate fast sensor (BLE strap / bedside radar). When present, its sub-minute
        # HR/movement is fused onto every Pod frame (zero device risk; controller unchanged).
        self.wearable = wearable
        self.shift_plan = None  # advisory cross-shift sleep plan, refreshed on the control tick
        self.trial_arm = None   # tonight's randomized controller-policy assignment (blinded)
        self._bed_temp_source = None  # which sensor supplied bed_temp_f, when not the Pod
        # Optional WeatherSource for environmental pre-compensation (None -> feature off,
        # keeps the simulator/test path network-free).
        self.weather = weather
        self.precomp = compute_precompensation(None, cfg)
        self._precomp_checked = 0.0
        # The bedroom temperature (Pod room sensor, else estimates) and the room bias it drives
        # (sleepctl.learning.room_comfort); the model is refit a few times a day.
        self.room: dict = {"f": None, "source": None, "age_min": None}
        self._room_model: Optional[dict] = None
        self._room_model_at: Optional[datetime] = None
        self._room_recorded_key: Optional[str] = None
        self._room_recorded_at: Optional[datetime] = None
        # The thermal strategy (sleepctl.learning.thermal_strategy): tonight's terms, the offset
        # they add to the controller's command on its way to the bed (eased in), the room's
        # recent readings (its trend), the pre-warm check and the bed-surface shadow loop.
        self._strategy_extra_f = 0.0
        self._strategy_applied_f = 0.0
        self._strategy_curve = (0.0, 0.0)
        self._strategy: dict = {}
        self._strategy_cache: dict = {}
        self._room_hist: list = []
        self._prewarm_lead_min = 0.0
        self._prewarm_early_ok_min = 0.0
        self._prewarm_state: dict = {}
        self._surface_loop = None
        self._surface_shadow: dict = {}
        self._steady = None
        self._hold_status: dict = {}
        self._hold_writes: list = []
        controller = SleepController(cfg, setpoints=repo.latest_setpoints())
        self.cycle = ControlCycle(cfg, repo, controller)
        self.nightly = NightlyUpdater(cfg, repo)
        # Confirms the bed is actually heating/cooling from the Hub's water-side device level
        # (not the cover-side bed temp, which can be an ambient artifact).
        self.thermal = ThermalResponseMonitor(cfg)
        self._thermal_state = "unknown"
        self.context = ContextRecord(date=datetime.now().date().isoformat())
        # control state (mirrors the simulator daemon)
        self.mode = "auto"
        self.paused = False
        self.power_on = True
        self.away = False
        self._away_heal_mono = 0.0  # throttle for the away self-heal read (see _heal_away)
        self.manual_target_f: Optional[float] = None
        self.last_target_f: Optional[float] = None
        self.wake = None
        self.session_mode = "night"
        self.nap_plan = None          # NapPlan.to_dict() (dashboard-facing) when a nap is active
        self._night_wake_before_nap = None  # the night's alarm while a nap borrows the deadline
        self.nap_deadline = None      # CURRENT operative deadline fed to required_wake_time
        # Time-anchoring bookkeeping for the active nap (see sleepctl.controller.nap): the actual
        # NapPlan object (kept internally so it can be re-planned once onset is known), when the
        # button was pressed (duration-nap fallback math), the immutable hard wake-by deadline
        # (wake-by requests only; None for a duration nap, whose deadline is onset-derived) and
        # whether the one-time re-plan-on-onset has already run this session.
        self._nap_plan_obj = None
        self.nap_start = None
        self.nap_hard_deadline = None
        self._nap_replanned = False
        # "Help me fall asleep" surfaced constraint when a wake deadline leaves little sleep
        # opportunity remaining (see ``_apply_induce_deadline_awareness``); None otherwise.
        self._induce_note = None
        # Which onset timestamp (if any) has already been logged to `events` this bed session --
        # see _maybe_log_onset. Keyed by the onset event's own timestamp rather than a bare bool
        # so a fresh onset after a reset (out of bed and back in) logs again.
        self._onset_logged_ts = None
        self._prev_state = ControllerState.IDLE
        self._saw_sleep = False
        self._consec_errors = 0
        # Rolling window of recent tick-error reprs, persisted into runtime_state.extra each tick
        # (see _snapshot) so app.services.evaluate_and_sync_health_alerts can see a sustained
        # cloud/device outage (e.g. daytime Eight Sleep API down) and push a critical alert via
        # health_monitor.evaluate_health's recent_errors path -- capped well above the 3-error
        # alert threshold so the count stays accurate for any realistic outage.
        self._recent_errors: list[str] = []
        self._last_decision = None  # reused by the fast telemetry tick between control ticks
        self.active_experiment = None  # tonight's applied n-of-1 arm, if any
        self.efficacy_arm = None  # tonight's standing efficacy-trial arm, if the trial is enabled
        self.efficacy_trial_arm = None  # tonight's randomized efficacy MICRO-trial arm, if any
        self.thermal_trial_arm = None   # tonight's n-of-1 thermal DOSE-RESPONSE arm, if any
        self._phone_fused = False  # was the phone sample fused on the last frame (presence-gated)
        self.hue_driver = None     # Philips Hue dawn-light driver (best-effort)
        self.plug_driver = None    # non-Hue Wi-Fi wake-therapy plug driver (best-effort)
        self._light_dose_until = None  # a bright-light dose in progress ("I'm awake" / manual)
        self._light_off_until = None   # "Light off" by hand holds against the wake orchestrator
        self._light_dose_why = None
        # True once the Pod has refused an alarm WRITE with 402/403 (the vibration alarm worked
        # on 2026-12-01; a refusal would mean the account lost alarm access).
        # Latched so we stop retrying a refusal no client can talk its way past, and so
        # the snapshot can say plainly that vibration is unavailable this night.
        self._alarm_write_denied = self._load_alarm_write_denied(repo)
        # The phone alarm (ntfy / Pushover): the run ringing now, if any. See _start_phone_alarm.
        self._phone_alarm = None
        self._phone_alarm_hold_idle = None   # a run that outlives the nap it ended (see below)
        self._phone_alarm_reported = set()
        self._restore_phone_alarm()
        self._our_levels = self._load_our_levels(repo)
        self._pending_wake = None  # captured wake conditions, flushed to wake_log at close-out
        self._wake_last_stage = None
        self._wake_base_window = cfg.tunables.wake_window_min  # learned per-user window base
        self._wake_thermal_f = cfg.tunables.wake_ramp_temp_f   # tonight's wake-ramp temperature
        self._onset_warm_f = cfg.tunables.onset_warm_nudge_f   # tonight's learned onset warmth
        self._onset_cold_settle_f = cfg.tunables.onset_cold_settle_temp_f  # tonight's cold opener
        self._warm_pulse_on = True     # tonight's A/B: run the brief warm pulse (user opted in)
        self._deepen_policy = None     # learned deepening-response policy (do-no-harm gate)
        self._precursor_profile = None  # learned personalized awakening-precursor trajectory
        self._last_history_ts = 0.0    # monotonic clock: throttles state_history writes
        self._last_applied_commands: list = []
        self.blackbox = BlackBoxRecorder(bridge.run_dir())   # crash pre-history ring buffer
        # Load the learned profiles onto the controller AFTER all the state above exists (the
        # attach path flushes the wake log + applies every per-phase learner). Doing this last
        # fixes a startup ordering bug where the whole load was silently skipped.
        self._attach_profiles(controller)

    # ------------------------------------------------------ onset / nap sessions
    def _ensure_night_targets(self, why: str = "session start") -> None:
        """Arm the in-night steerer with tonight's ideal architecture whenever a session runs
        without one.

        ``_apply_night_type`` plans the targets, and it only ever ran from the set-alarm
        handler. A night that starts on wearable bed entry with no alarm set -- every night on
        this account -- therefore ran with ``night_targets`` None, and ``_evaluate_steering``
        returned on its very first gate: 2026-09-18 recorded 1970/1970 ticks as "hold" with no
        reason, while the same physiology replayed with targets deepened on 156 ticks. A
        restart mid-night lost the targets the same way. Idempotent: never replaces targets the
        alarm handler already set."""
        try:
            ctrl = self.cycle.controller
            if getattr(ctrl, "night_targets", None) is not None:
                return
            from sleepctl.controller.sleep_plan import plan_night
            plan = plan_night(datetime.now(), self.context.required_wake_time,
                              self._watch_nights(14),
                              hint=getattr(self.context, "night_type", None) or "auto",
                              repo=self.repo)
            ctrl.set_night_targets(plan.targets, plan.est_sleep_min)
            self._apply_staging_trust()
            est = plan.est_sleep_min
            self._log(f"night targets planned at {why}: {plan.mode.value}, est sleep "
                      f"{est:.0f} min" if est else
                      f"night targets planned at {why}: {plan.mode.value}")
        except Exception as exc:
            self._skip("night-target planning", exc)

    def _start_induce(self) -> None:
        if not self._app_hold_active():     # a temperature you just set outlasts "Going to sleep"
            self._user_override = None
        self.session_mode = "induce"
        self.mode, self.power_on, self.paused, self.away = "auto", True, False, False
        self.nap_plan, self.nap_deadline = None, None
        self._nap_plan_obj, self.nap_start = None, None
        self.nap_hard_deadline, self._nap_replanned = None, False
        self._induce_note = None
        self._onset_logged_ts = None
        self._apply_induce_deadline_awareness()
        # Re-read the learned profiles so this morning's review (filed after the close-out
        # that last attached them) sets tonight's comfort anchor.
        self._attach_profiles(self.cycle.controller)
        self.cycle.controller.set_session("induce", keep_light=False)
        self._last_session_kind = "night"
        # _attach_profiles just re-set the setpoints, which overwrote any trial arm applied at
        # set_wake -- the arm stayed on record while the bed ran the control dose. Re-apply
        # (assignment is idempotent per night) so the dose on record is the dose delivered, and
        # nights started without an alarm get an arm at all.
        self._apply_efficacy_micro_trial()
        self._apply_thermal_dose_trial()
        self._apply_autopilot()
        self._ensure_night_targets("induce")
        self._persist_session()

    def _apply_induce_deadline_awareness(self) -> None:
        """'Help me fall asleep' must know how much sleep opportunity is actually left. If a wake
        deadline is set and the opportunity remaining RIGHT NOW (not whatever ``plan_night``
        computed back when the alarm was set — the user may have been awake a while since) is
        short, route tonight onto the EXISTING short-night/DAMAGE_CONTROL compression path
        (``InductionRoutine`` halves the warm-opener phase — see induction.py) so a slow,
        luxurious cascade doesn't eat the little time left. This reuses the same classification
        the controller already understands (``context.is_short_sleep_day`` ->
        ``NightObjective.DAMAGE_CONTROL``); it does not invent any new behaviour. Best-effort:
        never raises."""
        try:
            ctx = self.context
            wake = ctx.required_wake_time
            if wake is None:
                return
            remaining_min = (wake - datetime.now()).total_seconds() / 60.0
            if remaining_min <= 0:
                return
            from sleepctl.benchmarks import CONSTRAINED_OPPORTUNITY_MIN
            if remaining_min < CONSTRAINED_OPPORTUNITY_MIN:
                ctx.is_short_sleep_day = True
                self._induce_note = (
                    f"only ~{remaining_min / 60.0:.1f}h left before your wake time — "
                    "keeping the onset cascade short so it doesn't eat the time you have")
                self._log(f"induce: {self._induce_note}")
                self._emit_event(
                    "induction", "info", "induce_deadline_constrained", self._induce_note,
                    {"remaining_min": round(remaining_min, 1)})
        except Exception as exc:
            self._skip("induction deadline-awareness", exc)

    def _start_nap(self, duration_min=None, wake_time=None) -> None:
        from sleepctl.controller.nap import NapRequestKind, NapStrategy, fallback_deadline, nap_strategy
        if not self._app_hold_active():     # (a temperature you just set is kept)
            self._user_override = None
        now = datetime.now()
        if wake_time:
            hh, mm = (int(x) for x in str(wake_time).split(":"))
            hard_deadline = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if hard_deadline <= now:
                hard_deadline += timedelta(days=1)
            requested_window_min = max(5, int((hard_deadline - now).total_seconds() // 60))
            plan = nap_strategy(requested_window_min, now_hour=now.hour, cfg=self.cfg,
                                request_kind=NapRequestKind.WAKE_BY.value,
                                requested_window_min=requested_window_min)
            deadline = hard_deadline
        else:
            requested_window_min = max(1, int(duration_min or 20))
            plan = nap_strategy(requested_window_min, now_hour=now.hour, cfg=self.cfg,
                                request_kind=NapRequestKind.DURATION.value,
                                requested_window_min=requested_window_min)
            hard_deadline = None  # no externally-fixed wall for a pure duration nap
            # Anchor the wake to onset once it's known (see _maybe_replan_nap); until then this
            # fallback cap guards the "never actually falls asleep" case (see fallback_deadline).
            deadline = fallback_deadline(now, plan)
        ctrl_mode = "nap_power" if plan.strategy in (NapStrategy.POWER, NapStrategy.TRAP) \
            else "nap_cycle"
        self.session_mode = "nap"
        self.mode, self.power_on, self.paused, self.away = "auto", True, False, False
        self._nap_plan_obj = plan
        self.nap_plan = plan.to_dict()
        self.nap_deadline = deadline
        self.nap_start = now
        self.nap_hard_deadline = hard_deadline
        self._nap_replanned = False
        self._induce_note = None
        # The nap's deadline stands in for the night's alarm only while the nap runs.
        if getattr(self, "_night_wake_before_nap", None) is None and self.wake:
            self._night_wake_before_nap = self.context.required_wake_time
        self.context.required_wake_time = deadline
        self.cycle.controller.set_session(ctrl_mode, keep_light=plan.keep_light)
        self._last_session_kind = "nap"
        self._persist_session()

    def _maybe_replan_nap(self) -> None:
        """Once sleep onset is CONFIRMED (see ``SleepController.sleep_onset_time``), re-plan the
        active nap against the TRUE sleep window instead of the press-time estimate — the fix for
        the historical bug where a nap's deadline was anchored to button-press time (time in bed)
        rather than onset (time asleep). Runs once per nap session, right when onset first
        confirms. Best-effort: a failure here must never break the control loop; the fallback
        cap / hard wake-by deadline already set by ``_start_nap`` remains the safety backstop."""
        if self.session_mode != "nap" or self._nap_replanned or self._nap_plan_obj is None:
            return
        onset = self.cycle.controller.sleep_onset_time
        if onset is None:
            return
        try:
            from sleepctl.controller.nap import NapRequestKind, replan_on_onset
            deadline_for_replan = self.nap_hard_deadline or self.nap_deadline
            new_plan = replan_on_onset(self._nap_plan_obj, onset, deadline_for_replan, cfg=self.cfg)
            self._nap_plan_obj = new_plan
            self.nap_plan = new_plan.to_dict()
            self._nap_replanned = True
            planned_wake = onset + timedelta(minutes=new_plan.target_sleep_min)
            if new_plan.request_kind == NapRequestKind.WAKE_BY.value and self.nap_hard_deadline:
                # The hard wake-by wall is NEVER exceeded; a trap-zone "cap short" resolution
                # (see nap.py) brings the effective planned wake EARLIER than the wall the user
                # asked for -- min() enforces that (planned_wake is always <= the wall by
                # construction of replan_on_onset, so this is a no-op outside the trap case).
                self.nap_deadline = min(self.nap_hard_deadline, planned_wake)
            else:
                self.nap_deadline = planned_wake
            self.context.required_wake_time = self.nap_deadline
            self.cycle.controller.update_nap_keep_light(new_plan.keep_light)
            self._log(f"nap replanned on confirmed onset: {new_plan.headline} "
                      f"(realized_sleep_min={new_plan.realized_sleep_min}, "
                      f"deadline={self.nap_deadline.isoformat()})")
            self._emit_event("nap", "info", "nap_replanned", new_plan.headline, new_plan.to_dict())
            # Persist the new deadline: a restart restored the pre-replan one, 20 min later,
            # waking the napper out of the deep sleep the replan avoided (2026-12-04 break test).
            started = None
            try:
                row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                             (self._SESSION_KV_KEY,)).fetchone()
                started = (json.loads(row[0]) or {}).get("started") if row and row[0] else None
            except Exception:
                started = None
            self._persist_session(started=started)
        except Exception as exc:
            self._skip("nap replan", exc)

    def _maybe_log_onset(self) -> None:
        """Persist the confirmed SleepOnsetEvent -- WHICH signals actually fired, not just that
        onset happened -- the first time it appears each bed session.

        Before this, ``SleepOnsetDetector.evaluate()``'s result was kept on the controller as
        ``last_onset_event`` and then never read by anything: no log line, no DB row, nothing a
        later audit (or a person asking "did fall-asleep detection use the accelerometer last
        night") could query. The timestamp survived (into ``sleep_onset_latency_min`` via
        ``_bed_entry_time``), but the EVIDENCE -- which of stillness/hr_drop/hrv_rise/
        respiration_regular actually voted -- was computed live and discarded every single
        night. Runs alongside ``_maybe_replan_nap`` at both tick call sites."""
        try:
            event = self.cycle.controller.last_onset_event
            if event is None or event.timestamp == self._onset_logged_ts:
                return
            self._onset_logged_ts = event.timestamp
            self._log(f"sleep onset confirmed at {event.timestamp.isoformat()} "
                      f"(confidence={event.confidence:.2f}, signals={event.signals})")
            self._emit_event("sleep", "info", "onset_confirmed",
                             f"onset confirmed on {len(event.signals)} signal(s): "
                             f"{', '.join(event.signals)}",
                             {"timestamp": event.timestamp.isoformat(),
                              "confidence": event.confidence, "signals": event.signals,
                              "latency_min": event.latency_min})
        except Exception as exc:
            self._skip("onset event log", exc)

    def _end_session(self, reason: str = "session ended by user",
                     clear_alarm: bool = False, by_you: bool = True) -> None:
        """End the current session: the controller goes IDLE (not just relabelled) and stays
        there until the next explicit start.

        The NIGHT's alarm survives unless the user says they are up (``clear_alarm``, from
        "I'm awake"): ending a nap restores the alarm the nap temporarily replaced, and ending
        an induce session early (getting up for a while) leaves the morning alarm armed. It
        used to be wiped on every path, so a nap silently cancelled the next morning's wake."""
        was_nap = self.session_mode == "nap"
        self.session_mode = "night"
        self.nap_plan, self.nap_deadline = None, None
        self._nap_plan_obj, self.nap_start = None, None
        self.nap_hard_deadline, self._nap_replanned = None, False
        self._induce_note = None
        self._onset_logged_ts = None
        # A manual temperature or a phone override belonged to the session that just ended. A
        # temperature you set in the app is yours for its whole window: only you end it, not a
        # nap running out (``by_you`` False).
        self.mode = "auto"
        if by_you or not self._app_hold_active():
            self._user_override = None
            self._end_app_hold("the night was ended")
        if clear_alarm:
            self.wake = None
            self.context.required_wake_time = None
        elif was_nap:
            night = getattr(self, "_night_wake_before_nap", None)
            self.context.required_wake_time = (
                night if night is not None and night > datetime.now() else None)
            if self.context.required_wake_time is None:
                self.wake = None
        self._night_wake_before_nap = None
        try:
            # the daemon's clock (the one every decision uses), not the controller's default
            self.cycle.controller.end_bed_session(reason, now=datetime.now())
        except Exception as exc:
            self._skip("controller session end", exc)
            self.cycle.controller.set_session("night", keep_light=False)
        self._persist_session_clear()
        self._persist_wake()

    # ------------------------------------------------------------------ helpers
    def _log(self, msg: str) -> None:
        if not self.verbose:
            return
        # Belt-and-suspenders: main() forces UTF-8 stdout, but a log line must NEVER be able to
        # raise (a UnicodeEncodeError here previously killed the control loop AND its crash
        # handler, crash-looping the daemon). Fall back to an ASCII-safe render if anything goes
        # wrong, and swallow even that as a last resort.
        try:
            print(msg, flush=True)
        except Exception:
            try:
                print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
            except Exception:
                pass

    def _skip(self, subsystem: str, exc, note: str = "") -> None:
        """Record a SWALLOWED subsystem failure, then log it.

        The bare ``_log`` this replaces was invisible twice over: it no-ops entirely when
        ``verbose`` is off, and even when on it lands in daemon.log, which the watchdog overwrites
        on the next restart. A subsystem could therefore fail on every tick all night while /diag,
        the published health snapshot and the verdict all stayed green — the loop is fine, the
        feature just isn't running. ``sleepctl.degradation`` persists the tally so that shows up.
        See the ``degraded`` diagnostics check."""
        try:
            from sleepctl import degradation

            degradation.record(subsystem, exc, repo=self.repo)
        except Exception:
            pass
        self._log(f"{subsystem} skipped: {exc}" + (f" ({note})" if note else ""))

    def _emit_event(self, category: str, severity: str, code: str, message: str,
                    data: Optional[dict] = None) -> None:
        """Best-effort structured event log entry (see ``sleepctl.storage.repository.
        Repository.log_event``). Never allowed to break the control loop."""
        try:
            self.repo.log_event(category, severity, code, message, data)
        except Exception:
            pass

    @staticmethod
    def _clamp_temp(f) -> float:
        return cs.clamp_temp(f)

    def _learn_mode(self):
        """Tonight's night-mode for constraint-aware learning ('constrained'|'recovery'|'normal'),
        or None to pool across modes when the mode isn't set yet."""
        nt = (getattr(self.context, "night_type", None) or "").lower()
        return nt if nt in ("constrained", "recovery", "normal") else None

    def _scan_bed_faults(self) -> None:
        """Mark recent nights the bed did not do what it was told. Never raises."""
        try:
            from sleepctl.learning import bed_faults
            for nd in bed_faults.scan(self.repo.conn):
                self._log(f"night {nd}: {bed_faults.records(self.repo.conn).get(nd)} -- "
                          "left out of what the bed learns")
        except Exception as exc:
            self._skip("faulty nights scan", exc)

    # ------------------------------------------------- one experiment at a time
    def _night_experiment(self) -> dict:
        """Tonight's one varying experiment (learning.night_arbiter), chosen once per night."""
        try:
            from sleepctl import experiments as ex
            from sleepctl.learning import night_arbiter
            nd = self.cycle.night_date(datetime.now())
            rec = night_arbiter.decide(self.repo.conn, nd,
                                       not self._simple() and ex.hand_experiment_active(self.repo),
                                       self._experiment_candidates)
            self._arbitrated_night = nd
            if rec.pop("new", False):
                self._log(f"experiments: tonight only {rec['owner'] or 'nothing'} varies; held "
                          f"at their default: {', '.join(rec['held'])}")
            return rec
        except Exception as exc:
            self._skip("experiment arbiter", exc, note="nothing is varied tonight")
            return {}

    def _varies(self, name: str) -> bool:
        return self._night_experiment().get("owner") == name

    def _experiment_candidates(self) -> list:
        """What could actually vary the bed tonight."""
        if self._simple():
            return []
        t, cfg, conn = self.cfg.tunables, self.cfg, self.repo.conn
        out = ["deepening", "look_ahead", "wake_ramp"]

        def add(name, test) -> None:
            try:
                if test():
                    out.append(name)
            except Exception as exc:
                self._skip(f"experiment candidate {name}", exc)

        def overnight() -> bool:
            if self._autopilot_on():
                from sleepctl.learning import autopilot
                return autopilot.can_explore(conn, float(getattr(t, "late_phase_warm_f", 1.0)))
            row = conn.execute(
                "SELECT value FROM settings_kv WHERE key='thermal_trial'").fetchone()
            return bool(json.loads(row[0]) if row and row[0] not in (None, "")
                        else cfg.thermal_trial.enabled)

        def standing() -> bool:
            from sleepctl.eval.efficacy import get_efficacy_config
            return get_efficacy_config(self.repo)["enabled"]

        def auto() -> bool:
            from sleepctl.learning import auto_experiments
            return not self._autopilot_on() and auto_experiments.enabled()

        # the bedtime curve replaces the warm-opener cascade, so there is nothing to vary in it
        add("bedtime", lambda: not getattr(t, "bedtime_curve_enabled", False))
        add("overnight", overnight)
        add("efficacy", lambda: cfg.efficacy_trial.enabled)
        add("controller_trial", lambda: getattr(t, "controller_trial_enabled", False))
        add("efficacy_standing", standing)
        add("auto_program", auto)
        add("preempt_withhold", lambda: float(t.preempt_withhold_frac or 0) > 0)
        add("preempt_dose", lambda: len(t.preempt_dose_ladder_f or []) > 1)
        return out

    def _restore_preempt_gates(self) -> None:
        """Undo a sham or static night's disabled pre-emption on the long-lived controller."""
        ctl, t = self.cycle.controller, self.cfg.tunables
        for det, key in (("wake_risk_assessor", "wake_risk_preempt_threshold"),
                         ("precursor_detector", "precursor_preempt_threshold")):
            if getattr(ctl, det, None) is not None:
                getattr(ctl, det).preempt_threshold = getattr(t, key)

    def _refresh_hand_history(self, now) -> None:
        """Which way the hand has gone lately (learning.hand_changes), and, when the night has
        turned over with no session running, the new night's experiment."""
        try:
            nd = self.cycle.night_date(datetime.now())      # the arbiter's own clock
            if (getattr(self, "_arbitrated_night", None) not in (None, nd)
                    and not self._session_running()):
                self._attach_profiles(self.cycle.controller)
            mono = time.monotonic()
            if mono - getattr(self, "_hand_read", -1e9) < 300.0:
                return
            self._hand_read = mono
            from sleepctl.learning import hand_changes
            got = hand_changes.recent(self.repo.conn, now)
            ctl = self.cycle.controller
            ctl.recent_cooler_hand = got["recent_cooler"]
            ctl.running_hot = got["running_hot"]
        except Exception as exc:
            self._skip("hand history", exc)

    def _attach_profiles(self, controller: SleepController) -> None:
        self._scan_bed_faults()      # before anything below learns from those nights
        try:
            from sleepctl.learning.lead_time import build_lead_time_profile
            from sleepctl.learning.settle import learn_settle_nudge
            from sleepctl.ml.wake_profile import build_wake_profile
            controller.set_wake_profile(build_wake_profile(self.repo),
                                        lead_profile=build_lead_time_profile(self.repo))
            # Feed the in-bed self-test's measured ramp rates to the stall detector + wake warm-up
            # so both reason about YOUR bed's real cool/heat speed.
            cal = self.repo.get_thermal_calibration()
            if cal:
                thermal = getattr(self, "thermal", None)
                if thermal is not None:
                    thermal.set_measured_rates(cal.get("cool_levels_per_min"),
                                               cal.get("heat_levels_per_min"))
                controller.set_measured_thermal(cal.get("cool_lag_min"), cal.get("heat_lag_min"))
            # Reach-time (traverse) model: prefers the measured self-test rates and the continuous
            # thermal_samples dataset. Makes the onset cascade's warm-pulse phase long enough to be
            # felt (warming-from-cold is slow) and widens — never shortens — the wake warm-up runway.
            try:
                from sleepctl.controller.thermal_latency import ThermalLatencyModel
                controller.set_induction_latency(ThermalLatencyModel.from_repo(self.repo))
            except Exception as exc:
                self._skip("induction latency", exc)
            # In-bed resting-physiology baseline → arousal/wake-risk anchor.
            controller.set_resting_baseline(self.repo.get_resting_baseline())
            # Recover TONIGHT's bed entry across a restart. `_bed_entry_time` is process-local
            # and this box redeploys itself, so without this a mid-night restart re-anchors bed
            # entry to the restart moment -- which on 2026-08-27 reported all three onsets at
            # ~1 min latency against a real 36.3 min, and (worse) stripped `minutes_since_start`
            # from the stager, the feature whose loss collapses the hypnogram onto LIGHT.
            try:
                controller.restore_bed_entry(self._recover_bed_entry())
            except Exception as exc:
                self._skip("bed-entry recovery", exc)
            # Same reasoning, different clock: the abandoned-session timeout measures an hour
            # without physiology, and a restart used to reset that hour to zero. On a day of
            # frequent deploys it could therefore never elapse -- which is how 2026-08-25 held
            # WAKE_RECOVERY from 12:00 to 18:37 on 786 ticks with no heart rate at all.
            try:
                controller.restore_last_physio(self._recover_last_physio())
            except Exception as exc:
                self._skip("physiology-clock recovery", exc)
            # Personal comfort mapping → the controller's neutral is what YOU feel neutral, not the
            # device's water-scale default.
            # One-time, version-controlled correction of a band its own evidence refutes -- see
            # sleepctl.controller.comfort_correction. Runs BEFORE the profile is read so the
            # corrected band takes effect on this very session rather than the next one. It is
            # surgical (matches one specific superseded source), idempotent (the source changes
            # once applied) and self-cancelling (skipped the moment the stored band can reach
            # the measured best-sleep temperature), so a real comfort sweep always wins.
            try:
                from sleepctl.controller.comfort_correction import apply_comfort_correction
                corrected = apply_comfort_correction(self.repo)
                if corrected is not None:
                    self._log(f"comfort band corrected -> cool {corrected['cool_edge_f']}F / "
                              f"neutral {corrected['neutral_f']}F / "
                              f"warm {corrected['warm_edge_f']}F")
            except Exception as exc:
                self._skip("comfort-band correction", exc)
            comfort = self.repo.get_comfort_profile()
            sweep = dict(comfort) if isinstance(comfort, dict) else None
            if comfort and comfort.get("neutral_f") is not None:
                # The sweep's neutral was measured awake; the sleeper's mornings say where it
                # sits asleep. Re-anchor the whole band on that (bounded, logged, reversible
                # through the morning review) before anything below reads it.
                try:
                    from sleepctl.learning.comfort_feedback import comfort_anchor, shifted_profile
                    anchor = comfort_anchor(self.repo, self.cfg, float(comfort["neutral_f"]))
                    self._comfort_anchor = anchor
                    if abs(float(anchor["offset_f"])) > 1e-9:
                        comfort = shifted_profile(comfort, float(anchor["offset_f"]))
                        self._log(f"comfort anchor: measured {anchor['measured_neutral_f']}F "
                                  f"{float(anchor['offset_f']):+.1f}F -> neutral "
                                  f"{anchor['neutral_f']}F (re-anchor "
                                  f"{float(anchor['base_offset_f']):+.1f}, mornings "
                                  f"{float(anchor['feedback_f']):+.1f} over "
                                  f"{anchor['n_reviews']} reviews / {anchor['n_notes']} notes)")
                except Exception as exc:
                    self._skip("comfort anchor", exc)
                # set_measured_neutral (not a bare assignment) so the controller KNOWS this
                # neutral came from the user rather than the population default. Without that
                # flag the hot-sleeper cool bias is stacked on top of a neutral already measured
                # from a hot sleeper -- double-counting that resolved to 62.5 F on a night whose
                # own data showed 63-64 F waking them.
                controller.thermal.set_measured_neutral(float(comfort["neutral_f"]))
            # ...and then on what you have actually been CHOOSING in bed (Manual settings,
            # hands on the Pod), which outranks a summer sweep: the band is re-centred on it.
            # Warmer and cooler choices are learned alike, at most 4 F a night.
            # Works with or without a stored band. sleepctl/learning/comfort_revealed.py.
            try:
                from sleepctl.learning import comfort_revealed as cr
                rev = cr.revealed(self.repo.conn)
                model_n = (float(comfort["neutral_f"])
                           if comfort and comfort.get("neutral_f") is not None
                           else float(controller.thermal.profile.neutral_f))
                new_n, why = cr.blend(model_n, rev)
                # per-phase warmth measured from the neutral the bed will actually use
                self._comfort_revealed = {**(rev or {}), "model_neutral_f": model_n,
                                          "neutral_f": new_n, "why": why,
                                          "phase_extra_f": cr.phase_extra(
                                              (rev or {}).get("phase_f") or {}, new_n),
                                          "own_f": cr.own_phases(rev, new_n)}
                rev = self._comfort_revealed if rev else None
                own = (rev or {}).get("own_f") or {}
                controller.learned_bedtime_f = (new_n + own["early"] if "early" in own else None)
                if rev and (abs(new_n - model_n) > 1e-6 or own):
                    late = float((rev.get("phase_extra_f") or {}).get("late") or 0.0)
                    late = max(late, own.get("late", 0.0))
                    comfort = dict(comfort or {})
                    comfort["neutral_f"] = round(new_n, 2)
                    comfort["cool_edge_f"] = round(new_n + min(0.0, own.get("early", 0.0)) - 2.0, 2)
                    comfort["warm_edge_f"] = round(new_n + max(3.0, late + 0.5), 2)
                    # The band is now YOURS, whatever it started from: say so. (setdefault
                    # kept the sweep's "evidence_corrected_2026-08-28" on a band re-centred on
                    # 82 F, so every reader took your choice for the summer sweep.)
                    if comfort.get("source") and comfort.get("source") != "revealed_choices":
                        comfort["base_source"] = comfort.get("source")
                    comfort["source"] = "revealed_choices"
                    comfort["revealed"] = True
                    controller.thermal.set_measured_neutral(float(comfort["neutral_f"]))
                    self._log(f"comfort: neutral {model_n:.1f}F -> {new_n:.1f}F ({why}); "
                              f"band {comfort['cool_edge_f']}-{comfort['warm_edge_f']}F")
                    if own:
                        self._log("comfort: learned apart -- "
                                  + ", ".join(f"{'bedtime' if k == 'early' else 'morning'} "
                                              f"{new_n + v:.1f}F" for k, v in own.items()))
            except Exception as exc:
                self._comfort_revealed = None
                self._skip("revealed comfort", exc)
            # ATTACH the whole profile, not just the neutral. Without this
            # ``controller.comfort_profile`` stays None forever, and BOTH consumers of the
            # personal comfort BAND silently no-op: the guardrail's out-of-band check
            # (guardrail.py's documented reason (b)) and the hard comfort clamp in decide().
            # set_comfort_profile existed but was called from nowhere in production -- so the
            # cool/warm edges the comfort sweep exists to produce were being computed, stored,
            # and then ignored.
            controller.set_comfort_profile(comfort)
            # ...and PERSIST what was attached. Only the controller used to know it, so the
            # health check, the snapshot and the dashboard judged nights against the summer
            # sweep's 67-69.5 F band while the bed ran your own 80-85 F one -- and advised
            # "lower warm_edge_f" to a cold sleeper (2026-12-14). Recorded separately: the
            # sweep row stays the input the anchor and the blend start from.
            try:
                from sleepctl.learning import comfort_in_force
                comfort_in_force.record(self.repo.conn, comfort, base=sweep)
            except Exception as exc:
                self._skip("comfort band record", exc)
            controller.set_settle_nudge(learn_settle_nudge(self.repo, self.cfg))
            # Habitual wake (median of recent mornings) anchors the late-phase warmth on nights
            # with no alarm -- three of the last four. It never arms an alarm.
            try:
                import statistics as _st
                mins = []
                for n in self.repo.recent_nights(14):
                    w = getattr(n, "wake_time", None)
                    if w is not None and 3 <= w.hour < 13:
                        mins.append(w.hour * 60 + w.minute)
                controller.habitual_wake_min_of_day = (float(_st.median(mins))
                                                       if len(mins) >= 3 else None)
            except Exception as exc:
                self._skip("habitual wake", exc)
            # The body-clock model (Hannay 2019 via the sidecar; learning.circadian_model): its
            # natural wake -- next CBTmin + your own CBTmin-to-wake gap -- replaces the median
            # when it is fresh, so a schedule shift moves the no-alarm late phase with your
            # clock. The run itself is a few seconds of subprocess, on its own thread.
            try:
                from sleepctl.learning import circadian_model as _cm
                from app.db import get_repo as _gr

                def _open():
                    return _gr().conn
                _cm.refresh_in_background(_open, self.repo.recent_nights(21))
                nat = _cm.natural_wake_min_of_day(self.repo.conn)
                if nat is not None:
                    prev = controller.habitual_wake_min_of_day
                    controller.habitual_wake_min_of_day = nat
                    if prev is None or abs(prev - nat) >= 20:
                        self._log(f"body clock: natural wake {int(nat // 60):02d}:{int(nat % 60):02d} "
                                  f"from the circadian model (sleep-history median was "
                                  f"{'none' if prev is None else f'{int(prev // 60):02d}:{int(prev % 60):02d}'})")
            except Exception as exc:
                self._skip("circadian model", exc)
            # A travel plan's days at home move the wake by its schedule (learning.shift_plan).
            try:
                from sleepctl.learning import shift_plan as _sp
                planned = _sp.tonight_wake_min(self.repo.conn)
                if planned is not None:
                    controller.habitual_wake_min_of_day = planned
                    self._log(f"travel plan: tonight's natural wake {int(planned // 60):02d}:"
                              f"{int(planned % 60):02d} (shifting your clock before the trip)")
            except Exception as exc:
                self._skip("travel plan", exc)
            from sleepctl.benchmarks import sleep_debt_min
            from sleepctl.learning.recovery import watch_measured_nights
            controller.wake_debt_min = sleep_debt_min(
                watch_measured_nights(self.repo.conn, self.repo.recent_nights(14)))
            self._flush_wake_log()        # persist last night's wake conditions
            mode = self._learn_mode()     # constraint-aware: learn for tonight's night-type
            # Personalize the alarm to YOUR grogginess curve (window + lift bar), per night-type.
            from sleepctl.learning.wake_tuning import learn_wake_tuning, wake_tuning_records
            tuning = learn_wake_tuning(wake_tuning_records(self.repo),
                                       base_window=self.cfg.tunables.wake_window_min, mode=mode)
            controller.wake_orch.cfg.p_wake_liftable = tuning.p_wake_liftable
            self._wake_base_window = tuning.window_min
            # Personalized ONSET maneuver (warm nudge for fastest onset, per night-type) + explore.
            from sleepctl.learning.onset_tuning import (
                decide_warm_pulse, learn_cold_settle, learn_onset, next_cold_settle_f,
                next_onset_warm_f, onset_records)
            yday = datetime.now().timetuple().tm_yday
            ons = learn_onset(onset_records(self.repo),
                              base_f=self.cfg.tunables.onset_warm_nudge_f, mode=mode)
            # Only tonight's one experiment varies (learning.night_arbiter); else the best.
            vary_bed = self._varies("bedtime")
            self._onset_warm_f = (next_onset_warm_f(ons.onset_warm_f, yday) if vary_bed
                                  else ons.onset_warm_f)
            controller.set_onset_warm(self._onset_warm_f)
            # 3-phase onset opener: learn the really-cold depth (per night-type) + explore, and
            # A/B whether tonight runs the brief warm pulse (both arms keep getting sampled).
            cold = learn_cold_settle(onset_records(self.repo),
                                     base_f=self.cfg.tunables.onset_cold_settle_temp_f, mode=mode)
            self._onset_cold_settle_f = (next_cold_settle_f(cold.onset_cold_settle_f, yday)
                                         if vary_bed else cold.onset_cold_settle_f)
            controller.set_onset_cold_settle(self._onset_cold_settle_f)
            self._warm_pulse_on, _ = decide_warm_pulse(onset_records(self.repo), yday,
                                                       explore=vary_bed)
            if self._simple():
                # simple mode: a fixed warm start every night (recorded as what it is, so the
                # onset learner is not credited with an arm it never delivered)
                self._onset_warm_f = float(getattr(self.cfg.tunables,
                                                   "simple_bedtime_warm_f", 2.5))
                controller.set_onset_warm(self._onset_warm_f)
                self._warm_pulse_on = True
            controller.set_warm_pulse_arm(self._warm_pulse_on)
            # Deepening-response: gate tonight's deepen actuation on the learned do-no-harm policy
            # and the n-of-1 control schedule (does cooling actually deepen you, without waking you?).
            from sleepctl.learning.deepening import deepening_records, learn_deepening
            self._deepen_policy = learn_deepening(deepening_records(self.repo), mode=mode)
            # The control arm is a coin per episode on the nights this experiment owns, so both
            # arms come from the same nights (it used to be one whole night in four).
            controller.set_steer_policy(actuate=self._deepen_policy.enabled,
                                        per_moment=self._varies("deepening"))
            # Personalized awakening prediction: tune the precursor detector to the trajectory that
            # precedes YOUR awakenings (earlier, more accurate pre-emption).
            from sleepctl.learning.wake_causation import awakening_precursor_profile
            self._precursor_profile = awakening_precursor_profile(self.repo)
            controller.set_precursor_profile(self._precursor_profile)
            # Wake prevention: the warm dose each pre-empt episode draws (learned from the
            # acted episodes' outcomes), and this sleeper's recurring wake windows, which the
            # pre-empt now warms ahead of by the bed's reach time plus the skin lag. The report
            # was computed for the dashboard but never handed to the controller.
            try:
                from sleepctl.learning.prevention import dose_policy
                controller.preempt_withhold_on = self._varies("preempt_withhold")
                controller.preempt_dose_policy = dose_policy(
                    self.repo.conn, list(getattr(self.cfg.tunables, "preempt_dose_ladder_f",
                                                 [0.5, 1.0, 1.5]))) \
                    if self._varies("preempt_dose") else None
            except Exception as exc:
                self._skip("prevention dose policy", exc)
            try:
                from sleepctl.analysis.wake_patterns import wake_analysis_report
                controller.set_wake_window_report(
                    wake_analysis_report(self.repo, cfg=self.cfg).get("recurring_windows"))
            except Exception as exc:
                self._skip("recurring wake windows", exc)
            # Staging personalisation: wake threshold from declared awakenings, stage
            # transitions from this user's own nights (both learn-only until enough data).
            try:
                from sleepctl.controller.state_estimator import _get_stager
                from sleepctl.learning.wake_truth import wake_truth_profile
                from sleepctl.learning.hypnogram_priors import learn_transitions
                stager = _get_stager()
                if stager is not None:
                    self._wake_truth = wake_truth_profile(self.repo)
                    stager.set_wake_bias(self._wake_truth.get("bias", 1.0))
                    self._hmm_priors = learn_transitions(self.repo, stager.hmm or {})
                    if self._hmm_priors.get("personalized"):
                        stager.set_personal_hmm(self._hmm_priors["trans"], self._hmm_priors.get("prior"))
                    self._log(f"staging personalisation: wake x{self._wake_truth.get('bias', 1.0):.2f} "
                              f"({self._wake_truth.get('n', 0)} markers); hmm "
                              f"{'personal' if self._hmm_priors.get('personalized') else 'population'} "
                              f"({self._hmm_priors.get('n_nights', 0)} nights)")
            except Exception as exc:
                self._skip("staging personalisation", exc)
            # Personal architecture from the CONSENSUS nights (learning.personal_staging):
            # transitions + cycle length (switched on after enough nights, shrunk toward the
            # population) and the deep/REM share the live label-shift correction aims at. The
            # consensus matrix replaces the self-labelled blend above when it is in use (that
            # one learns from our own labels, a feedback loop). Counts only in the log.
            try:
                from sleepctl.controller.state_estimator import _get_stager
                from sleepctl.learning.personal_staging import refresh as _ps_refresh
                stager = _get_stager()
                prof = _ps_refresh(self.repo.conn, getattr(stager, "hmm", None) or None)
                controller.set_personal_staging(prof)
                if stager is not None and prof.get("in_use") == "personal":
                    stager.set_personal_hmm(prof["trans"], prof.get("prior"))
                self._log(f"staging transitions: {prof.get('in_use', 'population')} "
                          f"({prof.get('n_nights', 0)} consensus nights)")
            except Exception as exc:
                self._skip("personal staging profile", exc)
            # EEG-headband calibration (learning.eeg_calibration): fitted on imported scored
            # nights and stored enabled only when it beat the unadjusted stager on held-out
            # nights. Applied last, so its ground-truth transitions supersede the self-labelled
            # ones above. Its own guard: a bad profile must never cost the rest of start-up.
            try:
                from sleepctl.controller.state_estimator import _get_stager
                from sleepctl.learning.eeg_calibration import apply_stored_calibration
                applied = apply_stored_calibration(self.repo, _get_stager())
                if applied:
                    from sleepctl.learning.eeg_calibration import load_calibration
                    ref = (load_calibration(self.repo.conn) or {}).get("reference") or "EEG"
                    self._log(f"staging calibration ({ref} nights): {applied}")
            except Exception as exc:
                self._skip("EEG staging calibration", exc)
        except Exception as exc:
            self._skip("learned profile load", exc)
        # Apply tonight's active experiment arm on top of the learned setpoint (closes the
        # n-of-1 loop: the assigned arm now actually drives the controller).
        try:
            from dataclasses import replace

            from sleepctl.experiments import apply_experiment_arm
            from sleepctl.learning.thermal_wake import (
                learn_thermal_wake, next_wake_f, thermal_wake_records)
            base = self.repo.latest_setpoints() or self.cfg.default_setpoints()
            # Learn the per-person THERMAL wake maneuver (warm vs cool, magnitude) from grogginess,
            # with active exploration so the curve gets sampled. Sets tonight's wake-ramp temp.
            tw = learn_thermal_wake(thermal_wake_records(self.repo),
                                    base_f=self.cfg.tunables.wake_ramp_temp_f)
            self._wake_thermal_f = (next_wake_f(tw.wake_f, datetime.now().timetuple().tm_yday)
                                    if self._varies("wake_ramp") else tw.wake_f)
            base = replace(base, wake_ramp_f=self._wake_thermal_f)
            # The standing program (learning.auto_experiments): concludes / adopts / starts the
            # next "Auto:" experiment, judged on the Apple-measured recovery score. Never touches
            # an experiment started by hand.
            owner = None if self._simple() else self._night_experiment().get("owner")
            if owner not in ("auto_program", "user_experiment"):
                # simple mode, or another experiment has tonight: no arm on the bed
                prof, arm = base, None
            else:
                try:
                    from sleepctl.learning.auto_experiments import labels_actionable
                    from sleepctl.learning.auto_experiments import tick as _auto_tick
                    auto = (_auto_tick(self.repo, labels_actionable(self.repo, self.cfg),
                                       superseded=self._autopilot_on())
                            if owner == "auto_program" else {"action": "waiting"})
                    if auto.get("action") not in ("off", "waiting", "running"):
                        self._log(f"experiment program: {auto}")
                except Exception as exc:
                    self._skip("experiment program", exc)
                # the NIGHT's date (noon cutoff), as outcomes are keyed: the calendar date
                # re-armed the bed differently after a 01:00 restart (2026-12-04 break test)
                prof, arm = apply_experiment_arm(
                    self.repo, self.cycle.night_date(datetime.now()), base)
            controller.set_setpoints(prof)
            self.active_experiment = arm
            if arm and arm.get("applied"):
                self._log(f"experiment '{arm.get('name')}' arm {arm.get('arm')} applied tonight")
        except Exception as exc:
            self._log(f"experiment-arm apply skipped: {exc}")
        # Standing "does the controller help?" efficacy trial (opt-in, default OFF): assign
        # tonight CONTROLLED vs a do-no-harm HELD baseline and, on a HELD night, force a neutral
        # setpoint + disable experimental steering/preemption via EXISTING controller setters.
        # Applied AFTER the n-of-1 experiment arm above so a HELD night always wins (the stricter,
        # do-no-harm baseline) if the two features are ever enabled at once.
        try:
            from sleepctl.eval.efficacy import apply_efficacy_arm
            base_eff = controller.thermal.profile
            eff_prof, eff_info = base_eff, None
            if self._varies("efficacy_standing"):
                eff_prof, eff_info = apply_efficacy_arm(
                    self.repo, self.cfg, controller,
                    self.cycle.night_date(datetime.now()), base_eff)
            controller.set_setpoints(eff_prof)
            self.efficacy_arm = eff_info
            if eff_info:
                self._log(f"efficacy trial: tonight is {eff_info['arm']}")
        except Exception as exc:
            self._log(f"efficacy-trial apply skipped: {exc}")
        # What the night just ended says about the live stages and the look-ahead, and whether
        # this night is the look-ahead's to vary. It used to be read once per process: a move
        # judged "off" went on acting, and one night's coin went on being tossed.
        self._apply_staging_trust()

    def _apply_staging_trust(self) -> None:
        """Open or close tonight's trust gate for acting on stage labels (the deepen maneuver),
        from the last morning comparison with Apple / Eight Sleep. Closed on any error."""
        ctrl = self.cycle.controller
        try:
            from sleepctl.learning.wearable_consensus import staging_trust
            gate = staging_trust(self.repo.conn)
        except Exception as exc:
            gate = {"trusted": False, "reason": f"trust check failed: {exc!r}"[:160]}
        changed = bool(gate.get("trusted")) != bool(getattr(ctrl, "labels_trusted", False))
        ctrl.labels_trusted = bool(gate.get("trusted"))
        ctrl.labels_trust_reason = gate.get("reason")
        try:    # ...the same question by question, and what the look-ahead may do tonight
            from sleepctl.learning import steer_skill
            pol = steer_skill.policy(self.repo)
            ctrl.set_look_ahead(pol, randomise=self._varies("look_ahead"))
            said = ", ".join(f"{m} {v['status']}" for m, v in pol["moves"].items())
            if said != getattr(self, "_look_ahead_said", None):
                self._look_ahead_said = said
                self._log(f"look-ahead: {said}; trust " + ", ".join(
                    f"{q} {v['trusted']}" for q, v in pol["trust"].items()))
        except Exception as exc:
            ctrl.set_look_ahead(None)
            self._skip("look-ahead policy", exc)
        if changed or getattr(self, "_trust_logged", None) is None:
            self._trust_logged = True
            self._log(f"staging trust gate {'OPEN' if ctrl.labels_trusted else 'closed'}: "
                      f"{gate.get('reason')}")
        # ...and whether the Pod's late label still overrides the live estimator (measured
        # head to head each morning; learning.live_sources). Unchanged on any error.
        try:
            from sleepctl.learning.live_sources import demote_pod_label
            pol = demote_pod_label(self.repo.conn)
            was = bool(getattr(ctrl, "pod_label_demoted", False))
            ctrl.pod_label_demoted = bool(pol.get("demote"))
            ctrl.pod_label_reason = pol.get("reason")
            if was != ctrl.pod_label_demoted or getattr(self, "_pod_order_logged", None) is None:
                self._pod_order_logged = True
                self._log("live stage order: "
                          + ("the estimator leads" if ctrl.pod_label_demoted
                             else "the Pod's label leads") + f" -- {pol.get('reason')}")
        except Exception as exc:
            self._skip("live stage order", exc)
        try:    # the motion wake override as last night's replay left it (shipped: on at 5)
            from sleepctl.learning import motion_wake_tuning as mwt
            mwt.apply(ctrl.cfg.tunables, mwt.setting(self.repo.conn))
        except Exception as exc:
            self._skip("motion wake setting", exc)

    def _apply_night_type(self, hint: str) -> None:
        try:
            from sleepctl.benchmarks import NightMode
            from sleepctl.controller.sleep_plan import plan_night
            plan = plan_night(datetime.now(), self.context.required_wake_time,
                              self._watch_nights(14), hint=hint, repo=self.repo)
            self.context.night_type = plan.mode.value
            self.context.is_short_sleep_day = plan.mode == NightMode.CONSTRAINED
            self.context.sleep_opportunity_min = plan.sleep_opportunity_min
            # Hand tonight's PERSONALIZED ideal architecture to the in-night steerer.
            self.cycle.controller.set_night_targets(plan.targets, plan.est_sleep_min)
            self._apply_staging_trust()
        except Exception as exc:
            self._skip("night-type planning", exc)
        # Randomized CONTROLLER-POLICY arm for tonight. Applied here because the trial
        # stratifies on the night TYPE that plan_night has just determined. Idempotent, so a
        # mid-night restart cannot re-roll the arm.
        try:
            from sleepctl.eval.trial_apply import apply_trial_arm
            if self._varies("controller_trial"):
                self.trial_arm = apply_trial_arm(
                    self.repo, self.cfg, self.cycle.controller,
                    self.cycle.night_date(datetime.now()), self.context.night_type)
            else:
                self.trial_arm = None
                self._restore_preempt_gates()
                self.cycle.controller.trial_stabilizer_enabled = False
            if self.trial_arm:
                # Deliberately NOT logged with the policy name: the daemon log is visible to the
                # user and printing the arm would defeat the blinding the trial exists to protect.
                self._log(f"controller trial: assigned (block {self.trial_arm['block_id']})")
        except Exception as exc:
            self._skip("controller-trial arm", exc)
        # Night TYPE is only known now (plan_night just classified it) -- the randomized efficacy
        # micro-trial's eligibility gate needs that, so it's applied here, not at daemon start-up.
        self._apply_efficacy_micro_trial()
        self._apply_thermal_dose_trial()
        self._apply_curve_latency()
        self._apply_autopilot()

    def _apply_curve_latency(self) -> None:
        """Your usual time to fall asleep, for a night with no live heart rate (the controller
        then assumes onset this long after you get into bed: SleepController._curve_tick).
        From the mornings' measured nights (Apple's onset where it has one), bounded 5-45 min."""
        try:
            from sleepctl.controller.sleep_plan import median_onset_latency
            self.cycle.controller.assumed_onset_latency_min = round(
                median_onset_latency(self._watch_nights(14), default_min=20.0), 1)
        except Exception as exc:
            self._skip("curve onset latency", exc)

    def _autopilot_on(self) -> bool:
        try:
            from sleepctl.learning import autopilot
            return autopilot.enabled(self.repo.conn)
        except Exception:
            return False

    def _apply_autopilot(self) -> None:
        """Autopilot (learning.autopilot): tonight's per-phase offsets from the personal neutral,
        learned from each night's awakenings and manual changes. One plan per night: a restart
        reuses it instead of re-drawing."""
        ctl = self.cycle.controller
        # Simple mode: no time-of-night curve (and so no night scored as a plan that never ran).
        if not self._autopilot_on() or self._simple():
            ctl.autopilot_offsets = None
            self.autopilot_plan = None
            return
        try:
            from sleepctl.learning import autopilot
            nd = self.cycle.night_date(datetime.now())
            owner = self._night_experiment().get("owner")
            cur = autopilot._kv_get(self.repo.conn, autopilot.KV_PLAN, {}) or {}
            phase = cur.get("explore_phase")
            if cur.get("night_date") == nd and phase and owner != "overnight":
                # planned before another experiment took the night: back to the best offset
                cur["offsets"][phase] = cur["best"][phase]
                cur.update(explore_phase=None,
                           why="no exploring tonight (another experiment has tonight)")
                autopilot._kv_set(self.repo.conn, autopilot.KV_PLAN, cur)
                autopilot.record_plan_history(self.repo.conn, cur)
            if cur.get("night_date") != nd:
                late = float(getattr(self.cfg.tunables, "late_phase_warm_f", 1.0) or 0.0)
                sham = (self.efficacy_trial_arm or {}).get("arm") == "sham"
                room_f = (getattr(self, "room", None) or {}).get("f")
                cur = autopilot.plan(self.repo.conn, nd,
                                     room_temp_f=room_f if room_f is not None
                                     else self.context.room_temp_est_f,
                                     night_type=self.context.night_type, sham=sham,
                                     late_warm_f=late, explore=owner == "overnight")
                # Your experiment's arm (learning.experiments): written INTO tonight's plan so
                # the autopilot scores what was delivered.
                try:
                    from sleepctl.experiments import phase_offsets_for_tonight, tonight_params
                    arm = (tonight_params(self.repo, nd)
                           if owner in ("user_experiment", "auto_program") else None)
                    new = phase_offsets_for_tonight(arm, cur.get("offsets"))
                    if new is not None:
                        cur["offsets"] = new
                        cur["experiment"] = {"exp_id": arm["exp_id"], "arm": arm["arm"]}
                        autopilot._kv_set(self.repo.conn, autopilot.KV_PLAN, cur)
                        self._log(f"experiment: tonight is arm {arm['arm']} ({arm['label']})")
                except Exception as exc:
                    self._skip("experiment arm", exc)
                autopilot.record_plan_history(self.repo.conn, cur)
                self._log(f"autopilot: tonight {cur['offsets']} ({cur['why']})")
            offsets = dict(cur.get("offsets") or {}) or None
            # Your own warmer choices in a phase (comfort_revealed) are a floor under
            # Autopilot's offset there: it may explore warmer, never colder than you chose.
            extra = ((getattr(self, "_comfort_revealed", None) or {}).get("phase_extra_f")
                     or {})
            # ...and a phase learned on its own (bedtime, morning) is where Autopilot starts
            # from: its offset is on top of it, warmer or cooler alike.
            own = (getattr(self, "_comfort_revealed", None) or {}).get("own_f") or {}
            if offsets is not None:
                for ph, ex in extra.items():
                    if ph in offsets and ex is not None and ph not in own:
                        offsets[ph] = max(float(offsets[ph]), float(ex))
                for ph, ex in own.items():
                    if ph in offsets:
                        offsets[ph] = round(float(offsets[ph]) + float(ex), 2)
            ctl.autopilot_offsets = offsets
            self.autopilot_plan = cur
        except Exception as exc:
            ctl.autopilot_offsets = None
            self._skip("autopilot", exc, note="the fixed schedule runs tonight")

    def _apply_thermal_dose_trial(self) -> None:
        """n-of-1 thermal DOSE-RESPONSE trial: randomize tonight's maintenance temperature OFFSET
        across a comfort-clamped ladder, so we can measure THIS user's personal response curve
        (primary outcome: wake events) instead of shipping population defaults. Off unless
        ``cfg.thermal_trial.enabled`` -- it changes what the bed does overnight, so it is opt-in.

        Applied AFTER the efficacy micro-trial, and DELIBERATELY SKIPPED on a sham night: a sham
        night is defined as a neutral do-no-harm hold, so layering an experimental offset on top
        would both corrupt that arm and confound the two experiments with each other. Same for a
        HELD night from the older standing trial. When we skip, we say so, so the audit trail
        shows why a night carries no thermal arm."""
        if self._simple():
            self.thermal_trial_arm = None       # simple mode: no trials move the bed
            return
        try:
            trial_cfg = getattr(self.cfg, "thermal_trial", None)
            if trial_cfg is None:
                return
            # The dashboard can stop the trial without a deploy: an experiment that changes what
            # the bed does overnight must be revocable from the phone at 2am, not only by a push.
            enabled = bool(getattr(trial_cfg, "enabled", False))
            try:
                row = self.repo.conn.execute(
                    "SELECT value FROM settings_kv WHERE key='thermal_trial'").fetchone()
                if row and row[0] not in (None, ""):
                    enabled = bool(json.loads(row[0]))
            except Exception:
                pass
            if not enabled:
                return
            if self._autopilot_on():
                # Autopilot owns the offsets now (it learns per phase, and adopts what works);
                # the whole-night trial's recorded nights seed it.
                self.thermal_trial_arm = None
                return
            # Never stack this on top of another experiment's arm (validity + do-no-harm).
            eff = (self.efficacy_trial_arm or {}).get("arm")
            if eff == "sham":
                self._log("thermal dose-trial: skipped (efficacy micro-trial assigned SHAM tonight)")
                return

            if not self._varies("overnight"):
                self.thermal_trial_arm = None
                self._log("thermal dose-trial: held (another experiment has tonight)")
                return
            from sleepctl.ml.thermal_trial import apply_trial_arm
            base = self.cycle.controller.thermal.profile
            context = {"night_type": self.context.night_type, "session_mode": self.session_mode,
                       "started_hour": self._session_started_hour()}
            # Keyed by NIGHT (noon cutoff), the date its outcome is recorded under at
            # close-out. The calendar date filed a post-midnight start under the next day.
            prof, info = apply_trial_arm(
                self.repo, self.cfg, self.cycle.night_date(datetime.now()), context, base)
            # The dose trial shifts neutral on purpose; every other caller keeps the measured one.
            self.cycle.controller.set_setpoints(prof, keep_measured_neutral=False)
            self.thermal_trial_arm = info
            self._log(f"thermal dose-trial: offset {info.get('offset_f'):+.2f}F "
                      f"(eligible={info.get('eligible')})")
        except Exception as exc:
            self._skip("thermal dose-trial apply", exc)

    def _apply_efficacy_micro_trial(self) -> None:
        """Randomized efficacy MICRO-trial (on by default, conservative): assign 'active' vs
        'sham' -- eligibility-gated so short/recovery/nap nights ALWAYS run active -- and on a
        sham night force a neutral hold via the EXISTING controller setters (do-no-harm, same
        pattern as the standing trial in ``_attach_profiles``). Applied AFTER the standing trial
        so a HELD night from that (older, coarser) system still wins if both are ever enabled at
        once; a SHAM night here is equally conservative either way."""
        if self._simple():
            self.efficacy_trial_arm = None      # simple mode: no trials
            return
        try:
            if not self._varies("efficacy"):
                self.efficacy_trial_arm = None
                self._restore_preempt_gates()
                return
            from sleepctl.ml.efficacy_trial import apply_trial_arm
            base = self.cycle.controller.thermal.profile
            context = {"night_type": self.context.night_type, "session_mode": self.session_mode,
                       "started_hour": self._session_started_hour()}
            prof, info = apply_trial_arm(
                self.repo, self.cfg, self.cycle.controller,
                self.cycle.night_date(datetime.now()), context, base)
            self.cycle.controller.set_setpoints(prof)
            self.efficacy_trial_arm = info
            self._log(f"efficacy micro-trial: tonight is {info['arm']} "
                     f"(eligible={info['eligible']})")
        except Exception as exc:
            self._log(f"efficacy micro-trial apply skipped: {exc}")

    # ------------------------------------------------------------------ device
    @property
    def _delivery(self):
        """Whether the bed took the last temperature (sleepctl.controller.bed_delivery)."""
        d = self.__dict__.get("_bed_delivery")
        if d is None:
            from sleepctl.controller.bed_delivery import BedDelivery
            d = self.__dict__["_bed_delivery"] = BedDelivery()
        return d

    @staticmethod
    def _side_is_off(status: dict):
        """True / False / None (unknown): is our side of the bed switched off?"""
        if (status.get("external_schedule") or {}).get("activity") == "off":
            return True
        on = status.get("side_on")
        return (not on) if isinstance(on, bool) else None

    async def _check_delivery(self, frame) -> None:
        """Each tick: did the bed take what we last sent? Send it again if not, and say so when
        it keeps not taking it. Also notices the account moving to another side of the bed."""
        try:
            now = datetime.now()
            st = self._safe_device_status()
            self._note_bed_side(st, now)
            off = self._side_is_off(st)
            target = getattr(frame, "target_level", None) if frame is not None else None
            dv = self._delivery
            if (self.dry_run or not self.power_on or self.paused or self.away
                    or (getattr(self, "comfort", None) is not None and not self.comfort.done)):
                dv.clear()
                dv.see(target, off, now)
                self._bed_side = st.get("side")
                return
            ours = bool(self.mode == "manual" or self._session_running()
                        or self._user_override_active(self.client.now())
                        or self._pre_bed_window(self.client.now()))
            side, prev = st.get("side"), getattr(self, "_bed_side", None)
            self._bed_side = side
            moved = bool(prev and side and side != prev)
            what = dv.see(target, off, now)
            if moved:
                self._note_side_moved(prev, side, st.get("assigned_side"), ours, now)
                what = dv.see(target, off, now)
            if not ours:
                dv.clear()               # by day the bed is the user's: nothing is chased
                return
            if st.get("online") is False or st.get("priming"):
                return                   # those have their own alerts; nothing would be taken
            if what == "retry" and self._app_hold_active():
                return                   # your temperature: _defend_app_hold sends it
            if what in ("retry", "failed"):
                level = int(dv.level)
                reads = "off" if off else target
                if what == "failed":
                    self._log(f"WARNING: the bed has not taken {level} after {dv.retries} "
                              f"repeats (it reads {reads}, side {side}) -- trying every 10 min")
                    self._emit_event("device", "warn", "bed_not_following",
                                     f"the bed is not taking its temperature ({level}; reads "
                                     f"{reads})", dv.summary())
                    if self._session_running():
                        from sleepctl.learning import bed_faults
                        bed_faults.note(self.repo.conn, self.cycle.night_date(now),
                                        "the bed did not take its temperatures")
                    return
                self._log(f"the bed has not taken {level} yet (it reads {reads}) -- "
                          f"sending it again ({dv.retries + 1})")
                await self._set_level(level, retry=True)
            elif what == "recovered":
                self._log(f"the bed is following again ({dv.level})")
                self._emit_event("device", "info", "bed_following_again",
                                 "the bed is taking its temperatures again", dv.summary())
        except Exception as exc:
            self._skip("bed delivery check", exc)

    def _note_bed_side(self, st: dict, now) -> None:
        """Heating and cooling speeds are learned from one side's readings only."""
        side = st.get("side")
        if (side not in ("left", "right") or not st.get("assigned_side")
                or side == getattr(self, "_noted_bed_side", None)):
            return
        try:
            from sleepctl.controller.thermal_latency import note_side
            note_side(self.repo.conn, side, now)
            self._noted_bed_side = side
        except Exception as exc:
            self._skip("bed side record", exc)

    def _note_side_moved(self, prev, side, assigned, ours: bool, now) -> None:
        """The account moved to another side of the bed. What that side reads is nobody's
        instruction: an "off" hold taken from the old side ends, and ours is sent again."""
        self._log(f"Eight Sleep: this account moved from the {prev} side to the {side} side "
                  f"(assigned: {assigned}); reading and steering the {side} side now")
        self._emit_event("device", "info", "pod_side_moved",
                         f"now steering the {side} side of the bed", {"from": prev, "to": side,
                                                                      "assigned": assigned})
        uo = getattr(self, "_user_override", None)
        if uo and uo.get("side_off"):
            self._user_override = None
            self._last_commanded_level = int(uo["prior_level"])
            self._last_command_at = now
        self._guard_streak = 0
        if ours:
            self._delivery.resync(getattr(self, "_last_commanded_level", None), now)

    # ------------------------------------------------------------- the other side
    def _apply_sleep_side(self) -> None:
        """The side you sleep on (a setting): read while the account holds both sides."""
        if not hasattr(self.client, "sleep_side"):
            return
        from sleepctl.controller import split_sides
        self.client.sleep_side = split_sides.sleep_side(self.repo.conn)

    def _note_shared_night(self, st: dict, now: datetime) -> None:
        """Somebody else's side on while you sleep: the night is left out of what the stager
        learns from (learning.shared_nights). Written every ten minutes."""
        try:
            mono = time.monotonic()
            on = bool(st.get("separate") and st.get("on") is True and self._session_running())
            last, self._shared_mono = getattr(self, "_shared_mono", None), (mono if on else None)
            if on and last is not None and mono - last <= 300.0:
                self._shared_s = getattr(self, "_shared_s", 0.0) + mono - last
            if getattr(self, "_shared_s", 0.0) >= 600.0:
                from sleepctl.learning.shared_nights import note_side
                note_side(self.repo.conn, self.cycle.night_date(now), self._shared_s / 60.0)
                self._shared_s = 0.0
        except Exception as exc:
            self._skip("shared night", exc)

    async def _stop_other_side(self) -> bool:
        """EMERGENCY STOP covers a side this controller is driving too, even in dry-run. False:
        that write failed (off_owed.py tries again)."""
        from sleepctl.controller import split_sides
        try:
            cfg = split_sides.load(self.repo.conn)
            if cfg["mode"] is None or not hasattr(self.client, "turn_off_other_side"):
                return True
            split_sides.save(self.repo.conn, {**cfg, "on": False, "mode": "split"})
            if self.client.other_side_status().get("separate"):
                await self.client.turn_off_other_side()
                self._log("EMERGENCY STOP: the other side turned off")
            return True
        except Exception as exc:
            self._log(f"EMERGENCY STOP other side failed: {exc}")
            return False

    async def _split_tick(self) -> None:
        """Hold the other side at its own temperature (or at yours, once the split is switched
        off). Never writes it if the split was never used, or while nobody else is on it."""
        from sleepctl.controller import split_sides
        from sleepctl.controller.calibration import level_to_fahrenheit
        if not hasattr(self.client, "other_side_status"):
            return
        now = datetime.now()
        try:
            cfg = split_sides.load(self.repo.conn)
            st = self.client.other_side_status()
            mine = self._safe_device_status()
            self._note_shared_night(st, now)
            sp = self.__dict__.setdefault("_other_side", split_sides.OtherSide())
            target = st.get("target_level")
            is_off = (not st["on"]) if isinstance(st.get("on"), bool) else None
            if cfg["mode"] == "match":
                off = self._side_is_off(mine) is True or not self.power_on
                want = None if off else mine.get("device_target_level")
                sig = ("match", want)
            else:
                want = (int(self.cycle.controller.thermal.to_level(cs.clamp_temp(cfg["temp_f"])))
                        if split_sides.wanted_on(cfg, now) else None)
                sig = ("split", want, cfg["set_at"])
            shown = isinstance(target, (int, float)) and not is_off
            self._split_out = out = {
                "reading_side": mine.get("side"), "assigned_side": mine.get("assigned_side"),
                "other_side": st.get("side"), "separate": bool(st.get("separate")),
                "on": want is not None, "detail": None, "state": "unused",
                "bed_target_f": round(float(level_to_fahrenheit(int(target))), 1) if shown
                else None}
            if cfg["mode"] is None:
                return
            if not st.get("separate") or self.dry_run:
                out["state"] = "read_only" if st.get("separate") else "needs_person"
                sp.forget()
                return
            dur = int(getattr(self.cfg.tunables, "pod_write_duration_s", 7200) or 7200)
            if sp.sig is None:              # just started, or the profile was gone for a moment
                sp.restore(sig, split_sides.load_by_hand(self.repo.conn))
            was = sp.by_hand
            send = sp.step(sig, want, target, is_off, now, keepalive_s=dur / 2.0)
            if sp.by_hand != was:
                split_sides.save_by_hand(self.repo.conn, sp.by_hand_record())
            if send:
                try:
                    first = sp.tries == 0
                    sp.sent(now)
                    if want is None:
                        await self.client.turn_off_other_side()
                    else:
                        await self.client.set_other_side_level(want, dur)
                    if first:
                        self._log(f"other side ({st.get('side')}): "
                                  f"{'off' if want is None else want}"
                                  f"{' (matching yours)' if cfg['mode'] == 'match' else ''}")
                except Exception as exc:
                    sp.failed(exc, now)
                    self._log(f"other side: write failed ({str(exc)[:160]})")
            out["state"], out["detail"] = sp.state, sp.detail
        except Exception as exc:
            self._skip("other side", exc)

    async def _set_level(self, level: int, retry: bool = False) -> None:
        level = self._limit_level(level)        # Auto's warm limit (auto_limit.py)
        if not self.dry_run:
            # Recorded BEFORE it is sent: a write that fails outright is one the bed never took,
            # and is sent again rather than its old reading being taken for a hand on the bed.
            self._delivery.sent(level, datetime.now(), retry=retry)
            # A TIMED override, not a bare level set: the app's schedule session supersedes a
            # bare set (2026-09-20, 3.5 h at 80F against 49 writes of 68F); a timeBased write
            # with a real duration is the app's own mechanism for beating its schedule.
            dur = int(getattr(self.cfg.tunables, "pod_write_duration_s", 7200) or 0)
            await self.client.set_heating_level(level, dur)
        # What WE last asked the bed for, and when. The pod guard below compares the device's
        # accepted target against this to catch the Eight Sleep app (or its schedule) writing
        # over it, and re-asserts it.
        self._last_commanded_level = int(level)
        self._last_command_at = datetime.now()
        # Every level WE wrote recently. The device reports our own timed override under
        # the same "temperatureControl" activity a hand on the phone produces (2026-09-20
        # 05:48: our -54 came back through the register and was adopted as a second manual
        # change), so the guard needs its own memory of what is ours.
        ours = list(getattr(self, "_our_levels", []) or [])
        ours.append((int(level), datetime.now()))
        self._our_levels = ours[-20:]
        self._save_our_levels()

    _OUR_LEVELS_KV_KEY = "pod_our_levels"

    def _save_our_levels(self) -> None:
        """Our recent writes outlive the process: a daemon restarted mid-night (heartbeat stale,
        deploy) would otherwise meet its own previous override on the bed and adopt it as a
        hand on the phone -- and skip the controller's writes for an hour (2026-09-20 06:08)."""
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self._OUR_LEVELS_KV_KEY,
                 json.dumps([[int(l), at.isoformat()] for l, at in self._our_levels])))
            self.repo.conn.commit()
        except Exception:
            pass

    @classmethod
    def _load_our_levels(cls, repo) -> list:
        try:
            row = repo.conn.execute(
                "SELECT value FROM settings_kv WHERE key=?", (cls._OUR_LEVELS_KV_KEY,)).fetchone()
            if not row or not row[0]:
                return []
            out = []
            for l, at in json.loads(row[0]):
                out.append((int(l), datetime.fromisoformat(at)))
            return out[-20:]
        except Exception:
            return []

    def _ours_recently(self, level, now) -> bool:
        """True when ``level`` is (within the guard delta) something we wrote inside the
        override duration -- i.e. the device echoing us, not someone else driving it."""
        try:
            lv = int(level)
        except Exception:
            return False
        dur = float(getattr(self.cfg.tunables, "pod_write_duration_s", 7200) or 7200)
        for l, at in getattr(self, "_our_levels", []) or []:
            try:
                if abs(int(l) - lv) < self._GUARD_DELTA and (now - at).total_seconds() <= dur:
                    return True
            except Exception:
                continue
        return False

    def _session_running(self) -> bool:
        try:
            return getattr(self.cycle.controller.sm.state, "value", "idle") != "idle"
        except Exception:
            return False

    # ------------------------------------------------------------------ pod guard
    #: Levels of disagreement between the device's accepted target and ours before it counts.
    _GUARD_DELTA = 3
    #: Seconds after our own command during which a disagreement is the bed still accepting it.
    _GUARD_SETTLE_S = 90.0
    #: Consecutive disagreeing reads before re-asserting (two ticks: one bad read is not a fight).
    _GUARD_STREAK = 2
    #: Minimum spacing between re-asserts.
    _GUARD_REASSERT_EVERY_S = 120.0
    #: The Pod's phase levels are re-parked once ours has moved this far from them, no more
    #: often than this (a cloud read and write each time).
    PARK_MOVED = 3
    PARK_EVERY_S = 300.0
    #: A value we replaced on the Pod may still be applied by it for this long. Kept short: a
    #: person setting that same temperature in the Eight Sleep app looks exactly like it.
    PARK_OLD_S = 180.0
    #: ...and once we have put ours back over it, the same value coming again after this long is
    #: a person, whose temperature wins.
    PARK_AGAIN_S = 90.0
    PARK_TIMEOUT_S = 10.0
    _GUARD_KV_KEY = "pod_guard"

    def _pod_guard_enabled(self) -> bool:
        """The Settings toggle ("block the Eight Sleep app"), default ON. Read at most once a
        minute; a missing or unparsable row means the default."""
        now = datetime.now()
        cached = getattr(self, "_guard_enabled_cache", None)
        if cached and (now - cached[1]).total_seconds() < 60.0:
            return cached[0]
        enabled = True
        try:
            row = self.repo.conn.execute(
                "SELECT value FROM settings_kv WHERE key=?", (self._GUARD_KV_KEY,)).fetchone()
            if row and row[0] not in (None, ""):
                enabled = bool(json.loads(row[0]))
        except Exception:
            enabled = True
        self._guard_enabled_cache = (enabled, now)
        return enabled

    def _adopt_user_override(self, observed: int, ours: int, now, bounds: bool = True,
                             first_look: bool = False, side_off: bool = False,
                             explicit: bool = False, action_logged: bool = False) -> None:
        """A manual temperature change is an instruction: hold it, and learn from it.

        ``bounds`` is False outside a session: a hand on the bed by day is honoured (held, not
        fought) but says nothing about tonight, so it moves no floor or ceiling. ``first_look``
        is the level found on the bed when a fresh process has nothing of its own to compare
        with: it is held the same way, but it is not counted or reported as the user's hand,
        because it may just as well be our own previous override still in force."""
        try:
            hold = float(getattr(self.cfg.tunables, "user_override_hold_min", 60.0) or 0.0)
            if self._simple():
                # simple mode: your change holds until you change it again or the night ends
                hold = float(getattr(self.cfg.tunables, "simple_hold_night_min", 720.0) or hold)
            prev = getattr(self, "_user_override", None)
            if (prev and prev.get("level") == observed and now < prev.get("until", now)
                    and not explicit):
                return                      # already holding this one
            cold_edge = self._night_cold_threshold_f()
            if (cold_edge is not None and not side_off and not explicit and self._session_running()
                    and not self._cold_choice_waived(now)):
                try:
                    from sleepctl.controller.calibration import level_to_fahrenheit
                    if float(level_to_fahrenheit(int(observed))) < cold_edge[0]:
                        # far below your range at night: honoured, but not for the full hour
                        hold = min(hold, float(getattr(self.cfg.tunables,
                                                       "night_cold_hold_min", 45.0)))
                except Exception:
                    pass
            if not explicit and self._ours_recently(observed, now):
                # the device echoing our own write. Not for ``explicit`` (a change sent from
                # the app): 2026-12-13 two "+" taps landed on a level the controller had
                # written an hour earlier, were taken for that echo, never held, and the next
                # tick wrote the bed straight back.
                return
            prior_f = None
            try:
                prior_f = float(self.cycle.controller.thermal.default_level_to_f(ours)) \
                    if hasattr(self.cycle.controller.thermal, "default_level_to_f") else None
            except Exception:
                prior_f = None
            if prior_f is None:
                from sleepctl.controller.thermal import default_level_to_f
                prior_f = float(default_level_to_f(ours))
            warmer = observed > ours
            self._user_override = {"level": observed, "prior_level": ours, "prior_f": prior_f,
                                   "warmer": warmer, "at": now, "side_off": bool(side_off),
                                   "until": now + timedelta(minutes=hold)}
            # The side switched OFF (the Pod after its alarm is dismissed, or the power button)
            # is not a temperature: it is held like any hand on the bed, but it moves no ceiling
            # and is not logged as a "cooler" change the learners read. 2026-12-04 06:37 the
            # alarm's dismissal switched the side off, it was learned as "wanted it cooler",
            # and 18 s later the user, cold, set 90.5 F.
            if side_off:
                self._last_commanded_level = observed
                self._last_command_at = now
                self._guard_streak = 0
                self._log(f"pod guard: the side was switched off on the Pod (ours was {ours}) -- "
                          f"not read as a temperature change; holding for {hold:.0f} min")
                self._emit_event("device", "info", "pod_side_off",
                                 f"bed side switched off on the Pod (ours was {ours})",
                                 {"commanded_level": ours})
                return
            # Hold THEIR level: the keepalive renews it, the guard measures against it.
            self._last_commanded_level = observed
            self._last_command_at = now
            self._guard_streak = 0
            bounds = bool(bounds) and self._session_running()
            if bounds:
                try:
                    self.cycle.controller.note_user_override(prior_f, warmer, level=observed,
                                                             now=now)
                    self._save_session_bounds()
                except Exception as exc:
                    self._skip("tonight's bounds", exc)
            if bounds and not first_look:
                self._note_night_hand(observed, warmer, now, action_logged)
            if first_look:
                self._log(f"pod guard: found the bed holding {observed} at start -- leaving it "
                          f"for {hold:.0f} min before writing over it")
                return
            log = getattr(self, "_user_override_log", [])
            log.append({"at": now, "level": observed, "prior_level": ours, "warmer": warmer,
                        "bounds": bounds})
            self._user_override_log = log[-100:]
            if bounds:
                # the value really in force, not a guess at it
                name = "floor" if warmer else "ceiling"
                value = getattr(self.cycle.controller, f"session_{name}_f", None)
                tail = (f"tonight's {name} moves to {value:.1f}F" if value is not None
                        else f"tonight's {name} is unchanged")
            else:
                tail = "no session running, so tonight's bounds are untouched"
            self._log(f"pod guard: the bed was set to {observed} by hand (ours was {ours}, "
                      f"{'warmer' if warmer else 'cooler'}) -- honouring it for {hold:.0f} min; {tail}")
            self._emit_event("device", "info", "user_override_adopted",
                             f"manual temperature change honoured ({ours} -> {observed})",
                             {"observed_level": observed, "commanded_level": ours,
                              "warmer": warmer, "prior_f": prior_f,
                              "pod": getattr(self, "_guard_seen", None)})
        except Exception as exc:
            self._skip("user override", exc)

    def _app_change_is_override(self, p: dict) -> bool:
        """An app temperature change in Auto during a session (not from Manual mode, and not
        flagged ``{"manual": true}``) is a timed override like the dial, not a mode switch."""
        return (self.mode == "auto" and self._session_running() and not p.get("manual")
                and not self.paused and self.power_on)

    def _simple(self) -> bool:
        """Simple mode: see SleepController._simple_target. The Settings toggle
        (settings_kv ``simple_control``) wins over the config default; read at most once a
        minute, and copied onto the tunables the controller reads."""
        now = time.monotonic()
        cached = getattr(self, "_simple_cache", None)
        if cached is not None and now - cached[1] < 60.0:
            return cached[0]
        if not hasattr(self, "_simple_default"):
            # The config default, captured once: the setting is copied onto the tunables below,
            # so re-reading them would make a since-removed setting stick.
            self._simple_default = bool(getattr(self.cfg.tunables, "simple_control", False))
        on = self._simple_default
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         ("simple_control",)).fetchone()
            if row and row[0] not in (None, ""):
                on = bool(json.loads(row[0]))
        except Exception:
            pass
        self.cfg.tunables.simple_control = on
        self._simple_cache = (on, now)
        return on

    _BEDTIME_KEYS = {"bedtime_curve_enabled": bool, "bedtime_get_in_dial": float,
                     "bedtime_sleep_dial": float, "bedtime_cool_hold_min": float,
                     "bedtime_ramp_min": float, "bedtime_ready_from_hour": float}

    def _bedtime_settings(self) -> None:
        """Copy the Settings page's bedtime-curve values onto the tunables (at most once a
        minute); a key not set keeps the config default."""
        now = time.monotonic()
        if now - getattr(self, "_bedtime_read", -1e9) < 60.0:
            return
        self._bedtime_read = now
        t = self.cfg.tunables
        if not hasattr(self, "_bedtime_defaults"):
            self._bedtime_defaults = {k: getattr(t, k) for k in self._BEDTIME_KEYS}
        vals = dict(self._bedtime_defaults)
        try:
            rows = self.repo.conn.execute(
                "SELECT key, value FROM settings_kv WHERE key IN (%s)"
                % ",".join("?" * len(self._BEDTIME_KEYS)), tuple(self._BEDTIME_KEYS)).fetchall()
            for k, v in rows:
                try:
                    vals[k] = self._BEDTIME_KEYS[k](json.loads(v))
                except Exception:
                    pass
        except Exception:
            pass
        for k, v in vals.items():
            setattr(t, k, int(v) if k == "bedtime_ready_from_hour" else v)

    def _pre_bed_window(self, now) -> bool:
        """The evening before you get in: from ``bedtime_ready_from_hour`` until 05:00, while no
        session runs, in Auto with the bed on. The bed waits at your get-in temperature."""
        t = self.cfg.tunables
        if (not bool(getattr(t, "bedtime_curve_enabled", False)) or self._simple()
                or self.mode != "auto" or not self.power_on or self.paused or self.away
                or self.dry_run or self._session_running()):
            return False
        start = int(getattr(t, "bedtime_ready_from_hour", 20) or 20)
        if now.hour >= start or now.hour < 5:
            return True
        # A cold room starts the pre-warm earlier (thermal strategy; 0 = as before), and only
        # when holding would warm the bed (_prewarm_is_warmer).
        lead = float(getattr(self, "_prewarm_early_ok_min", 0.0) or 0.0)
        if lead > 0:
            try:
                begin = now.replace(hour=start, minute=0, second=0, microsecond=0)
                return begin - timedelta(minutes=lead) <= now < begin
            except Exception:
                return False
        return False

    def _slept_tonight(self, now) -> bool:
        """Has a session run since this evening's get-in hold began?"""
        start = int(getattr(self.cfg.tunables, "bedtime_ready_from_hour", 20) or 20)
        evening = now.replace(hour=start, minute=0, second=0, microsecond=0)
        if now.hour < start:
            evening -= timedelta(days=1)
        last = getattr(self, "_last_session_seen_at", None)
        return last is not None and last >= evening

    async def _hold_pre_bed_level(self, frame, now) -> None:
        """Hold the get-in temperature before bed (a change made on the Pod is honoured, as by
        day). Written on a change or a keepalive, like Manual."""
        from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit
        if await self._bed_rest(frame, now):
            return                               # nobody got in: off for the night (bed_rest.py)
        dial = float(getattr(self.cfg.tunables, "bedtime_get_in_dial", -2.0))
        level = int(round(max(-10.0, min(10.0, dial)) * 10))
        ctl = self.cycle.controller
        if self._slept_tonight(now):
            # A session has already run tonight: whoever is or was in this bed is asleep or
            # coming back to it, so the bed waits at the night temperature, not the cool get-in.
            # 2026-12-09 a session ended at 00:20 with the sleeper still in bed and this hold
            # kept them at dial -2 (~76 F) for four hours.
            level = int(fahrenheit_to_level(float(ctl.thermal.profile.neutral_f)))
            dial = level / 10.0
        wanted = level
        level = self._limit_level(level)
        dial = level / 10.0
        # the curve starts from here when you get in (its first tick is not a slew from 85 F)
        ctl._last_target_f = float(level_to_fahrenheit(level))
        if not self._slept_tonight(now):
            # tonight's warm-only offset on the get-in hold (last night's cold wrist; thermal
            # strategy, 0 = as before). The controller keeps the plain get-in as its start.
            wanted = max(wanted, self._prewarm_hold_level())
            level = self._limit_level(wanted)
            dial = level / 10.0
            try:
                self._note_prewarm(frame, now, level)
            except Exception as exc:
                self._skip("pre-warm check", exc)
        if getattr(self, "_last_commanded_level", None) is not None:
            await self._guard_pod(frame, now)
        if self._user_override_active(now):
            return
        if wanted > level:
            self._note_auto_limited(float(level_to_fahrenheit(wanted)))
        mono = time.monotonic()
        last = getattr(self, "_pre_bed_written", None)
        if last and last[0] == level and mono - last[1] < self.MANUAL_KEEPALIVE_S:
            return
        await self._set_level(level)
        self._pre_bed_written = (level, mono)
        if not last or last[0] != level:
            self._log(f"bedtime: the bed waits at {dial:+.0f} ({level}) for you to get in")

    APP_NUDGE_BURST_S = 30.0
    APP_NUDGE_BURST_MAX_F = 7.0      # about two Eight Sleep dial steps
    APP_NIGHT_OVER_WARM_F = 4.0
    APP_NIGHT_MAX_F = 95.0

    async def _app_override(self, p: dict, kind: str) -> None:
        now = self.client.now()
        ctl = self.cycle.controller
        uo = getattr(self, "_user_override", None)
        from_f = cs.nudge_from_f(p) if kind == "nudge_temp" else None
        if from_f is not None:
            # where the app's dial started (see command_spec.nudge_from_f)
            base_f = from_f
        elif uo and self._user_override_active(now):
            from sleepctl.controller.calibration import level_to_fahrenheit
            base_f = float(uo.get("target_f") or level_to_fahrenheit(int(uo["level"])))
        else:
            base_f = float(self.last_target_f if self.last_target_f is not None
                           else cs.NUDGE_FALLBACK_F)
        # Phantom touches: 2026-12-05 01:25 a phone with the WEB dashboard open sent seven "+"
        # in 12 s as the user lay down (they touched nothing); the bed was held at 99 F for an
        # hour. From the web dashboard only, a burst is limited to APP_NUDGE_BURST_MAX_F of
        # change per APP_NUDGE_BURST_S and held at most a few degrees over the warm edge.
        # The iPhone app and the Watch are exact (2026-12-15: their batched taps -- three
        # steps in one request -- were dropped whole by the burst limit, and warm choices were
        # capped): a deliberate change there is never limited beyond the bed's own range.
        guarded = str(p.get("source") or "") == "web"
        if kind == "nudge_temp" and guarded:
            mono = time.monotonic()
            delta = abs(float(p.get("delta_f", 0) or 0.0))
            recent = [(t0, d0) for t0, d0 in getattr(self, "_app_nudge_log", [])
                      if mono - t0 <= self.APP_NUDGE_BURST_S]
            if sum(d0 for _, d0 in recent) + delta > self.APP_NUDGE_BURST_MAX_F:
                self._app_nudge_log = recent
                if not getattr(self, "_app_nudge_ignored", False):
                    self._app_nudge_ignored = True
                    self._log("app temperature taps ignored: more than "
                              f"{self.APP_NUDGE_BURST_MAX_F:.0f}F in "
                              f"{self.APP_NUDGE_BURST_S:.0f}s looks like an accidental burst")
                    self._emit_event("device", "warning", "app_taps_ignored",
                                     "Several temperature taps in a few seconds were ignored "
                                     "(possible accidental touches).", {"delta_f": delta})
                return
            self._app_nudge_ignored = False
            self._app_nudge_log = recent + [(mono, delta)]
        target = (cs.clamp_temp(p.get("target_f")) if kind == "set_temp"
                  else cs.clamp_temp(base_f + float(p.get("delta_f", 0))))
        # ...and (web dashboard only) held at most a few degrees above the warm edge of your
        # comfort range, never above APP_NIGHT_MAX_F.
        band = getattr(ctl, "comfort_profile", None) or {}
        warm = band.get("warm_edge_f")
        cap = min(self.APP_NIGHT_MAX_F,
                  (float(warm) if warm is not None else float(ctl.thermal.profile.neutral_f) + 3.0)
                  + self.APP_NIGHT_OVER_WARM_F)
        if guarded and target > cap:
            self._log(f"app temperature change capped at {cap:.1f}F (asked {target:.1f}F); "
                      "use Manual to run the bed hotter")
            target = cap
        level = ctl.thermal.to_level(target)
        ours = getattr(self, "_last_commanded_level", None)
        if ours is None:
            ours = ctl.thermal.to_level(base_f)
        # Adopt first (it ignores a level that is our own recent write), then write it.
        self._adopt_user_override(level, int(ours), now, bounds=True, explicit=True,
                                  action_logged=(kind == "set_temp"))
        if getattr(self, "_user_override", None):
            self._user_override["target_f"] = target
            self._save_user_override()
        minutes = self._app_hold_minutes()
        self._start_app_hold(level, target, now, minutes)
        await self._send_app_hold(self._app_hold, datetime.now())
        self._log(f"app temperature change: {target:.1f}F held "
                  f"{float(getattr(self.cfg.tunables, 'user_override_hold_min', 60.0)):.0f} min, "
                  "then Autopilot resumes")

    def _app_hold_minutes(self) -> float:
        key = "simple_hold_night_min" if self._simple() else "user_override_hold_min"
        return float(getattr(self.cfg.tunables, key, 60.0) or 60.0)

    def _waive_cold_limit(self) -> None:
        """A Manual temperature chosen in our own app is never a stray touch or the Pod's
        automation, so the night cold limit does not ease it back tonight (2026-12-23: 72 F
        would have gone to 80 F). Survives a restart."""
        self._cold_waived_night = (datetime.now() - timedelta(hours=12)).date()
        self._persist_power_state()

    async def _app_manual_set(self) -> None:
        """Manual's temperature, set in our app: locked on the bed for the same window (after
        it, Manual goes on holding it as before)."""
        self._user_override = None      # set through OUR UI: an instruction to us
        self._waive_cold_limit()
        level = int(self.cycle.controller.thermal.to_level(self.manual_target_f))
        self._start_app_hold(level, self.manual_target_f, datetime.now(), self._app_hold_minutes())
        await self._send_app_hold(self._app_hold, datetime.now())

    # --- the person's manual hold survives a restart ------------------------------------
    # A deploy or crash mid-hold used to drop it: the first tick after the restart wrote the
    # controller's level over the person's (2026-12-04 break test: set -21 by hand, restart 5
    # min later, bed back to -54). Every change is saved to settings_kv and restored at start.
    USER_HOLD_KV_KEY = "user_override_hold"

    @property
    def _user_override(self):
        return self.__dict__.get("_uo_state")

    @_user_override.setter
    def _user_override(self, value) -> None:
        self.__dict__["_uo_state"] = value
        self._save_user_override()

    def _save_user_override(self) -> None:
        uo = self.__dict__.get("_uo_state")
        try:
            blob = ""
            if uo:
                blob = json.dumps({k: (v.isoformat() if isinstance(v, datetime) else v)
                                   for k, v in uo.items()})
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.USER_HOLD_KV_KEY, blob))
            self.repo.conn.commit()
        except Exception:
            pass

    def _restore_user_override(self, now) -> None:
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         (self.USER_HOLD_KV_KEY,)).fetchone()
            st = json.loads(row[0]) if row and row[0] else None
            if not st:
                return
            for k in ("at", "until"):
                if st.get(k):
                    st[k] = datetime.fromisoformat(str(st[k]))
            if not st.get("until") or now >= st["until"]:
                return
            self.__dict__["_uo_state"] = st
            self._last_commanded_level = int(st["level"])
            self._last_command_at = now
            self._log(f"restored your manual hold at {st['level']} until "
                      f"{st['until']:%H:%M}")
        except Exception as exc:
            self._skip("restore manual hold", exc)

    def _note_night_hand(self, level: int, warmer: bool, now, action_logged: bool) -> None:
        """A temperature change by hand during the night, fed to everything that learns.

        * the controller counts it as an awakening with its cause (too_cold / too_warm):
          wake_causes, the tick's wake_event, the morning "why", the wake audit;
        * a declared-awake instant (``marker_vs_stage``, kind ``manual_change``): ground truth
          the wake detector is tuned against, exactly like a marker gesture;
        * a ``manual_override`` action for the ML dataset (the API files its own for
          POST /tonight/temp, hence ``action_logged``).
        The comfort learners already read the change itself (``user_override_adopted``)."""
        counted = False
        try:
            counted = bool(self.cycle.controller.note_manual_awakening(now, warmer))
        except Exception as exc:
            self._skip("manual awakening", exc)
        if counted:
            try:
                rt = bridge.read_runtime_state(self.repo.conn)
                stage = ((rt.get("frame") or {}).get("stage")
                         or (rt.get("decision") or {}).get("stage") or rt.get("stage"))
                self.repo.conn.execute(
                    "INSERT INTO events (ts, category, severity, code, message, data) "
                    "VALUES (?,?,?,?,?,?)",
                    (datetime.now().isoformat(), "sensor", "info", "marker_vs_stage",
                     f"temperature changed by hand while the stager said {stage or 'unknown'}",
                     json.dumps({"stage_at_marker": stage, "kind": "manual_change",
                                 "declared_awake": True, "warmer": bool(warmer)})))
                self.repo.conn.commit()
            except Exception as exc:
                self._skip("manual awakening marker", exc)
            self._log(f"night: the bed was turned {'up' if warmer else 'down'} by hand -- "
                      f"counted as an awakening ({'too cold' if warmer else 'too warm'})")
        if not action_logged:
            try:
                from sleepctl.models import ActionRecord
                from sleepctl.loop.cycle import ControlCycle
                from sleepctl.controller.calibration import level_to_fahrenheit
                self.repo.log_action(ActionRecord(
                    date=ControlCycle.night_date(datetime.now()), action_name="manual_override",
                    params={"target_f": float(level_to_fahrenheit(int(level))), "level": int(level)},
                    source="manual", applied=True))
            except Exception as exc:
                self._skip("manual override action", exc)

    # --- tonight's floor and ceiling survive a restart ------------------------------------
    BOUNDS_KV_KEY = "session_bounds"

    def _save_session_bounds(self) -> None:
        """Written when they change (and emptied when the session ends)."""
        try:
            state = self.cycle.controller.bounds_state()
            blob = json.dumps(state) if state else ""
            if blob == self.__dict__.get("_bounds_saved"):
                return
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.BOUNDS_KV_KEY, json.dumps(
                    {"at": datetime.now().isoformat(), "bounds": state}) if state else ""))
            self.repo.conn.commit()
            self.__dict__["_bounds_saved"] = blob
        except Exception as exc:
            self._skip("save tonight's bounds", exc)

    def _restore_session_bounds(self) -> None:
        """Only into a session that was itself restored."""
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         (self.BOUNDS_KV_KEY,)).fetchone()
            rec = json.loads(row[0]) if row and row[0] else None
            if not rec or not self._session_running():
                return
            age_h = (datetime.now() - datetime.fromisoformat(rec["at"])).total_seconds() / 3600.0
            if age_h > self._SESSION_MAX_AGE_H:
                return
            self.cycle.controller.restore_bounds(rec["bounds"])
            self._log("restored tonight's bounds from your changes by hand")
        except Exception as exc:
            self._skip("restore tonight's bounds", exc)

    def _user_override_active(self, now) -> bool:
        uo = getattr(self, "_user_override", None)
        return bool(uo and now < uo.get("until", now))

    def _pod_guard_summary(self) -> dict:
        cutoff = datetime.now() - timedelta(hours=24)
        recent = [t for t in getattr(self, "_guard_reassert_log", []) if t["at"] >= cutoff]
        self._guard_reassert_log = recent
        last = recent[-1] if recent else None
        cutoff24 = datetime.now() - timedelta(hours=24)
        uo_recent = [u for u in getattr(self, "_user_override_log", []) if u["at"] >= cutoff24]
        uo = getattr(self, "_user_override", None)
        return {"enabled": self._pod_guard_enabled(),
                "user_overrides_24h": len(uo_recent),
                "user_override_active": bool(uo and datetime.now() < uo.get("until", datetime.now())),
                "user_override_level": uo.get("level") if uo else None,
                "reasserts_24h": len(recent),
                # of those, the Pod applying a level WE had stored on it (not another writer)
                "parked_reasserts_24h": sum(1 for t in recent if t.get("own_parked")),
                "last_was_parked": bool(last and last.get("own_parked")),
                "parked_levels": ([self._parked_level]
                                  if getattr(self, "_parked_level", None) is not None else []),
                "last_at": last["at"].isoformat() if last else None,
                "last_observed_level": last["observed"] if last else None,
                "last_commanded_level": last["commanded"] if last else None,
                "commanded_level": getattr(self, "_last_commanded_level", None),
                # manual mode used to switch the guard off entirely; show which mode is in force
                "mode": getattr(self, "mode", None)}

    async def _guard_pod(self, frame, now) -> bool:
        """Re-assert our level when something else has written over it. Returns True if it did.

        The Eight Sleep app's schedule / Autopilot / a hand on the phone can set the bed's
        target out from under this controller, and on a free account the schedule cannot be
        disabled through the API (403). The only defence that always works is to notice the
        device's ACCEPTED target disagreeing with ours and write ours back -- within about a
        minute, every time, for as long as the Settings toggle is on."""
        try:
            if self.dry_run or not self._pod_guard_enabled():
                return False
            if not self.power_on or self.paused or self.away:
                return False
            if getattr(self, "comfort", None) is not None and not self.comfort.done:
                return False
            last_hf = getattr(self, "_guard_hot_flash_at", None)
            if last_hf is None or (now - last_hf).total_seconds() > 3600.0:
                self._guard_hot_flash_at = now
                await self._disable_hot_flash("hourly check")
                await self._park_phase_levels("hourly check")
            if self._app_hold_active(now):
                return False             # your temperature is locked: _defend_app_hold keeps it
            cmd = getattr(self, "_last_commanded_level", None)
            if cmd is None:
                # FIRST LOOK after a (re)start: nothing of ours is on the bed yet. A manual
                # temperature already in force is the user's, and it is adopted BEFORE our
                # first write rather than written over (2026-09-20 05:48: the daemon restarted
                # on a deploy and its first tick wrote 69F over the 80F the user had set).
                try:
                    sched = self._safe_device_status().get("external_schedule") or {}
                    tgt = sched.get("target_level")
                    if sched.get("activity") == "temperatureControl" and isinstance(tgt, (int, float)):
                        self._adopt_user_override(int(tgt), int(tgt), now, bounds=False,
                                                  first_look=True)
                except Exception:
                    pass
                return False
            last_cmd = getattr(self, "_last_command_at", None)
            # KEEPALIVE: our timed override lapses after pod_write_duration_s, and the controller
            # only writes when its target CHANGES -- a long hold would let the schedule back in.
            # Renew the same level at half-life.
            dur = float(getattr(self.cfg.tunables, "pod_write_duration_s", 7200) or 0)
            if dur > 0 and last_cmd is not None and (now - last_cmd).total_seconds() >= dur / 2.0:
                await self._set_level(int(cmd))
                return False
            # The bed still reads what it read before our last write: it has not heard us yet
            # (Eight Sleep's cloud can be slow, or lose a write). That is not a person's change
            # and not the end of one. _check_delivery sends it again.
            try:
                st0 = self._safe_device_status()
                heard = getattr(frame, "target_level", None) if frame is not None else None
                if self._delivery.unheard(heard, self._side_is_off(st0)):
                    self._guard_streak = 0
                    return False
            except Exception:
                pass
            # SIGNAL 1 -- the device's OWN SCHEDULE holds a different target. This is the register
            # the 2026-09-20 takeover lived in: the user-level accepted target kept echoing our
            # -58 while the schedule's currentTargetLevel read -3 and the water followed IT.
            # Not gated by the settle window: a schedule target is not something our write
            # "settles" into -- when our write takes, the schedule target equals ours.
            sched_target = None
            activity = None
            try:
                sched = self._safe_device_status().get("external_schedule") or {}
                activity = sched.get("activity")
                # what the Pod said, kept with any change adopted this tick (forensics)
                self._guard_seen = {k: sched.get(k) for k in ("activity", "active",
                                                               "target_level", "source")}
                if activity in ("schedule", "temperatureControl") or sched.get("active") is True:
                    sched_target = sched.get("target_level")
            except Exception:
                sched_target = None
            foreign = (isinstance(sched_target, (int, float))
                       and abs(int(sched_target) - int(cmd)) >= self._GUARD_DELTA
                       and not self._ours_recently(sched_target, now))
            # The Pod applying its own (parked) phase level is never a person -- even when that
            # level is one we wrote earlier tonight. 2026-12-04 break test: a hand-set -26 held
            # until 01:03 was ended at 00:13 by the Pod's phase change to -51, read as "back at
            # ours". Against a hold, it is fought like any schedule write.
            phase_echo = (isinstance(sched_target, (int, float)) and activity == "schedule"
                          and bool(getattr(self, "_eight_phase_levels", None))
                          and self._is_pod_phase_level(sched_target)
                          and abs(int(sched_target) - int(cmd)) >= self._GUARD_DELTA)
            if phase_echo:
                foreign = True
            # It is our own stored value coming back, not another writer: fixed at once.
            own_parked = bool(phase_echo and self._is_our_parked_level(sched_target))
            # A held manual level giving way to one of OUR recent levels is the app's own
            # override lapsing (or the user putting it back), not a second manual change.
            uo = getattr(self, "_user_override", None)
            if uo and now < uo.get("until", now):
                seen = [v for v in (sched_target, getattr(frame, "target_level", None) if frame is not None else None)
                        if isinstance(v, (int, float))]
                back = next((int(v) for v in seen if abs(int(v) - int(cmd)) >= self._GUARD_DELTA
                             and self._ours_recently(v, now)
                             and not (phase_echo and int(v) == int(sched_target))), None)
                if back is not None:
                    self._user_override = None
                    self._last_commanded_level = back
                    self._last_command_at = now
                    self._guard_streak = 0
                    self._log(f"pod guard: the bed is back at our {back} -- the manual hold ({int(cmd)}) has ended")
                    return False
            # WHOSE hand. "schedule" is the app's bedtime schedule: fought. Anything else
            # driving the device to a different target -- "temperatureControl" is what the app
            # reports when a PERSON sets a temperature -- is the user, and the user wins.
            # 2026-09-20 01:03 that person woke cold at 68F and set 80F by hand; a guard that
            # wrote 68F back every two minutes would have fought them all night.
            # The Pod 3 reports EVERY change as activity "schedule" -- its own phase changes,
            # our writes, a person in the Eight Sleep app. Its phase levels are parked at ours
            # (_park_phase_levels), so a foreign target that is NOT one of those phase levels
            # is a person, not the Pod's schedule: theirs wins. Without known phase levels
            # (they could not be read) the old rule stands.
            if foreign and activity == "schedule" and not self._is_pod_phase_level(sched_target):
                if await self._refuse_external_cold(int(sched_target), int(cmd), now, activity):
                    return True
                self._adopt_user_override(int(sched_target), int(cmd), now)
                return False
            if foreign and activity != "schedule":
                side_off = activity == "off" or \
                    self._safe_device_status().get("side_on") is False
                if not side_off and await self._refuse_external_cold(
                        int(sched_target), int(cmd), now, activity):
                    return True
                self._adopt_user_override(int(sched_target), int(cmd), now, side_off=side_off)
                return False
            schedule_fight = foreign
            # SIGNAL 2 -- the accepted target itself disagrees (a hand on the phone), after a
            # settle window so our own fresh write is not mistaken for a foreign one.
            accepted = getattr(frame, "target_level", None) if frame is not None else None
            accepted_fight = (accepted is not None
                              and abs(int(accepted) - int(cmd)) >= self._GUARD_DELTA
                              and not self._ours_recently(accepted, now)
                              and (last_cmd is None
                                   or (now - last_cmd).total_seconds() >= self._GUARD_SETTLE_S))
            if accepted_fight and not schedule_fight:
                # The accepted target moved with no schedule driving it: a person did that.
                side_off = activity == "off" or self._safe_device_status().get("side_on") is False
                if not side_off and await self._refuse_external_cold(
                        int(accepted), int(cmd), now, activity):
                    return True
                self._adopt_user_override(int(accepted), int(cmd), now, side_off=side_off)
                return False
            if not schedule_fight:
                self._guard_streak = 0
                return False
            self._guard_streak = getattr(self, "_guard_streak", 0) + 1
            if self._guard_streak < self._GUARD_STREAK and not own_parked:
                return False
            accepted = sched_target if schedule_fight else accepted
            last_re = getattr(self, "_guard_last_reassert", None)
            if (not own_parked and last_re is not None
                    and (now - last_re).total_seconds() < self._GUARD_REASSERT_EVERY_S):
                return False
            self._guard_last_reassert = now
            self._guard_streak = 0
            observed = int(accepted)
            await self._set_level(int(cmd))
            log = getattr(self, "_guard_reassert_log", [])
            log.append({"at": now, "observed": observed, "commanded": int(cmd),
                        "own_parked": own_parked})
            self._guard_reassert_log = log[-200:]
            if own_parked:
                back = getattr(self, "_parked_put_back", None)
                if back is None or abs(observed - back[0]) > 2 or (
                        now - back[1]).total_seconds() > self.PARK_OLD_S:
                    self._parked_put_back = (observed, now)
                self._log(f"pod guard: the Pod applied the level we had parked on it earlier "
                          f"({observed}); ours is now {int(cmd)} -- putting ours back and "
                          f"updating the parked level")
                self._emit_event("device", "info", "parked_level_reapplied",
                                 f"the Pod applied our earlier parked level ({observed}); "
                                 f"put back to {int(cmd)}",
                                 {"observed_level": observed, "commanded_level": int(cmd)})
                if self._parked_stale(int(cmd)):
                    await self._park_phase_levels("it applied the old one")
                return True
            self._log(f"pod guard: the bed's {'schedule' if schedule_fight else 'accepted'} target "
                      f"read {observed} against our {int(cmd)} -- something else is driving it; "
                      f"re-asserting ours as a timed override")
            self._emit_event("device", "warn", "external_override_reasserted",
                             f"external write to the bed ({observed}) overridden back to {int(cmd)}",
                             {"observed_level": observed, "commanded_level": int(cmd)})
            # If the device says its own schedule is driving, try once more to switch it off
            # (works for Autopilot; the bedtime schedule is paywalled but it costs nothing to ask).
            try:
                sched = (self._safe_device_status().get("external_schedule") or {})
                last_try = getattr(self, "_guard_schedule_try_at", None)
                if (sched.get("activity") == "schedule" and hasattr(self.client, "set_schedule_enabled")
                        and (last_try is None or (now - last_try).total_seconds() > 3600.0)):
                    self._guard_schedule_try_at = now
                    await self.client.set_schedule_enabled(False)
                # ...and Autopilot, in case the Eight Sleep app switched it back on: only the
                # controller sets the temperature (its sleep tracking is left alone).
                fn = getattr(self.client, "set_level_suggestions", None)
                last_ap = getattr(self, "_guard_autopilot_try_at", None)
                if fn is not None and (last_ap is None or (now - last_ap).total_seconds() > 3600.0):
                    self._guard_autopilot_try_at = now
                    if await fn(False):
                        self._log("pod guard: Eight Sleep's Autopilot had been switched back on -- "
                                  "off again (only the controller sets the temperature)")
            except Exception:
                pass
            return True
        except Exception as exc:
            self._skip("pod guard", exc)
            return False

    def _watch_nights(self, n: int = 14) -> list:
        """Recent nightly summaries with Apple's measured total sleep where it has one."""
        from sleepctl.learning.recovery import watch_measured_nights
        try:
            return watch_measured_nights(self.repo.conn, self.repo.recent_nights(n))
        except Exception:
            return self.repo.recent_nights(n)

    def _is_pod_phase_level(self, level) -> bool:
        """Is ``level`` one of the Pod's own stored phase levels (its schedule applying a
        phase)? True when those levels are not known, so the schedule is still fought."""
        known = getattr(self, "_eight_phase_levels", None)
        if not known:
            return True
        try:
            return (any(abs(int(level) - int(v)) <= 2 for v in known)
                    or self._is_our_parked_level(level))
        except Exception:
            return True

    def _is_our_parked_level(self, level) -> bool:
        """Is ``level`` a value WE stored on the Pod: the one there now, or one we replaced
        minutes ago (the Pod can still be applying it)?"""
        now = datetime.now()
        ours = [v for v, at in getattr(self, "_old_parked", [])
                if (now - at).total_seconds() <= self.PARK_OLD_S]
        back = getattr(self, "_parked_put_back", None)       # (level, when)
        if (back is not None and abs(int(level) - int(back[0])) <= 2
                and (now - back[1]).total_seconds() > self.PARK_AGAIN_S):
            ours = []
        if getattr(self, "_parked_level", None) is not None:
            ours.append(self._parked_level)
        return any(abs(int(level) - int(v)) <= 2 for v in ours)

    async def _park_phase_levels(self, why: str) -> None:
        """Keep the Pod's own sleep-phase levels at the controller's level, so its phase
        changes (bedtime -> initial -> final, applied even with Autopilot off) move nothing:
        our last commanded level in a night, else the comfort neutral."""
        if self.dry_run or not hasattr(self.client, "park_phase_levels"):
            return
        try:
            level = getattr(self, "_last_commanded_level", None)
            if level is None:
                from sleepctl.controller.calibration import fahrenheit_to_level
                level = fahrenheit_to_level(
                    float(self.cycle.controller.thermal.profile.neutral_f))
            self._park_tried_at = datetime.now()
            res = await self._park_capped(int(level))
            before = res.get("before") or {}
            prev = getattr(self, "_parked_level", None)
            if res.get("changed") and prev is not None:
                self._old_parked = [(v, at) for v, at in getattr(self, "_old_parked", [])
                                    if (datetime.now() - at).total_seconds() <= self.PARK_OLD_S
                                    ] + [(prev, datetime.now())]
            self._parked_level = int(res["level"])
            self._eight_phase_levels = (
                [int(res["level"])] * 3 if res.get("changed") else
                [int(v) for v in before.values() if isinstance(v, (int, float))])
            if res.get("changed"):
                self._log(f"Eight Sleep phase levels parked at {res['level']} ({why}); were "
                          f"{res['before']}")
        except Exception as exc:
            self._log(f"could not park Eight Sleep phase levels ({why}): {exc!r}")

    def _parked_stale(self, level: int) -> bool:
        """Is what the Pod has stored away from ``level``? True when that is not known."""
        stored = getattr(self, "_eight_phase_levels", None) or (
            [self._parked_level] if getattr(self, "_parked_level", None) is not None else [])
        return not stored or any(abs(int(level) - int(v)) >= self.PARK_MOVED for v in stored)

    async def _keep_phase_levels_current(self) -> None:
        """Keep the Pod's stored phase levels at what we command NOW, not what we commanded at
        the last hourly check: the Pod applies them on its own (2026-12-23 21:28: parked at 30,
        ours since 12, the bed jumped to 30). Runs after the tick's writes, rate limited, and
        steps aside for a change you have waiting."""
        if (self.dry_run or not self.power_on or self.paused or self.away
                or not hasattr(self.client, "park_phase_levels")
                or (getattr(self, "comfort", None) is not None and not self.comfort.done)):
            return
        cmd = getattr(self, "_last_commanded_level", None)
        if cmd is None or not self._parked_stale(int(cmd)):
            return
        if not (self.mode == "manual" or self._session_running() or self._app_hold_active()
                or self._pre_bed_window(self.client.now())):
            return
        if self._app_hold_active() and self._app_hold.get("state") != "on":
            return                                   # your temperature is still on its way
        tried = getattr(self, "_park_tried_at", None)
        if tried is not None and (datetime.now() - tried).total_seconds() < self.PARK_EVERY_S:
            return
        try:
            if self.repo.conn.execute(
                    "SELECT 1 FROM commands WHERE status='pending' LIMIT 1").fetchone():
                return                               # your tap first
            await asyncio.wait_for(self._park_phase_levels("our level moved"),
                                   self.PARK_TIMEOUT_S)
        except Exception as exc:
            self._skip("parked levels", exc)

    async def _disable_hot_flash(self, why: str) -> None:
        """Keep Eight Sleep's Hot Flash mode off (only the controller sets the temperature).
        Startup and hourly from the pod guard; never in dry-run."""
        if self.dry_run or not hasattr(self.client, "set_hot_flash"):
            return
        try:
            if await self.client.set_hot_flash(False):
                self._log(f"Eight Sleep Hot Flash mode was ON -- switched off ({why}); it cools "
                          "the bed by its full delta whenever you warm up, over the controller")
                self._emit_event("device", "warn", "hot_flash_disabled",
                                 "Eight Sleep Hot Flash mode switched off", {"why": why})
            elif why == "startup":
                self._log("Eight Sleep Hot Flash mode: off")
        except Exception as exc:  # pragma: no cover - network dependent
            self._log(f"WARNING: could not check/disable Hot Flash mode: {exc!r}")

    #: ``.run/readonly``: the hand-over switch (see _apply_readonly_switch).
    READONLY_SWITCH = "readonly"

    def _apply_readonly_switch(self) -> None:
        """While ``.run/readonly`` exists this daemon writes nothing to the Pod (dry-run, and
        through it a read-only client), whatever its environment says. It is how the home PC
        hands the bed to a cloud server, and back, without two controllers ever writing at once
        (scripts/move-to-cloud.ps1 -HandOver on the PC; ``sleepctl read-only`` on the server).
        A file, not an env var: the PC's watchdog reads deploy\\.env only when it starts, so a
        changed setting would not reach a daemon it restarts. Removing the file returns the
        daemon to the dry-run setting it started with. Checked every command poll (~2 s)."""
        try:
            on = os.path.exists(os.path.join(bridge.run_dir(), self.READONLY_SWITCH))
        except Exception:
            return
        if not hasattr(self, "_started_dry_run"):
            self._started_dry_run = self.dry_run
        want = True if on else self._started_dry_run
        if want == self.dry_run:
            return
        self.dry_run = want
        msg = ("read-only switch ON (.run/readonly): no writes to the Pod from this machine"
               if on else "read-only switch removed: back to "
               + ("dry-run" if want else "controlling the bed"))
        self._log(msg)
        self._emit_event("device", "warn" if on else "info", "readonly_switch", msg,
                         {"readonly": bool(on), "dry_run": bool(want)})

    async def _apply_commands(self) -> bool:
        """Drain the dashboard command queue, applying each to the REAL device. Returns
        True if any device-affecting change occurred."""
        self._apply_readonly_switch()
        changed = False
        self._last_applied_commands = []   # reset each call; read by the blackbox recorder
        while True:
            cmd = bridge.next_pending_command(self.repo.conn)
            if cmd is None:
                break
            t, p = cmd["type"], cmd["payload"]
            changed = True
            self._last_applied_commands.append(t)
            try:
                self._bed_touched(t, p)
                if t == "stop":
                    # EMERGENCY STOP is a safety override: hard-off the side ALWAYS, even in
                    # dry-run. A silent no-op emergency stop is exactly what you don't want.
                    cs.apply_stop_state(self)
                    self._end_app_hold("emergency stop")
                    self._owe_off("stop")
                    try:
                        await self.client.turn_off_side()
                        self._off_sent()
                        self._log("EMERGENCY STOP: side turned off")
                    except Exception as exc:
                        self._log(f"EMERGENCY STOP turn_off_side failed: {exc}")
                    if await self._stop_other_side():
                        self._off_other_done()
                elif t == "power_off":
                    cs.apply_power_off_state(self)
                    self._end_app_hold("powered off")
                    self._owe_off("power_off")
                    if not self.dry_run:
                        await self.client.turn_off_side()
                        self._off_sent()
                elif t == "pause":
                    cs.apply_pause(self)
                elif t in ("start", "resume"):
                    cs.apply_start_or_resume(self)
                elif t == "power_on":
                    cs.apply_power_on_state(self)
                    if not self.dry_run:
                        await self.client.turn_on_side()
                elif t == "away_on":
                    cs.apply_away_on_state(self)
                    self._end_app_hold("away")
                    self._owe_off("away_on")
                    if not self.dry_run:
                        await self.client.set_away_mode(True)
                        self._off_sent()
                elif t == "away_off":
                    cs.apply_away_off_state(self)
                    if not self.dry_run:
                        await self.client.set_away_mode(False)
                        await self.client.turn_on_side()
                elif t == "prime":
                    if not self.dry_run:
                        await self.client.prime_pod()
                elif t == "set_sides":
                    self._apply_sleep_side()
                    await self._split_tick()
                elif t == "safe_default":
                    cs.apply_safe_default_state(self)
                    self._end_app_hold("back to the defaults")
                    self.repo.save_setpoints(self.cfg.default_setpoints())
                elif t == "set_mode":
                    was = self.mode
                    cs.apply_set_mode(self, p)
                    if self.mode != was:
                        if self.mode == "manual" and self._app_hold_active():
                            self.manual_target_f = float(self._app_hold["target_f"])
                            self._waive_cold_limit()
                        elif self.mode != "manual":
                            self._end_app_hold(f"switched to {self.mode}")
                elif t in ("set_temp", "nudge_temp") and self._app_change_is_override(p):
                    # In Auto during a night, the app's +/- behaves like the Eight Sleep dial:
                    # held for an hour, then Autopilot resumes -- and recorded, so Autopilot
                    # learns from it and tonight's floor/ceiling moves. (It used to switch the
                    # rest of the night to Manual, unlearned.)
                    await self._app_override(p, t)
                elif t in ("set_temp", "nudge_temp") and self._app_change_while_idle(p):
                    await self._idle_app_change(p, t)      # held for its window, never Manual
                elif t == "bed_prep":
                    await self._start_prep(p)
                elif t == "bed_prep_stop":
                    await self._stop_prep()
                elif t == "set_temp":
                    cs.apply_set_temp(self, p)
                    await self._app_manual_set()
                elif t == "nudge_temp":
                    cs.apply_nudge_temp(self, p)
                    await self._app_manual_set()
                elif t == "set_wake":
                    raw_time = p.get("wake_time")
                    # Time normalized ("07:00:00" -> "07:00"), window clamped to 10-60 min,
                    # strength to 0-100: the queue is not trusted to have been validated.
                    p = cs.sanitize_wake_payload(p)
                    wk = _parse_wake_dt(p.get("wake_time"))
                    if wk is None:
                        # A malformed time leaves the armed wake exactly as it was. It used to
                        # wipe it: "7:00 AM" silently cancelled tonight's alarm.
                        self._log(f"set_wake ignored: bad wake_time {raw_time!r}; "
                                  "the armed wake is unchanged")
                    else:
                        self.wake = cs.build_wake_dict(self.cfg, p)
                        # A new alarm: no "I'm awake" from before carries over, and a "cleared
                        # for tonight" is lifted.
                        self._pod_ring_awake = False
                        await self._unquiet_bed()
                        self._save_wake_cleared(None)
                        self.cycle.controller.wake_vibration_power = self._armed_wake_power
                        # Gym advisor wires into the alarm: a GO call moves the deadline earlier.
                        normal_wk = wk
                        try:
                            from app import services
                            wk = services.gym_effective_wake(self.repo, wk)
                        except Exception as exc:
                            self._log(f"gym wake adjust skipped: {exc}")
                        self.context.required_wake_time = wk
                        self._apply_night_type(p.get("night_type") or "auto")
                        # Choose an appropriate smart-wake window for THIS night and feed it to the
                        # orchestrator (wide when rested, narrow when sleep is scarce).
                        try:
                            from sleepctl.controller.wake_orchestrator import choose_wake_window
                            explicit = p.get("window_min")
                            if explicit and int(explicit) > 0:   # user override from the picker
                                win = int(explicit)
                            else:                                  # Auto: choose for this night
                                win = choose_wake_window(self.context.night_type,
                                                         self.cycle.controller.wake_debt_min,
                                                         gym_go=wk < normal_wk,
                                                         base=self._wake_base_window)
                            fixed = bool(explicit and int(explicit) > 0)
                            self.cycle.controller.set_wake_window(win, explicit=fixed)
                            self.wake["window_min"] = win
                            self.wake["window_explicit"] = fixed
                        except Exception as exc:
                            self._skip("wake window selection", exc)
                    self._persist_wake()
                elif t == "clear_wake":
                    self._stop_phone_alarm("alarm cleared")
                    # The bed must stop too: a ring in progress is put back with today's ring
                    # skipped, and the deadline alarm we wrote (free-sleep's held one included)
                    # is disarmed. Clearing used to leave both, so the bed still buzzed.
                    await self._disarm_wake("alarm cleared")
                    self._end_snooze("alarm cleared")
                    self._note_wake_cleared()
                    await self._quiet_bed("alarm cleared")
                    cs.apply_clear_wake(self)
                    self.cycle.controller.wake_vibration_power = self._armed_wake_power
                    self._persist_wake()
                elif t == "arrived_home":
                    # Home in the evening: the wind-down (if it is due) waits a few minutes for
                    # the lights you switch on, then dims them; away mode, if presence set it,
                    # is lifted by its own away_off command.
                    self._wind_down_not_before = datetime.now() + timedelta(minutes=3)
                    self._log("presence: home")
                elif t == "wind_down_now":
                    drv = self.hue_driver
                    if drv is not None and drv.targets:
                        self._hue_async(lambda: drv.wind_down(self.WIND_DOWN_FADE_S), "wind-down")
                elif t == "alarm_off":
                    # "Alarm off" from the Watch / phone while it rings: the bed's vibration,
                    # the phone alarm and the wake lights all stop and STAY off, and the night
                    # goes on (sleeping in). Unlike "I'm awake" it neither ends the session nor
                    # starts the morning light; unlike clearing the alarm it also darkens the
                    # sunrise and holds the lamp off for the rest of the morning.
                    self._stop_phone_alarm("alarm off")
                    await self._disarm_wake("alarm off")
                    self._end_snooze("alarm off")
                    self._lights_off_for_snooze(datetime.now() + timedelta(hours=4))
                    self._note_wake_cleared()
                    await self._quiet_bed("alarm off")
                    cs.apply_clear_wake(self)
                    self.cycle.controller.wake_vibration_power = self._armed_wake_power
                    self._persist_wake()
                    self._log("alarm off: vibration, lights and phone stopped; sleeping in")
                    self._emit_event("wake", "info", "alarm_off",
                                     "alarm turned off from the app; session continues",
                                     {"source": str(p.get("source") or "app")})
                elif t == "autopilot":
                    from sleepctl.learning import autopilot
                    autopilot.set_enabled(self.repo.conn, bool(p.get("enabled", True)))
                    self._apply_autopilot()
                    self._log(f"autopilot {'on' if self._autopilot_on() else 'off'} (dashboard)")
                elif t == "wake_test":
                    await self._wake_test(p.get("vibration_power"),
                                          vibration=bool(p.get("vibration", True)),
                                          lamp_on=bool(p.get("lamp", True)),
                                          hue=bool(p.get("hue", True)))
                elif t == "induce_sleep":
                    self._start_induce()
                    if p.get("lights_out", True):
                        self._bedtime_lights_out()
                elif t == "start_nap":
                    self._start_nap(p.get("duration_min"), p.get("wake_time"))
                elif t == "end_session":
                    self._stop_phone_alarm("session ended")
                    self._end_snooze("session ended")
                    self._end_session("session ended by user")
                elif t == "woke_up":
                    # "I'm awake": end the session AND give the morning light dose. Separate
                    # from end_session so ending a nap or abandoning a session never lights
                    # the room. The user is up, so tonight's alarm is done with.
                    was_nap = self.session_mode == "nap"
                    self._stop_phone_alarm("woke_up")
                    # A ring in progress stops (no backstop) and a deadline alarm we wrote does
                    # not ring. The "awake" flag is set only while a ring is out (a failed put-
                    # back is retried with the skip): set with nothing ringing it outlived the
                    # morning and made the NEXT night's ring stand down after a minute.
                    await self._disarm_wake("woke_up")
                    self._end_snooze("woke_up")
                    if not was_nap and 3 <= datetime.now().hour < 12:
                        # Up for the morning: no alarm rings after it, whoever set it. (An
                        # evening "I'm awake" leaves the morning's alarm alone.)
                        self._note_wake_cleared()
                        await self._quiet_bed("woke_up")
                    self._end_session("user is awake", clear_alarm=not was_nap)
                    if not was_nap:
                        self._start_light_dose("woke_up")
                elif t == "snooze":
                    await self._snooze(p.get("minutes"), str(p.get("source") or "app"))
                elif t == "room_calibrate":
                    self._room_calibrate(p.get("thermometer_f"))
                elif t == "light_on":
                    self._light_off_until = None
                    self._start_light_dose("manual", minutes=p.get("minutes"), manual=True)
                elif t == "declared_awake":
                    # "Why are you awake?" (POST /night/awake, Watch or phone): count it
                    try:
                        ok = self.cycle.controller.note_declared_awakening(
                            self.client.now(), str(p.get("reason") or "unexplained"))
                        self._log(f"night: awake ({p.get('reason')}) declared on the {p.get('source') or 'watch'}"
                                  + ("" if ok else " -- not asleep yet, not counted"))
                    except Exception as exc:
                        self._skip("declared awakening", exc)
                elif t == "light_off":
                    self._stop_light_dose("manual", force=True)
                    # Latch past the orchestrator's post-wake window (window close + margin).
                    close_min = float(getattr(self.cfg.tunables, "wake_window_close_min", 60.0))
                    self._light_off_until = datetime.now() + timedelta(minutes=close_min + 30)
                    # ...and this wake's alarm-time lamp dose is spent: it used to start a fresh
                    # 30-minute dose at the deadline right after "Light off".
                    w = getattr(self.context, "required_wake_time", None)
                    if w is not None:
                        self._alarm_light_fired = w.isoformat()
                elif t == "self_test":
                    await self._run_self_test(p.get("mode", "full"))
                elif t == "self_test_cancel":
                    pass  # handled live by the running battery's cancel poll; no-op here
                elif t == "comfort_cal_start":
                    await self._comfort_start(p)
                elif t == "comfort_cal_rate":
                    await self._comfort_rate(p.get("rating"))
                elif t == "comfort_cal_cancel":
                    await self._comfort_cancel()
            except Exception as exc:  # never let a device hiccup wedge the queue
                # repr + type + the underlying cause: many cloud errors (e.g. RequestError) have an
                # empty str(), which made the log useless ("command prime failed:").
                cause = getattr(exc, "__cause__", None)
                self._log(f"command {t} failed: {type(exc).__name__}: {exc!r}"
                          + (f" <- {cause!r}" if cause is not None else ""))
            else:
                # A device command actually applied: log it to the structured event log (the
                # "what happened and when" query surface). Best-effort, never raises.
                if t in ("prime", "power_on", "power_off", "away_on", "away_off",
                        "set_temp", "stop", "self_test"):
                    self._emit_event("device", "info", t, f"device command applied: {t}", p)
            bridge.mark_applied(self.repo.conn, cmd["id"])
        if changed:
            self._persist_power_state()
        return changed

    _POWER_KV_KEY = "daemon_power_state"

    def _persist_power_state(self) -> None:
        """Emergency Stop, Power Off, Pause, Away and manual mode survive a restart. They lived
        only in memory, so a restart after an Emergency Stop came back powered on, resumed the
        restored session and turned the side back on."""
        try:
            payload = {"power_on": bool(self.power_on), "paused": bool(self.paused),
                       "away": bool(self.away), "mode": self.mode,
                       "manual_target_f": self.manual_target_f,
                       "cold_waived_night": str(getattr(self, "_cold_waived_night", None) or ""),
                       "ts": datetime.now().isoformat()}
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self._POWER_KV_KEY, json.dumps(payload)))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("power-state persistence", exc)

    def _restore_power_state(self) -> None:
        try:
            row = self.repo.conn.execute(
                "SELECT value FROM settings_kv WHERE key=?", (self._POWER_KV_KEY,)).fetchone()
            if not row or not row[0]:
                return
            d = json.loads(row[0])
            self.power_on = bool(d.get("power_on", True))
            self.paused = bool(d.get("paused", False))
            self.away = bool(d.get("away", False))
            if d.get("mode") in ("auto", "manual", "view"):     # view-only survives a restart too
                self.mode = d["mode"]
            if d.get("manual_target_f") is not None:
                self.manual_target_f = float(d["manual_target_f"])
            if d.get("cold_waived_night"):
                self._cold_waived_night = datetime.fromisoformat(d["cold_waived_night"]).date()
            if not self.power_on or self.paused or self.away:
                self._log(f"restored power state after restart: power_on={self.power_on} "
                          f"paused={self.paused} away={self.away}")
        except Exception as exc:
            self._skip("power-state restore", exc)

    async def _run_self_test(self, mode: str) -> None:
        """Run the on-bed self-test / thermal-calibration battery. Pauses normal control (the
        battery drives the device directly), streams progress into runtime_state so the phone
        shows live PASS/FAIL, persists the measured cool/heat calibration for the timing modules,
        and leaves the side OFF (the user presses Power On to resume)."""
        from sleepctl.loop.self_test import run_self_test

        self._log(f"self-test starting (mode={mode})")
        self._emit_event("self_test", "info", "self_test_start",
                         f"self-test starting (mode={mode})", {"mode": mode})
        # Pause the closed loop so we're the only thing driving the device.
        self.paused = True

        def _on_progress(report) -> None:
            self._self_test_report = report.to_dict()
            try:
                bridge.write_self_test(self.repo.conn, self._self_test_report)
            except Exception:
                pass

        def _cancelled() -> bool:
            # Peek the queue WITHOUT consuming it: an emergency stop or an explicit cancel aborts
            # the battery promptly (it then SAFE-OFFs). Non-destructive read (status stays pending).
            try:
                row = self.repo.conn.execute(
                    "SELECT type FROM commands WHERE status='pending' "
                    "AND type IN ('stop','self_test_cancel') LIMIT 1").fetchone()
                return row is not None
            except Exception:
                return False

        try:
            report = await run_self_test(self.client, mode=mode, dry_run=self.dry_run,
                                         on_progress=_on_progress, cancelled=_cancelled)
            self._self_test_report = report.to_dict()
            try:
                if report.calibration:
                    self.repo.save_thermal_calibration(report.calibration)
                if report.resting_baseline:
                    self.repo.save_resting_baseline(report.resting_baseline)
                if report.calibration or report.resting_baseline:
                    self._attach_profiles(self.cycle.controller)  # apply the new anchors now
                    self._log(f"self-test saved: cal={report.calibration} "
                              f"rest={report.resting_baseline}")
            except Exception as exc:
                self._log(f"self-test persistence skipped: {exc}")
            self._log(f"self-test done (overall_passed={report.overall_passed}, "
                      f"aborted={report.aborted})")
            self._emit_event("self_test", "info", "self_test_end",
                             f"self-test done (overall_passed={report.overall_passed})",
                             {"mode": mode, "overall_passed": report.overall_passed,
                              "aborted": report.aborted})
        finally:
            # The battery already powered the side OFF; reflect that and hold so the loop doesn't
            # immediately re-drive. The user presses Power On to resume normal control.
            self.power_on, self.paused = False, True

    # ----------------------------------------------------- comfort calibration
    async def _comfort_set_level(self) -> None:
        """Hold the bed at the current comfort step so you can rate a settled temperature."""
        c = getattr(self, "comfort", None)
        if c is None:
            return
        target = c.current_target_f()
        if target is None:
            return
        self.power_on, self.paused, self.away = True, False, False
        if not self.dry_run:
            await self.client.set_heating_level(
                self.cycle.controller.thermal.to_level(float(target)))

    async def _comfort_start(self, p: dict) -> None:
        from sleepctl.controller.comfort import ComfortCalibration, steps_around
        steps = p.get("steps_f")
        if not steps:
            neutral = self.cycle.controller.thermal.profile.neutral_f
            steps = steps_around(neutral)
        self.comfort = ComfortCalibration(steps_f=[float(s) for s in steps])
        self._comfort_result = None
        self._log(f"comfort calibration started (steps={self.comfort.steps_f})")
        await self._comfort_set_level()

    async def _comfort_rate(self, rating) -> None:
        c = getattr(self, "comfort", None)
        if c is None or rating is None:
            return
        c.rate(int(rating))
        if c.done:
            await self._comfort_finalize()
        else:
            await self._comfort_set_level()

    async def _comfort_finalize(self) -> None:
        c = self.comfort
        prof = c.finalize()
        self._comfort_result = prof.to_dict()
        try:
            self.repo.save_comfort_profile(self._comfort_result)
            self._attach_profiles(self.cycle.controller)  # apply the new neutral now
            self._log(f"comfort calibration saved: {self._comfort_result}")
        except Exception as exc:
            self._log(f"comfort save skipped: {exc}")
        self.comfort = None
        # Leave the bed at the learned neutral, powered + on auto for the night.
        self.power_on, self.paused, self.mode = True, False, "auto"

    async def _comfort_cancel(self) -> None:
        if getattr(self, "comfort", None) is not None:
            self.comfort.cancel()
        self.comfort = None
        self.power_on, self.paused = False, True
        self._log("comfort calibration cancelled")

    def _comfort_snapshot(self) -> Optional[dict]:
        c = getattr(self, "comfort", None)
        if c is not None:
            return c.progress()
        return getattr(self, "_comfort_result", None) and {"running": False, "cancelled": False,
                                                           "result": self._comfort_result}

    def _refresh_precomp(self, now) -> None:
        """Refresh the forecast-driven feed-forward bias (~every 30 min). No-op without a
        weather source. The bias is applied to the thermal controller and surfaced."""
        if self.weather is None:
            return
        # The monotonic clock itself (it is what a loop's time() returns). This method is not a
        # coroutine: asking asyncio for "the current loop" from plain code answers only while
        # the thread happens to have one, and raises once anything has closed it.
        loop_now = time.monotonic()
        if self.precomp.get("trend") is not None and (loop_now - self._precomp_checked) < 1800:
            return
        self._precomp_checked = loop_now
        try:
            fc = self.weather.overnight_forecast(from_dt=now)
            self.precomp = compute_precompensation(fc, self.cfg)
            bias = float(self.precomp.get("bias_f", 0.0) or 0.0)
            # During a night the weather bias may rise but never fall. It is computed from the
            # hours still AHEAD, which warm toward morning, so on 2026-12-03 it eased from +1.2 F
            # at 02:00 to +0.5 F by 07:00 while the bedroom held 73.8 F -- the bed cooled into
            # the wake for a sleeper whose awakenings are cold ones. Reset when the night ends.
            if self._session_running():
                held = getattr(self, "_night_bias_floor", None)
                if held is None:
                    held = self._load_bias_floor(now)       # a restart mid-night keeps it
                if held is not None and bias < held:
                    self.precomp["bias_f_forecast"] = round(bias, 2)
                    bias = held
                    self.precomp["bias_f"] = round(bias, 2)
                    self.precomp["reason"] = (str(self.precomp.get("reason") or "")
                                              + " Held at tonight's level until morning.")
                self._night_bias_floor = max(bias, held) if held is not None else bias
                self._save_bias_floor(self._night_bias_floor, now)
            else:
                if getattr(self, "_night_bias_floor", None) is not None:
                    self._save_bias_floor(None, now)
                self._night_bias_floor = None
            self.cycle.controller.thermal.set_ambient_bias(bias)
            # ...and keep the overnight mean on the night's context, which is saved at
            # close-out: the ML dataset and the trials read context.outdoor_temp_f as their
            # ambient covariate, and the production daemon never wrote it (always NULL).
            mean_f = self.precomp.get("overnight_mean_f")
            if mean_f is not None:
                self.context.outdoor_temp_f = round(float(mean_f), 1)
        except Exception as exc:
            self._skip("ambient precompensation", exc)

    ROOM_MODEL_REFIT_S = 6 * 3600

    def _room_now(self, frame, now) -> dict:
        """The bedroom temperature, corrected by the owner's thermometer checks.

        The Pod's sensor (``sensor``/``pod``/``saved``) is corrected by the median thermometer
        offset (``room_comfort.calibration``); ``raw_f`` keeps what the Pod said. If the checks
        show the Pod does not follow the room at all, there is no room reading (and the bed
        falls back to the forecast). The idle-water estimate is not the Pod's room sensor and is
        left as it is."""
        from sleepctl.learning import room_comfort as rc
        # The home's own thermostat / sensor (HomeKit via the phone, learning.room_climate)
        # first, then a Hue motion sensor's thermometer: real room sensors, as they are.
        try:
            from sleepctl.learning import room_climate
            hk = room_climate.latest(self.repo.conn)
            if hk and hk.get("temp_f") is not None:
                return {"f": float(hk["temp_f"]), "source": hk.get("source") or "homekit",
                        "age_min": hk.get("age_min"), "humidity": hk.get("humidity")}
        except Exception as exc:
            self._skip("home room sensor", exc)
        hue = self._hue_room_reading()
        if hue is not None:
            return hue
        room = self._room_raw(frame, now)
        if room.get("f") is None or room.get("source") == "water":
            return room
        try:
            stamp = time.monotonic()
            cached = getattr(self, "_room_cal_cache", None)
            if cached is None or stamp - cached[1] > 600:
                cached = (rc.calibration(self.repo.conn), stamp)
                self._room_cal_cache = cached
            cal = cached[0]
        except Exception:
            cal = {"offset_f": 0.0, "n": 0, "tracks": None}
        raw = float(room["f"])
        if cal.get("tracks") is False:
            return {"f": None, "source": "pod_unreliable", "age_min": room.get("age_min"),
                    "raw_f": raw, "calibration": cal}
        off = float(cal.get("offset_f") or 0.0)
        return {**room, "f": round(raw + off, 1), "raw_f": raw, "offset_f": off,
                "calibrated_n": int(cal.get("n") or 0)}

    def _room_calibrate(self, thermometer_f) -> Optional[dict]:
        """The owner's thermometer reading, paired with what the Pod's room sensor says now."""
        from sleepctl.learning import room_comfort as rc
        try:
            raw = self._room_raw(None, datetime.now()).get("f")
            if raw is None or self._room_raw(None, datetime.now()).get("source") == "water":
                self._log("room check: no Pod room reading to compare with yet")
                return None
            cal = rc.add_calibration(self.repo.conn, thermometer_f, raw)
            self._room_cal_cache = None
            self._room_model = None                      # usual room is re-read corrected
            if cal is None:
                self._log(f"room check ignored: {thermometer_f!r} is not a room temperature")
                return None
            self._log(f"room check: thermometer {float(thermometer_f):.1f}F vs Pod {raw:.1f}F "
                      f"-> Pod corrected by {cal['offset_f']:+.1f}F over {cal['n']} check(s)"
                      + ("; the Pod does NOT follow the room, room adjustment off"
                         if cal.get("tracks") is False else ""))
            self._emit_event("device", "info", "room_calibrated",
                             f"Room sensor checked against your thermometer "
                             f"({cal['offset_f']:+.1f}°F).",
                             {"offset_f": cal["offset_f"], "n": cal["n"],
                              "tracks": cal.get("tracks")})
            return cal
        except Exception as exc:
            self._skip("room calibration", exc)
            return None

    HUE_ROOM_POLL_S = 300.0

    def _hue_room_reading(self) -> Optional[dict]:
        """The bedroom from a Hue motion sensor's thermometer, when the bridge has one.

        The bridge is asked at most every 5 min, on a worker thread (the loop never waits on
        it); the newest reachable sensor's reading is used while it is under
        ``room_comfort.MAX_AGE_MIN`` old. Paired, but no temperature sensor: None."""
        from sleepctl.learning import room_comfort as rc
        now_m = time.monotonic()
        if now_m - getattr(self, "_hue_room_polled", -1e9) >= self.HUE_ROOM_POLL_S:
            self._hue_room_polled = now_m
            try:
                from app import services
                c = services._get_hue_config(self.repo)
                ip, tok = c.get("bridge_ip"), c.get("token")
            except Exception:
                ip = tok = None
            if ip and tok:
                def _poll(ip=ip, tok=tok):
                    from sleepctl.adapters.hue import room_temperatures
                    got = room_temperatures(ip, tok)
                    self._hue_room = got[0] if got else None
                threading.Thread(target=_poll, name="hue-room", daemon=True).start()
            else:
                self._hue_room = None
        r = getattr(self, "_hue_room", None)
        if not r or r.get("f") is None:
            return None
        age = None
        if r.get("updated") is not None:
            age = (datetime.now(timezone.utc) - r["updated"]).total_seconds() / 60.0
            if age > rc.MAX_AGE_MIN:
                return None
        return {"f": float(r["f"]), "source": "hue", "age_min": round(max(0.0, age), 0)
                if age is not None else None, "sensor": r.get("name")}

    def _room_raw(self, frame, now) -> dict:
        """The bedroom temperature and where it came from, freshest source first:

        * ``sensor``: the frame's own measured room (free-sleep's ambient, or Eight Sleep's
          while its physiology is fresh);
        * ``pod``: the Pod's newest room sample, up to ``room_comfort.MAX_AGE_MIN`` old (Eight
          Sleep's arrive 35-70 min late, and a bedroom moves slowly);
        * ``water``: the idle Pod's settled water (only after hours switched off);
        * ``saved``: the last reading kept across a restart, within the same age limit.
        """
        from sleepctl.learning import room_comfort as rc
        f = getattr(frame, "room_temp_f", None) if frame is not None else None
        if f is not None and rc._finite(f) is not None:
            return {"f": round(float(f), 1), "source": "sensor", "age_min": 0.0}
        reader = getattr(self.client, "room_reading", None)
        if callable(reader):
            try:
                got = reader()
            except Exception:
                got = None
            if got:
                rf, at = got
                age = (datetime.now(timezone.utc) - at).total_seconds() / 60.0
                if -10.0 <= age <= rc.MAX_AGE_MIN:
                    return {"f": rf, "source": "pod", "age_min": round(max(0.0, age), 0),
                            "sample_at": at.isoformat()}
        est = getattr(frame, "room_temp_est_f", None) if frame is not None else None
        if est is not None and rc._finite(est) is not None:
            return {"f": round(float(est), 1), "source": "water", "age_min": None}
        saved = rc.last_reading(self.repo.conn)
        if saved:
            sf, at = saved
            ref = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - ref).total_seconds() / 60.0
            if 0.0 <= age <= rc.MAX_AGE_MIN:
                return {"f": sf, "source": "saved", "age_min": round(age, 0)}
        return {"f": None, "source": None, "age_min": None}

    def _refresh_room(self, frame, now) -> None:
        """Follow the ROOM, not just the forecast: a bedroom colder than your usual warms the bed
        (and a warmer one cools it) by your learned slope, bounded by ``precomp_max_bias_f``.
        Without a room reading the forecast's bias stands, exactly as before. Never raises."""
        try:
            from sleepctl.learning import room_comfort as rc
            room = self._room_now(frame, now)
            self.room = room
            if not bool(getattr(self.cfg.tunables, "room_comfort_enabled", True)):
                return
            stamp = datetime.now(timezone.utc)
            if (self._room_model is None or self._room_model_at is None
                    or (stamp - self._room_model_at).total_seconds() > self.ROOM_MODEL_REFIT_S):
                self._room_model = rc.fit(self.repo.conn)
                self._room_model_at = stamp
            forecast_bias = float(self.precomp.get("bias_f", 0.0) or 0.0)
            if room.get("f") is None:
                self.precomp["room"] = {**room, "model": self._room_model, "bias_f": None,
                                        "reason": "bedroom temperature unknown -- following "
                                                  "the forecast"}
                return
            cap = float(getattr(self.cfg.tunables, "precomp_max_bias_f", 2.0) or 0.0)
            bias, why = rc.bias_for(room["f"], self._room_model, cap)
            self.cycle.controller.thermal.set_ambient_bias(bias)
            self.precomp["room"] = {**room, "model": self._room_model, "bias_f": bias,
                                    "forecast_bias_f": round(forecast_bias, 2), "reason": why}
            # A new Pod sample (or a measured room every 10 min) joins tonight's record, with the
            # bias the bed ran, which is what the slope learns from.
            if self._session_running() and room["source"] in ("sensor", "pod", "hue"):
                key = room.get("sample_at") or None
                due = (self._room_recorded_at is None
                       or (stamp - self._room_recorded_at).total_seconds() >= 600)
                if (key is not None and key != self._room_recorded_key) or \
                        (key is None and due):
                    nd = self.cycle.night_date(now)
                    # stored RAW: the thermometer correction is applied on reading, so a
                    # later check also corrects these
                    is_pod = room["source"] != "hue"
                    raw = room.get("raw_f", room["f"])
                    rc.record(self.repo.conn, nd, raw, bias, pod=is_pod)
                    if is_pod:                 # "saved" stands in for the Pod only
                        rc.remember_last(self.repo.conn, raw, stamp)
                    self._room_recorded_key = key
                    self._room_recorded_at = stamp
        except Exception as exc:
            self._skip("room comfort", exc)

    # ------------------------------------------------------------------ thermal strategy
    STRATEGY_REFRESH_S = 1800.0
    STRATEGY_RECORD_S = 600.0
    ROOM_HIST_MIN_GAP_MIN = 4.0

    def _note_room_point(self, room: dict, now_utc) -> None:
        """Keep the bedroom's recent readings (for its trend): a Pod reading at its own sample
        time, a live sensor at now minus its age. At most one point per few minutes, 4 h kept."""
        f = room.get("f")
        if f is None or room.get("source") in (None, "water", "pod_unreliable"):
            return
        at = None
        if room.get("sample_at"):
            try:
                at = datetime.fromisoformat(str(room["sample_at"]))
                at = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
            except Exception:
                at = None
        if at is None:
            at = now_utc - timedelta(minutes=float(room.get("age_min") or 0.0))
        hist = self._room_hist
        if hist and abs((at - hist[-1][0]).total_seconds()) < self.ROOM_HIST_MIN_GAP_MIN * 60:
            return
        hist.append((at, float(f)))
        cut = now_utc - timedelta(hours=4)
        self._room_hist = [p for p in hist if p[0] >= cut][-120:]

    def _strategy_off(self) -> None:
        """Today's behaviour exactly: no strategy offset, no early pre-warm, no widened band."""
        ctl = self.cycle.controller
        ctl.comfort_warm_widen_f = 0.0
        self._strategy_extra_f = 0.0
        self._strategy_curve = (0.0, 0.0)
        self._prewarm_lead_min = 0.0
        self._prewarm_early_ok_min = 0.0

    def _apply_thermal_strategy(self, frame, now) -> None:
        """Each temperature signal doing its own job (sleepctl.learning.thermal_strategy): last
        night's wrist -> tonight's starting offset, the room's fall -> warmth ahead of it, a cold
        room -> an earlier/stronger wake warm-up and onset pre-warm, a fever night -> a wider warm
        side. Computes tonight's terms only: the offset is added to the controller's command on
        its way to the bed (``_strategy_actuate``), so the controller's own decisions are exactly
        today's. Each term is bounded and 0 without its signal; any failure is today. Never
        raises."""
        try:
            from sleepctl.learning import thermal_strategy as ts
            ctl = self.cycle.controller
            t = self.cfg.tunables
            now_utc = datetime.now(timezone.utc)
            night = self.cycle.night_date(now)
            room = self.room or {}
            self._note_room_point(room, now_utc)
            st = {"night": night, "terms": {}, "extra_f": 0.0,
                  "surface_loop_live": bool(getattr(t, "surface_loop_live", False))}
            if not bool(getattr(t, "thermal_strategy_enabled", True)):
                self._strategy_off()
                self._strategy = {**st, "status": "off (thermal_strategy_enabled false)"}
                return
            if self._simple():
                self._strategy_off()
                self._strategy = {**st, "status": "simple mode: the bed is your temperature"}
                return
            nap = str(getattr(self, "session_mode", "") or "").startswith("nap")
            running = self._session_running()
            conn = self.repo.conn
            # Wrist and fever: once per night, re-read every 30 min (Health data lands by day).
            cache = self._strategy_cache or {}
            mono = time.monotonic()
            if cache.get("night") != night or mono - float(cache.get("at", -1e9)) \
                    > self.STRATEGY_REFRESH_S:
                fever = ts.fever_tonight(conn, night)
                dev = ts.wrist_deviation(conn, night)
                try:
                    from sleepctl.learning import comfort_correlates
                    val = ts.wrist_validation(comfort_correlates.cached(conn))
                except Exception:
                    val = {"validated": False}
                if fever.get("fever"):
                    ts.mark_fever(conn, night, fever.get("signals") or [])
                    if not (cache.get("night") == night and (cache.get("fever") or {}).get("fever")):
                        self._log(f"thermal strategy: wrist temperature up with "
                                  f"{', '.join(fever.get('signals') or [])}: comfort band's warm "
                                  f"side widened {ts.FEVER_WARM_WIDEN_F:.0f}F, the night kept out "
                                  f"of comfort learning")
                cache = {"night": night, "at": mono, "fever": fever, "dev": dev, "val": val}
                self._strategy_cache = cache
            fever = bool((cache.get("fever") or {}).get("fever"))
            validated = bool((cache.get("val") or {}).get("validated"))
            w = ts.wrist_offset(cache.get("dev"), validated, fever)
            wrist_f = 0.0 if nap else float(w["offset_f"])
            # Room: the trend ahead, and how cold it is against your usual.
            model = self._room_model or {}
            room_ok = (bool(getattr(t, "room_comfort_enabled", True)) and room.get("f") is not None
                       and room.get("source") not in (None, "water", "pod_unreliable"))
            slope = ts.room_trend(self._room_hist, now_utc) if room_ok else None
            if room_ok and running and not nap:
                tb, twhy = ts.trend_bias(slope, room.get("age_min"),
                                         float(model.get("slope", 0.3) or 0.0))
            else:
                tb, twhy = 0.0, ("no room reading" if not room_ok else "no session")
            scale = (ts.room_cold_scale(room.get("f"), model.get("usual_room_f"))
                     if room_ok else 0.0)
            wb, wlead, wwhy = 0.0, 0.0, "no session"
            if running and not nap:
                try:
                    wake_at = ctl._phase_wake(now, getattr(self.context, "required_wake_time",
                                                           None))
                except Exception:
                    wake_at = None
                wb, wlead, wwhy = ts.wake_pre_ramp(now, wake_at, ctl.effective_wake_window_min(),
                                                   scale)
            terms = {"wrist": round(wrist_f, 2), "room_trend": tb, "wake_room": wb}
            if bool(getattr(t, "surface_loop_live", False)) and self._surface_loop is not None \
                    and running and not nap:
                terms["surface_loop"] = self._surface_loop.live_correction()
            self._strategy_extra_f = ts.sum_terms(terms)
            plan = ts.prewarm_plan(scale, max(0.0, wrist_f))
            self._strategy_curve = (plan["curve_warm_f"], plan["ramp_speedup"])
            ctl.comfort_warm_widen_f = ts.FEVER_WARM_WIDEN_F if fever else 0.0
            self._prewarm_lead_min = plan["lead_min"]
            self._prewarm_early_ok_min = (plan["lead_min"]
                                          if plan["lead_min"] > 0 and self._prewarm_is_warmer(frame)
                                          else 0.0)
            dev = cache.get("dev") or {}
            st.update({
                "status": "on", "terms": terms, "extra_f": self._strategy_extra_f,
                "applied_f": round(float(getattr(self, "_strategy_applied_f", 0.0) or 0.0), 2),
                "wrist": {"offset_f": round(wrist_f, 2), "direction": w.get("direction"),
                          "validated": validated, "why": w.get("why"),
                          "dev_c": dev.get("dev_c"), "baseline_nights": dev.get("baseline_nights")},
                "fever": {"on": fever, "signals": (cache.get("fever") or {}).get("signals"),
                          "warm_widen_f": ctl.comfort_warm_widen_f},
                "room": {"f": room.get("f"), "source": room.get("source"),
                         "age_min": room.get("age_min"), "trend_f_per_h": slope,
                         "trend_why": twhy, "cold_scale": scale},
                "wake": {"bias_f": wb, "lead_min": wlead, "why": wwhy},
                "prewarm": {**plan, "early_start_ok_min": self._prewarm_early_ok_min,
                            **({k: v for k, v in (self._prewarm_state or {}).items()
                                if k != "night"} if (self._prewarm_state or {}).get("night")
                               == night else {})},
            })
            self._strategy = st
            # tonight's private record for the learners, every 10 min of a night session
            if running and not nap:
                last = getattr(self, "_strategy_recorded_mono", None)
                if last is None or mono - last >= self.STRATEGY_RECORD_S:
                    self._strategy_recorded_mono = mono
                    ts.record_night(
                        conn, night, room_trend_f_h=slope,
                        wrist_dev_f=(round(float(dev["dev_c"]) * 1.8, 2)
                                     if dev.get("dev_c") is not None else None),
                        wrist_offset_f=round(wrist_f, 2), fever=fever or None,
                        room_cold_scale=scale)
        except Exception as exc:
            self._skip("thermal strategy", exc, note="today's behaviour kept")
            try:
                self._strategy_off()
                self._strategy = {"status": f"error ({type(exc).__name__}): today's behaviour"}
            except Exception:
                pass

    #: The strategy offset moves at most this much per control tick (a new term eases in).
    STRATEGY_SLEW_F = 0.5
    _STRATEGY_STATES = ("induction", "maintenance", "wake_recovery", "wake_window")

    def _strategy_actuate(self, decision, now):
        """The command on its way to the bed: the controller's decision (exactly today's) plus
        the strategy offset, through ``thermal_strategy.offset_target`` -- never colder than the
        decision, within the comfort band's warm side, eased in at ``STRATEGY_SLEW_F`` per tick.
        Returns the SAME decision object when there is nothing to add (the bed gets exactly what
        it got before); otherwise a copy (the controller keeps its own). Never raises."""
        if decision is None:
            return decision
        try:
            from dataclasses import replace

            from sleepctl.learning import thermal_strategy as ts
            ctl = self.cycle.controller
            state = getattr(decision.state, "value", str(decision.state))
            nap = str(getattr(self, "session_mode", "") or "").startswith("nap")
            want = float(getattr(self, "_strategy_extra_f", 0.0) or 0.0)
            curve_w, curve_s = getattr(self, "_strategy_curve", (0.0, 0.0)) or (0.0, 0.0)
            if (state not in self._STRATEGY_STATES or nap or self.mode != "auto"
                    or not self._session_running()):
                self._strategy_applied_f = 0.0
                self._strategy_last_f = None
                return decision
            today = float(decision.target_temp_f)
            target = today
            why = None
            reason = str(decision.reason or "")
            if state == "induction" and reason.startswith("bedtime curve") and (curve_w or curve_s):
                # your bedtime curve, tonight's version: warmer by the wrist term, sooner in a
                # cold room -- slew-limited from what the bed was last given, never below today
                got = ctl._bedtime_curve_target(decision.state, now, self.cfg,
                                                warm_offset_f=curve_w, ramp_speedup=curve_s)
                if got is not None:
                    step = float(getattr(self.cfg.tunables, "max_step_f", 2.0) or 2.0)
                    prev = getattr(self, "_strategy_last_f", None)
                    # the session's first tick is the controller's own (its slew from the hold)
                    f = today if prev is None else min(float(got[0]), float(prev) + step)
                    target = max(today, f)
                    why = f"bedtime curve +{target - today:.1f}F (thermal strategy)"
                self._strategy_applied_f = round(target - today, 3)
            else:
                cur = float(getattr(self, "_strategy_applied_f", 0.0) or 0.0)
                cur = cur + max(-self.STRATEGY_SLEW_F, min(self.STRATEGY_SLEW_F, want - cur))
                self._strategy_applied_f = round(cur, 3)
                if abs(cur) > 1e-9:
                    band = getattr(ctl, "comfort_profile", None) or {}
                    hi = None
                    if band.get("warm_edge_f") is not None:
                        t = self.cfg.tunables
                        hi = float(band["warm_edge_f"]) + float(
                            getattr(t, "comfort_clamp_margin_f", 0.0) or 0.0)
                        neutral = getattr(ctl.thermal, "measured_neutral_f", None)
                        allow = float(getattr(t, "comfort_clamp_warm_allowance_f", 0.0) or 0.0)
                        if neutral is not None and allow > 0:
                            hi = max(hi, float(neutral) + allow)
                        hi += float(getattr(ctl, "comfort_warm_widen_f", 0.0) or 0.0)
                    target = ts.offset_target(today, cur, band.get("cool_edge_f"), hi,
                                              getattr(ctl, "session_floor_f", None))
                    why = f"thermal strategy {target - today:+.1f}F"
            cap = (ctl.induction_cap_f() if state == "induction"
                   else ctl.ceiling_in_force(decision.state, decision.thermal_intent))
            if cap is not None and target > max(cap, today):
                # tonight's ceiling (your cooler change) is the last word: no offset above it
                target = max(cap, today)
                self._strategy_applied_f = round(target - today, 3)
            self._strategy_last_f = target
            if abs(target - today) < 1e-9:
                return decision
            from sleepctl.controller.calibration import clamp_fahrenheit
            target = float(clamp_fahrenheit(target))
            level = ctl.thermal.to_level(target)
            payload = dict(decision.log_payload or {})
            payload["controller_target_f"] = round(today, 2)
            payload["controller_target_level"] = decision.target_level
            return replace(decision, target_temp_f=round(target, 2), target_level=level,
                           reason=f"{reason}; {why}", log_payload=payload)
        except Exception as exc:
            self._skip("thermal strategy actuation", exc, note="the controller's command stands")
            return decision

    def _prewarm_hold_level(self) -> int:
        """The pre-bed hold level the bedtime curve starts from, with tonight's warm offset."""
        from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit
        dial = float(getattr(self.cfg.tunables, "bedtime_get_in_dial", -2.0))
        level = int(round(max(-10.0, min(10.0, dial)) * 10))
        off = max(0.0, float((getattr(self, "_strategy_curve", None) or (0.0, 0.0))[0] or 0.0))
        if off > 0:
            level = max(level, int(fahrenheit_to_level(float(level_to_fahrenheit(level)) + off)))
        return max(-100, min(100, level))

    def _prewarm_is_warmer(self, frame) -> bool:
        """Starting the pre-bed hold early may only ever warm the bed: the Pod's own target must
        not be warmer than the hold (an app schedule running warmer is left alone)."""
        try:
            tl = getattr(frame, "target_level", None) if frame is not None else None
            return tl is None or int(tl) <= self._prewarm_hold_level()
        except Exception:
            return False

    def _note_prewarm(self, frame, now, level: int) -> None:
        """Did the bed reach the pre-bed temperature before you got in? Tracks the water (device
        level within 5 of the hold) and, when there is one, the bed-surface reading."""
        night = self.cycle.night_date(now)
        st = self._prewarm_state if (self._prewarm_state or {}).get("night") == night else {}
        if not st:
            st = {"night": night, "started_at": now.isoformat(timespec="minutes"),
                  "target_level": int(level), "reached_at": None}
        st["target_level"] = int(level)
        dl = getattr(frame, "device_level", None) if frame is not None else None
        if dl is not None and st.get("reached_at") is None and abs(int(dl) - int(level)) <= 5:
            st["reached_at"] = now.isoformat(timespec="minutes")
        sf = getattr(frame, "bed_temp_f", None) if frame is not None else None
        if sf is None:
            reader = getattr(self.client, "bed_surface_reading", None)
            try:
                got = reader() if callable(reader) else None
                sf = got[0] if got else None
            except Exception:
                sf = None
        if sf is not None:
            st["surface_f"] = round(float(sf), 1)
        self._prewarm_state = st

    def _prewarm_entry(self, now) -> None:
        """At bed entry: freeze whether the pre-warm had arrived, onto tonight's record."""
        st = self._prewarm_state or {}
        night = self.cycle.night_date(now)
        if st.get("night") != night or st.get("entry_at"):
            return
        st["entry_at"] = now.isoformat(timespec="minutes")
        reached = st.get("reached_at")
        st["reached_before_entry"] = reached is not None
        if reached:
            try:
                st["reached_min_before_entry"] = round(
                    (now - datetime.fromisoformat(reached)).total_seconds() / 60.0, 0)
            except Exception:
                pass
        self._prewarm_state = st
        try:
            from sleepctl.learning import thermal_strategy as ts
            ts.record_night(self.repo.conn, night,
                            prewarm_reached=st["reached_before_entry"],
                            prewarm_min_ahead=st.get("reached_min_before_entry"))
            self._log("pre-warm: the bed " + ("had reached" if reached else "had NOT reached")
                      + " the get-in temperature when you got in")
        except Exception as exc:
            self._skip("pre-warm record", exc)

    def _surface_now(self, frame, now_utc):
        """``(°F, sample time UTC, source)`` of the bed surface: the Pod's newest ``tempBedC`` with
        its own sample time (35-70 min late: the populated source on Eight Sleep's feed), else
        the frame's live reading (free-sleep's cover sensor / an external one), stamped now."""
        reader = getattr(self.client, "bed_surface_reading", None)
        if callable(reader):
            try:
                got = reader()
            except Exception:
                got = None
            if got:
                return (float(got[0]), got[1], "pod_trends")
        f = getattr(frame, "bed_temp_f", None) if frame is not None else None
        if f is not None:
            return (float(f), now_utc, getattr(self, "_bed_temp_source", None) or "pod_live")
        return None

    def _surface_shadow_tick(self, frame, decision, now) -> None:
        """The closed loop on the bed SURFACE, in shadow (controller.surface_loop): what it would
        command beside what the bed got, on the decision's telemetry and tonight's summary. It
        writes nothing to the bed; ``surface_loop_live`` alone would add its correction (via
        the strategy terms, next tick). Never raises."""
        if decision is None:
            return
        try:
            from sleepctl.controller.surface_loop import SurfaceLoop, load_calibration
            from sleepctl.learning import thermal_strategy as ts
            running = self._session_running()
            if running:
                self._prewarm_entry(now)
            if not running or str(getattr(self, "session_mode", "") or "").startswith("nap"):
                self._surface_shadow = {"status": "no night session"}
                return
            if self._owner_hold(now)[0] is not None:
                # the bed is holding YOUR level: the steady hold (live) owns the surface loop
                self._surface_shadow = {"status": "your setting: steady hold is live"}
                return
            ctl = self.cycle.controller
            now_utc = datetime.now(timezone.utc)
            night = self.cycle.night_date(now)
            loop = self._surface_loop
            if loop is None or loop.night != night:
                if loop is not None:
                    loop.save(self.repo.conn)
                loop = SurfaceLoop(load_calibration(self.repo.conn))
                self._surface_loop = loop
            band = getattr(ctl, "comfort_profile", None) or {}
            state = getattr(decision.state, "value", str(decision.state))
            pres = getattr(frame, "presence", None) if frame is not None else None
            occupied = (True if pres is True or (pres is None and state in (
                "maintenance", "wake_recovery", "wake_window", "induction")) else
                False if pres is False else None)
            live_corr = float((self._strategy or {}).get("terms", {}).get("surface_loop") or 0.0)
            surface = self._surface_now(frame, now_utc)
            out = loop.tick(now_utc, night, decision.target_temp_f, occupied, surface,
                            cool_edge_f=band.get("cool_edge_f"),
                            warm_edge_f=band.get("warm_edge_f"),
                            floor_f=getattr(ctl, "session_floor_f", None),
                            open_loop_f=decision.target_temp_f - live_corr)
            out["live"] = bool(getattr(self.cfg.tunables, "surface_loop_live", False))
            self._surface_shadow = out
            try:
                if isinstance(decision.log_payload, dict):
                    decision.log_payload["thermal_strategy"] = {
                        k: v for k, v in (self._strategy or {}).items()
                        if k in ("status", "terms", "extra_f")}
                    decision.log_payload["thermal_strategy"]["applied_f"] = round(
                        float(getattr(self, "_strategy_applied_f", 0.0) or 0.0), 3)
                    decision.log_payload["surface_shadow"] = {
                        k: out.get(k) for k in ("status", "shadow_f", "divergence_f",
                                                "correction_f", "error_f", "surface_age_min",
                                                "uncommanded_rise_f", "live")}
            except Exception:
                pass
            if out.get("new_sample") and occupied and surface is not None:
                ts.record_night(self.repo.conn, night, surface_f=surface[0])
            if out.get("uncommanded_rise_f") is not None and \
                    loop.stats.get("rise_episodes", 0) != getattr(self, "_rise_logged", 0):
                self._rise_logged = loop.stats.get("rise_episodes", 0)
                self._emit_event("thermal", "info", "surface_rise_uncommanded",
                                 "The bed surface rose without a warmer command (heating up "
                                 "under the duvet?). Shadow only: the surface loop would have "
                                 f"eased to {out['shadow_f']:.1f}F.",
                                 {"rise_f": out["uncommanded_rise_f"], "shadow_f": out["shadow_f"],
                                  "actual_f": out.get("actual_f"), "actuated": False})
            mono = time.monotonic()
            if mono - getattr(self, "_surface_saved_mono", -1e9) >= self.STRATEGY_RECORD_S:
                self._surface_saved_mono = mono
                loop.save(self.repo.conn)
        except Exception as exc:
            self._skip("surface shadow loop", exc)

    # ------------------------------------------------------------------ steady hold
    def _owner_hold(self, now):
        """``(key, level)`` of the level YOU chose and the bed is holding -- Manual mode, or a
        change of yours held in Auto -- else ``(None, None)``. The key changes with every new
        owner setting (the steady hold resets on it)."""
        try:
            if not self.power_on or self.paused or self.away:
                return None, None
            uo = getattr(self, "_user_override", None)
            uo_on = bool(uo and self._user_override_active(now))
            if uo_on and uo.get("side_off"):
                return None, None                      # a side switched off is not a level
            if self.mode == "manual" and self.manual_target_f is not None:
                # a hand on the Pod in Manual becomes the manual level (_set_manual_level): the
                # same key either way, so the hold does not restart when that hold lapses
                level = (int(uo["level"]) if uo_on else
                         int(self.cycle.controller.thermal.to_level(float(self.manual_target_f))))
                return ("manual", level), level
            if self.mode == "auto" and uo_on:
                at = uo.get("at")
                return (("hold", int(uo["level"]),
                         at.isoformat() if isinstance(at, datetime) else str(at)),
                        int(uo["level"]))
        except Exception:
            pass
        return None, None

    def _hold_desired(self, level: int) -> int:
        """Your level plus the steady hold's correction, when the hold is live on that level."""
        sh = getattr(self, "_steady", None)
        if (sh is None or not bool(getattr(self.cfg.tunables, "surface_hold_live", True))
                or sh.owner_level is None or int(sh.owner_level) != int(level)):
            return int(level)
        return self._cap_hold_level(int(sh._level()), int(level))

    def _cap_hold_level(self, desired, level):
        """The steady hold's correction may not warm past tonight's ceiling (your own level
        stands, whatever it is)."""
        cap = getattr(self.cycle.controller, "session_ceiling_f", None)
        if desired is None or level is None:
            return desired
        limited = self._limit_level(int(desired))
        if limited < int(desired):
            from sleepctl.controller.calibration import level_to_fahrenheit
            self._note_auto_limited(float(level_to_fahrenheit(int(desired))))
            desired = limited
        if cap is None:
            return desired
        return min(int(desired),
                   max(int(level), int(self.cycle.controller.thermal.to_level(float(cap)))))

    def _hold_occupied(self, frame) -> Optional[bool]:
        pres = getattr(frame, "presence", None) if frame is not None else None
        if pres is not None:
            return bool(pres)
        state = getattr(getattr(self.cycle.controller, "sm", None), "state", None)
        # no presence reading: a night session the controller believes you are asleep in
        if getattr(state, "value", "") in ("maintenance", "wake_recovery", "wake_window"):
            return True
        return None

    async def _steady_hold_tick(self, frame, now) -> None:
        """Hold the bed SURFACE where your chosen level put it (controller.steady_hold). Writes
        your level + a slow, bounded correction; nothing at all with ``surface_hold_live`` off,
        no owner setting, an empty bed, unknown presence or no fresh surface reading. Never
        raises."""
        try:
            if not bool(getattr(self.cfg.tunables, "surface_hold_live", True)):
                self._steady = None
                self._hold_status = {"status": "off (surface_hold_live false)"}
                return
            from sleepctl.controller.steady_hold import SteadyHold
            key, level = self._owner_hold(now)
            sh = getattr(self, "_steady", None)
            if sh is None:
                sh = self._steady = SteadyHold()
            if self._app_hold_active():
                # Exactly what you set, for its window: no corrections around it.
                self._hold_status = {"status": "as you set it", "level": level}
                return
            now_utc = datetime.now(timezone.utc)
            out = sh.tick(now_utc, key, level, self._hold_occupied(frame),
                          self._surface_now(frame, now_utc), night=self.cycle.night_date(now))
            self._hold_status = out
            for ev in out.get("events") or []:
                self._log(f"steady hold: {ev}")
            mono = time.monotonic()
            if mono - getattr(self, "_hold_saved_mono", -1e9) >= self.STRATEGY_RECORD_S:
                self._hold_saved_mono = mono
                sh.save(self.repo.conn)
            desired = self._cap_hold_level(out.get("level"), level)
            cmd = getattr(self, "_last_commanded_level", None)
            if level is None or desired is None or cmd is None or int(desired) == int(cmd):
                return
            await self._set_level(int(desired))
            self._remember_hold_write(int(desired), now)
            if self.mode == "manual":
                self._manual_written = (int(desired), mono)
            delta = int(desired) - int(cmd)
            self._log(f"steady hold: level {cmd} -> {desired} (yours {level}; surface "
                      f"{out.get('measured_f')}F vs reference {out.get('reference_f')}F)")
            self._emit_event("thermal", "info", "steady_hold_correction",
                             f"steady hold: level {cmd} -> {desired} (yours {level})",
                             {"reason": "steady hold", "reference_f": out.get("reference_f"),
                              "measured_f": out.get("measured_f"), "error_f": out.get("error_f"),
                              "level_delta": delta, "level": int(desired),
                              "owner_level": int(level),
                              "correction_levels": out.get("correction_levels"),
                              "status": out.get("status")})
        except Exception as exc:
            self._skip("steady hold", exc, note="your level is held as written")

    def _hold_brief(self) -> dict:
        """For /status: ``{reference_f, measured_f, error_f, correcting, ...}`` -- the app's
        "holding 85.2F"."""
        h = getattr(self, "_hold_status", None) or {}
        return {"live": bool(getattr(self.cfg.tunables, "surface_hold_live", True)),
                "status": h.get("status"), "owner_level": h.get("owner_level"),
                "reference_f": h.get("reference_f"), "measured_f": h.get("measured_f"),
                "error_f": h.get("error_f"), "correcting": bool(h.get("correcting")),
                "level": h.get("level"), "correction_levels": h.get("correction_levels"),
                "surface_age_min": h.get("surface_age_min")}

    def _remember_hold_write(self, level: int, now) -> None:
        """The pod guard must know the hold's writes are ours (``_ours_recently``) -- but only the
        latest two: a tap of yours landing on a level the hold passed through an hour ago is a
        tap, not our echo."""
        mine = list(getattr(self, "_hold_writes", []) or [])
        ours = list(getattr(self, "_our_levels", []) or [])
        if ours and int(ours[-1][0]) == int(level):
            mine.append(ours[-1])
        old, mine = mine[:-2], mine[-2:]
        self._hold_writes = mine
        if old:
            self._our_levels = [e for e in ours if e not in old]
            self._save_our_levels()

    BIAS_FLOOR_KV_KEY = "night_bias_floor"

    def _load_bias_floor(self, now) -> Optional[float]:
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         (self.BIAS_FLOOR_KV_KEY,)).fetchone()
            st = json.loads(row[0]) if row and row[0] else None
            if not st:
                return None
            at = datetime.fromisoformat(str(st.get("at")))
            if abs((now - at).total_seconds()) > 12 * 3600:
                return None                     # another night's
            # the same night only, and never into a nap: a 15:00 nap after a restart picked up
            # last night's +1.4 F (2026-12-04 break test)
            if st.get("night") and st["night"] != self.cycle.night_date(now):
                return None
            if str(getattr(self, "session_mode", "") or "").startswith("nap"):
                return None
            return float(st["bias"])
        except Exception:
            return None

    def _save_bias_floor(self, bias: Optional[float], now) -> None:
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.BIAS_FLOOR_KV_KEY,
                 json.dumps({"bias": round(float(bias), 3), "at": now.isoformat(),
                             "night": self.cycle.night_date(now)})
                 if bias is not None else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("night bias floor", exc)

    def _read_frame(self):
        """Read the Pod frame and fuse a fresh wearable sample over it (if a wearable is
        attached) — sub-minute HR/movement onto the ~60s Pod data, controller-transparent.

        Presence-gated: the phone is only fused while the Pod senses you in bed. The moment
        bed presence drops (you got up), the phone feed is ignored — so it auto-engages on
        bed-in and disengages on bed-out with no phone-side action. (Unknown presence still
        fuses, so we never lose data to a missing reading.)"""
        frame = self.client.read_frame()
        # INDEPENDENT bed temperature, when the Pod will not supply one. This is the measurement
        # ThermalPlanner.resolve needs to close its loop; without it every thermal decision is
        # open-loop feedforward the system cannot check. Never overrides a real Pod reading --
        # only fills the gap, and only while fresh (read_bed_temp_sample enforces that).
        if frame is not None and frame.bed_temp_f is None:
            try:
                ext = bridge.read_bed_temp_sample(self.repo.conn)
                if ext:
                    frame.bed_temp_f = float(ext["temp_f"])
                    self._bed_temp_source = ext.get("source") or "external"
            except Exception as exc:
                self._skip("external bed temperature", exc)
        self._phone_fused = False
        # The bed's own live movement (Eight Sleep's real-time feed / the free-sleep raw stream):
        # whole-body, every second, always there when the bed is. It outranks a wearable's
        # movement, whose scale differs (wrist actigraphy), so the controller sees ONE consistent
        # movement signal instead of a source that changes from tick to tick.
        bed_live = getattr(self.client, "bed_movement_live", None)
        try:
            bed_live = bool(bed_live()) if bed_live is not None else False
        except Exception:
            bed_live = False
        bed_movement = frame.movement if (frame is not None and bed_live) else None
        if self.wearable is not None and frame.presence is not False:
            try:
                from sleepctl.adapters.wearable import fuse_sample
                self._phone_fused = fuse_sample(frame, self.wearable.read_sample())
            except Exception as exc:
                self._skip("wearable fusion", exc)
            if bed_movement is not None:
                frame.movement = bed_movement
            # Attach the DENSE trailing HR/movement series (~1 sample/2 s from the Verity) for the
            # wearable sleep-stager. The frame fields alone are ~1 sample/minute, which washes out
            # the short-timescale HR variability staging relies on. Purely additive and
            # best-effort: on any failure the stager falls back to the frame buffer.
            try:
                reader = getattr(self.wearable, "read_history", None)
                if reader is not None:
                    hist = reader(minutes=45.0) or {}
                    if hist.get("hr"):
                        frame.hr_history = hist["hr"]
                    if hist.get("activity"):
                        frame.activity_history = hist["activity"]
                        # Which SCALE that series is on. bridge.sensor_history_series returns
                        # "counts" for the wearable's own PIM and "phone_index" for the iPhone's
                        # 0..1 index -- a ~17x difference measured on real data. Any absolute
                        # motion threshold is meaningless without it, so thread it through rather
                        # than letting the controller guess.
                        frame.activity_units = hist.get("activity_units")
                    if hist.get("rr"):
                        frame.rr_history = hist["rr"]   # beat intervals for per-epoch HRV
                    self._attach_night_hr(frame, hist.get("hr") or [])
            except Exception as exc:
                self._skip("dense sensor history", exc)
        # The band's own word that it is off the arm (charger / not worn), fresh. This is what
        # ends a session the moment the band goes on its charger instead of an hour later.
        if frame is not None:
            try:
                off = bridge.read_wearable_off_arm(self.repo.conn)
                # only the band that is steering: a Verity on its charger must not end a night
                # the Watch is measuring (2026-12-15 audit)
                steering = str(getattr(frame, "hr_source", None) or "")
                mine = not off or not off.get("source") or not steering \
                    or str(off.get("source")) == steering
                if off and mine and float(off.get("age_s") or 0.0) >= self._OFF_ARM_MIN_AGE_S:
                    frame.wearable_off_arm = True
            except Exception as exc:
                self._skip("wearable off-arm state", exc)
        self._record_bed_movement(bed_movement)
        return frame

    @staticmethod
    def _night_rr_batches(lo: float, hi: float) -> list:
        """Beat-interval batches in [lo, hi] for SleepECG. Runs on the stager's own thread, so
        it opens (and closes) its own database connection."""
        from app.db import get_repo
        from sleepctl.ml.oss_sidecar import rr_batches
        repo = get_repo()
        try:
            return rr_batches(repo.conn, lo, hi)
        finally:
            repo.close()

    def _attach_night_hr(self, frame, window_hr) -> None:
        """The night's heart rate SO FAR, binned to 30 s, for the live OpenVitals stager (it reads
        the whole night from bed entry, not a 45-min window). Built once from the database when a
        night starts (or after a restart), then refreshed from each tick's dense window."""
        ctrl = self.cycle.controller
        entry = getattr(ctrl, "_bed_entry_time", None)
        if entry is None:
            self._night_hr = None
            return
        start = entry.timestamp()
        nh = getattr(self, "_night_hr", None)
        if nh is None or nh.get("start") != start:
            rows = []
            try:
                mins = min(16 * 60.0, max(1.0, (time.time() - start) / 60.0 + 2.0))
                rows = bridge.sensor_history_series(self.repo.conn, minutes=mins,
                                                    max_rows=120000).get("hr") or []
            except Exception as exc:
                self._skip("night heart-rate backfill", exc)
            nh = self._night_hr = {"start": start, "bins": {}}
            self._bin_night_hr(nh, rows, overwrite_from=None)
        if window_hr:
            self._bin_night_hr(nh, window_hr, overwrite_from=min(t for t, _ in window_hr) + 30.0)
        frame.hr_night = sorted((k * 30.0 + 15.0, v[0] / v[1])
                                for k, v in nh["bins"].items() if k * 30.0 >= start - 30.0)
        frame.night_start_unix = start
        # SleepECG (the second live vote, from beat intervals) reads the night's beats itself,
        # in its own thread and on its own connection, at most every 5 min.
        frame.rr_loader = self._night_rr_batches
        try:
            from sleepctl.controller.state_estimator import live_openvitals
            from sleepctl.learning.ov_calibration import active_offsets
            stager = live_openvitals()
            mono = time.monotonic()
            if stager is not None and mono - getattr(self, "_ov_offsets_at", -1e9) > 1800.0:
                self._ov_offsets_at = mono
                stager.set_offsets(active_offsets(self.repo.conn))
        except Exception as exc:
            self._skip("live stager tuning", exc)

    @staticmethod
    def _bin_night_hr(nh: dict, samples, overwrite_from) -> None:
        """Add (t, bpm) samples to 30 s bins. Bins from ``overwrite_from`` on are rebuilt from
        these samples alone (the trailing window is re-read every tick; adding it again would
        count the same beats twice)."""
        fresh = {}
        for t, v in samples:
            if v is None:
                continue
            k = int(float(t) // 30.0)
            b = fresh.setdefault(k, [0.0, 0])
            b[0] += float(v)
            b[1] += 1
        for k, b in fresh.items():
            if overwrite_from is None or k * 30.0 >= overwrite_from:
                nh["bins"][k] = b
            else:
                nh["bins"].setdefault(k, b)

    #: Seconds a charging / off-arm report must have stood before it ends a session -- one
    #: control tick, so a single spurious report cannot end a night.
    _OFF_ARM_MIN_AGE_S = 45.0

    def _recover_bed_entry(self):
        """Earliest sample of the CURRENT night at which a session was already running.

        Returns None when tonight has no session yet (a fresh evening), which leaves the live
        path to stamp bed entry normally.
        """
        from datetime import datetime as _dt
        night = self.cycle.night_date(_dt.now())
        row = self.repo.conn.execute(
            "SELECT MIN(ts) FROM raw_samples WHERE night_date = ? "
            "AND controller_state IS NOT NULL AND controller_state != 'idle'",
            (night,)).fetchone()
        if not row or not row[0]:
            return None
        try:
            return _dt.fromisoformat(str(row[0]))
        except Exception:
            return None

    def _recover_last_physio(self):
        """Timestamp of the most recent sample that actually carried physiology.

        Feeds ``SleepController.restore_last_physio`` so the abandoned-session timeout survives
        a restart. Deliberately NOT restricted to tonight: the whole point is to recognise a
        session whose feed died long ago, and a night boundary would hide exactly that case.
        """
        from datetime import datetime as _dt
        row = self.repo.conn.execute(
            "SELECT MAX(ts) FROM raw_samples WHERE heart_rate IS NOT NULL").fetchone()
        if not row or not row[0]:
            return None
        try:
            return _dt.fromisoformat(str(row[0]))
        except Exception:
            return None

    def _refresh_shift_plan(self) -> None:
        """Advisory cross-shift sleep-debt plan: debt + strategy from recent nights, plus banking /
        prophylactic-nap logic from the next shift (auto-synced from the work calendar when
        connected, else the manual next-shift hint — see ``services.sync_calendar_to_shift``)."""
        try:
            from app import services
            self.shift_plan = services.shift_plan_view(self.repo)
        except Exception as exc:
            self._skip("shift plan", exc)
            return
        # Calendar-driven auto-wake (mirrors the gym advisor's effective-wake pattern above in
        # `set_wake`): only when the user has NOT set tonight's wake by hand (self.wake is None
        # exactly when no "set_wake" command has been applied / it was cleared) do we let the
        # next calendar shift arm a morning alarm. A manual wake pick ALWAYS wins — this branch
        # never runs once self.wake is set, and never touches self.context.required_wake_time
        # in that case. Night shifts intentionally get no morning alarm here (calendar_effective_
        # wake returns None) — the banking/anchor-sleep plan above already covers those.
        # ...and never during a nap: the nap's deadline IS the wake, and replacing it every
        # tick with tomorrow's calendar alarm left the nap with no wake ramp at all.
        # A wake that came from the Eight Sleep app (or the usual-wake guess) FOLLOWS the app:
        # 2026-12-01 the app alarm read 07:00 when it was adopted and was moved to 07:30 at
        # 22:30; the controller kept 07:00, lit the lamp at 06:57, and the Pod buzzed at 07:30.
        # The app alarm is what the vibration rings on, so the controller re-arms to it.
        if (self.wake is not None and self.session_mode != "nap" and self.nap_deadline is None
                and (self.wake or {}).get("source") in ("eight_sleep_app", "usual")):
            try:
                if self._adopt_app_alarm(replacing=self.wake.get("wake_time")):
                    return
            except Exception as exc:
                self._skip("app alarm follow", exc)
        if self.wake is None and self.session_mode != "nap" and self.nap_deadline is None:
            try:
                from app import services as _svc
                if self._adopt_app_alarm():
                    return
                if self._wake_cleared_tonight() is not None:
                    # Cleared by hand tonight: no calendar alarm and no usual-time guess comes
                    # back in its place (a restart used to re-arm it).
                    return
                auto_wake = _svc.calendar_effective_wake(self.repo)
                if auto_wake is not None:
                    self.context.required_wake_time = auto_wake
                else:
                    self._arm_usual_wake()
            except Exception as exc:
                self._skip("calendar auto-wake", exc)

    def _adopt_app_alarm(self, replacing: Optional[str] = None) -> bool:
        """The alarm set in the Eight Sleep app IS tonight's wake: arm it as a smart alarm (the
        controller times the wake, warms the bed and lights the room around it) with the app's
        vibration strength. Evening/night only, once per ring (the same alarm repeating tomorrow
        is a new ring and is armed again).

        ``replacing``: the wake time currently armed from the app (or the usual-wake guess).
        Then only a DIFFERENT app time re-arms, so a moved alarm is followed and an unchanged
        one is left alone."""
        a = getattr(self.client, "app_alarm", None)
        now = datetime.now()
        if not a or not a.get("time") or not (now.hour >= 18 or now.hour < 5):
            return False
        if self._pod_ring_state():
            return False          # the app alarm is OUR moved ring right now, not a new alarm
        if replacing is not None:
            armed = {str(replacing)[:5]}
            rw = getattr(self.context, "required_wake_time", None)
            if rw is not None:
                armed.add(rw.strftime("%H:%M"))    # our own (e.g. gym-shifted) write echoed back
            if str(a["time"])[:5] in armed:
                return False
        try:
            nxt = datetime.fromisoformat(str(a.get("next")).replace("Z", "+00:00")).astimezone()
            if not 0 < (nxt - now.astimezone()).total_seconds() < 18 * 3600:
                return False
        except Exception:
            return False
        if a.get("skipped"):
            return False                          # its next ring is skipped in the Eight Sleep app
        key = (a["time"], str(a.get("next")))
        if getattr(self, "_app_alarm_adopted", None) == key:
            return False
        cleared = self._wake_cleared_tonight() if replacing is None else None
        if cleared is not None and str(a["time"])[:5] in (
                [cleared.get("time")] + list(cleared.get("times") or [])):
            # This alarm was cleared tonight on the dashboard: not adopted again (the in-memory
            # "already adopted" key is lost on a restart). A different app time is a new alarm.
            return False
        self._app_alarm_adopted = key
        vib = a.get("vibration") or {}
        power = int(vib.get("powerLevel") or 0) if vib.get("enabled") else 0
        # The smart window: the app's own "smart wake" minutes when it has them, else the fixed
        # default (30 min: a 6:00 alarm wakes in the lightest moment from 5:30).
        sm = a.get("smart") or {}
        win = int(sm.get("sleepCapMinutes") or 0) if sm.get("lightSleepEnabled") else 0
        win = win if 10 <= win <= 60 else int(getattr(self.cfg.tunables, "smart_wake_window_min", 30))
        bridge.enqueue_command(self.repo.conn, "set_wake",
                               {"wake_time": a["time"], "vibration_power": power,
                                "window_min": win, "source": "eight_sleep_app"})
        self._log(f"alarm from the Eight Sleep app ({a['time']}) armed as tonight's smart wake"
                  + (f" (was {replacing}: the app alarm moved)" if replacing else ""))
        return True

    def _arm_usual_wake(self) -> None:
        """No alarm from the phone, the dashboard or the calendar by evening: arm the time you
        usually wake on mornings like tomorrow (learning.habitual_wake), WITHOUT vibration -- the
        bed warms toward it, it never buzzes on a guess. Once per evening; any real alarm that
        arrives later replaces it through the normal set_wake path."""
        now = datetime.now()
        if not (now.hour >= 20 or now.hour < 3):
            return
        morning = (now + timedelta(days=1)).date() if now.hour >= 20 else now.date()
        if getattr(self, "_usual_wake_for", None) == morning:
            return
        if self._wake_cleared_tonight(now) is not None:
            return                                # tonight's alarm was cleared by hand
        self._usual_wake_for = morning
        from sleepctl.learning.habitual_wake import usual_wake
        hhmm = usual_wake(self.repo.conn, morning, now)
        if hhmm is None:
            return
        bridge.enqueue_command(self.repo.conn, "set_wake",
                               {"wake_time": hhmm, "vibration_power": 0, "source": "usual"})
        self._log(f"no alarm set: arming your usual {hhmm} wake for {morning} "
                  "(warm-up only, no vibration)")

    #: settings_kv: tonight's alarm was cleared by hand ({"night", "time"}). The auto-arming
    #: (app alarm, usual-time guess, calendar) honours it, across restarts.
    WAKE_CLEARED_KV_KEY = "wake_cleared"

    def _load_wake_cleared(self) -> Optional[dict]:
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         (self.WAKE_CLEARED_KV_KEY,)).fetchone()
            v = json.loads(row[0]) if row and row[0] else None
        except Exception:
            return None
        return v if isinstance(v, dict) else None

    def _wake_cleared_tonight(self, now: "datetime | None" = None) -> Optional[dict]:
        v = self._load_wake_cleared()
        if v is None:
            return None
        now = now or datetime.now()
        if v.get("until") and now.timestamp() < float(v["until"]):
            return v                              # turned off in the morning's own afternoon
        return v if v.get("night") == self.cycle.night_date(now) else None

    def _save_wake_cleared(self, value: Optional[dict]) -> None:
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.WAKE_CLEARED_KV_KEY, json.dumps(value) if value else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("wake cleared state", exc)

    def _note_wake_cleared(self) -> None:
        """Remember tonight's clear, with the time cleared, so nothing re-arms it."""
        w = getattr(self.context, "required_wake_time", None)
        hhmm = None
        if self.wake and self.wake.get("wake_time"):
            hhmm = str(self.wake.get("wake_time"))[:5]
        elif w is not None:
            hhmm = w.strftime("%H:%M")
        now = datetime.now()
        # until the next noon (or an hour past a later alarm): "tonight"
        noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
        until = noon if now < noon else noon + timedelta(days=1)
        if w is not None and self.session_mode != "nap":
            try:
                until = max(until, min(w + timedelta(hours=1), now + timedelta(hours=24)))
            except TypeError:
                pass
        self._save_wake_cleared({"night": self.cycle.night_date(now), "time": hhmm,
                                 "until": until.timestamp(), "quiet": None})

    #: Seconds between looks at the bed once it has confirmed that no alarm is left.
    QUIET_RECHECK_S = 600.0

    def _wake_off_now(self, now: "datetime | None" = None) -> Optional[dict]:
        """The record of "no alarm tonight" while it holds, else None."""
        now = now or datetime.now()
        v = self._wake_cleared_tonight(now)
        return v if v and v.get("until") and now.timestamp() < float(v["until"]) else None

    async def _quiet_bed(self, why: str) -> None:
        """No alarm tonight: stop what is buzzing and silence every alarm on the bed, whoever
        set it, and check that it took. ``_tend_quiet`` retries until the bed confirms it.

        2026-12-27: an alarm set in the Eight Sleep app was cleared here at 21:56, was left on
        the Pod as "not ours", and buzzed at 07:36 with no Stop button on any screen."""
        rec = self._wake_off_now()
        if rec is None or self.session_mode == "nap" or self.nap_deadline is not None:
            return
        self._quiet_mono = time.monotonic()
        if self.dry_run or not hasattr(self.client, "quiet_alarms"):
            self._save_wake_cleared({**rec, "quiet": True})     # nothing of its own can ring
            return
        first = rec.get("quiet") is None and not rec.get("times")
        try:
            for t in await self.client.stop_any_ring():
                self._log(f"the bed's {t} alarm was buzzing: stopped ({why})")
            if self._pod_ring_state():
                raise RuntimeError("our own ring is not put back yet")
            if getattr(self.client, "slot_before", None):
                await self.client.put_back_slot(float(rec["until"]))
                self._save_slot_before()
            only = None if first else sorted(set(rec.get("times") or [])
                                             | ({rec["time"]} if rec.get("time") else set()))
            res = await self.client.quiet_alarms(float(rec["until"]), only=only)
        except Exception as exc:
            self._save_wake_cleared({**rec, "quiet": False, "error": repr(exc)[:160]})
            self._skip("alarm off on the bed", exc, note=f"{why}; retrying next tick")
            return
        quiet = not res["still_on"]
        self._save_wake_cleared({
            **rec, "quiet": quiet, "error": None,
            "times": sorted(set(rec.get("times") or []) | set(res["times"])),
            "paused": sorted(set(rec.get("paused") or []) | set(res["paused"]))})
        if res["times"]:
            self._log(f"alarm off on the bed: {', '.join(res['times'])} "
                      + ("will not ring" if quiet else "STILL ON, retrying") + f" ({why})")
        if not quiet and rec.get("quiet") is not False:
            self._emit_event("wake", "warn", "alarm_still_on",
                             "The bed still has an alarm you turned off; retrying.",
                             {"times": res["still_on"]})

    async def _tend_quiet(self, now: "datetime | None" = None) -> None:
        """Each tick: "no alarm tonight" stays true (a failed write, a restart, an alarm the
        server switched back on); after it, anything switched off for the night is switched back
        on, and a slot used for a one-night alarm is put back as the user had it."""
        if self.dry_run or not hasattr(self.client, "quiet_alarms"):
            return
        now = now or datetime.now()
        rec = self._wake_off_now(now)
        if rec is not None and self.wake is None:
            if (rec.get("quiet") is not True or time.monotonic()
                    - getattr(self, "_quiet_mono", -1e9) >= self.QUIET_RECHECK_S):
                await self._quiet_bed("tonight's alarm is off")
            return
        if rec is None:
            old = self._load_wake_cleared()
            if old and old.get("paused"):
                try:
                    await self.client.unquiet_alarms(paused=old["paused"], keep_skip=True)
                    self._save_wake_cleared({**old, "paused": []})
                    self._log("the bed's own alarm is switched back on (it was off for one night)")
                except Exception as exc:
                    self._skip("switching the bed's alarm back on", exc, note="retrying next tick")
        prev = getattr(self.client, "slot_before", None)
        if not prev or self._pod_ring_state() or self._snooze_state():
            return
        dl = prev.get("deadline_unix")
        if dl is None or now.timestamp() < float(dl) + 60.0 * 20:
            return
        end = datetime.fromtimestamp(float(dl))
        noon = end.replace(hour=12, minute=0, second=0, microsecond=0)
        try:
            res = await self.client.put_back_slot(max(noon, end + timedelta(hours=1)).timestamp())
            self._save_slot_before()
            if (res or {}).get("put_back"):
                self._log("one-night alarm over: the bed's own alarm is back as it was")
        except Exception as exc:
            self._skip("putting the bed's own alarm back", exc, note="retrying next tick")

    async def _unquiet_bed(self) -> None:
        """An alarm is set again after "no alarm tonight": the bed's own one at that time rings
        again, and anything switched off is switched back on."""
        old = self._load_wake_cleared()
        if not old or self.dry_run or not hasattr(self.client, "unquiet_alarms"):
            return
        at = str((self.wake or {}).get("wake_time") or "")[:5]
        times = [at] if at in (old.get("times") or []) else []
        if not times and not old.get("paused"):
            return
        try:
            await self.client.unquiet_alarms(times=times, paused=old.get("paused"))
        except Exception as exc:
            self._skip("alarm back on", exc, note="the wake itself is still armed")

    SLOT_BEFORE_KV_KEY = "pod_slot_before"

    def _save_slot_before(self) -> None:
        """Persist the slot as it was before our one-night write: a restart must not lose it."""
        v = getattr(self.client, "slot_before", None)
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.SLOT_BEFORE_KV_KEY, json.dumps(v) if v else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("slot before state", exc)

    def _load_slot_before(self) -> None:
        if not hasattr(self.client, "put_back_slot"):
            return
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         (self.SLOT_BEFORE_KV_KEY,)).fetchone()
            v = json.loads(row[0]) if row and row[0] else None
            self.client.slot_before = v if isinstance(v, dict) and v.get("body") else None
        except Exception as exc:
            self._skip("slot before state", exc)

    def _bed_alarm_status(self, now: "datetime | None" = None) -> dict:
        """What the bed itself will do tonight, for the app: never "off" unless the bed said so."""
        now = now or datetime.now()
        rec = self._wake_off_now(now)
        if rec is not None and self.wake is None:
            on = rec.get("quiet") is not True
            return {"state": "still_on" if on else "off_tonight",
                    "time": rec.get("time") or next(iter(rec.get("times") or []), None),
                    "source": None, "repeats": None}
        w = self.wake or {}
        noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
        until = noon if now < noon else noon + timedelta(days=1)
        due = None
        if hasattr(self.client, "due_alarms"):
            try:
                due = self.client.due_alarms(until.timestamp())
            except Exception:
                due = None
        if w.get("wake_time") and int(w.get("vibration_power") or 0) > 0:
            at = str(w["wake_time"])[:5]
            src = "eight_sleep_app" if w.get("source") == "eight_sleep_app" else "app"
            return {"state": "armed", "time": at, "source": src,
                    "repeats": True if src == "eight_sleep_app" else False}
        if due is None and hasattr(self.client, "due_alarms"):
            return {"state": "unknown", "time": None, "source": None, "repeats": None}
        if due:
            s = min(due, key=lambda a: self.client.slot_ring_unix(a) or 0.0)
            return {"state": "armed", "time": str(s.get("time") or "")[:5],
                    "source": "eight_sleep_app",
                    "repeats": bool((s.get("repeat") or {}).get("enabled", True))}
        return {"state": "none", "time": None, "source": None, "repeats": None}

    def _armed_wake_power(self) -> Optional[int]:
        """The armed wake's own vibration strength, for the Pod's deadline alarm (the controller
        calls this). None = not known (a nap, a calendar wake): the tunable default applies."""
        if self.session_mode == "nap" or self.nap_deadline is not None or not self.wake:
            return None
        v = self.wake.get("vibration_power")
        if v is None:
            return None
        try:
            return max(0, min(100, int(v)))
        except (TypeError, ValueError):
            return None

    def _warm_up_only(self) -> bool:
        """The usual-time guess: the bed warms toward it, nothing else fires -- no buzz, no
        sunrise, no lamp, no phone."""
        return (self.session_mode != "nap" and self.nap_deadline is None
                and (self.wake or {}).get("source") == "usual")

    def _record_bed_movement(self, movement) -> None:
        """Keep the bed's live movement, breathing rate and breathing regularity in
        ``sensor_samples`` (source ``pod_live``), one row a tick, so the morning analysis and the
        bed-only stager's training have them, not just the live loop."""
        live = getattr(self.client, "live", None)
        if movement is None or live is None:
            return
        breath = None
        try:
            fn = getattr(self.client, "bed_breathing", None)
            breath = fn() if fn is not None else None
        except Exception:
            breath = None
        try:
            bridge.append_sensor_sample(self.repo.conn, {
                "hr": None, "hrv": None, "movement": float(movement), "source": "pod_live",
                "n_samples": getattr(live, "lines", None),
                "respiratory_rate": (breath or {}).get("rate"),
                "breath_regularity": (breath or {}).get("regularity")})
        except Exception as exc:
            self._skip("bed movement history", exc)

    def _handle_pod_gestures(self) -> None:
        """Taps on the cover (a free-sleep Pod reports them). Double/triple taps are left to
        free-sleep's own tap settings (cooler/warmer): the pod guard sees that change as a hand
        on the bed and moves tonight's bounds, like a change in the app. A QUAD tap during a
        session means "I'm up": it ends the night and starts the morning, phone-free."""
        take = getattr(self.client, "take_gestures", None)
        if take is None:
            return
        try:
            events = take() or []
        except Exception:
            return
        for gesture, _at in events:
            self._log(f"cover tap: {gesture}")
            ringing = bool(self._pod_ring_state()) or bool(
                (self._wake_alert_status() or {}).get("ringing"))
            if gesture == "doubleTap" and ringing:
                bridge.enqueue_command(self.repo.conn, "snooze", {"source": "cover_tap"})
                self._log("double tap while the bed rings: snoozing")
                continue
            if gesture == "quadTap" and self._session_running():
                bridge.enqueue_command(self.repo.conn, "woke_up", {"source": "cover_tap"})
                self._log("quad tap during the night: treating it as 'I'm awake'")

    _DIP_LEVELS = 8          # device level this far below the bed's own target = a dip

    def _watch_level_dips(self, frame, now) -> None:
        """Log when the bed's level falls well below the bed's own target, and what the Pod said.

        The Pod's level was seen several times a day running down ~1 level a minute to cold and
        snapping back, with the target unchanged and no one touching it. These lines record
        whether the side was switched off, priming, or under the app's schedule at the time, so
        the cause can be told from the log. Levels and device flags only -- nothing biometric."""
        try:
            level = getattr(frame, "device_level", None)
            target = getattr(frame, "target_level", None)
            open_dip = getattr(self, "_level_dip", None)
            dipped = (isinstance(level, (int, float)) and isinstance(target, (int, float))
                      and level <= target - self._DIP_LEVELS)
            if dipped and open_dip is None:
                st = self._safe_device_status()
                sched = st.get("external_schedule") or {}
                self._level_dip = {"at": now, "low": int(level)}
                self._log(f"bed level dip: level {int(level)} vs the bed's target {int(target)} "
                          f"-- side_on={st.get('side_on')} priming={st.get('priming')} "
                          f"schedule={sched.get('activity')}/{sched.get('target_level')} "
                          f"session={'yes' if self._session_running() else 'no'}")
            elif dipped:
                open_dip["low"] = min(open_dip["low"], int(level))
            elif open_dip is not None:
                mins = (now - open_dip["at"]).total_seconds() / 60.0
                st = self._safe_device_status()
                self._level_dip = None
                self._log(f"bed level dip over after {mins:.0f} min (lowest {open_dip['low']}) "
                          f"-- side_on={st.get('side_on')} priming={st.get('priming')}")
        except Exception as exc:
            self._skip("level dip watch", exc)

    def _safe_device_status(self) -> dict:
        fn = getattr(self.client, "device_status", None)
        try:
            return fn() if fn else {}
        except Exception:
            return {}

    _ALARM_DENIED_KV_KEY = "alarm_write_denied"

    @classmethod
    def _load_alarm_write_denied(cls, repo) -> bool:
        """The Pod's refusal of the alarm write, persisted across restarts.

        This flag lived in process memory and reset to False on every restart -- and the
        watchdog restarts this process on every deploy. So after each deploy the wake_alarm and
        wake_cue checks reported vibration as AVAILABLE until the next refused write, which is
        the next alarm, which is the next night. The user's own report ("the alarm doesn't
        work") was true while the page said the opposite."""
        try:
            row = repo.conn.execute(
                "SELECT value FROM settings_kv WHERE key=?", (cls._ALARM_DENIED_KV_KEY,)).fetchone()
            return bool(row and row[0] and json.loads(row[0]).get("denied"))
        except Exception:
            return False

    def _save_alarm_write_denied(self, denied: bool, error: str = "") -> None:
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self._ALARM_DENIED_KV_KEY,
                 json.dumps({"denied": bool(denied), "ts": datetime.now().isoformat(),
                             "error": (error or "")[:200]})))
            self.repo.conn.commit()
        except Exception:
            pass

    #: Eight Sleep trends timeseries keys, in words, for the sensor-inventory log line.
    _TRENDS_NAMES = {"heartRate": "heart rate", "hrv": "HRV", "respiratoryRate": "breathing rate",
                     "tempBedC": "bed temperature", "tempRoomC": "room temperature",
                     "tnt": "tosses and turns"}

    _POD_MODEL_KEY = "pod_model"

    def _note_pod_model(self, model) -> None:
        """A different Pod model than last time (Pod 2 -> Pod 3) is a different water loop:
        start this Pod's thermal history (``pod_epoch``) so the learned heat/cool rates come
        from it alone, and drop the old Pod's one-shot calibration (the next self-test or the
        new Pod's own nights replace it; until then the evidence defaults apply)."""
        if not model or model == getattr(self, "_pod_model_seen", None):
            return
        self._pod_model_seen = model
        try:
            from sleepctl.controller.thermal_latency import POD_EPOCH_KEY
            conn = self.repo.conn
            row = conn.execute("SELECT value FROM settings_kv WHERE key=?",
                               (self._POD_MODEL_KEY,)).fetchone()
            prev = row[0] if row else None
            if prev == model:
                return
            now = datetime.now().isoformat()
            conn.execute("INSERT INTO settings_kv (key, value) VALUES (?,?) ON CONFLICT(key) "
                         "DO UPDATE SET value=excluded.value", (self._POD_MODEL_KEY, model))
            history = False
            if not prev:
                # The model was never recorded before (older code), so the existing thermal
                # history cannot be attributed: it may well be another Pod's. Start fresh.
                try:
                    history = conn.execute("SELECT 1 FROM thermal_samples LIMIT 1").fetchone() \
                        is not None
                except Exception:
                    history = False
            if prev or history:
                conn.execute("INSERT INTO settings_kv (key, value) VALUES (?,?) ON CONFLICT(key) "
                             "DO UPDATE SET value=excluded.value", (POD_EPOCH_KEY, now))
                try:
                    conn.execute("DELETE FROM thermal_calibration")
                    if "pod 3" in str(model).lower() or "pod3" in str(model).lower():
                        from sleepctl.controller.thermal_latency import POD3_MEASURED_CALIBRATION
                        self.repo.save_thermal_calibration(dict(POD3_MEASURED_CALIBRATION))
                except Exception:
                    pass
                self._log(f"new Pod: {prev or 'unrecorded'} -> {model}. Heat/cool rates are relearned from this "
                          f"Pod only; the old Pod's calibration was set aside.")
            conn.commit()
        except Exception as exc:
            self._skip("pod model", exc)

    def _store_pod_hypnogram(self) -> None:
        """The Pod's own staging of recorded nights -> ``pod_sleep``, a rater in the morning
        comparison (``wearable_consensus``). Only when the trends history was re-read."""
        segs = getattr(self.client, "pod_hypnogram", None)
        if not segs or segs is getattr(self, "_pod_hyp_seen", None):
            return
        self._pod_hyp_seen = segs
        try:
            from sleepctl.learning.wearable_consensus import store_pod_hypnogram
            added = store_pod_hypnogram(self.repo.conn, segs)
            if added:
                self._log(f"Eight Sleep staging: stored {added} new stage segments for the "
                          f"morning comparison")
                # ...and RUN the comparison. It only ran after an Apple upload, so on a morning
                # with Eight Sleep's stages but no Apple export (2026-12-02) our stager was never
                # scored at all and the staging trust gate could not move. Throttled inside.
                try:
                    from app.apple_health import kick_consensus
                    self._log(f"morning comparison: {kick_consensus()}")
                except Exception as exc:
                    self._skip("morning comparison", exc)
        except Exception as exc:
            self._skip("pod hypnogram", exc)

    def _store_eight_nights(self) -> None:
        """Each night Eight Sleep recorded, kept whole (``eight_nights``) whenever the trends
        history is re-read: its 5-min heart rate / HRV / breathing series and stages."""
        days = getattr(self.client, "history_days", None)
        if not days or days is getattr(self, "_eight_days_seen", None):
            return
        self._eight_days_seen = days
        try:
            from sleepctl.learning.wearable_consensus import store_eight_nights
            n = store_eight_nights(self.repo.conn, days)
            if n:
                self._log(f"Eight Sleep: kept {n} night(s) with their heart rate/HRV/breathing series")
        except Exception as exc:
            self._skip("eight nights", exc)

    #: one-time pull of every night Eight Sleep has (it only serves what is asked for)
    EIGHT_BACKFILL_KEY = "eight_history_backfilled"
    #: how often the paced backfill checks whether a step is due (it is cheap when it is not)
    EIGHT_BACKFILL_CHECK_S = 60.0

    async def _eight_backfill(self) -> None:
        """The account's whole Eight Sleep history, a window at a time (learning.eight_backfill):
        read-only GETs, one per ~2 min, in daytime quiet hours (or when asked through the diag
        action), NEVER while a night or nap session is running; resumable and idempotent."""
        if not callable(getattr(self.client, "fetch_trends_window", None)):
            return                                     # free-sleep, the simulator
        mono = time.monotonic()
        last = getattr(self, "_eight_backfill_mono", None)
        if last is not None and mono - last < self.EIGHT_BACKFILL_CHECK_S:
            return
        self._eight_backfill_mono = mono
        try:
            from sleepctl.learning import eight_backfill
            busy = bool(self._session_running() or getattr(self, "nap_deadline", None) is not None
                        or (getattr(self, "comfort", None) is not None
                            and not getattr(self.comfort, "done", True)))
            res = await eight_backfill.step(self.repo.conn, self.client, session_running=busy)
            if not res.get("ran"):
                return
            st = res.get("state") or {}
            if st.get("last_error") and st.get("consecutive_errors"):
                if st.get("consecutive_errors") in (1, 5, 20):
                    self._log(f"Eight Sleep history backfill: request failed, will retry "
                              f"({st.get('last_error')})")
                return
            if st.get("phase") == "done" and not getattr(self, "_eight_backfill_logged", False):
                self._eight_backfill_logged = True
                self._log(f"Eight Sleep history backfill finished: {st.get('windows')} window(s), "
                          f"{st.get('nights_kept')} night(s) kept, {st.get('segments_added')} "
                          f"stage segment(s), {st.get('intervals_kept')} interval(s); oldest "
                          f"night {st.get('oldest_night')}")
            elif st.get("windows") and st["windows"] % 10 == 0 and st.get("phase") == "trends":
                self._log(f"Eight Sleep history backfill: {st['windows']} window(s) back to "
                          f"{st.get('cursor')}, {st.get('nights_kept')} night(s) kept so far")
        except Exception as exc:
            self._skip("eight history backfill", exc)

    def _log_sensor_inventory(self) -> None:
        """Log what Eight Sleep's sleep-data feed returns, whenever that changes (a
        subscription bought or lapsed shows up as one line in the published daemon log)."""
        inv = getattr(self.client, "sensor_inventory", None)
        if not isinstance(inv, dict) or not inv.get("checked"):
            return
        self._store_pod_hypnogram()
        self._store_eight_nights()
        self._note_pod_model(inv.get("device_model"))
        choice = (inv.get("device_choice"), inv.get("device_model"))
        if inv.get("device_choice") and choice != getattr(self, "_device_choice_sig", None):
            self._device_choice_sig = choice
            self._log(f"Eight Sleep: {inv.get('devices_on_account')} Pods on the account; driving "
                      f"{inv.get('device_model') or 'a Pod'} -- {inv.get('device_choice')}")
        nights = inv.get("nights_7d")
        if isinstance(nights, list):
            hsig = (tuple((n.get("day"), n.get("sessions")) for n in nights),
                    inv.get("assigned_side"), inv.get("reading_side"), inv.get("away"),
                    json.dumps(inv.get("intervals"), sort_keys=True, default=str))
            if hsig != getattr(self, "_sensor_hist_sig", None):
                self._sensor_hist_sig = hsig
                rec = sum(1 for n in nights if (n.get("sessions") or 0) > 0)
                self._log(f"Eight Sleep recorded {rec} of the last {len(nights)} nights; this "
                          f"account is assigned the {inv.get('assigned_side') or 'NO'} side, the "
                          f"controller reads the {inv.get('reading_side')} side; away mode "
                          f"{inv.get('away')}; intervals feed: {inv.get('intervals')}")
        sig = (tuple(inv.get("trends_keys") or ()), bool(inv.get("stages")),
               bool(inv.get("presence")), bool(inv.get("trends_error")))
        if sig == getattr(self, "_sensor_inv_sig", None):
            return
        self._sensor_inv_sig = sig
        if inv.get("trends_error"):
            self._log(f"Eight Sleep sleep data: feed refused ({inv['trends_error'][:120]})")
            return
        names = [self._TRENDS_NAMES.get(k, k) for k in inv.get("trends_keys") or []]
        if inv.get("stages"):
            names.append("sleep stages")
        if inv.get("presence"):
            names.append("in-bed times")
        self._log("Eight Sleep sleep data now includes: " + (", ".join(names) or
                  "nothing yet (it fills once a sleep session has been recorded)"))

    def _publish_session_state(self) -> None:
        """Write .run/session.state so the WATCHDOG can see a night is running.

        The auto-updater redeploys within 10 minutes of any push, and a restart during
        INDUCTION re-arms the session as a fresh induction: the onset detector starts from
        zero and the +2F warm opener runs again, on someone who is in the middle of falling
        asleep. ``restore_session_state`` only covers states PAST onset, so induction is
        exactly the window that has no protection -- and it is the window a push is most
        likely to land in, because that is when someone is awake and asking for changes.
        """
        try:
            state = getattr(self.cycle.controller.sm.state, "value", "idle")
            path = os.path.join(bridge.run_dir(), "session.state")
            with open(path, "w", encoding="ascii") as fh:
                fh.write(f"{state} protect" if self._restart_would_damage(state) else str(state))
        except Exception:
            pass

    def _session_started_hour(self):
        """Local hour this session began: bed entry when known, else now (the trials are
        assigned as the session starts, so now is the start in practice)."""
        try:
            be = getattr(self.cycle.controller, "_bed_entry_time", None)
            return int((be or datetime.now()).hour)
        except Exception:
            return None

    def _driving_the_bed(self) -> bool:
        """True when this controller is the thing setting the bed's temperature."""
        if self.dry_run or not self.power_on or self.paused or self.away:
            return False
        if self.mode == "manual":
            return True
        if self._bed_resting() and not self._session_running():
            return False
        if self._user_override_active(datetime.now()):
            return False      # a hand on the phone owns it for the hold
        return bool(self._session_running()
                    or getattr(self.cfg.tunables, "idle_pod_writes", False)
                    or self._pre_bed_window(datetime.now()))

    def _restart_would_damage(self, state: str) -> bool:
        """Is this a state a daemon restart cannot be recovered from?

        Only INDUCTION and CALIBRATION are, plus an armed nap: ``restore_session_state`` covers
        every state past onset, so a restart in MAINTENANCE / WAKE_RECOVERY / WAKE_WINDOW costs
        a tick, while a restart in induction re-arms a fresh one (the onset detector starts from
        zero and the warm opener runs again on someone falling asleep) and a restart mid-nap
        loses the deadline that ends it.

        The watchdog defers the deploy on this flag alone. It used to defer on ANY non-idle
        state, which on 2026-09-21 meant a WAKE_RECOVERY that failed to end (the band had been
        on its charger since 05:28) held the day's deploy for over ten hours -- including the
        accelerometer fix that the previous night's data loss had been waiting for."""
        if str(state) in ("induction", "calibration"):
            return True
        return getattr(self, "nap_deadline", None) is not None

    def _record_thermal(self, frame, now) -> None:
        """Track the Hub's water-side device level vs target; warn when it stalls."""
        self.thermal.record(now, frame.target_level, frame.device_level)
        th = self.thermal.status(now)
        # The guardrail folds a stalled device into its trajectory checks (a warning, never a
        # hold). It was never handed the reading, so the check could not run.
        try:
            self.cycle.controller.set_thermal_health_status(
                th if self._driving_the_bed() else None)
        except Exception:
            pass
        if th.state != self._thermal_state:
            # Outside a session nothing of ours is being followed (idle_pod_writes=False), and
            # while a manual level is honoured the device is following the user, not us.
            judged = self._driving_the_bed()
            if th.state == "stalled" and judged:
                self._log(f"WARNING: thermal: {th.reason}")
                self._emit_event("thermal", "warn", "thermal_stalled",
                                 th.reason or "thermal response stalled",
                                 {"device_level": frame.device_level,
                                  "target_level": frame.target_level})
            self._thermal_state = th.state

        # Persist a timestamped thermal-response sample ONLY while the bed is really actuating
        # toward a target (a genuine heat/cool event). Skips OFF/paused/away and skips ticks
        # parked at setpoint (|delta| <= 3) to keep the dataset lean. Best-effort: wrapped so a
        # logging failure never disrupts control. Called from both the control (~60s) and
        # command ticks — a few samples/min during a move is exactly the resolution we want.
        try:
            if (self.power_on and not self.paused and not self.away and frame is not None
                    and self._side_is_off(self._safe_device_status()) is not True
                    and frame.target_level is not None and frame.device_level is not None):
                delta = frame.target_level - frame.device_level
                direction = "heating" if delta > 3 else ("cooling" if delta < -3 else "hold")
                if direction != "hold":
                    state = self._prev_state.value if self._prev_state is not None else None
                    bridge.record_thermal_sample(self.repo.conn, {
                        "ts": now.isoformat(),
                        "device_level": frame.device_level,
                        "target_level": frame.target_level,
                        "delta_level": delta,
                        "direction": direction,
                        "bed_temp_f": frame.bed_temp_f,
                        "room_temp_f": frame.room_temp_f,
                        "state": state,
                        "session_mode": self.session_mode,
                    })
        except Exception as exc:
            self._skip("thermal sampling", exc)

    # ------------------------------------------------------------------ snapshot
    def _bed_surface(self, frame) -> Optional[dict]:
        """Eight Sleep's own measured bed surface (``tempBedC``, minutes old) for the app. None
        unless somebody is in bed and the reading side is known to be yours."""
        try:
            reader = getattr(self.client, "bed_surface_reading", None)
            got = reader() if callable(reader) else None
            if not got or self._hold_occupied(frame) is not True:
                return None
            assigned = self._safe_device_status().get("assigned_side")
            from sleepctl.controller import split_sides
            mine = split_sides.sleep_side(self.repo.conn)
            if assigned not in ("left", "right", "both") or (
                    mine and assigned != "both" and assigned != mine):
                return None
            return {"f": round(float(got[0]), 1), "at": got[1].isoformat()}
        except Exception as exc:
            self._skip("bed surface reading", exc)
            return None

    def _snapshot(self, decision, frame, error: Optional[str] = None) -> dict:
        target = decision.target_temp_f if decision else None
        if self.mode == "manual" and self.manual_target_f is not None:
            target = self.manual_target_f
        else:
            # A held override (the dial, or the app's +/- in Auto) is what the bed runs now.
            uo = getattr(self, "_user_override", None)
            try:
                if uo and self._user_override_active(self.client.now()):
                    from sleepctl.controller.calibration import level_to_fahrenheit
                    target = float(uo.get("target_f") or level_to_fahrenheit(int(uo["level"])))
            except Exception:
                pass
        if target is not None:
            self.last_target_f = target
        mode = "away" if self.away else ("paused" if self.paused else self.mode)
        return {
            "state": "OFF" if not self.power_on else (decision.state.value if decision else "IDLE"),
            "objective": decision.objective.value if decision else None,
            "mode": mode,
            "target_temp_f": target if self.power_on else None,
            "bed_temp_f": frame.bed_temp_f if frame else None,
            "room_temp_f": frame.room_temp_f if frame else None,
            "stage": frame.stage.value if frame else None,
            "confidence": decision.confidence if decision else None,
            "target_level": decision.target_level if decision else None,
            "daemon_alive": True,
            # DEVICE-REPORTED truth read back from the bed (vs the commanded target_level above):
            # device_level = what the Pod says it's actually doing, device_target_level = the level
            # the Pod accepted. Round-trip verification compares these against the command.
            "extra": {"manual_target_f": self.manual_target_f,
                      "manual_by_limit": (self.manual_target_f is not None and self.manual_target_f
                                          == getattr(self, "_manual_limit_f", None)),
                      "power_on": self.power_on,
                      "away": self.away, "wake": self.wake, "live": True,
                      "device_level": frame.device_level if frame else None,
                      "device_target_level": frame.target_level if frame else None,
                      "room_temp_est_f": getattr(frame, "room_temp_est_f", None) if frame else None,
                      "eight_sensors": getattr(self.client, "sensor_inventory", None),
                      "bed_presence": frame.presence if frame else None,
                      "bed_surface": self._bed_surface(frame),
                      "dry_run": self.dry_run, "session_mode": self.session_mode,
                      # True once the Pod refused an alarm WRITE (402/403). Published
                      # so /diag, the health branch and the preflight can all say plainly that
                      # vibration is unavailable and the wake is running on light + warmth.
                      "alarm_write_denied": bool(getattr(self, "_alarm_write_denied", False)),
                      # WHY the sensed bed temperature was unavailable on the last read (None =
                      # it was available). bed_temp_f has been None on every sample of every
                      # captured night, holding the thermal loop permanently open, and the cause
                      # was not knowable from outside the box. Published so /diag and the health
                      # branch can name it instead of leaving it to be inferred.
                      "bed_temp_reason": getattr(self.client, "last_bed_temp_reason", None),
                      "nap": self.nap_plan,
                      "nap_deadline": self.nap_deadline.isoformat() if self.nap_deadline else None,
                      # Surfaced constraint when "help me fall asleep" is pressed with little
                      # sleep opportunity left before a wake deadline (see
                      # _apply_induce_deadline_awareness); None outside that situation.
                      "induce_note": self._induce_note,
                      "thermal_health": self.thermal.status().to_dict(),
                      # Are we COMMANDING the bed at all right now? Outside a session we
                      # deliberately are not (idle_pod_writes=False), so a device level that
                      # does not follow our last decision is the Eight Sleep app doing its
                      # job -- not a stalled loop and not a conflict. Every check that judges
                      # the bed's obedience has to know which it is.
                      "driving": self._driving_the_bed(),
                      "pod_guard": self._pod_guard_summary(),
                      # Did the bed take the last temperature we sent (or is it being resent)?
                      "bed_delivery": self._delivery.summary(),
                      # A temperature you set: on the bed, being sent, or not taken; until when.
                      "app_hold": self._app_hold_summary(),
                      # Auto's "never warmer than" limit, and the empty bed switched off.
                      "auto_limit": self._auto_limit_status(),
                      "bed_rest": self._bed_rest_status(),
                      "bed_prep": self._prep_status(),
                      "off_pending": self._off_pending(),
                      # The other side of the bed (split sides); see app/bed_sides.py.
                      "sides": getattr(self, "_split_out", None),
                      "thermal_trial": self.thermal_trial_arm,
                      # Where tonight's neutral sits and why: the sweep's reading, the fixed
                      # re-anchor and what the morning reviews have added. No biometrics.
                      "comfort_anchor": getattr(self, "_comfort_anchor", None),
                      "comfort_revealed": getattr(self, "_comfort_revealed", None),
                      "simple_control": self._simple(),
                      # No live heart rate: the night follows the learned curve.
                      "curve": self._curve_status(),
                      # The bed's own sensors on a night with no heart rate (docs/NO_WATCH.md).
                      "no_watch": self._no_watch_status(),
                      # Why tonight's awakenings happened (noise / phone / unexplained).
                      "wake_causes": (getattr(self.cycle.controller, "wake_causes", None)
                                      or [])[-8:],
                      # The wake light: configured, and whether a dose is running.
                      "wake_light": self._wake_light_status(),
                      # The phone alarm: ringing or not, backend, sends. No topic, keys or
                      # receipt -- this block reaches the dashboard and diagnostics.
                      "phone_alarm": self._phone_alarm_status(),
                      # The smart alarm: what fires at the wake and what happened last time.
                      "smart_wake": self._smart_wake_status(),
                      "wake_alert": self._wake_alert_status(),
                      "autopilot": self._autopilot_status(),
                      "preemption": self.cycle.controller.preemption_summary(),
                      "steering": self.cycle.controller.steering_summary(),
                      "data_quality": self.cycle.controller.data_quality_summary(),
                      "guardrail": self.cycle.controller.guardrail_summary(),
                      "precompensation": self.precomp,
                      "room": {"f": (self.room or {}).get("f"),
                               "source": (self.room or {}).get("source"),
                               "age_min": (self.room or {}).get("age_min"),
                               "raw_f": (self.room or {}).get("raw_f"),
                               "offset_f": (self.room or {}).get("offset_f"),
                               "calibrated_n": (self.room or {}).get("calibrated_n"),
                               "bias_f": (self.precomp.get("room") or {}).get("bias_f"),
                               "usual_f": ((self.precomp.get("room") or {}).get("model")
                                           or {}).get("usual_room_f"),
                               "reason": (self.precomp.get("room") or {}).get("reason")},
                      # Each signal's job tonight (learning.thermal_strategy) and what the
                      # bed-surface loop would command, shadow only (controller.surface_loop).
                      "thermal_strategy": getattr(self, "_strategy", None) or {},
                      "surface_shadow": getattr(self, "_surface_shadow", None) or {},
                      # your chosen level held steady on the measured surface (LIVE)
                      "hold": self._hold_brief(),
                      "device": self._safe_device_status(),
                      "experiment": self.active_experiment,
                      "efficacy_arm": self.efficacy_arm,
                      "shift_plan": self.shift_plan,
                      "self_test": getattr(self, "_self_test_report", None),
                      "comfort_cal": self._comfort_snapshot(),
                      # Tonight's induction program (cold opener depth, warm-nudge magnitude, and
                      # whether the brief warm pulse is armed) so the dashboard can show it.
                      "onset_warm_f": getattr(self, "_onset_warm_f", None),
                      "onset_cold_settle_f": getattr(self, "_onset_cold_settle_f", None),
                      "warm_pulse_on": getattr(self, "_warm_pulse_on", None),
                      "device_error": error,
                      # Consecutive tick-error count + a rolling window of their reprs -- read by
                      # app.services.evaluate_and_sync_health_alerts (via runtime_state.extra) so a
                      # sustained daytime cloud outage crosses health_monitor's repeated-error
                      # threshold and pushes a critical alert, instead of silently retrying forever.
                      "consec_errors": self._consec_errors,
                      "recent_errors": list(self._recent_errors),
                      "data_age_s": round(frame.data_age_seconds, 1)
                      if frame is not None and frame.data_age_seconds is not None else None,
                      "telemetry_stale": bool(
                          frame is not None and frame.data_age_seconds is not None
                          and frame.data_age_seconds > self.cfg.tunables.telemetry_stale_seconds),
                      # Age of the WEARABLE cardiac feed specifically. `data_age_s` above tracks
                      # the Pod's telemetry, which keeps flowing happily while the band is dead
                      # -- so it cannot detect the failure that actually matters here, where the
                      # Verity is the only source of stage/HR/movement. Feeds health_monitor's
                      # `cardiac_sensor_lost` alert.
                      "cardiac_age_s": self._cardiac_age_s(),
                      # Seconds since the controller last had a heart rate from any source:
                      # the band being silent is not blindness while the watch streams.
                      "hr_age_s": (round(time.monotonic() - self._last_hr_mono, 1)
                                   if getattr(self, "_last_hr_mono", None) else None),
                      "phone_fused": self._phone_fused,
                      # "estimated" => the sleep stage steering the controller was DERIVED from an
                      # external HR sensor's vitals (no Pod stage); "sensor" => a real device stage.
                      "stage_source": (decision.log_payload or {}).get("stage_source")
                      if decision else None,
                      "wake_action": (decision.log_payload or {}).get("wake_action")
                      if decision else None},
        }


    # ---- wake persistence across daemon restarts ------------------------------------------
    # `self.wake` used to live only in memory, so ANY daemon restart silently dropped the
    # alarm -- and the watchdog restarts the daemon on its own (stale heartbeat, deploy,
    # self-update). Observed live: a wake set at bedtime was gone twice before morning, each
    # time with no error and no user-visible signal. The wake deadline is the one piece of
    # state the whole night is planned around, so it is persisted here and restored on boot.
    _WAKE_KV_KEY = "daemon_wake_state"

    def _persist_wake(self) -> None:
        """Best-effort: never let a persistence failure break the control loop."""
        try:
            payload = None
            if self.wake and self.context.required_wake_time is not None:
                payload = {"wake": self.wake,
                           "required_wake_time": self.context.required_wake_time.isoformat()}
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self._WAKE_KV_KEY, json.dumps(payload) if payload else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("wake persistence", exc)

    _SESSION_KV_KEY = "daemon_session_state"

    #: A restored session older than this is treated as stale and dropped, so a session left
    #: open days ago cannot resurrect itself. Comfortably longer than any real night or nap.
    _SESSION_MAX_AGE_H = 16.0

    def _cardiac_age_s(self):
        """Seconds since the last wearable HR sample, or None when there has never been one.

        Read-only and best-effort: this feeds an alert, and an alert must never be able to break
        the control loop it is watching.
        """
        try:
            s = bridge.read_cardiac_sample(self.repo.conn)
            age = (s or {}).get("age_seconds")
            return round(float(age), 1) if age is not None else None
        except Exception:
            return None

    def _persist_session(self, started: "str | None" = None) -> None:
        """Persist the ACTIVE session (induce / nap) across a daemon restart.

        The wake time was already persisted; the session was not -- so any restart dropped the
        controller straight back to IDLE. That is unrecoverable on this deployment, because the
        state machine only leaves IDLE on ``presence is True`` and this Pod has NEVER once
        reported presence True (checked over every sample ever recorded). The session is started
        by an explicit "Help me fall asleep" command, so once it is lost nothing re-arms it and
        the rest of the night silently goes uncontrolled -- including the morning wake, which can
        only fire from inside a session.

        Observed 2026-08-05: a restart at 23:30:17 took a live MAINTENANCE session to IDLE two
        seconds later while the user was asleep, and it stayed there until the command was
        re-issued by hand.
        """
        try:
            payload = None
            # "night" is the RESTING default (_end_session sets it), not an active session --
            # only "induce" and "nap" are things a restart could lose.
            if self.session_mode in ("induce", "nap"):
                payload = {
                    "session_mode": self.session_mode,
                    "started": started or datetime.now().isoformat(),
                    "nap_plan": self.nap_plan,
                    "nap_deadline": (self.nap_deadline.isoformat()
                                     if self.nap_deadline else None),
                    "nap_hard_deadline": (self.nap_hard_deadline.isoformat()
                                          if self.nap_hard_deadline else None),
                    "nap_start": self.nap_start.isoformat() if self.nap_start else None,
                    "nap_replanned": bool(getattr(self, "_nap_replanned", False)),
                }
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self._SESSION_KV_KEY, json.dumps(payload) if payload else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("session persistence", exc)

    def _restore_session(self) -> None:
        """Re-arm a persisted session on startup so a restart no longer ends the night."""
        try:
            row = self.repo.conn.execute(
                "SELECT value FROM settings_kv WHERE key=?", (self._SESSION_KV_KEY,)).fetchone()
            if not row or not row[0]:
                return
            data = json.loads(row[0])
            mode = data.get("session_mode")
            if not mode:
                return
            started = data.get("started")
            if started:
                age_h = (datetime.now() - datetime.fromisoformat(started)).total_seconds() / 3600.0
                if age_h > self._SESSION_MAX_AGE_H:
                    self._log(f"persisted {mode} session is {age_h:.1f}h old; not restoring")
                    self._persist_session_clear()
                    return
            if mode == "nap" and (not self.power_on or self.paused):
                self._log("persisted nap not restored: the bed was powered off / paused")
                self._persist_session_clear()
                return
            if mode == "nap":
                # A nap is anchored to a deadline; without one there is nothing to restore to.
                dl = data.get("nap_deadline")
                if not dl or datetime.fromisoformat(dl) <= datetime.now():
                    self._log("persisted nap deadline has passed; not restoring")
                    self._persist_session_clear()
                    return
                self.session_mode = "nap"
                self.nap_plan = data.get("nap_plan")
                self.nap_deadline = datetime.fromisoformat(dl)
                hd = data.get("nap_hard_deadline")
                self.nap_hard_deadline = datetime.fromisoformat(hd) if hd else None
                ns = data.get("nap_start")
                self.nap_start = datetime.fromisoformat(ns) if ns else None
                self.mode, self.power_on, self.paused, self.away = "auto", True, False, False
                self.context.required_wake_time = self.nap_deadline
                keep_light = bool((self.nap_plan or {}).get("keep_light"))
                ctrl_mode = "nap_power" if keep_light else "nap_cycle"
                self.cycle.controller.set_session(ctrl_mode, keep_light=keep_light)
                # A restored nap must still END as a nap: without this its close-out ran as the
                # night's (summary, setpoints, trials) -- 2026-12-04 break test.
                self._last_session_kind = "nap"
                self._nap_replanned = bool(data.get("nap_replanned"))
            elif not self.power_on or self.paused:
                self._log("persisted induce session not restored: the bed was powered off / paused")
                self._persist_session_clear()
                return
            else:
                self._start_induce()
                self._last_session_kind = "night"
                # ...and keep the fall-asleep program's place: _start_induce is the button
                # press, which restarts the cascade from the warm opener. On 2026-12-03 a
                # deploy at 22:18 restarted it 40 min in, so the user lying awake got a second
                # warm opener and a second cold settle.
                if started:
                    try:
                        ctl = self.cycle.controller
                        ctl._induction_entered_at = datetime.fromisoformat(started)
                        ctl._induction_restart = False
                    except Exception as exc:
                        self._skip("induction clock restore", exc)
                # Keep the ORIGINAL start: re-stamping it on every restore meant a session
                # that restarts often enough could never age out.
                self._persist_session(started=started)
            self._log(f"restored {mode} session after daemon restart")
        except Exception as exc:
            self._skip("session restore", exc)

    def _restore_session_state(self) -> None:
        self._restore_user_override(datetime.now())     # a person's manual hold, if any
        try:
            from sleepctl.controller.session_recovery import (live_session_night,
                                                              recover_session_state)
            now = datetime.now()
            # The night the running session STARTED, not the noon-cutoff date of now: a restart
            # past noon looked under the wrong date, dropped the session and split it in two.
            night = live_session_night(self.repo.conn, now) or self.cycle.night_date(now)
            rec = recover_session_state(self.repo.conn, night, now)
            if not rec:
                return
            # ...and the rest of it is recorded under that night too.
            if getattr(self.cycle, "_session_night", None) is None:
                self.cycle._session_night = night
            self.cycle.controller.restore_session_state(
                rec["state"], rec["onset_ts"], rec.get("architecture"))
            self._ensure_night_targets("session-state recovery")
            if getattr(self.cycle.controller, "_restored_session", None):
                a = rec.get("architecture") or {}
                self._log(f"resumed {rec['state']} after daemon restart: onset "
                          f"{rec['onset_ts'].strftime('%H:%M')}, deep {a.get('deep_min', 0):.0f} / "
                          f"REM {a.get('rem_min', 0):.0f} / light {a.get('light_min', 0):.0f} min")
        except Exception as exc:
            self._skip("session-state recovery", exc)

    def _persist_session_clear(self) -> None:
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,'') "
                "ON CONFLICT(key) DO UPDATE SET value=''", (self._SESSION_KV_KEY,))
            self.repo.conn.commit()
        except Exception:
            pass

    def _restore_wake(self) -> None:
        """Reload a persisted wake on startup. Ignores one whose wake window has closed -- a
        stale deadline from a previous night must not arm a phantom alarm. A deadline that has
        only just passed is still THIS morning's wake (until ``wake_window_close_min`` after
        it): a restart at or just after the deadline used to drop it, so free-sleep never
        vibrated and the phone alarm and lamp were lost."""
        self._load_slot_before()
        try:
            self.cycle.controller.wake_vibration_power = self._armed_wake_power
            row = self.repo.conn.execute(
                "SELECT value FROM settings_kv WHERE key=?", (self._WAKE_KV_KEY,)).fetchone()
            if not row or not row[0]:
                return
            data = json.loads(row[0])
            wk = datetime.fromisoformat(data["required_wake_time"])
            close_min = float(getattr(self.cfg.tunables, "wake_window_close_min", 60.0))
            if wk + timedelta(minutes=close_min) <= datetime.now():
                self._log("persisted wake time is in the past; not restoring")
                return
            self.wake = data.get("wake")
            self.context.required_wake_time = wk
            win = (self.wake or {}).get("window_min")
            if win:
                self.cycle.controller.set_wake_window(
                    int(win), explicit=bool((self.wake or {}).get("window_explicit")))
            self._log(f"restored wake {wk.strftime('%H:%M')} "
                      f"(window {win} min) after daemon restart")
        except Exception as exc:
            self._skip("wake restore", exc)

    # ---- diagnostics: 48h state-history trend + black-box crash pre-history --------------
    def _record_state_history(self, snapshot: dict) -> None:
        """Append a throttled (~60s) copy of ``snapshot`` to ``state_history`` (see
        ``Repository.record_state_snapshot``) so /diag/history has a real trend, not just the
        latest instant. Best-effort: a DB hiccup here must never affect the control loop."""
        now = time.monotonic()           # not a coroutine: see _refresh_precomp
        if now - self._last_history_ts < 60.0:
            return
        self._last_history_ts = now
        try:
            self.repo.record_state_snapshot(snapshot)
        except Exception:
            pass

    def _blackbox_entry(self, decision, frame) -> dict:
        """One tick's black-box summary: state/decision + key frame fields + any command
        applied this tick (see ``sleepctl.diagnostics_blackbox.BlackBoxRecorder``)."""
        return {
            "state": decision.state.value if decision else None,
            "intent": decision.thermal_intent.value if decision else None,
            "target_temp_f": decision.target_temp_f if decision else None,
            "reason": decision.reason if decision else None,
            "hr": frame.heart_rate if frame else None,
            "hrv": frame.hrv if frame else None,
            "rr": frame.respiratory_rate if frame else None,
            "stage": frame.stage.value if frame and frame.stage else None,
            "bed_temp_f": frame.bed_temp_f if frame else None,
            "presence": frame.presence if frame else None,
            "data_age_s": frame.data_age_seconds if frame else None,
            "commands": list(self._last_applied_commands),
        }

    def _maybe_backup(self) -> None:
        """Once-a-day rotating DB backup (see ``sleepctl.storage.backup``), called from the
        nightly close-out seam (``_maybe_close_out``). Filename-timestamp-gated so it's safe to call
        more than once/night and survives daemon restarts. Best-effort: never allowed to break
        the control loop."""
        try:
            path = maybe_run_backup(self.repo.path)
            if path:
                self._emit_event("backup", "info", "db_backup", "rotating DB backup written",
                                 {"path": path})
        except Exception as exc:
            self._log(f"db backup skipped: {exc}")

    def _check_failure_alerts(self) -> None:
        """Nighttime failure push: an offline bed, empty reservoir, wedged command queue, or a
        stalled control loop should page the phone before the user finds out by being
        uncomfortable at 3am -- see ``app.services.check_and_alert_failures`` for the detection +
        live/night gating + per-condition hourly rate limit. Called once per control tick
        (~poll_seconds, default 60s -- fine cadence for a per-condition-throttled push).
        Best-effort: a push/DB hiccup here must never affect the control loop."""
        try:
            from app import services
            services.check_and_alert_failures(self.repo)
        except Exception as exc:
            self._skip("failure-alert check", exc)
        # Separately: the once-an-evening readiness check. The detector above is a NIGHTTIME
        # pager — right for "the reservoir just ran dry", useless for "the daemon died this
        # afternoon", which you can only act on BEFORE you're in bed. Self-gated to the pre-bed
        # window and once per calendar day, so calling it every tick costs nothing.
        try:
            from app import services
            services.check_pre_bed_readiness(self.repo)
        except Exception as exc:
            self._skip("pre-bed readiness check", exc)
        # Daytime pushes: "Last night's report is ready" once the night is closed out, and
        # "Remote access is down" (one a day, waking hours). Self-throttled, cheap per tick.
        try:
            from app import services
            services.check_daytime_alerts(self.repo)
        except Exception as exc:
            self._skip("daytime alerts", exc)
        try:
            from app import services
            services.update_live_activity(self.repo)
        except Exception as exc:
            self._skip("live activity", exc)
        try:
            from app import services
            services.check_presence_automation(self.repo)
        except Exception as exc:
            self._skip("presence automation", exc)

    def _refresh_hue(self) -> None:
        """(Re)build the Hue dawn driver from the stored config; toggle the orchestrator's light
        ramp accordingly. Rebuilds only when the config changes.

        The Wi-Fi plug is refreshed FIRST and unconditionally. It used to sit after the Hue
        signature's early return, so it ran only when the Hue config changed: a plug set up from
        the phone never took effect until a restart, and its LAN scan never ran at all."""
        self._refresh_wake_plug()
        self._poll_health_drop()
        try:
            from app import services
            c = services._get_hue_config(self.repo)
            self._hue_flags = {"wind_down": c.get("wind_down", True),
                               "path_light": c.get("path_light", True),
                               "lights_out": c.get("lights_out", True)}
            sig = (c["enabled"], c["bridge_ip"], c["token"], tuple(c["target_ids"]),
                   tuple(c["therapy_ids"]), c["kind"])
            if sig == getattr(self, "_hue_sig", None):
                return
            self._hue_sig = sig
            ready = bool(c["enabled"] and c["bridge_ip"] and c["token"]
                         and (c["target_ids"] or c["therapy_ids"]))
            if ready:
                from sleepctl.adapters.hue import HueDawnDriver
                self.hue_driver = HueDawnDriver(c["bridge_ip"], c["token"], c["target_ids"],
                                                c["kind"], therapy_ids=c["therapy_ids"])
            else:
                self.hue_driver = None
            # Sunrise ramp only matters with actual dawn bulbs; the therapy plug fires off
            # should_wake regardless. Either way the lights now ride the orchestrator's wake logic.
            self.cycle.controller.set_dawn_light(bool(ready and c["target_ids"]))
        except Exception as exc:
            self._log(f"hue refresh skipped: {exc}")

    def _refresh_wake_plug(self) -> None:
        """(Re)build the NON-Hue wake-therapy plug driver from its stored config.

        Separate from the Hue driver because it is a different transport, but it is driven from
        the SAME wake decision in _drive_dawn -- the orchestrator stays the only thing that
        decides WHEN the lamp fires. Rebuilt only when the config changes."""
        try:
            from app import services
            c = services._get_plug_config(self.repo)
            self._maybe_relocate_plug(c)
            self._maybe_scan_for_plug(c)
            sig = (c["enabled"], c["backend"], c["max_on_min"],
                   tuple(sorted((c["config"] or {}).items())))
            if sig == getattr(self, "_plug_sig", None):
                return
            self._plug_sig = sig
            if c["enabled"] and c["config"]:
                from sleepctl.adapters.smart_plug import SmartPlugTherapyDriver
                self.plug_driver = SmartPlugTherapyDriver(
                    c["backend"], c["config"], max_on_min=c["max_on_min"])
                self._log(f"wake therapy plug enabled (backend={c['backend']}, "
                          f"max_on={c['max_on_min']:.0f} min)")
            else:
                # Turn it OFF on the way out -- disabling the feature must not strand an
                # energised lamp.
                old = getattr(self, "plug_driver", None)
                if old is not None:
                    try:
                        old.off()
                    except Exception:
                        pass
                self.plug_driver = None
        except Exception as exc:
            self._log(f"wake plug refresh skipped: {exc}")

    #: How often the Apple Watch samples Eight Sleep synced from Apple Health are fetched.
    WATCH_SYNC_EVERY_S = 1800.0

    async def _watch_sync_backfill(self) -> None:
        """Every 30 min, store the Watch heart rate / HRV that Eight Sleep's app has synced from
        Apple Health (last 36 h). It arrives whenever the phone syncs, so it is a backfill for
        the night's record (gaps when Eight Sleep drops its session, the morning comparison),
        not live data. No-op on a client without the route (free-sleep, the simulator)."""
        fetch = getattr(self.client, "fetch_watch_records", None)
        mono = time.monotonic()
        last = getattr(self, "_watch_sync_mono", None)
        if fetch is None or (last is not None and mono - last < self.WATCH_SYNC_EVERY_S):
            return
        self._watch_sync_mono = mono
        try:
            from datetime import timezone as _tz
            from app import apple_health
            end = datetime.now(_tz.utc)
            start = end - timedelta(hours=36)
            got = {k: apple_health.ingest_synced(self.repo.conn, k, await fetch(k, start, end))
                   for k in ("heart_rate", "hrv")}
            if any(got.values()) and not getattr(self, "_watch_sync_logged", False):
                self._log(f"Watch data via Eight Sleep's Health sync: {got['heart_rate']} heart-rate, "
                          f"{got['hrv']} HRV sample(s) in the last 36 h")
                self._watch_sync_logged = True
        except Exception as exc:
            self._log(f"Watch sync backfill skipped: {exc!r}")

    def _note_eight_session_gap(self) -> None:
        """Log once when Eight Sleep has closed its session while the bed still reads occupied."""
        inv = getattr(self.client, "sensor_inventory", None) or {}
        gap = inv.get("session_gap_min")
        if gap is None:
            self._eight_gap_logged = False
            return
        if not getattr(self, "_eight_gap_logged", False):
            self._log(f"Eight Sleep closed its session {gap:.0f} min ago but the bed still reads "
                      "occupied: its heart rate/HRV/breathing are paused; using the Watch and the "
                      "bed's own movement and breathing")
            self._eight_gap_logged = True

    @contextlib.contextmanager
    def _worker_repo(self):
        """A Repository on its OWN connection to the same database, for a background thread.

        ``self.repo`` belongs to the control loop. The folder import and the plug scan / relocate
        threads used to write and commit through that same connection, and sqlite3 keeps one
        transaction per connection: a worker's commit landed between the loop's statement and
        the loop's own commit (and the reverse), so either side could raise "cannot commit - no
        transaction is active" / "cannot start a transaction within a transaction", and the
        loop's half-written work was committed by whichever thread got there first. On separate
        connections that is ordinary write-lock waiting (busy_timeout), the same as against the
        API process.

        An in-memory database exists only on its one connection, so there the loop's own repo
        is handed back (and left open)."""
        path = str(getattr(self.repo, "path", "") or "")
        if not path or path == ":memory:" or path.startswith("file::memory:"):
            yield self.repo
            return
        from sleepctl.storage.repository import Repository
        repo = Repository(path, check_same_thread=False, ensure_schema=False)
        try:
            yield repo
        finally:
            try:
                repo.close()
            except Exception:
                pass

    #: How often the Health Auto Export cloud-folder mirror is checked for a new export.
    HEALTH_DROP_EVERY_S = 600.0

    def _poll_health_drop(self) -> None:
        """Read new Health Auto Export files from the locally mirrored Google Drive / iCloud Drive
        folder (apple_health.import_drop_folders), in a background thread every 10 minutes."""
        mono = time.monotonic()
        last = getattr(self, "_health_drop_mono", None)
        if getattr(self, "_health_drop_running", False) or (
                last is not None and mono - last < self.HEALTH_DROP_EVERY_S):
            return
        self._health_drop_mono = mono
        self._health_drop_running = True

        def _run():
            try:
                from app import apple_health
                with self._worker_repo() as repo:
                    out = apple_health.import_drop_folders(repo.conn)
                if out.get("read") or out.get("errors"):
                    self._log(f"Apple Health folder import: {out['read']} file(s), "
                              f"{out['stored']} point(s)/segment(s), {out['errors']} error(s)")
                elif not getattr(self, "_health_drop_logged", False):
                    self._log(f"Apple Health folder import: {out['folders']} folder(s) found")
                self._health_drop_logged = True
            except Exception as exc:
                self._log(f"Apple Health folder import skipped: {exc!r}")
            finally:
                self._health_drop_running = False

        import threading
        threading.Thread(target=_run, name="health-drop", daemon=True).start()

    #: How often the Tuya plug's LAN address is re-checked. Home routers hand out addresses by
    #: DHCP, and a plug that moved would otherwise fail silently at the one moment it matters.
    PLUG_RELOCATE_EVERY_S = 6 * 3600.0

    def _maybe_relocate_plug(self, c: dict) -> None:
        """Re-find a Tuya plug by its id in a background thread (the LAN listen takes ~20 s and
        must never stall the control tick), and store its new address if it moved."""
        cfg = c.get("config") or {}
        is_wiz = c.get("backend") == "wiz" and bool(cfg.get("mac"))
        if not (c.get("enabled") and (is_wiz or (c.get("backend") == "tuya"
                                                 and cfg.get("device_id")))):
            return
        mono = time.monotonic()
        last = getattr(self, "_plug_relocate_mono", None)
        if cfg.get("ip") and last is not None and mono - last < self.PLUG_RELOCATE_EVERY_S:
            return
        if getattr(self, "_plug_relocating", False):
            return
        if not cfg.get("ip") and last is not None and mono - last < 600.0:
            return                                   # no address yet: retry every 10 min
        self._plug_relocate_mono = mono
        self._plug_relocating = True

        if is_wiz:
            def _run_wiz():
                try:
                    from app import services as _svc
                    with self._worker_repo() as repo:
                        ip = _svc.wiz_relocate(repo)
                    if ip:
                        self._log(f"wake plug (WiZ) found at a new address ({ip})")
                except Exception as exc:
                    self._log(f"wake plug relocate skipped: {exc!r}")
                finally:
                    self._plug_relocating = False

            import threading
            threading.Thread(target=_run_wiz, name="wake-plug-relocate", daemon=True).start()
            return

        def _run(device_id=cfg["device_id"], old_ip=cfg.get("ip"), old_ver=cfg.get("version")):
            try:
                import tinytuya
                hit = tinytuya.find_device(device_id) or {}
                ip, ver = hit.get("ip"), hit.get("version")
                if ip and (ip != old_ip or (ver and str(ver) != str(old_ver))):
                    from app import services as _svc
                    with self._worker_repo() as repo:
                        cur = _svc._get_plug_config(repo)
                        new_cfg = dict(cur.get("config") or {})
                        if new_cfg.get("device_id") == device_id:
                            new_cfg["ip"] = ip
                            if ver:
                                new_cfg["version"] = str(ver)
                            _svc.plug_config_update(repo, {"config": new_cfg})
                            self._log(f"wake plug found at a new address ({ip})")
            except Exception as exc:
                self._log(f"wake plug relocate skipped: {exc!r}")
            finally:
                self._plug_relocating = False

        import threading
        threading.Thread(target=_run, name="wake-plug-relocate", daemon=True).start()

    def _maybe_scan_for_plug(self, c: dict) -> None:
        """Until a plug is configured, listen for one on the LAN once a day in the background,
        so the phone's setup screen (and the health report) already know what is there."""
        if (c.get("config") or {}) or getattr(self, "_plug_scanning", False):
            return
        mono = time.monotonic()
        last = getattr(self, "_plug_scan_mono", None)
        # Daily -- but every 10 min for the first day, so a plug set up in its app this evening
        # is found (and a WiZ plug configured) before tomorrow's alarm, not after.
        first_day = getattr(self, "_plug_scan_first", None)
        if first_day is None:
            first_day = self._plug_scan_first = mono
        every = 600.0 if mono - first_day < 24 * 3600.0 else 24 * 3600.0
        if last is not None and mono - last < every:
            return
        self._plug_scan_mono = mono
        self._plug_scanning = True

        def _run():
            try:
                from app import services as _svc
                with self._worker_repo() as repo:
                    out = _svc.plug_scan(repo)
                devs = out.get("devices") or []
                n_wiz = sum(1 for x in devs if x.get("kind") == "wiz")
                if out.get("configured"):
                    self._log("wake plug: found a WiZ plug on the LAN and set it up as the wake lamp")
                elif devs or not getattr(self, "_plug_scan_logged", False):
                    self._log(f"wake plug scan: {n_wiz} WiZ plug(s), {len(devs) - n_wiz} Tuya "
                              f"device(s) on the LAN")
                    self._plug_scan_logged = True
            except Exception as exc:
                self._log(f"wake plug scan skipped: {exc!r}")
            finally:
                self._plug_scanning = False

        threading.Thread(target=_run, name="wake-plug-scan", daemon=True).start()

    async def _refuse_external_cold(self, observed: int, ours: int, now, activity) -> bool:
        """At night, a change made outside our app (the Pod, the Eight Sleep app, or the Pod's
        own automation -- it reports them all alike) to a COLD EXTREME is not adopted: ours is
        written back at once. 2026-12-06 03:34-03:46 the Pod was stepped to max cold off a 97 F
        bed; the user did not do it, it was honoured, and it woke them cold at 05:47. Changes
        from our app, and milder outside ones, are honoured as before. Returns True if it
        refused (and re-asserted ours)."""
        try:
            lim = self._night_cold_threshold_f()
            if lim is None or not self._cold_guard_window(now):
                return False
            from sleepctl.controller.calibration import level_to_fahrenheit
            obs_f = float(level_to_fahrenheit(int(observed)))
            if obs_f >= lim[0] or observed >= ours:
                return False
            await self._set_level(int(ours))
            self._guard_streak = 0
            self._log(f"pod guard: the bed was set to {observed} ({obs_f:.1f}F) from outside our "
                      f"app (Pod activity {activity!r}) -- far below your range at night, not "
                      f"honoured; back to {ours}")
            self._emit_event("device", "warn", "external_cold_refused",
                             f"outside change to {observed} ({obs_f:.1f}F) refused at night; "
                             f"back to {ours}",
                             {"observed_level": observed, "commanded_level": ours,
                              "observed_f": obs_f, "pod": getattr(self, "_guard_seen", None)})
            return True
        except Exception as exc:
            self._skip("external cold refusal", exc)
            return False

    # 2026-12-15 07:40: the night ended at 07:21 and the Eight Sleep schedule's own morning
    # phase then took the bed to -86 (about 62 F) with the sleeper most likely still lying in it.
    COLD_GUARD_AFTER_SESSION_S = 2 * 3600.0

    def _cold_guard_window(self, now) -> bool:
        """True while a cold extreme from outside our app is refused: a night is running, or
        one ended less than two hours ago (the lie-in after the alarm). By day it is honoured."""
        if self._session_running():
            self._cold_guard_session_at = now
            return True
        last = getattr(self, "_cold_guard_session_at", None)
        if last is None:
            return False
        try:
            age = (now - last).total_seconds()
        except Exception:
            return False
        return 0.0 <= age < self.COLD_GUARD_AFTER_SESSION_S

    def _night_cold_threshold_f(self):
        """(threshold, edge) °F for the night cold limit, or None when off: a setting colder
        than ``threshold`` is a cold extreme for this sleeper, and ``edge`` is where it eases
        back to (the comfort range's cool edge; the night floor without a comfort range)."""
        t = self.cfg.tunables
        if not bool(getattr(t, "night_cold_limit_enabled", True)):
            return None
        cp = getattr(self.cycle.controller, "comfort_profile", None) or {}
        edge = cp.get("cool_edge_f")
        if edge is None:
            edge = getattr(t, "maintenance_floor_f", None)
        if edge is None:
            return None
        edge = float(edge)
        # ...and once you have cooled the bed yourself tonight, "far below your range" is
        # measured from where that left it, not from a range learned too warm.
        cap = getattr(self.cycle.controller, "session_ceiling_f", None)
        if cap is not None:
            edge = min(edge, float(cap))
        return edge - float(getattr(t, "night_cold_margin_f", 4.0) or 0.0), edge

    def _cold_choice_waived(self, now) -> bool:
        """True once you chose cold again tonight after the limit eased it back."""
        try:
            return getattr(self, "_cold_waived_night", None) == (now - timedelta(hours=12)).date()
        except Exception:
            return False

    def _limit_night_cold_manual(self, now) -> None:
        """Manual holds its temperature for the night -- including one set on the Pod or in
        the Eight Sleep app, which Manual adopts. A cold extreme is honoured for
        ``night_cold_hold_min``, then the manual temperature goes back to the cool edge of the
        comfort range (2026-12-06: max cold held two hours until the user woke cold)."""
        try:
            lim = self._night_cold_threshold_f()
            if (lim is None or not self._session_running() or self.manual_target_f is None
                    or self._app_hold_active(now)):      # yours, for its whole window
                self._manual_cold_since = None
                return
            threshold, edge = lim
            uo = getattr(self, "_user_override", None)
            cur = float(self.manual_target_f)
            if uo and self._user_override_active(now) and not uo.get("side_off"):
                from sleepctl.controller.calibration import level_to_fahrenheit
                cur = float(level_to_fahrenheit(int(uo["level"])))
            if cur >= threshold:
                self._manual_cold_since = None
                return
            if self._cold_choice_waived(now):
                self._manual_cold_since = None
                return
            night = (now - timedelta(hours=12)).date()
            if getattr(self, "_cold_restored_night", None) == night:
                # The limit already eased one cold setting back tonight and you chose cold
                # AGAIN: that is your decision, not a stray tap or the Pod. 2026-12-11 the limit
                # warmed three deliberate cold settings back, each after 45 min.
                self._cold_waived_night = night
                self._manual_cold_since = None
                self._log(f"night cold limit: you set it cold again ({cur:.1f}F) after it was "
                          f"eased back -- your choice stands for the rest of the night")
                self._emit_event("thermal", "info", "night_cold_limit_waived",
                                 f"cold setting {cur:.1f}F chosen again; limit off tonight",
                                 {"f": cur})
                return
            since = getattr(self, "_manual_cold_since", None)
            if since is None or since > now:
                self._manual_cold_since = since = now
            hold = float(getattr(self.cfg.tunables, "night_cold_hold_min", 45.0) or 0.0)
            if (now - since).total_seconds() / 60.0 < hold:
                return
            self._manual_cold_since = None
            # After a deliberate cooler change tonight it eases back to that ceiling, not to
            # the cool edge of the range (which may be the very temperature you fled).
            cap = getattr(self.cycle.controller, "session_ceiling_f", None)
            if cap is not None:
                edge = float(cap)
                if edge <= cur + 0.05:
                    return                      # nothing to ease: never made colder
            self._user_override = None          # not re-adopted from the Pod next tick
            self.manual_target_f = round(edge, 1)
            # the limit's own setting: not a comfort choice (learning.comfort_revealed skips it)
            self._manual_limit_f = self.manual_target_f
            self._cold_restored_night = (now - timedelta(hours=12)).date()
            self._persist_power_state()
            self._log(f"night cold limit: {cur:.1f}F held {hold:.0f} min -- back to "
                      f"{edge:.1f}F, " + ("tonight's ceiling from your cooler change"
                                          if cap is not None else "the cool edge of your range"))
            self._emit_event("thermal", "info", "night_cold_limit",
                             f"cold setting {cur:.1f}F eased back to {edge:.1f}F after "
                             f"{hold:.0f} min", {"from_f": cur, "to_f": edge})
        except Exception as exc:
            self._skip("night cold limit", exc)

    #: A manual level is re-sent at most this often when it has not changed (the timed Pod
    #: override lasts pod_write_duration_s; this renews it well inside that).
    MANUAL_KEEPALIVE_S = 1800.0

    async def _set_manual_level(self) -> None:
        """Manual mode writes on a CHANGE (or a keepalive), not every tick: each write is three
        cloud requests plus a commit, and every control and command tick used to make one."""
        mono = time.monotonic()
        if self._app_hold_active():
            return                       # locked: _defend_app_hold keeps it on the bed
        self._limit_night_cold_manual(datetime.now())
        # In Manual, a hand on the Pod (or the Eight Sleep app) IS the new manual temperature.
        # The 30-min keepalive used to write the old one back over it: 2026-12-03 the user's
        # +30 (22:40) and +40 (00:01) were overwritten at 23:06 and 00:06 mid-hold. A side
        # switched off is not a temperature, so it is only left alone, not adopted.
        uo = getattr(self, "_user_override", None)
        if uo and self._user_override_active(datetime.now()):
            if not uo.get("side_off"):
                from sleepctl.controller.calibration import level_to_fahrenheit
                try:
                    new_f = round(float(level_to_fahrenheit(int(uo["level"]))), 1)
                    self._manual_written = (int(uo["level"]), mono)
                    if new_f != self.manual_target_f:
                        self.manual_target_f = new_f
                        self._persist_power_state()        # a restart keeps their setting
                except Exception as exc:
                    self._skip("manual adopt", exc)
            return
        level = self.cycle.controller.thermal.to_level(self.manual_target_f)
        level = self._hold_desired(level)          # + the steady hold's correction, if any
        last = getattr(self, "_manual_written", None)
        if last and last[0] == level and mono - last[1] < self.MANUAL_KEEPALIVE_S:
            return
        await self._set_level(level)
        self._manual_written = (level, mono)

    def _start_light_dose(self, why: str, minutes=None, manual: bool = False,
                          now: "datetime | None" = None) -> bool:
        """Turn the therapy lamp on for a morning dose. Returns whether it was started.

        A manual request is honoured at any hour (the user asked, and can see the light). The
        automatic "I'm awake" dose only runs inside the morning window: bright light before the
        body's temperature minimum delays the clock -- the opposite of the point."""
        now = now or self._clock_now()
        t = self.cfg.tunables
        if not manual:
            hour = now.hour + now.minute / 60.0
            lo = float(getattr(t, "wake_light_earliest_hour", 4.5))
            hi = float(getattr(t, "wake_light_latest_hour", 13.0))
            if not (lo <= hour < hi):
                self._log(f"light dose skipped ({why}): {now:%H:%M} is outside the "
                          f"{lo:g}-{hi:g}h morning window")
                return False
        try:
            mins = float(minutes) if minutes is not None else float(
                getattr(t, "wake_light_dose_min", 30.0))
        except (TypeError, ValueError):
            mins = float(getattr(t, "wake_light_dose_min", 30.0))
        mins = max(1.0, min(mins, 45.0))          # the plug driver's own hard cap is 45 min
        self._light_dose_until = now + timedelta(minutes=mins)
        self._light_dose_why = why
        self._log(f"light dose started ({why}) for {mins:.0f} min")
        # Now, not on the next control tick: a test press should light the lamp while the
        # user is looking at it, and an alarm dose should not wait a minute.
        self._push_light(True)
        return True

    def _push_light(self, on: bool, force: bool = False) -> None:
        plug = getattr(self, "plug_driver", None)
        try:
            if plug:
                plug.set_therapy(bool(on))
            if self.hue_driver:
                self._hue_therapy(bool(on), force=force)
        except Exception as exc:
            self._log(f"light {'on' if on else 'off'} skipped: {exc}")

    #: settings_kv: the Hue therapy lamp is on because WE turned it on. The driver never
    #: switches off a lamp it did not light; this lets a restarted daemon still own (and so
    #: switch off) the lamp its own dose lit before the restart.
    HUE_THERAPY_KV_KEY = "hue_therapy_ours"

    def _hue_therapy(self, on: bool, force: bool = False) -> None:
        drv = self.hue_driver
        if drv is None:
            return
        if getattr(drv, "_therapy_on", None) is None and not on:
            try:
                row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                             (self.HUE_THERAPY_KV_KEY,)).fetchone()
                if row and row[0] == "1" and hasattr(drv, "adopt_therapy_on"):
                    drv.adopt_therapy_on()
            except Exception:
                pass
        before = getattr(drv, "_therapy_on", None)
        try:
            drv.set_therapy(on, force=force)
        except TypeError:                         # a driver without the force flag
            drv.set_therapy(on)
        after = getattr(drv, "_therapy_on", None)
        if after is not None and after != before:
            try:
                self.repo.conn.execute(
                    "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (self.HUE_THERAPY_KV_KEY, "1" if after else ""))
                self.repo.conn.commit()
            except Exception as exc:
                self._skip("therapy lamp state", exc)

    #: The alarm dose starts if the daemon sees the alarm time within this long of it passing
    #: (a tick that lands a minute late still fires; a restart an hour later does not).
    ALARM_LIGHT_GRACE_MIN = 15.0

    def _expire_passed_wake(self, now: "datetime | None" = None) -> None:
        """Clear a night alarm once its wake window has closed.

        It used to stay set forever: the next night had no alarm while the app still showed
        one, the calendar auto-wake (which only runs with no wake set) was blocked for good,
        and the persisted copy disagreed with memory. Never a nap's deadline -- the nap ends
        itself at its deadline."""
        w = getattr(self.context, "required_wake_time", None)
        if w is None or self.session_mode == "nap" or self.nap_deadline is not None:
            return
        now = now or self._clock_now()
        close_min = float(getattr(self.cfg.tunables, "wake_window_close_min", 60.0))
        try:
            passed = now > w + timedelta(minutes=close_min)
        except TypeError:
            return
        if not passed:
            return
        self._log(f"wake time {w:%H:%M} has passed; clearing it")
        self.wake = None
        self.context.required_wake_time = None
        self._persist_wake()

    def _maybe_alarm_light(self, now: "datetime | None" = None) -> bool:
        """Turn the lamp on at the alarm time set in the app. Returns whether it fired.

        Follows ``required_wake_time`` -- the wake picked by hand (after any gym adjustment) or
        the calendar's auto-wake -- whether or not a sleep session is running. Not a nap's
        deadline. The user chose this time, so the morning-window rule for "I'm awake" does not
        apply; pressing "I'm awake" first clears the alarm, so it never fires twice."""
        # The Pod's deadline alarm reads the armed wake's own strength through this lookup
        # (kept current every tick: the controller is the daemon's for its whole life).
        self.cycle.controller.wake_vibration_power = self._armed_wake_power
        w = getattr(self.context, "required_wake_time", None)
        if w is None or self.session_mode == "nap":
            return False
        if not (getattr(self, "plug_driver", None) or self.hue_driver):
            return False
        if self._warm_up_only():
            return False                          # the usual-time guess: warm-up only
        now = now or self._clock_now()
        try:
            due = w <= now < w + timedelta(minutes=self.ALARM_LIGHT_GRACE_MIN)
        except TypeError:                         # aware vs naive: compare on the wall clock
            due = False
        key = w.isoformat()
        if not due or getattr(self, "_alarm_light_fired", None) == key:
            return False
        off_until = getattr(self, "_light_off_until", None)
        if off_until is not None and now < off_until:
            # "Light off" by hand holds for the rest of this wake: the deadline used to start a
            # fresh 30-minute dose minutes after the user switched it off.
            self._alarm_light_fired = key
            return False
        self._alarm_light_fired = key
        return self._start_light_dose("alarm", manual=True, now=now)

    # ------------------------------------------------------------------ phone alarm
    # A backup to the bed's vibration (which rings at the smart-wake moment, _tend_pod_ring):
    # the phone rings (ntfy / Pushover, see app.phone_alarm) until "I'm awake", when it is
    # configured. Every call is best-effort: nothing here may raise into
    # the control loop, and the network runs on the alarm's own thread.
    #: One run per night: which night (and which nap) already rang, persisted in settings_kv so
    #: a restart or a calendar alarm re-armed after "I'm awake" cannot ring the same morning twice.
    PHONE_ALARM_RUN_KEY = "phone_alarm_last_run"
    #: A Pushover emergency's receipt, kept so "I'm awake" can cancel it even after a restart.
    PHONE_ALARM_RECEIPT_KEY = "phone_alarm_pushover_receipt"
    #: ntfy re-send cadence and count (class attributes so tests can shorten them).
    PHONE_ALARM_REPEAT_S = 60.0
    PHONE_ALARM_MAX_SENDS = 15

    def _phone_alarm_run_key(self, w: datetime) -> tuple:
        if self.session_mode == "nap" or self.nap_deadline is not None:
            return "nap", (getattr(self, "nap_start", None) or w).isoformat()
        return "night", self.cycle.night_date(w)

    def _start_phone_alarm(self, why: str, *, stage: "str | None" = None,
                           minutes_early: "float | None" = None, again: bool = False) -> bool:
        """Ring the phone for this wake. Returns whether a run started; never raises.

        Only for an ARMED wake (the night's alarm or a nap's deadline) -- never on a night
        without one -- and at most once per night / per nap."""
        try:
            run = getattr(self, "_phone_alarm", None)
            if run is not None and run.active:
                return False
            w = getattr(self.context, "required_wake_time", None)
            if w is None:
                return False
            from app import phone_alarm as _pa
            from app import services as _svc
            cfg = _pa.get_config(self.repo)
            if not _pa.is_ready(cfg):
                return False
            kind, key = self._phone_alarm_run_key(w)
            last = _svc._kv_get_json(self.repo, self.PHONE_ALARM_RUN_KEY) or {}
            if not isinstance(last, dict):
                last = {}
            if last.get(kind) == key and not again:      # ``again``: a snooze ran out
                return False
            if again:
                body = "Snooze is over."
            elif stage in ("light", "awake") and minutes_early:
                body = (f"{minutes_early:.0f} min early, from {stage} sleep -- the easiest moment "
                        "to get up.")
            elif not again:
                body = "Your wake time is here."
            body += " Open SleepCtl: \"Snooze\" for a few more minutes, \"I'm awake\" to stop."
            run = _pa.PhoneAlarmRun(cfg, title="Time to get up", message=body,
                                    click=_pa.click_url(cfg),
                                    interval_s=self.PHONE_ALARM_REPEAT_S,
                                    max_sends=self.PHONE_ALARM_MAX_SENDS)
            # Recorded BEFORE ringing: a restart mid-alarm must not turn into a second run.
            _svc._kv_set_json(self.repo, self.PHONE_ALARM_RUN_KEY, {**last, kind: key})
            self._phone_alarm = run.start()
            self._phone_alarm_hold_idle = None
            self._phone_alarm_reported = set()
            self._log(f"phone alarm ringing ({run.backend}; {why})")
            self._emit_event("wake", "info", "phone_alarm_started",
                             f"Phone alarm ringing ({run.backend}).",
                             {"backend": run.backend, "why": why, "kind": kind})
            return True
        except Exception as exc:
            self._skip("phone alarm", exc)
            return False

    def _stop_phone_alarm(self, reason: str) -> None:
        """Stop the ringing and cancel a Pushover emergency. Never raises, never blocks."""
        try:
            run = getattr(self, "_phone_alarm", None)
            self._phone_alarm_hold_idle = None
            if run is None or not run.active:
                return
            run.stop(reason)
            self._log(f"phone alarm stopped ({reason}) after {run.sends} send(s)")
            self._emit_event("wake", "info", "phone_alarm_stopped",
                             f"Phone alarm stopped ({reason}).",
                             {"backend": run.backend, "reason": reason, "sends": run.sends})
            from app import services as _svc
            _svc._kv_set_json(self.repo, self.PHONE_ALARM_RECEIPT_KEY, None)
        except Exception as exc:
            self._skip("phone alarm stop", exc)

    def _maybe_phone_alarm(self, now: "datetime | None" = None) -> bool:
        """The backstop: ring at the armed wake's deadline if the smart wake has not already.
        Naps included -- a nap's deadline is exactly when it must end."""
        w = getattr(self.context, "required_wake_time", None)
        if w is None or self._warm_up_only() or self._snoozing():
            return False                          # no alarm, the usual-time guess, or snoozed
        now = now or self._clock_now()
        try:
            due = w <= now < w + timedelta(minutes=self.ALARM_LIGHT_GRACE_MIN)
        except TypeError:
            return False
        return self._start_phone_alarm("deadline") if due else False

    def _tend_phone_alarm(self) -> None:
        """Main-thread bookkeeping for the alarm's worker: report a failed send and the end of
        the run once each, and keep a Pushover receipt cancellable across a restart."""
        run = getattr(self, "_phone_alarm", None)
        if run is None:
            return
        try:
            from app import services as _svc
            seen = getattr(self, "_phone_alarm_reported", None)
            if seen is None:
                seen = self._phone_alarm_reported = set()
            if run.failures and "failed" not in seen:
                seen.add("failed")
                self._log(f"phone alarm send failed ({run.backend}): {run.last_error}")
                self._emit_event("wake", "warn", "phone_alarm_send_failed",
                                 f"The phone alarm could not reach {run.backend}.",
                                 {"backend": run.backend, "error": run.last_error})
            if run.receipt and run.active and "receipt" not in seen:
                seen.add("receipt")
                _svc._kv_set_json(self.repo, self.PHONE_ALARM_RECEIPT_KEY,
                                  {"receipt": run.receipt,
                                   "started_at": run.started_at.isoformat()})
            if run.finished and "finished" not in seen:
                seen.add("finished")
                self._emit_event("wake", "info", "phone_alarm_finished",
                                 f"Phone alarm ran its course ({run.sends} send(s)).",
                                 {"backend": run.backend, "sends": run.sends,
                                  "failures": run.failures})
                _svc._kv_set_json(self.repo, self.PHONE_ALARM_RECEIPT_KEY, None)
        except Exception as exc:
            self._skip("phone alarm upkeep", exc)

    def _restore_phone_alarm(self) -> None:
        """A Pushover emergency sent before a restart keeps repeating on Pushover's side; adopt
        its receipt so "I'm awake" can still cancel it."""
        try:
            from app import phone_alarm as _pa
            from app import services as _svc
            rec = _svc._kv_get_json(self.repo, self.PHONE_ALARM_RECEIPT_KEY)
            if not (isinstance(rec, dict) and rec.get("receipt")):
                return
            cfg = _pa.get_config(self.repo)
            run = _pa.PhoneAlarmRun.resume_pushover(
                cfg, rec["receipt"], datetime.fromisoformat(rec["started_at"]))
            if run.active:
                self._phone_alarm = run
                self._phone_alarm_reported = {"receipt"}
            else:
                _svc._kv_set_json(self.repo, self.PHONE_ALARM_RECEIPT_KEY, None)
        except Exception as exc:
            self._skip("phone alarm restore", exc)

    def _phone_alarm_status(self) -> dict:
        run = getattr(self, "_phone_alarm", None)
        return run.status() if run is not None else {"ringing": False}

    def _clock_now(self) -> datetime:
        try:
            now = self.client.now()
            if isinstance(now, datetime):
                return now.replace(tzinfo=None) if now.tzinfo else now
        except Exception:
            pass
        return datetime.now()

    def _stop_light_dose(self, why: str, force: bool = False) -> None:
        if self._light_dose_until is not None:
            self._log(f"light dose stopped ({why})")
        self._light_dose_until = None
        self._light_dose_why = None
        # An explicit "off" must reach the lamp even if nothing else is driving it this tick
        # (``force``: the user's own "Light off", sent even to a lamp we did not light).
        self._push_light(False, force=force)

    def _light_dose_active(self, now: "datetime | None" = None) -> bool:
        until = getattr(self, "_light_dose_until", None)
        if until is None:
            return False
        if (now or self._clock_now()) >= until:
            self._light_dose_until = None
            self._light_dose_why = None
            return False
        return True

    def _wake_light_status(self) -> dict:
        until = getattr(self, "_light_dose_until", None)
        return {"configured": bool(getattr(self, "plug_driver", None) or self.hue_driver),
                "on_until": until.isoformat() if until else None,
                "why": getattr(self, "_light_dose_why", None),
                "alarm_fired": getattr(self, "_alarm_light_fired", None)}

    # ------------------------------------------------------------------ smart-wake vibration
    # The Pod only vibrates through its alarm, at a set time. To ring at the moment the
    # orchestrator picks (the first light-sleep moment in the window) the alarm is MOVED to the
    # next minute (eightsleep_direct.ring_now: RISE pattern, gentle and building) and put back
    # afterwards. The original alarm is persisted first, so a restart cannot lose it. If the
    # daemon is down, the alarm at the deadline (written without the Pod's own smart window)
    # still rings: the backstop.
    POD_RING_KV_KEY = "pod_ring_state"
    #: Left ringing this long while the sleeper stays in bed, then put back. Bed exit puts it
    #: back sooner (after POD_RING_MIN_HOLD_MIN).
    POD_RING_HOLD_MIN = 12.0
    POD_RING_MIN_HOLD_MIN = 1.0
    #: The original alarm is put back at least this long before the deadline. Control ticks
    #: come every ~61-62 s, so a put-back aimed at "a minute before" landed with under 45 s to
    #: go (or after the deadline) most of the time, and the deadline's backstop ring was lost.
    POD_RING_RESTORE_LEAD_S = 150.0
    #: A put-back that would land with less than this left cannot be relied on to ring: the
    #: deadline is covered by ringing again instead.
    POD_RING_RESTORE_MIN_LEFT_S = 45.0
    #: Closer than this to the deadline the alarm at the deadline rings by itself. Covers the
    #: ring's own lead (the next whole minute >= 45 s ahead: up to 105 s), a minute of ringing
    #: and the put-back lead, with a tick to spare.
    POD_RING_MIN_LEAD_S = 360.0
    #: Out of bed only counts as up once it has lasted this long: one presence=False reading
    #: mid-ring (a glitch, a roll to the edge) stood the ring down and skipped the backstop.
    POD_RING_ABSENT_S = 180.0

    WAKE_ONCE_KV_KEY = "wake_once"

    def _wake_once(self, kind: str) -> Optional[str]:
        """The wake (its deadline) a once-per-wake action already ran for ("ring" / "hue"),
        persisted: a restart inside the wake window must not ring again or re-run the sunrise
        over lights the user turned off."""
        cache = getattr(self, "_wake_once_cache", None)
        if cache is None:
            try:
                row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                             (self.WAKE_ONCE_KV_KEY,)).fetchone()
                cache = json.loads(row[0]) if row and row[0] else {}
            except Exception:
                cache = {}
            self._wake_once_cache = cache
        return cache.get(kind)

    def _mark_wake_once(self, kind: str, key: Optional[str]) -> None:
        self._wake_once(kind)
        self._wake_once_cache[kind] = key
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.WAKE_ONCE_KV_KEY, json.dumps(self._wake_once_cache)))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("wake-once state", exc)

    # ------------------------------------------------------------------ snooze
    # "Snooze": the bed stops vibrating, the room lights and lamp go off, the phone stops, and
    # after ``wake_snooze_min`` it all starts again (bed ring, lights, phone). A deadline alarm
    # due inside the snooze is skipped, since the snooze's own ring replaces it. Persisted, so a
    # restart mid-snooze still rings at its end. "I'm awake", clearing the alarm or ending the
    # session ends it.
    SNOOZE_KV_KEY = "wake_snooze"
    SNOOZE_MIN_MIN, SNOOZE_MAX_MIN = 1, 30

    def _snooze_state(self) -> Optional[dict]:
        if hasattr(self, "_snooze_cache"):
            return self._snooze_cache
        st = None
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         (self.SNOOZE_KV_KEY,)).fetchone()
            st = json.loads(row[0]) if row and row[0] else None
        except Exception:
            st = None
        self._snooze_cache = st if isinstance(st, dict) and st.get("until") else None
        return self._snooze_cache

    def _save_snooze(self, st: Optional[dict]) -> None:
        self._snooze_cache = st
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.SNOOZE_KV_KEY, json.dumps(st) if st else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("snooze state", exc)

    def _snoozing(self, now: "datetime | None" = None) -> bool:
        st = self._snooze_state()
        if not st:
            return False
        try:
            return (now or datetime.now()) < datetime.fromisoformat(st["until"])
        except Exception:
            return False

    def _end_snooze(self, why: str) -> None:
        self._snooze_count_carry = 0
        if self._snooze_state():
            self._log(f"snooze ended ({why})")
            self._save_snooze(None)
            if getattr(self, "_light_off_until", None) is not None:
                self._light_off_until = None

    def _lights_off_for_snooze(self, until: datetime) -> None:
        """Room lights (only if we lit them), the therapy lamp, a wake plug: off, and held off
        until the snooze ends (the orchestrator and the alarm-time lamp honour the latch)."""
        self._light_off_until = until
        self._stop_light_dose("snooze", force=True)
        try:
            if self.hue_driver:
                self.hue_driver.set_level(0.0)
                self.hue_driver.set_therapy(False, force=True)
        except Exception as exc:
            self._log(f"hue off for snooze skipped: {exc}")
        try:
            plug = getattr(self, "plug_driver", None)
            if plug:
                plug.set_therapy(False)
        except Exception as exc:
            self._log(f"wake plug off for snooze skipped: {exc}")

    async def _stop_bed_ringing(self, skip_deadline: bool) -> None:
        """Stop the vibration now: a smart-wake ring we moved is put back (its deadline ring
        skipped when the snooze covers it); any other ring (the deadline alarm itself) is
        dismissed."""
        if self.dry_run or self.client is None:
            return
        st = self._pod_ring_state()
        if st and hasattr(self.client, "restore_alarm"):
            # putting the moved alarm back also dismisses its ring
            try:
                await self._restore_pod_alarm(st, skip_today=skip_deadline)
                self._save_pod_ring_state(None)
                self._pod_ring_awake = False
            except Exception as exc:
                self._skip("snooze: alarm restore", exc, note="retrying next tick")
            return
        # Otherwise only the deadline alarm can be ringing, and only just after its time. A
        # dismiss sent with nothing ringing could skip the NEXT ring, so it is sent only then.
        w = getattr(self.context, "required_wake_time", None)
        try:
            ringing = w is not None and w <= datetime.now() < w + timedelta(minutes=15)
        except TypeError:
            ringing = False
        if not ringing and self.wake is None and hasattr(self.client, "stop_any_ring"):
            try:                                  # an alarm we did not arm is buzzing
                await self.client.stop_any_ring()
            except Exception as exc:
                self._skip("snooze: stop vibration", exc)
            return
        stop = getattr(self.client, "stop_ringing", None)
        if ringing and callable(stop):
            try:
                await stop()
            except Exception as exc:
                self._skip("snooze: stop vibration", exc)

    async def _snooze(self, minutes, source: str = "app") -> Optional[dict]:
        now = datetime.now()
        try:
            m = int(round(float(minutes)))
        except (TypeError, ValueError):
            m = int(getattr(self.cfg.tunables, "wake_snooze_min", 9) or 9)
        m = max(self.SNOOZE_MIN_MIN, min(self.SNOOZE_MAX_MIN, m))
        until = now + timedelta(minutes=m)
        prev = self._snooze_state() or {}
        run = getattr(self, "_phone_alarm", None)
        phone_was_ringing = bool(run is not None and getattr(run, "active", False))
        ring = self._pod_ring_state()
        power = int((ring or {}).get("power") or prev.get("power")
                    or (self.wake or {}).get("vibration_power") or 0)
        if not power and self.wake is None:
            try:                                  # an alarm we did not arm: again at its strength
                power = max([int((a.get("vibration") or {}).get("powerLevel") or 0)
                             for a in self.client.ringing_alarms()] or [0])
            except Exception:
                power = 0
        # The deadline alarm due before the snooze ends (or ringing now) must not buzz through it.
        w = getattr(self.context, "required_wake_time", None)
        dl = None
        try:
            dl = w.timestamp() if w is not None else None
        except Exception:
            dl = None
        covers_deadline = dl is not None and dl <= until.timestamp() + 60
        await self._stop_bed_ringing(skip_deadline=covers_deadline)
        if covers_deadline and dl > now.timestamp() and hasattr(self.client, "cancel_wake_alarm"):
            sent_at = str(getattr(self.cycle, "_wake_alarm_sent_time", "") or "")
            ours = bool(getattr(self.cycle, "_wake_alarm_sent", False)) and (
                sent_at[11:16] == w.strftime("%H:%M"))
            try:
                await self.client.cancel_wake_alarm(dl, ours=ours)
            except Exception as exc:
                self._skip("snooze: deadline skip", exc)
        self._stop_phone_alarm("snooze")
        self._lights_off_for_snooze(until)
        count = int(prev.get("count") or getattr(self, "_snooze_count_carry", 0) or 0) + 1
        st = {"until": until.isoformat(), "minutes": m, "count": count,
              "power": power, "phone": phone_was_ringing or bool(prev.get("phone")),
              "lights": True, "since": now.isoformat(), "source": source}
        self._save_snooze(st)
        self._log(f"snooze {st['count']}: quiet until {until:%H:%M} ({source})")
        self._emit_event("wake", "info", "snoozed", f"Snoozed until {until:%H:%M}.",
                         {"until": until.isoformat(), "minutes": m, "count": st["count"],
                          "source": source})
        return st

    async def _tend_snooze(self, now: "datetime | None" = None) -> None:
        """At the end of a snooze: ring the bed again, light the room, ring the phone."""
        st = self._snooze_state()
        if not st:
            return
        now = now or datetime.now()
        try:
            until = datetime.fromisoformat(st["until"])
        except Exception:
            self._save_snooze(None)
            return
        if now < until:
            return
        self._save_snooze(None)
        self._snooze_last = {"count": st.get("count"), "ended": now.isoformat()}
        self._light_off_until = None
        self._log(f"snooze {st.get('count')} over: waking you again")
        self._emit_event("wake", "info", "snooze_over", "Snooze over: waking you again.",
                         {"count": st.get("count")})
        power = int(st.get("power") or 0)
        if power > 0 and not self._pod_ring_state():
            try:
                await self._ring_pod_now(power, f"snooze {st.get('count')} over")
            except Exception as exc:
                self._skip("snooze re-ring", exc)
        if st.get("lights", True):
            try:
                if self.hue_driver:
                    self._start_sunrise(60.0)          # quicker than the first: you've been up
                    self._hue_therapy(True)
                self._start_light_dose("snooze_over")
            except Exception as exc:
                self._skip("snooze lights", exc)
        if st.get("phone"):
            self._start_phone_alarm("snooze_over", again=True)
        self._snooze_count_carry = int(st.get("count") or 0)

    def _wake_alert_status(self) -> dict:
        """What the app needs for its Snooze / I'm awake bar."""
        st = self._snooze_state()
        ring = self._pod_ring_state()
        run = getattr(self, "_phone_alarm", None)
        w = getattr(self.context, "required_wake_time", None)
        now = datetime.now()
        at_deadline = False
        try:
            at_deadline = (w is not None and w <= now < w + timedelta(minutes=15)
                           and self._session_running())
        except TypeError:
            at_deadline = False
        # The bed buzzing for an alarm this controller did not arm: the Stop buttons still show.
        try:
            off = self._wake_off_now(now)
            foreign = (self.wake is None and not self.away
                       and not (off and off.get("quiet"))
                       and bool(getattr(self.client, "ringing_alarms", lambda: [])()))
        except Exception:
            foreign = False
        ringing = bool((ring and not ring.get("test")) or (run is not None and run.active)
                       or at_deadline or foreign)
        return {"bed": self._bed_alarm_status(now),
                "ringing": ringing and not self._snoozing(now),
                "snoozed_until": st.get("until") if st and self._snoozing(now) else None,
                "snooze_count": int((st or {}).get("count")
                                    or getattr(self, "_snooze_count_carry", 0) or 0),
                "snooze_min": int(getattr(self.cfg.tunables, "wake_snooze_min", 9) or 9)}

    def _pod_ring_state(self) -> Optional[dict]:
        if hasattr(self, "_pod_ring_cache"):
            return self._pod_ring_cache
        st = None
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         (self.POD_RING_KV_KEY,)).fetchone()
            st = json.loads(row[0]) if row and row[0] else None
        except Exception:
            st = None
        self._pod_ring_cache = st or None
        return self._pod_ring_cache

    def _save_pod_ring_state(self, st: Optional[dict]) -> None:
        self._pod_ring_cache = st
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.POD_RING_KV_KEY, json.dumps(st) if st else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("pod ring state", exc)

    async def _ring_pod_now(self, power: int, why: str, min_hold_min: float = None,
                            deadline_unix: Optional[float] = None, test: bool = False) -> bool:
        """Move the Pod alarm to ring now. Returns whether the ring was set.

        ``deadline_unix``: the real alarm time; the original alarm is back in place a minute
        before it, so the deadline still rings as the backstop. ``test``: a wake test never
        skips the next real ring when the alarm is restored."""
        if self.dry_run or not hasattr(self.client, "ring_now") or self._pod_ring_state():
            return False
        if getattr(self, "_alarm_write_denied", False):
            return False
        hold = float(min_hold_min if min_hold_min is not None else self.POD_RING_MIN_HOLD_MIN)
        try:
            res = await self.client.ring_now(int(power))
        except Exception as exc:
            # The PUT may have reached the Pod even though the reply failed: keep the original
            # alarm on record, so the restore path still puts it back.
            orig = getattr(self.client, "_ring_restore", None)
            if orig:
                self._save_pod_ring_state({
                    "fire_unix": time.time(), "fire": None, "orig": orig, "why": why,
                    "power": int(power), "min_hold_min": hold, "deadline_unix": deadline_unix,
                    "test": bool(test), "failed": True})
            self._skip("smart-wake vibration", exc, note="the alarm at the deadline still rings")
            return False
        self._save_pod_ring_state({
            "fire_unix": res.get("fire_unix"), "fire": res.get("fire"), "orig": res.get("orig"),
            "why": why, "power": int(power), "min_hold_min": hold,
            "deadline_unix": deadline_unix, "test": bool(test)})
        self._pod_ring_awake = False              # only an "I'm awake" during THIS ring counts
        self._smart_wake_last = {"fire": res.get("fire"), "why": why,
                                 "stage": getattr(self, "_wake_last_stage", None)}
        self._log(f"smart wake: Pod vibration set for {str(res.get('fire'))[11:16]} ({why})")
        self._emit_event("wake", "info", "pod_ring", "Bed vibration started (smart wake).",
                         {"fire": res.get("fire"), "why": why})
        return True

    async def _restore_pod_alarm(self, st: dict, skip_today: bool, deadline_unix=None):
        """Put the moved alarm back (``client.restore_alarm``), passing the deadline's real
        moment where the client takes it, so "skip today's ring" is judged against the actual
        deadline, not "later today" on the wall clock."""
        kwargs = {"skip_today": bool(skip_today), "orig": st.get("orig")}
        dl = deadline_unix if deadline_unix is not None else st.get("deadline_unix")
        if dl is not None:
            try:
                import inspect
                params = inspect.signature(self.client.restore_alarm).parameters
                if "deadline_unix" in params or any(
                        v.kind is inspect.Parameter.VAR_KEYWORD for v in params.values()):
                    kwargs["deadline_unix"] = float(dl)
            except (TypeError, ValueError):
                pass
        return await self.client.restore_alarm(**kwargs)

    async def _disarm_wake(self, why: str) -> None:
        """The armed wake is off (cleared, or the sleeper says they are up): the bed must not
        buzz for it. A ring in progress is put back with the deadline's ring skipped; the
        deadline alarm we wrote is disarmed (cloud: its next ring skipped; free-sleep: the
        held alarm dropped); the controller's pending alarm is forgotten. Never raises."""
        w = getattr(self.context, "required_wake_time", None)
        try:
            dl = w.timestamp() if w is not None else None
        except Exception:
            dl = None
        if self.dry_run or self.client is None:
            return
        st = self._pod_ring_state()
        if st and hasattr(self.client, "restore_alarm"):
            try:
                res = await self._restore_pod_alarm(
                    st, skip_today=not st.get("test"),
                    deadline_unix=st.get("deadline_unix") or dl)
                self._save_pod_ring_state(None)
                self._pod_ring_awake = False
                self._log(f"smart wake: ring stopped ({why}); alarm put back to "
                          f"{(res or {}).get('time')} (skip today's ring: "
                          f"{(res or {}).get('skip_next')})")
            except Exception as exc:
                # Retried by _tend_pod_ring on the next tick, as "awake": with the skip.
                self._pod_ring_awake = True
                self._skip("alarm restore", exc, note=f"{why}; retrying next tick")
        if dl is not None and hasattr(self.client, "cancel_wake_alarm"):
            sent_at = str(getattr(self.cycle, "_wake_alarm_sent_time", "") or "")
            ours = bool(getattr(self.cycle, "_wake_alarm_sent", False)) and (
                sent_at[11:16] == w.strftime("%H:%M"))
            try:
                res = await self.client.cancel_wake_alarm(dl, ours=ours)
                if (res or {}).get("cancelled"):
                    self._log(f"deadline alarm {w:%H:%M} disarmed ({why})")
            except Exception as exc:
                self._skip("deadline alarm disarm", exc)
        try:
            self.cycle.controller.pending_wake_alarm = None
            self.cycle._wake_alarm_sent = False
        except Exception:
            pass

    async def _tend_pod_ring(self, decision, frame, now) -> None:
        """Ring the Pod at the smart-wake moment; put the alarm back after it."""
        if self.dry_run or self.client is None or not hasattr(self.client, "ring_now"):
            return
        try:
            now_ts = now.timestamp()
        except Exception:
            now_ts = time.time()
        st = self._pod_ring_state()
        la = (decision.log_payload or {}).get("wake_action") if decision else None
        if not st:
            # "I'm awake" only means something while a ring is out: a flag left from a morning
            # with nothing ringing stood the NEXT night's ring down after a minute.
            self._pod_ring_awake = False
        if st:
            fire = float(st.get("fire_unix") or 0.0)
            # Out of bed = SUSTAINED absence (persisted with the ring, so a restart keeps it).
            presence = getattr(frame, "presence", None) if frame is not None else None
            if presence is False and not st.get("absent_since"):
                st["absent_since"] = now_ts
                self._save_pod_ring_state(st)
            elif presence is True and st.get("absent_since"):
                st["absent_since"] = None
                self._save_pod_ring_state(st)
            since = st.get("absent_since")
            out_of_bed = bool(since) and now_ts - float(since) >= self.POD_RING_ABSENT_S
            # Awake counts as up even in bed: "I'm awake" pressed, or the orchestrator has
            # confirmed the wake (surfacing signs). Otherwise lying awake past the hold had the
            # deadline backstop buzz a second time (2026-12-03 07:43 ring, 08:00 backstop).
            awake = (out_of_bed or bool(getattr(self, "_pod_ring_awake", False))
                     or bool(la and la.get("phase") in ("post_wake", "done")))
            held = now_ts - fire
            hold_s = 60.0 * self.POD_RING_HOLD_MIN
            min_hold_s = 60.0 * float(st.get("min_hold_min") or 1.0)
            dl = st.get("deadline_unix")
            if st.get("test"):
                hold_s = min_hold_s               # a wake test is put back after its ~2 min
            elif dl and not st.get("rerung"):
                # Back in place well before the deadline, so the deadline still rings.
                hold_s = max(60.0, min(hold_s, float(dl) - fire - self.POD_RING_RESTORE_LEAD_S))
            if (awake and held >= min_hold_s) or held >= hold_s:
                left = float(dl) - now_ts if dl else None
                if (not awake and not st.get("test") and not st.get("rerung")
                        and getattr(self.client, "moves_alarm_to_ring", True)
                        and left is not None and left < self.POD_RING_RESTORE_MIN_LEFT_S
                        and left > -60.0 * float(getattr(self.cfg.tunables,
                                                         "wake_window_close_min", 60.0))):
                    # Too late to put the original back in time for the deadline (a slow or
                    # failed tick, a restart): ring again instead, so the deadline still buzzes.
                    # The original stays on record; it is put back after this ring.
                    try:
                        res = await self.client.ring_now(int(st.get("power") or 0) or 60)
                        st.update(fire_unix=res.get("fire_unix"), fire=res.get("fire"),
                                  rerung=True)
                        self._log(f"smart wake: too close to the deadline to put the alarm "
                                  f"back; ringing again at {str(res.get('fire'))[11:16]}")
                    except Exception as exc:
                        st["rerung"] = True
                        self._skip("deadline re-ring", exc, note="putting the alarm back")
                    self._save_pod_ring_state(st)
                    return
                try:
                    # Up: the deadline's own ring today is skipped. Still asleep in bed: it is
                    # left armed, so the deadline rings again as the backstop. A wake test never
                    # skips the next real ring.
                    res = await self._restore_pod_alarm(
                        st, skip_today=bool(awake and not st.get("test")))
                    self._save_pod_ring_state(None)
                    self._pod_ring_awake = False
                    self._log(f"smart wake: alarm put back to {(res or {}).get('time')} "
                              f"(skip today's ring: {(res or {}).get('skip_next')})")
                except Exception as exc:
                    self._skip("alarm restore", exc, note="retrying next tick")
            return
        if not la or not la.get("should_wake") or la.get("phase") in ("post_wake", "done"):
            return
        key = la.get("target_time")
        if key is None or self._wake_once("ring") == key:
            return
        self._mark_wake_once("ring", key)
        power = int((self.wake or {}).get("vibration_power") or 0)
        if power <= 0:
            return                                # a warm-up-only wake (the usual-time guess)
        try:
            lead = datetime.fromisoformat(key).timestamp() - now_ts
        except Exception:
            lead = 0.0
        if lead < self.POD_RING_MIN_LEAD_S:
            return                                # the deadline alarm is about to ring anyway
        await self._ring_pod_now(power, f"{la.get('reason') or 'light sleep'}; "
                                        f"{lead / 60:.0f} min before the alarm",
                                 deadline_unix=now_ts + lead)

    def _note_autopilot_tick(self, decision) -> None:
        """Count tonight's maintenance ticks with the plan in force (auto mode, offsets set), so
        a night mostly in manual mode or with Autopilot off is not scored as its plan."""
        try:
            if decision is None or getattr(decision.state, "value", "") != "maintenance":
                return
            nd = self.cycle.night_date(datetime.now())
            plan = getattr(self, "autopilot_plan", None) or {}
            if self._autopilot_on() and plan.get("night_date") != nd:
                # A night started by presence alone ran (and counted its ticks against) the
                # previous night's plan: plan tonight now (2026-12-04 break test).
                self._apply_autopilot()
            from sleepctl.learning import autopilot
            ctl = self.cycle.controller
            autopilot.note_tick(self.repo.conn, nd, bool(
                self.mode == "auto" and ctl.autopilot_offsets),
                curve=bool(getattr(ctl, "curve_active", False)))
            if getattr(ctl, "onset_assumed", False) and ctl.sleep_onset_time is not None:
                # The curve's phases ran from this onset: the morning scoring must use it.
                autopilot.note_assumed_onset(self.repo.conn, nd, ctl.sleep_onset_time)
        except Exception as exc:
            self._skip("autopilot tick count", exc)

    #: Seconds between reads of the replay gate and the mode override (both change rarely).
    _NO_WATCH_GATE_EVERY_S = 120.0

    def _no_watch_mode_gate(self):
        """``(mode, gate)``: the mode ("auto" | "on" | "off": ``settings_kv`` ``no_watch_mode`` over
        the ``no_watch_mode`` tunable) and the replay report's verdict (``no_watch_gate``)."""
        mono = time.monotonic()
        cached = getattr(self, "_nw_cfg", None)
        if cached is not None and mono - cached[0] < self._NO_WATCH_GATE_EVERY_S:
            return cached[1], cached[2]
        mode = str(getattr(self.cfg.tunables, "no_watch_mode", "auto") or "auto")
        gate = None
        try:
            row = self.repo.conn.execute(
                "SELECT value FROM settings_kv WHERE key='no_watch_mode'").fetchone()
            if row and row[0]:
                v = json.loads(row[0])
                if v in ("auto", "on", "off"):
                    mode = v
            from sleepctl.eval import no_watch_replay
            gate = no_watch_replay.load_gate(self.repo.conn)
        except Exception as exc:
            self._skip("no-watch gate", exc)
        self._nw_cfg = (mono, mode, gate)
        return mode, gate

    def _no_watch_tick(self, now) -> None:
        """Give the controller one epoch of the bed's own live feed (movement, breathing,
        presence) per tick, with whether the bed is shared and which parts may act
        (sleepctl/controller/no_watch.py). Reads the feed only; never writes to the bed."""
        try:
            from sleepctl.controller import no_watch
            mode, gate = self._no_watch_mode_gate()
            mono = time.monotonic()
            last = getattr(self, "_nw_last_mono", None)
            ep = None
            # one epoch about a minute: a control tick every 30 s must not make 30-second epochs
            if last is None or mono - last >= 55.0:
                window = 60.0 if last is None else min(90.0, mono - last)
                live = getattr(self.client, "live", None)
                if live is not None:
                    ep = no_watch.epoch_from_live(live, now, window_s=window)
                self._nw_last_mono = mono
            shared = bool((getattr(self, "_split_out", None) or {}).get("separate"))
            self.cycle.controller.note_pod_live(ep, shared=shared,
                                                acting=no_watch.acting(mode, gate))
        except Exception as exc:
            self._skip("no-watch feed", exc)

    def _no_watch_status(self) -> dict:
        mode, gate = self._no_watch_mode_gate()
        st = self.cycle.controller.no_watch_status()
        st["mode"] = mode
        st["gate"] = ({"evaluated_at": gate.get("evaluated_at"), "nights": gate.get("nights"),
                       "onset": (gate.get("onset") or {}).get("passed"),
                       "awake": (gate.get("awake") or {}).get("passed"),
                       "why": (gate.get("onset") or {}).get("why")} if gate else None)
        return st

    def _curve_status(self) -> dict:
        ctl = self.cycle.controller
        onset = ctl.sleep_onset_time if getattr(ctl, "onset_assumed", False) else None
        return {"active": bool(getattr(ctl, "curve_active", False)),
                "onset_assumed": onset.isoformat(timespec="minutes") if onset else None,
                "latency_min": getattr(ctl, "assumed_onset_latency_min", None)}

    def _autopilot_status(self) -> dict:
        p = getattr(self, "autopilot_plan", None) or {}
        return {"enabled": self._autopilot_on(), "tonight": p.get("offsets"),
                "best": p.get("best"), "explore_phase": p.get("explore_phase"),
                "why": p.get("why"), "nights": p.get("nights"), "night_date": p.get("night_date"),
                "leads_min": getattr(self.cycle.controller, "autopilot_leads", None),
                "neutral_f": round(float(self.cycle.controller.thermal.profile.neutral_f), 1),
                "phase_offset_f": getattr(self.cycle.controller.thermal, "phase_offset_f", None)}

    def _smart_wake_status(self) -> dict:
        st = self._pod_ring_state() or {}
        return {"vibration": not getattr(self, "_alarm_write_denied", False),
                "ringing_since": st.get("fire"),
                "room_lights": bool(self.hue_driver and self.hue_driver.targets),
                "lamp": bool(getattr(self, "plug_driver", None)
                             or (self.hue_driver and self.hue_driver.therapy_ids)),
                "last": getattr(self, "_smart_wake_last", None)}

    def _start_sunrise(self, duration_s: float) -> None:
        """Run the Hue sunrise off the control loop (two bridge requests, ~0.5 s apart); fall
        back to full light if the sunrise request fails."""
        drv = self.hue_driver
        if drv is None:
            return

        def _run():
            try:
                if not drv.sunrise(duration_s):
                    drv.set_level(1.0)
            except Exception as exc:
                self._log(f"hue sunrise skipped: {exc}")
                try:
                    drv.set_level(1.0)
                except Exception:
                    pass
            finally:
                drv.release()
        threading.Thread(target=_run, name="hue-sunrise", daemon=True).start()
        self._log(f"room lights: sunrise over {duration_s / 60:.0f} min")

    async def _wake_test(self, power=None, vibration: bool = True, lamp_on: bool = True,
                         hue: bool = True) -> None:
        """The wake sequence now: bed vibration (RISE), the room's sunrise, the therapy lamp --
        each can be left out (the room-lights test runs the sunrise alone)."""
        rang = False
        if vibration:
            p = int(power or (self.wake or {}).get("vibration_power") or 60)
            rang = await self._ring_pod_now(p, "wake test", min_hold_min=2.0, test=True)
        lit = False
        if hue and self.hue_driver:
            # The same sunrise as a real wake, shortened to 3 minutes so it can be watched.
            self._start_sunrise(180.0)
            lit = True
        lamp = self._start_light_dose("wake test", minutes=5, manual=True) if lamp_on else False
        self._log(f"wake test: vibration {'set' if rang else 'NOT set'}, room lights "
                  f"{'on' if lit else 'not configured'}, lamp {'on' if lamp else 'not configured'}")
        self._emit_event("wake", "info", "wake_test", "Wake test run.",
                         {"vibration": rang, "hue": lit, "lamp": lamp})

    def _drive_dawn(self, decision) -> None:
        plug = getattr(self, "plug_driver", None)
        if not self.hue_driver and not plug:
            return
        la = (decision.log_payload or {}).get("wake_action") if decision else None
        # The SAME wake decision drives both transports, so a Hue lamp and a generic Wi-Fi plug
        # can never disagree about whether it is time to get up. A dose started by "I'm awake"
        # (or by hand) holds the lamp on alongside it.
        should = bool(la.get("should_wake")) if la else False
        warm_up_only = getattr(self, "_warm_up_only", None)
        if should and warm_up_only is not None and warm_up_only():
            should = False          # the usual-time guess: the bed warms, the room stays dark
        # "Light off" by hand wins over the orchestrator for the rest of this wake: it keeps
        # should_wake true through its ~20-minute post-wake dose, so the next control tick
        # switched the lamp straight back on.
        if should and getattr(self, "_light_off_until", None) is not None:
            if datetime.now() < self._light_off_until:
                should = False
            else:
                self._light_off_until = None
        dose = bool(getattr(self, "_light_dose_active", lambda: False)())
        try:
            if self.hue_driver:
                key = (la or {}).get("target_time")
                if la is None:
                    # Outside the wake window: only a sunrise WE started and that never reached
                    # a wake (alarm cleared) is turned off; lights the user put on are theirs.
                    self.hue_driver.set_level(0.0)
                    self._hue_therapy(dose)
                elif should and self._wake_once("hue") != key:
                    # The wake moment: the room's sunrise -- the dimmest warm light, fading to
                    # full daylight over wake_sunrise_min (the bridge runs the fade) -- once,
                    # then left on until you turn the lights off.
                    self._mark_wake_once("hue", key)
                    self._release_path_light()      # the sunrise owns the bulbs now
                    self._start_sunrise(60.0 * float(
                        getattr(self.cfg.tunables, "wake_sunrise_min", 10.0) or 10.0))
                    self._hue_therapy(True)
                else:
                    # Before the wake the room lights stay as they are (no light before the
                    # wake moment), and after it they are the user's.
                    self._hue_therapy(should or dose)
        except Exception as exc:
            self._log(f"hue drive skipped: {exc}")
        try:
            if plug:
                plug.set_therapy(should or dose)
        except Exception as exc:
            self._log(f"wake plug drive skipped: {exc}")

    # ------------------------------------------------ room lights in the evening and at night
    #: The wind-down fade (bridge-run) and how long a path light may stay on.
    WIND_DOWN_FADE_S = 900.0
    PATH_LIGHT_MAX_MIN = 20.0
    PATH_LIGHT_ABSENT_TICKS = 2
    PATH_LIGHT_BACK_S = 60.0

    def _hue_evening(self, decision, frame, now) -> None:
        drv = self.hue_driver
        if drv is None or not getattr(drv, "targets", None) or decision is None:
            return
        flags = getattr(self, "_hue_flags", None) or {}
        try:
            if flags.get("wind_down", True):
                self._maybe_wind_down(decision, now)
            # A lit path light is always tended to its end, even if the switch was just turned
            # off, so it is never left on in the night.
            if flags.get("path_light", True) or self._path_state() or getattr(
                    self, "_path_busy", False):
                self._tend_path_light(decision, frame, now,
                                      enabled=bool(flags.get("path_light", True)))
        except Exception as exc:
            self._log(f"evening lights skipped: {exc}")

    def _biosignal_tick(self, frame, now) -> None:
        """The new biosignals into the night (learning.biosignals, docs/BIOSIGNALS.md):

        * breathing from wrist motion (else the phone's sonar) becomes the frame's breathing rate
          when nothing else gives one -- the onset and stage logic read it;
        * body movement from the phone's sonar echo goes to the stager (never to the frame)
          while no worn wrist band is sending movement counts (``_sonar_movement_tick``);
        * every 5 min in a session, breathing pauses (wrist / sonar / the snore->silence->gasp
          sound) and position changes go to the night-event log, where a pause before an
          awakening marks it "breathing" (not the bed) for the controller and the learners;
        * 5 min after the session ends, the stand test on the getting-up the Watch saw."""
        from sleepctl.learning import biosignals
        mono = time.monotonic()
        try:
            if frame is not None and getattr(frame, "respiratory_rate", None) is None:
                last = getattr(self, "_breath_cache", None)
                if last is None or mono - last[0] >= 60:
                    self._breath_cache = (mono, biosignals.recent_breathing(self.repo.conn))
                rb = self._breath_cache[1]
                if rb and rb.get("rate_bpm"):
                    frame.respiratory_rate = float(rb["rate_bpm"])
            # breathing regularity -> the live stage (controller.stage_evidence)
            cached = getattr(self, "_breath_cache", None)
            if cached is None or mono - cached[0] >= 60:
                self._breath_cache = (mono, biosignals.recent_breathing(self.repo.conn))
            self.cycle.controller.note_breathing(self._breath_cache[1])
        except Exception as exc:
            self._skip("wrist breathing", exc)
        self._sonar_movement_tick(mono)
        try:
            if self._session_running() and mono - getattr(self, "_derived_ev_mono", 0.0) >= 300:
                self._derived_ev_mono = mono
                hi = now.timestamp()
                from sleepctl.learning import night_events
                after = max(getattr(self, "_derived_ev_hi", 0.0), hi - 900)
                evs = biosignals.derived_events(self.repo.conn, hi - 900, hi - 60,
                                                emit_after=after)
                self._derived_ev_hi = hi - 60
                if evs:
                    night_events.record(self.repo.conn, evs, source="derived")
        except Exception as exc:
            self._skip("derived night events", exc)
        try:
            around = getattr(self, "_stand_test_around", None)
            if around is not None and now.timestamp() - around >= 300:
                self._stand_test_around = None
                st = biosignals.auto_stand_test(self.repo.conn, around)
                if st:
                    s = st["stand"]
                    self._log(f"stand test: heart rate {s['hr_lying']:.0f} -> {s['hr_peak']:.0f} "
                              f"on getting up (+{s['rise_bpm']:.0f})")
        except Exception as exc:
            self._skip("stand test", exc)

    #: Seconds between looks at the phone's sonar movement (the phone uploads once a minute).
    _SONAR_MOVEMENT_EVERY_S = 30.0

    def _sonar_movement_tick(self, mono: float) -> None:
        """The nightstand phone's sonar as a MOVEMENT input for staging, on a night the wrist is
        not measuring it (learning.biosignals.recent_sonar_movement, signals.sonar_motion).

        Handed to the controller (``note_sonar_movement``) and the stage feature log only
        while NO worn wrist band is sending movement counts (``bridge.wrist_movement_live``:
        the Watch not streaming, or saying it is off the wrist); otherwise, and on any failure,
        None -- the staging chain exactly as it runs without it. It is a labelled
        ("phone_sonar"), low-confidence reading that can doubt or allow DEEP. It is never
        written to ``frame.movement`` or the actigraphy history, so it cannot call anyone
        awake, end or pause a night, or feed bed-exit."""
        mv = None
        try:
            if not bridge.wrist_movement_live(self.repo.conn):
                last = getattr(self, "_sonar_mv_cache", None)
                if last is None or mono - last[0] >= self._SONAR_MOVEMENT_EVERY_S:
                    from sleepctl.learning import biosignals
                    cached = getattr(self, "_breath_cache", None)
                    last = self._sonar_mv_cache = (mono, biosignals.recent_sonar_movement(
                        self.repo.conn, breathing=cached[1] if cached else None))
                mv = last[1]
        except Exception as exc:
            mv = None
            self._skip("sonar movement", exc)
        self._sonar_movement = mv
        try:
            note = getattr(self.cycle.controller, "note_sonar_movement", None)
            if note is not None:
                note(mv)
        except Exception as exc:
            self._skip("sonar movement", exc)

    def _epoch_logger(self):
        lg = getattr(self, "_stage_epoch_logger", None)
        if lg is None:
            from sleepctl.ml.personal_stager import EpochLogger
            lg = self._stage_epoch_logger = EpochLogger()
        return lg

    def _stage_log_before(self, frame, now) -> None:
        """Everything the stager can use that is not on the frame (Pod trends as they arrived,
        wrist counts / posture, phone loudness, Apple Health spot readings, room, body clock,
        the day's context) onto ``frame.stage_ctx`` for ml.personal_stager. Fail-soft: the
        controller runs exactly as before without it."""
        if frame is None or not (self._session_running() or getattr(frame, "presence", None)):
            return
        try:
            cached = getattr(self, "_breath_cache", None)
            self._epoch_logger().before_decide(
                self.repo.conn, frame, now, client=self.client, context=self.context,
                breathing=cached[1] if cached else None,
                night_events=getattr(self.cycle.controller, "_night_events", None),
                sonar_movement=getattr(self, "_sonar_movement", None))
        except Exception as exc:
            self._skip("stage feature context", exc)

    def _stage_log_after(self, frame, now) -> None:
        """One ``stage_features`` row per 30-s epoch of a session: the exact vector the live
        estimator saw, each source's answer and the stage the controller used (train/serve
        parity for the personal stager and the morning replay). Never raises."""
        try:
            if frame is None or not self._session_running():
                return
            nd = getattr(self.cycle, "_session_night", None) or self.cycle.night_date(now)
            self._epoch_logger().after_decide(self.repo.conn, frame, now, night_date=nd,
                                              controller=self.cycle.controller, cfg=self.cfg)
        except Exception as exc:
            self._skip("stage feature log", exc)

    def _log_new_awakenings(self, frame) -> None:
        """Each awakening the controller saw (with its cause) goes to the event log, so the
        morning "why" card (learning.morning) can read it after the session is reset."""
        try:
            wc = getattr(self.cycle.controller, "wake_causes", None) or []
            last = getattr(self, "_wake_cause_last_ts", None)
            for w in wc:
                ts = str(w.get("ts") or "")
                if not ts or (last is not None and ts <= last):
                    continue
                bed = getattr(frame, "bed_temp_f", None) if frame is not None else None
                self._emit_event("sleep", "info", "awakening",
                                 f"awakening ({w.get('cause') or 'unexplained'})",
                                 {"at": ts, "cause": w.get("cause") or "unexplained",
                                  "bed_f": round(float(bed), 1) if isinstance(bed, (int, float)) else None,
                                  "target_f": getattr(self.cycle.controller, "_last_target_f", None)})
                last = ts
            self._wake_cause_last_ts = last
        except Exception as exc:
            self._skip("awakening log", exc)

    def _bedtime_lights_out(self) -> None:
        """"Going to sleep": fade the room lights off over a minute, and switch the wake lamp
        off (a plug left on from the evening). Hue setting ``lights_out`` (default on)."""
        if not (getattr(self, "_hue_flags", None) or {}).get("lights_out", True):
            return
        drv = self.hue_driver
        if drv is not None and drv.targets:
            self._hue_async(lambda: drv.lights_out(60.0), "lights-out")
            self._log("bedtime: room lights fading off")
        plug = getattr(self, "plug_driver", None)
        if plug is not None and hasattr(plug, "off"):
            self._hue_async(plug.off, "wake-lamp-off")

    def _hue_async(self, fn, what: str) -> None:
        def _run():
            try:
                fn()
            except Exception as exc:
                self._log(f"{what} skipped: {exc}")
        threading.Thread(target=_run, name=f"hue-{what}", daemon=True).start()

    def _tonight_wake_hhmm(self, now) -> Optional[str]:
        w = (self.wake or {}).get("wake_time")
        if w:
            s = str(w)
            return s[11:16] if "T" in s else s[:5]
        usual = None
        try:
            from sleepctl.learning.habitual_wake import usual_wake
            morning = (now + timedelta(days=1)).date() if now.hour >= 12 else now.date()
            usual = usual_wake(self.repo.conn, morning, now)
        except Exception:
            usual = None
        # an early meeting tomorrow moves tonight's wind-down with it
        try:
            from app import services as _svc
            cal = _svc.calendar_morning(self.repo, now, usual_wake=usual)
            if cal and cal.get("earlier_than_usual"):
                return cal["suggested_wake"]
        except Exception:
            pass
        return usual

    def _maybe_wind_down(self, decision, now) -> None:
        """An hour before tonight's in-bed time (from the sleep audit: the alarm, your need, the
        debt and how long you take to fall asleep), fade the room lights that are on to warm and
        dim. Once per evening; lights that are off stay off."""
        if not (now.hour >= 17 or now.hour < 2):
            return
        if decision.state not in (ControllerState.IDLE, ControllerState.CALIBRATION,
                                  ControllerState.INDUCTION):
            return
        evening = (now - timedelta(hours=2 if now.hour < 2 else 0)).date().isoformat()
        if self._wake_once("wind_down") == evening:
            return
        plan = getattr(self, "_wind_plan", None)
        if plan is None or plan[0] != evening or (now - plan[1]).total_seconds() > 1800:
            from sleepctl.learning import schedule_audit
            hhmm = self._tonight_wake_hhmm(now)
            lat = None
            try:
                from sleepctl.controller.sleep_plan import median_onset_latency
                lat = median_onset_latency(self._watch_nights(14))
            except Exception:
                pass
            t = (schedule_audit.audit(self.repo.conn, wake_time=hhmm,
                                      latency_fallback_min=lat) or {}).get(
                "tonight") if hhmm else None
            at = None
            if t and t.get("lights_down_by"):
                hh, mm = (int(x) for x in t["lights_down_by"].split(":"))
                base = datetime.fromisoformat(evening)
                at = base.replace(hour=hh, minute=mm) + (timedelta(days=1) if hh < 12 else
                                                          timedelta(0))
            plan = (evening, now, at)
            self._wind_plan = plan
        at = plan[2]
        if at is None or not (at <= now <= at + timedelta(hours=3)):
            return
        # Not home yet: wait (it fires when you are back, within the window), and just after
        # arriving give the lights a few minutes to be switched on.
        try:
            from app import services as _svc
            if _svc.presence_state(self.repo).get("at_home") is False:
                return
        except Exception:
            pass
        nb = getattr(self, "_wind_down_not_before", None)
        if nb is not None and now < nb:
            return
        self._mark_wake_once("wind_down", evening)
        drv = self.hue_driver
        self._hue_async(lambda: drv.wind_down(self.WIND_DOWN_FADE_S), "wind-down")
        self._log(f"room lights: evening wind-down (warm, dim) from {at:%H:%M}")
        self._emit_event("lights", "info", "wind_down", "Room lights dimmed for bedtime.",
                         {"at": at.isoformat(timespec="minutes")})

    PATH_KV_KEY = "path_light_state"

    def _path_state(self) -> Optional[dict]:
        """The bulbs the path light lit and when ({"lights", "on_at"}), kept in settings_kv so
        a restart or a Hue driver rebuild still turns them off."""
        if hasattr(self, "_path_cache"):
            return self._path_cache
        st = None
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         (self.PATH_KV_KEY,)).fetchone()
            st = json.loads(row[0]) if row and row[0] else None
        except Exception:
            st = None
        self._path_cache = st or None
        return self._path_cache

    def _save_path_state(self, st: Optional[dict]) -> None:
        self._path_cache = st or None
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.PATH_KV_KEY, json.dumps(st) if st else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("path light state", exc)

    #: settings_kv: this trip out of bed already had its path light (timed out, or the room was
    #: lit): kept across a restart, which used to relight the path on the same trip.
    PATH_DONE_KV_KEY = "path_light_done"

    def _path_is_done(self) -> bool:
        v = getattr(self, "_path_done", None)
        if v is None:
            try:
                row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                             (self.PATH_DONE_KV_KEY,)).fetchone()
                v = bool(row and row[0] == "1")
            except Exception:
                v = False
            self._path_done = v
        return bool(v)

    def _set_path_done(self, done: bool) -> None:
        self._path_done = bool(done)
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.PATH_DONE_KV_KEY, "1" if done else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("path light state", exc)

    def _release_path_light(self) -> None:
        """The wake sunrise takes the bulbs over: stop owning them without switching off."""
        if self._path_state():
            self._save_path_state(None)
            self._path_back_since = None

    def _tend_path_light(self, decision, frame, now, enabled: bool = True) -> None:
        """Out of bed in the night (after falling asleep, two absent readings in a row): the
        dimmest warm light on the room's dimmable bulbs, only if they are all off. Off a minute
        after you are back in bed, or after PATH_LIGHT_MAX_MIN -- and then not again until you
        have been back in bed. Bulbs you brightened yourself are left alone."""
        drv = self.hue_driver
        presence = getattr(frame, "presence", None) if frame is not None else None
        # A switch-on running off the loop: record what it lit (on this thread: the database
        # is not shared with the worker), then carry on.
        self._take_path_result()
        if getattr(self, "_path_busy", False):
            return
        if presence is True and self._path_is_done():
            self._set_path_done(False)          # back in bed: the next trip may light again
        owned = self._path_state()
        if owned:
            try:
                on_at = datetime.fromisoformat(str(owned.get("on_at")))
            except Exception:
                on_at = now - timedelta(hours=1)
            on_for = (now - on_at).total_seconds() / 60.0
            if presence is True:
                self._path_back_since = getattr(self, "_path_back_since", None) or now
            else:
                self._path_back_since = None
            back = (self._path_back_since is not None and
                    (now - self._path_back_since).total_seconds() >= self.PATH_LIGHT_BACK_S)
            if back or not enabled or on_for >= self.PATH_LIGHT_MAX_MIN or on_for < -5:
                lights = list(owned.get("lights") or [])
                self._save_path_state(None)
                self._path_back_since = None
                if not back:
                    self._set_path_done(True)   # timed out: no relighting on this trip
                self._hue_async(lambda: drv.path_off(lights), "path light off")
                self._log(f"path light off ({'back in bed' if back else 'timed out' if enabled else 'switched off'})")
            return
        in_night = (bool(getattr(self, "_saw_sleep", False)) and decision.state in (
            ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY))
        if (not enabled or not in_night or presence is not False
                or self._path_is_done()):
            self._path_absent = 0
            return
        self._path_absent = int(getattr(self, "_path_absent", 0)) + 1
        if self._path_absent < self.PATH_LIGHT_ABSENT_TICKS:
            return
        self._path_absent = 0
        self._path_busy = True

        def _on():
            lit = []
            try:
                lit = drv.path_on()
            finally:
                self._path_result = (lit, now)
        self._hue_async(_on, "path light")
        self._take_path_result()                # already back when the call ran inline

    def _take_path_result(self) -> None:
        res = getattr(self, "_path_result", None)
        if res is None:
            return
        self._path_result = None
        self._path_busy = False
        lit, at = res
        if lit:
            self._save_path_state({"lights": lit, "on_at": at.isoformat()})
            self._log(f"path light on (out of bed): {len(lit)} bulb(s)")
            self._emit_event("lights", "info", "path_light", "Path light on.",
                             {"bulbs": len(lit)})
        else:
            self._set_path_done(True)           # room already lit or bridge down: not again

    def _capture_wake(self, decision, frame, now) -> None:
        """Record how the user was woken (stage, how early, forced) for the grogginess learner."""
        if decision is None or frame is None:
            return
        la = (decision.log_payload or {}).get("wake_action")
        if not la:
            return
        st = frame.stage.value if getattr(frame, "stage", None) else None
        if getattr(frame, "stage_weak", False):
            st = None        # a prior / nowcast guess is not what the sleeper was woken from
        if st and st.lower() not in ("awake", "unknown"):
            self._wake_last_stage = st

        # Push the wake to the phone the moment the orchestrator commits to it, alongside the
        # bed's vibration (_tend_pod_ring) and the lights. Best-effort and idempotent per night:
        # a push failure must never disturb the control loop that owns the ramp itself.
        if la.get("should_wake") and not self._warm_up_only():
            mins_early = None
            dl = la.get("target_time")
            if dl:
                try:
                    mins_early = max(0.0, (datetime.fromisoformat(dl)
                                           - now).total_seconds() / 60.0)
                except Exception:
                    pass
            try:
                from app import services as _svc
                res = _svc.deliver_wake_push(
                    self.repo, stage=(self._wake_last_stage or st),
                    minutes_early=mins_early,
                    night_date=self.cycle.night_date(now), now=now)
                if res.get("sent"):
                    self._emit_event("wake", "info", "wake_push_sent",
                                     "Wake pushed to your phone.", res)
            except Exception as exc:
                self._skip("wake push", exc)
            # ...and ring it, until "I'm awake": the push above is a single buzz.
            self._start_phone_alarm("smart_wake", stage=(self._wake_last_stage or st),
                                    minutes_early=mins_early)
        # Capture at confirmation — first "post_wake" (light dose held) or "done" — not after the
        # post-wake hold, so minutes_early/forced reflect the real wake instant.
        if la.get("phase") in ("post_wake", "done") and self._pending_wake is None:
            mins_early, forced = None, False
            dl = la.get("target_time")
            if dl:
                try:
                    deadline = datetime.fromisoformat(dl)
                    mins_early = max(0.0, (deadline - now).total_seconds() / 60.0)
                    forced = now >= deadline
                except Exception:
                    pass
            if (self._wake_last_stage or "").lower() == "deep":
                forced = True
            self._pending_wake = {
                "woke_from_stage": self._wake_last_stage,
                "minutes_early": round(mins_early, 1) if mins_early is not None else None,
                "window_min": (self.wake or {}).get("window_min"),
                "forced": forced, "p_wake": la.get("p_wake"),
                "wake_thermal_f": self._wake_thermal_f,
                # Your bedtime curve ran instead of the onset explorer's warm opener: not a
                # sample of its arms (onset_records skips a night without them).
                **({"onset_warm_f": None, "onset_cold_settle_f": None, "warm_pulse_on": None}
                   if bool(getattr(self.cfg.tunables, "bedtime_curve_enabled", False)) else
                   {"onset_warm_f": getattr(self, "_onset_warm_f", None),
                    "onset_cold_settle_f": getattr(self, "_onset_cold_settle_f", None),
                    "warm_pulse_on": getattr(self, "_warm_pulse_on", None)}),
                "night_type": getattr(self.context, "night_type", None)}

    def _flush_wake_log(self) -> None:
        if not self._pending_wake:
            return
        try:
            nights = self.repo.recent_nights(1)
            date = nights[-1].date if nights else datetime.now().date().isoformat()
            bridge.write_wake_log(self.repo.conn, {"date": date, **self._pending_wake})
        except Exception as exc:
            self._skip("wake log", exc)
        finally:
            self._pending_wake, self._wake_last_stage = None, None

    async def _heal_away(self) -> None:
        """Keep away mode OFF unless the *user* commanded it. Away idles the pod to
        target 0 and blinds side resolution; Eight Sleep's own app/Autopilot can turn
        it on out from under us. Throttled to one authoritative read every ~5 min.
        No-op in dry-run and for clients without away introspection (e.g. simulator)."""
        if self.dry_run or self.away:
            return  # user-commanded away is honored; dry-run never writes
        # Outside a session the bed is the user's (idle_pod_writes=False): Away set in the
        # Eight Sleep app while travelling is theirs to keep.
        if not self._session_running():
            return
        if not hasattr(self.client, "is_away"):
            return
        mono = asyncio.get_event_loop().time()
        if mono - getattr(self, "_away_heal_mono", 0.0) < 300.0:
            return
        self._away_heal_mono = mono
        try:
            if await self.client.is_away():
                await self.client.set_away_mode(False)
                if hasattr(self.client, "turn_on_side"):
                    await self.client.turn_on_side()
                self._log("away mode was ON without a user command -> cleared (pod re-enabled).")
                self._emit_event("device", "warn", "away_auto_cleared",
                                 "away mode was enabled externally; auto-cleared", {})
        except Exception as exc:  # never let self-heal wedge the loop
            self._log(f"away self-heal skipped: {exc!r}")

    # ------------------------------------------------------------------ cycles
    async def control_tick(self) -> None:
        await self._apply_commands()
        self._apply_sleep_side()                 # before the read: whose side it describes
        self._auto_limiting = False              # set again below if Auto is held back now
        await self._heal_away()
        # Comfort calibration owns the bed while active: hold the current step and publish state,
        # bypassing the normal control decision (you're rating settled temperatures).
        if getattr(self, "comfort", None) is not None and not self.comfort.done:
            await self._comfort_set_level()
            await self.client.update()
            frame = self._read_frame()
            self._record_thermal(frame, self.client.now())
            bridge.write_runtime_state(self.repo.conn, self._snapshot(self._last_decision, frame))
            return
        self._refresh_hue()
        await self.client.update()
        frame = self._read_frame()
        if getattr(frame, "heart_rate", None) is not None:
            self._last_hr_mono = time.monotonic()      # from ANY source (watch, band, Pod)
        now = self.client.now()
        self._record_thermal(frame, now)
        await self._check_delivery(frame)
        await self._defend_app_hold(frame)
        await self._tend_off_owed()
        await self._tend_prep(now)
        await self._tend_after_getting_up(now)
        await self._split_tick()
        await self._watch_sync_backfill()
        await self._eight_backfill()
        self._note_eight_session_gap()
        self._watch_level_dips(frame, now)
        self._handle_pod_gestures()
        self._log_sensor_inventory()
        # Bedroom temperature from the Pod's settled water: recorded on tonight's context (the
        # learners' ambient covariate), never fed to the control law.
        if getattr(frame, "room_temp_est_f", None) is not None:
            self.context.room_temp_est_f = round(float(frame.room_temp_est_f), 1)
        self._refresh_precomp(now)
        self._refresh_room(frame, now)
        self._refresh_hand_history(now)
        self._apply_thermal_strategy(frame, now)
        self._refresh_shift_plan()
        decision = None
        if self.power_on and not self.paused and not self.away:
            # A session that is running without steering targets (bed entry on wearable
            # evidence, or a restart) gets them here rather than never.
            if (getattr(self.cycle.controller.sm.state, "value", "idle") != "idle"
                    and getattr(self.cycle.controller, "night_targets", None) is None):
                self._ensure_night_targets("mid-session")
            # The ledger must know when the bed is not following the controller (manual mode).
            # (Simple mode too: its maneuvers never reach the bed, so none is logged as acted
            # or as a control.)
            self.cycle.controller.actuation_suspended = ((self.mode != "auto")
                                                         or bool(self.dry_run) or self._simple())
            self._bedtime_settings()
            self._biosignal_tick(frame, now)
            try:
                # The nightstand phone's last few minutes (pickups, sounds): docs/NIGHT_SENSORS.md
                from sleepctl.learning import night_events
                self.cycle.controller.note_night_events(
                    night_events.recent(self.repo.conn, minutes=10))
            except Exception as exc:
                self._skip("night events", exc)
            self._no_watch_tick(now)
            try:    # a tap / gesture / dial turn: the live label is awake for its window
                from sleepctl.learning.wake_truth import latest_awake_marker
                marked = latest_awake_marker(self.repo.conn, datetime.now())
                if marked is not None:
                    self.cycle.controller.note_marker(now - (datetime.now() - marked))
            except Exception as exc:
                self._skip("awake marker", exc)
            self._stage_log_before(frame, now)
            decision = self.cycle.decide(frame, self.context, now)
            self._save_session_bounds()
            if self._session_running():
                self._last_session_seen_at = now
            # the thermal strategy's offset rides on the command (the controller keeps its own)
            decision = self._limit_decision(self._strategy_actuate(decision, now))
            # shadow only: computes and logs what a bed-surface loop would command
            self._surface_shadow_tick(frame, decision, now)
            self._log_new_awakenings(frame)
            self._maybe_replan_nap()
            self._maybe_log_onset()
            if self.mode == "manual" and self.manual_target_f is not None:
                await self._set_manual_level()
                # A manual level needs the same protection as an automatic one: 2026-12-01 the
                # bed sat in manual mode all night and Eight Sleep's Hot Flash mode walked it to
                # -100 six times between the 30-min keepalives, unchallenged.
                if self._session_running():
                    await self._guard_pod(frame, now)
            elif self.mode == "auto":
                if self._session_running():
                    self._lift_bed_rest("a session started")
                idle_writes = bool(getattr(self.cfg.tunables, "idle_pod_writes", False))
                if self._pre_bed_window(now) and not idle_writes:
                    try:
                        await self._hold_pre_bed_level(frame, now)
                    except Exception as exc:
                        self._skip("pre-bed hold", exc)
                elif self._session_running() or idle_writes:
                    # The guard looks FIRST, every tick: a person's change on the bed must be seen
                    # (and held) before the controller writes. Writing first re-sent our level
                    # over it whenever the water lagged the target (induction, any big step),
                    # and the change was lost unnoticed (2026-12-04 break test: set -10 during
                    # induction, three writes of -37, no hold). It also notices the schedule
                    # ignoring our own re-writes (2026-09-20).
                    reasserted = await self._guard_pod(frame, now)
                    level = self.cycle.pending_level(decision, frame, now)
                    if (level is not None and not reasserted
                            and not self._user_override_active(now)):
                        try:
                            await self._set_level(level)
                        except Exception as exc:
                            # pending_level marked it sent: forget that, so the next tick
                            # retries -- a failed write within the drift tolerance was never
                            # delivered (2026-12-04 break test: -54 never reached the bed), and
                            # the rest of this tick (logging, close-out) still runs.
                            self.cycle._last_action_level = None
                            self._skip("level write", exc, note="retrying next tick")
                elif getattr(self, "_last_commanded_level", None) is None:
                    await self._guard_pod(frame, now)     # first look: adopt a manual level
                # Outside a session the bed is the user's (and the app's) by day: nothing is
                # written, nothing is guarded. 2026-09-19 the daemon wrote ~70F all day, two
                # hundred times, and the conflict check spent the day DEGRADED over it.
                alarm = self.cycle.pending_alarm()
                # Not while a smart-wake ring has the alarm moved: the restore puts the original
                # back first, and the changed time is written on the next tick.
                if alarm is not None and not self.dry_run and not self._pod_ring_state():
                    # Confirm-on-success: if this raises (cloud 5xx, token refresh, or the Pod
                    # having no alarm slot), the spec stays pending and the next tick retries it,
                    # rather than the night silently losing its only wake mechanism.
                    #
                    # Contained, too. Unhandled, the failure propagated to the tick handler, which
                    # HOLDS the whole control loop for that tick -- so a missing alarm slot didn't
                    # just cost the alarm, it stopped thermal steering on every tick through the
                    # wake window. The alarm is a backstop for the in-loop escalation ladder;
                    # losing it must never take maintenance down with it.
                    try:
                        await self.client.set_wake_alarm(alarm)
                        self._save_slot_before()
                        self.cycle.mark_alarm_sent()
                        if self._alarm_write_denied:
                            self._save_alarm_write_denied(False)   # the Pod accepts writes again
                        self._alarm_write_denied = False
                    except Exception as exc:
                        # 402/403 is a SERVER-side refusal (Eight Sleep gating the alarm behind a
                        # subscription). No client can work around that, so retrying it every tick
                        # is pointless noise -- record it once, loudly, and stand down. The thermal
                        # wake ramp and the Hue sunrise are driven by us through the ordinary
                        # setpoint/light paths and keep working, so the wake degrades to
                        # light + warmth rather than disappearing. That is worth PAGING about:
                        # for a user who needs silence, vibration was the only tactile cue.
                        msg = str(exc)
                        permanent = "402" in msg or "403" in msg
                        if permanent and not getattr(self, "_alarm_write_denied", False):
                            self._alarm_write_denied = True
                            self._save_alarm_write_denied(True, msg)
                            self.cycle.mark_alarm_sent()   # stop re-offering a refused write
                            self._emit_event(
                                "alert", "warn", "alarm_write_denied",
                                "The Pod refused the alarm write. Vibration is unavailable until "
                                "it accepts one again; waking via the thermal ramp + lights only.",
                                {"error": msg[:300]})
                        self._skip("wake alarm programming", exc,
                                   note=("server refused (subscription) — falling back to thermal "
                                         "+ light wake" if permanent else
                                         "retrying next tick; if this says 'no alarm slot', "
                                         "create one wake alarm in the Eight Sleep app once"))
            await self._enforce_auto_limit()
            # your chosen level, held steady on the measured surface (live: surface_hold_live)
            if self.mode in ("manual", "auto"):
                await self._steady_hold_tick(frame, now)
            self.cycle.log(frame, decision, now)
            self._stage_log_after(frame, now)
            self._capture_wake(decision, frame, now)
            await self._maybe_close_out(decision, now)
            if decision.state != self._prev_state:
                self._emit_event("state", "info", "state_transition",
                                 f"{self._prev_state.value} -> {decision.state.value}",
                                 {"from": self._prev_state.value, "to": decision.state.value})
            self._prev_state = decision.state
        self._last_decision = decision
        await self._keep_phase_levels_current()    # after this tick's writes
        self._maybe_alarm_light()         # the lamp at the alarm time set in the app
        await self._tend_snooze(now)      # a snooze that has run out rings again
        await self._tend_pod_ring(decision, frame, now)   # vibration at the smart-wake moment
        await self._tend_quiet()          # "no alarm tonight" holds; one-night writes are undone
        self._note_autopilot_tick(decision)
        self._maybe_phone_alarm()         # the phone, at the deadline, if the smart wake has not
        self._tend_phone_alarm()
        self._expire_passed_wake()        # an alarm that has passed is over, in memory and on disk
        self._drive_dawn(decision)        # push the dawn light level to Hue (best-effort)
        self._hue_evening(decision, frame, now)   # wind-down before bed, path light at night
        snapshot = self._snapshot(decision, frame)
        bridge.write_runtime_state(self.repo.conn, snapshot)
        self._record_state_history(snapshot)
        self.blackbox.record(self._blackbox_entry(decision, frame))
        self._check_failure_alerts()
        # A nap's deadline is checked LAST, after this tick's decide()/device-actuation already
        # ran with the deadline still armed — so the tick that first crosses it still gets a full
        # wake_orch pass (guaranteed "fire" action, should_wake=True, native alarm) instead of
        # losing it to an end-of-session reset that would wipe required_wake_time out from under
        # this same tick (which would previously drop the deadline-crossing wake action).
        if self.nap_deadline is not None and datetime.now() >= self.nap_deadline:
            # Ending the nap here is not the user getting up: the phone keeps ringing through
            # the IDLE transition this causes on the next tick.
            self._phone_alarm_hold_idle = getattr(self, "_phone_alarm", None)
            self._end_session("nap deadline reached", by_you=False)

    async def command_tick(self) -> bool:
        """Fast path for realtime control: apply queued overrides and snapshot now.
        Returns True if a command was applied (the loop then resets its telemetry timer)."""
        if not await self._apply_commands():
            return False
        await self.client.update()
        frame = self._read_frame()
        now = self.client.now()
        self._record_thermal(frame, now)
        await self._check_delivery(frame)
        await self._defend_app_hold(frame)
        decision = None
        comfort_active = getattr(self, "comfort", None) is not None and not self.comfort.done
        if comfort_active:
            await self._comfort_set_level()
        elif self.power_on and not self.paused and not self.away:
            # A session that is running without steering targets (bed entry on wearable
            # evidence, or a restart) gets them here rather than never.
            if (getattr(self.cycle.controller.sm.state, "value", "idle") != "idle"
                    and getattr(self.cycle.controller, "night_targets", None) is None):
                self._ensure_night_targets("mid-session")
            # decide() is the controller's once-per-minute step (slew, sustain votes, streaks):
            # a tap on the dashboard must not advance it -- two taps during one minute of risk
            # started a pre-empt early (2026-12-04 break test). Only a command that starts or
            # ends a session gets a fresh decision now; otherwise the last one is reused and the
            # next control tick (<= 30 s) decides.
            session_cmds = {"induce_sleep", "start_nap", "end_session", "woke_up", "start",
                            "stop", "safe_default"}
            if (self._last_decision is None
                    or session_cmds & set(getattr(self, "_last_applied_commands", []) or [])):
                decision = self._limit_decision(
                    self.cycle.decide(frame, self.context, now))
                self._maybe_replan_nap()
                self._maybe_log_onset()
            else:
                decision = self._last_decision
            if self.mode == "manual" and self.manual_target_f is not None:
                await self._set_manual_level()
        self._last_decision = decision
        snapshot = self._snapshot(decision, frame)
        bridge.write_runtime_state(self.repo.conn, snapshot)
        self._record_state_history(snapshot)
        self.blackbox.record(self._blackbox_entry(decision, frame))
        return True

    async def telemetry_tick(self) -> None:
        """Fast, read-only telemetry refresh decoupled from control decisions: pulls fresh
        user data (HR/HRV/stage/level — the cloud's ~30s floor) WITHOUT the heavier device
        poll or any actuation, and re-publishes the snapshot reusing the last control
        decision. Keeps the dashboard's sensor data under ``live_telemetry_seconds`` old
        without changing control cadence or sending any device command."""
        await self.client.update(device=False)
        frame = self._read_frame()
        now = self.client.now()
        self._record_thermal(frame, now)
        self._publish_session_state()
        snapshot = self._snapshot(self._last_decision, frame)
        bridge.write_runtime_state(self.repo.conn, snapshot)
        self._record_state_history(snapshot)
        self.blackbox.record(self._blackbox_entry(self._last_decision, frame))

    def _session_went_idle(self) -> None:
        """The controller left the session on its own (bed exit, band off the arm, abandon, or
        after the user ended it). An "induce" label left behind was persisted and resurrected
        the session on the next restart, onto an empty bed."""
        # A manual temperature belonged to the night that just ended. Only "End" on the
        # dashboard used to clear it, so a night that ended on its own (2026-12-02, bed empty
        # after the alarm) left manual mode in force for the NEXT night: no automatic control,
        # no steering, the previous night's 80 F.
        if self.mode == "manual" or getattr(self, "_user_override", None) is not None:
            was = self.mode
            self.mode = "auto"
            if self._app_hold_active():
                # Judged over inside the window of a temperature you set (a brief exit, or a
                # wrong guess): yours stays until its time is up.
                h = self._app_hold
                if not self._user_override_active(datetime.now()):
                    self._user_override = {
                        "level": h["level"], "prior_level": h["level"], "prior_f": h["target_f"],
                        "warmer": False, "at": h["at"], "side_off": False, "until": h["until"],
                        "target_f": h["target_f"]}
            else:
                self._user_override = None
            try:
                self._persist_power_state()
            except Exception as exc:
                self._skip("persist power state", exc)
            if was == "manual":
                self._log("night over: manual temperature released, back to automatic control")
        if self.session_mode == "induce":
            self.session_mode = "night"
            self._persist_session_clear()
        elif self.session_mode == "nap":
            # A nap that ended without reaching its deadline (bed exit): close it properly but
            # without the user-ended bed-entry hold -- the controller is already IDLE.
            self.session_mode = "night"
            self.nap_plan, self.nap_deadline = None, None
            self._nap_plan_obj, self.nap_start = None, None
            self.nap_hard_deadline, self._nap_replanned = None, False
            night = getattr(self, "_night_wake_before_nap", None)
            self.context.required_wake_time = (
                night if night is not None and night > datetime.now() else None)
            self._night_wake_before_nap = None
            self.cycle.controller.set_session("night", keep_light=False)
            self._persist_session_clear()
            self._persist_wake()

    async def _maybe_close_out(self, decision, now) -> None:
        if decision.state in (ControllerState.MAINTENANCE, ControllerState.WAKE_RECOVERY,
                              ControllerState.WAKE_WINDOW):
            self._saw_sleep = True
        left_bed = (decision.state is ControllerState.IDLE
                    and self._prev_state is not ControllerState.IDLE)
        ended_kind = None
        if left_bed:
            run = getattr(self, "_phone_alarm", None)
            if run is not None and getattr(self, "_phone_alarm_hold_idle", None) is run:
                self._phone_alarm_hold_idle = None
            else:
                self._stop_phone_alarm("bed exit")
            self._session_went_idle()
            # the stand test runs on the getting-up the Watch saw (learning.biosignals)
            self._stand_test_around = now.timestamp()
            ended_kind = getattr(self, "_last_session_kind", None)
            self._last_session_kind = None      # the next session declares its own kind
        if left_bed and self._saw_sleep and ended_kind == "nap":
            # A nap is not the night. Its close-out used to save a nightly summary under
            # tonight's date, move setpoints and baselines, and record trial outcomes.
            self._log("nap ended: skipping the nightly close-out (a nap is not the night)")
            self._saw_sleep = False
            return
        if left_bed and self._saw_sleep:
            # the session's own night (fixed at its start), not the noon rule at bed exit
            night_date = (getattr(self.cycle, "last_session_night", None)
                          or self.cycle.night_date(now))
            self.context.date = night_date
            self.repo.save_context(self.context)
            try:
                # Reconstruct the night from OUR OWN persisted frames, then let any richer
                # upstream field win. The adapters' fetch_night_summary is a stub returning an
                # all-None NightSummary (the Eight Sleep nightly metrics are membership-gated),
                # which made nightly.run() throw here every single night -- silently, via the
                # except below -- leaving `nightly_summaries` permanently EMPTY and starving
                # every learner, efficacy trial and report downstream of it.
                # rollup_night: the recorded labels, or (offline_night_staging) the night restaged
                # with hindsight, falling back to the recorded labels on any error.
                from sleepctl.loop.night_rollup import merge_night_summary, rollup_night
                night = rollup_night(self.repo, night_date, self.cfg)
                try:
                    night = merge_night_summary(
                        night, await self.client.fetch_night_summary(night_date))
                except Exception as exc:
                    self._skip("upstream night summary", exc)
                self.nightly.run(night)
                # Record tonight's outcome against whichever arm the standing efficacy trial
                # assigned (no-op if the trial is off / this night was never assigned an arm).
                from sleepctl.eval.efficacy import record_efficacy_outcome
                total = night.total_sleep_min
                deep_pct = (night.deep_min / total) if (night.deep_min is not None and total) \
                    else None
                record_efficacy_outcome(
                    self.repo, night_date, wake_events=night.wake_events, deep_pct=deep_pct,
                    efficiency=night.sleep_efficiency, outcome_score=night.outcome_score)
                # Record tonight's outcome against whichever arm the randomized efficacy
                # MICRO-trial assigned (no-op if this night was never assigned one -- e.g. the
                # daemon restarted mid-night before `_apply_night_type` ran).
                from sleepctl.ml.efficacy_trial import record_trial_outcome
                record_trial_outcome(
                    self.repo, night_date, wake_events=night.wake_events, deep_pct=deep_pct,
                    hrv=night.avg_hrv, efficiency=night.sleep_efficiency,
                    outcome_score=night.outcome_score)
                # Same for the thermal dose-response arm (no-op when the night was never assigned
                # one -- trial disabled, ineligible night, or skipped as a sham night).
                try:
                    from sleepctl.ml.thermal_trial import record_trial_outcome as record_thermal
                    record_thermal(
                        self.repo, night_date, wake_events=night.wake_events,
                        deep_min=night.deep_min, sleep_efficiency=night.sleep_efficiency,
                        hrv=night.avg_hrv)
                except Exception as exc:
                    self._skip("thermal dose-trial outcome", exc)
                try:
                    from sleepctl.learning import autopilot
                    ctl = self.cycle.controller
                    autopilot.update(self.repo.conn, lag_min=autopilot.attribution_lag_min(
                        ctl.induction_latency, float(ctl.thermal.profile.neutral_f),
                        float(getattr(self.cfg.tunables, "thermal_response_lag_min", 12.0))))
                    # re-scored when Apple's stages arrive
                except Exception as exc:
                    self._skip("autopilot update", exc)
                try:
                    # the bed-surface shadow loop's summary of the night just ended
                    if getattr(self, "_surface_loop", None) is not None:
                        self._surface_loop.save(self.repo.conn)
                    if getattr(self, "_steady", None) is not None:
                        self._steady.save(self.repo.conn)
                except Exception as exc:
                    self._skip("surface shadow summary", exc)
                try:
                    # Which measurement best explains your comfort (analysis only; nothing
                    # steers on it). Cached for /comfort/correlates' readers and the snapshot.
                    from sleepctl.learning import comfort_correlates
                    cc = comfort_correlates.refresh(self.repo.conn)
                    self._log(f"comfort correlates: chosen-temp best "
                              f"{(cc.get('chosen_temperature') or {}).get('best')}, "
                              f"cold/warm best {(cc.get('comfort_error') or {}).get('best')} "
                              f"({(cc.get('nights') or {}).get('chosen')} chosen / "
                              f"{(cc.get('nights') or {}).get('comfort_error')} rated nights)")
                except Exception as exc:
                    self._skip("comfort correlates", exc)
                try:
                    # Personal biomarkers (sleepctl/biomarkers): last night + any unfinished
                    # history backfill, on their own thread and DB connection; one log line
                    # (counts only) when done.
                    from sleepctl.biomarkers import engine as _biomarkers
                    from sleepctl.storage import schema as _bm_schema
                    _bm_path = getattr(self.repo, "path", None)
                    if _bm_path and _bm_path != ":memory:":
                        _biomarkers.refresh_in_background(
                            lambda: _bm_schema.connect(_bm_path, check_same_thread=False),
                            log=self._log, force=True)
                except Exception as exc:
                    self._skip("biomarkers", exc)
                self._emit_event("nightly", "info", "nightly_close_out",
                                 f"nightly close-out ran for {night_date}",
                                 {"night_date": night_date})
                try:
                    # Refresh the dashboard's cached ML recommendation now that a new setpoint
                    # version may exist -- the ONLY place build_status's shown recommendation
                    # should change, since build_status itself never recomputes (see
                    # app.services.cached_ml_recommendation).
                    from app import services as dashboard_services
                    dashboard_services.refresh_ml_recommendation_cache(self.repo)
                except Exception:
                    pass
            except Exception as exc:
                self._skip("nightly close-out", exc)
            # Housekeeping runs on its OWN try: it is the only retention and backup path in the
            # system, and it used to share the block above -- so the learning step failing (which
            # it did every night on the stub summary) silently took pruning and the rotating DB
            # backup down with it.
            try:
                self.repo.prune_events()  # housekeeping: cap event-log growth, once/night
                # High-write tables with no prior retention (raw_samples/decisions/interventions/
                # thermal_samples) -- prune here (once/night), never on the per-tick hot path.
                self.repo.prune_raw_samples()
                self.repo.prune_decisions()
                self.repo.prune_interventions()
                bridge.prune_thermal_samples(self.repo.conn)
                self._maybe_backup()      # rotating DB backup: once/day, gated on-disk
            except Exception as exc:
                self._skip("nightly housekeeping", exc)
            self._attach_profiles(self.cycle.controller)  # learn from the night just ended
            self._saw_sleep = False

    async def run(self, poll_seconds: float = 60.0, command_poll_seconds: float = 2.0,
                  telemetry_seconds: Optional[float] = None,
                  dry_run: Optional[bool] = None, max_ticks: Optional[int] = None,
                  shutdown_event: Optional[asyncio.Event] = None) -> None:
        if dry_run is not None:
            self.dry_run = dry_run
        if telemetry_seconds is None:
            telemetry_seconds = self.cfg.tunables.live_telemetry_seconds
        # Heartbeat from a real OS THREAD, started BEFORE anything else. Unlike an asyncio task, a
        # thread keeps writing the liveness file even when the event loop is blocked by a synchronous
        # call (a slow/hung pyEight request, or the ~10-min on-bed self-test) — so the watchdog can
        # never false-restart a busy-but-healthy daemon. Beats through connect() too.
        self._hb_stop = threading.Event()
        self._hb_thread = threading.Thread(target=self._heartbeat_thread, name="daemon-heartbeat",
                                           daemon=True)
        self._hb_thread.start()
        # before the first read: on 2026-12-26 each start read the empty side, then "moved"
        self._apply_sleep_side()
        await self.client.connect()
        self._scan_bed_faults()
        # Take exclusive thermal control: disable Eight Sleep's Autopilot so its dynamic
        # bedtime engine stops overriding our commands (verified live -- Autopilot re-writes
        # currentLevel to its own escalating targets within ~45s, and away mode idles the pod).
        # smart.enabled=false keeps the pod actuating under our currentLevel. Skipped in dry-run
        # (read-only) and when the client doesn't support it (e.g. the simulator).
        if not self.dry_run and hasattr(self.client, "set_autopilot"):
            try:
                await self.client.set_autopilot(False)
                readback = None
                fn = getattr(self.client, "autopilot_enabled", None)
                if fn is not None:
                    readback = await fn()
                self._log("Eight Sleep Autopilot DISABLED (exclusive control; no schedule override)"
                          + (f"; the Pod reads autopilotEnabled={readback}." if readback is not None
                             else "."))
                self._emit_event("lifecycle", "info", "autopilot_disabled",
                                 "Autopilot disabled for exclusive control", {})
            except Exception as exc:  # pragma: no cover - network dependent
                self._log(f"WARNING: could not disable Autopilot: {exc!r}")
            await self._disable_hot_flash("startup")
            await self._park_phase_levels("startup")
        # The recurring bedtime SCHEDULE is a SEPARATE mechanism from Autopilot and can hold a
        # target that fights our commanded level even when Autopilot is off/unavailable (seen
        # live via diagnostics_thermal's external_setpoint_conflict on a non-Autopilot account).
        # Attempt to disable it too. On a free account Eight Sleep's own server paywalls that
        # write (verified live: 403 "Subscription required" on PUT .../bedtime), so here this can
        # usually only DISCOVER the conflict, not fix it -- say so distinctly rather than
        # emitting a generic warning that reads like a bug in this code.
        if not self.dry_run and hasattr(self.client, "set_schedule_enabled"):
            try:
                result = await self.client.set_schedule_enabled(False)
                if result.get("ok") and result.get("changed"):
                    self._log("Eight Sleep bedtime SCHEDULE disabled (exclusive control).")
                    self._emit_event("lifecycle", "info", "schedule_disabled",
                                     "Bedtime schedule disabled for exclusive control", {})
                elif result.get("ok"):
                    self._log(f"Eight Sleep bedtime schedule: {result.get('detail')} "
                              "(nothing to change).")
                elif result.get("paywalled"):
                    self._log("Eight Sleep bedtime schedule is still ACTIVE and CANNOT be "
                              "disabled via the API on this account -- Eight Sleep's own server "
                              "refuses the write with 'Subscription required'. It may keep "
                              "fighting our commanded level; the only known fix is disabling "
                              "the schedule in the Eight Sleep app itself.")
                    self._emit_event("lifecycle", "warn", "schedule_disable_paywalled",
                                     "Bedtime schedule disable blocked by Eight Sleep's "
                                     "subscription paywall", {})
                else:
                    self._log("WARNING: could not disable the Eight Sleep bedtime schedule "
                              f"({result.get('detail')}) -- it may still fight commanded levels.")
            except Exception as exc:  # pragma: no cover - network dependent
                self._log(f"WARNING: could not disable bedtime schedule: {exc!r}")
        # Can the Pod's alarm (vibration) be written? Asked of the server at start-up with a no-op
        # write (the alarm is read and put back unchanged), so a subscription change shows up at
        # once instead of at the next night's alarm, and a stale refusal latch is cleared.
        probe = getattr(self.client, "probe_alarm_capability", None)
        if probe is not None and not self.dry_run:
            try:
                res = await probe()
                if res.get("writable"):
                    if self._alarm_write_denied:
                        self._save_alarm_write_denied(False)
                    self._alarm_write_denied = False
                    self._log("Pod alarm: writes ACCEPTED -- vibration is available.")
                else:
                    self._log(f"Pod alarm: {res.get('detail') or 'not writable'}")
                self._emit_event("lifecycle", "info", "alarm_probe",
                                 "Pod alarm write probe", {"writable": bool(res.get("writable")),
                                                           "detail": (res.get("detail") or "")[:200]})
            except Exception as exc:  # pragma: no cover - network dependent
                self._log(f"Pod alarm probe skipped: {exc!r}")
        # Reload a wake deadline persisted by a previous daemon instance (see _restore_wake):
        # the watchdog restarts this process on its own, and losing the alarm silently is the
        # worst possible failure for the one thing the night is planned around.
        self._restore_wake()
        # Power first: a restored session must not undo an Emergency Stop / Power Off.
        self._restore_power_state()
        # ...and the SESSION itself. Without this a restart dropped a live night to IDLE, which
        # this Pod can never leave on its own (presence has never once read True), so the rest of
        # the night ran uncontrolled and the morning wake -- which only fires from inside a
        # session -- never came.
        self._restore_session()
        # ...and WHERE the night was. The session restore above re-arms it as a fresh induction;
        # if the previous process was already past sleep onset, resume MAINTENANCE with the
        # recorded onset and architecture instead of running the warm opener on a sleeper.
        self._restore_session_state()
        self._restore_session_bounds()
        self._restore_app_hold()
        # ...and tonight's Autopilot curve. Only night-type planning and "induce" applied it, so
        # a restart mid-night (a deploy) left the rest of the night on the fixed schedule
        # (2026-12-02 23:06). The plan is per night and reused, never re-drawn.
        if self._session_running():
            self._apply_autopilot()
        # Away mode idles the pod to target 0 (bed does nothing) and poisons side
        # resolution. Something outside our control (Eight Sleep's own app/Autopilot)
        # can enable it -- so the daemon owns this flag: unless the *user* commanded
        # away, ensure it is OFF at startup and keep it off each tick (see _heal_away).
        await self._heal_away()
        self._log(f"sleepctl dashboard LIVE daemon started (dry_run={self.dry_run}, "
                  f"control={poll_seconds:g}s, telemetry={telemetry_seconds:g}s)."
                  + ("  [READ-ONLY: no device commands]" if self.dry_run else ""))
        self._emit_event("lifecycle", "info", "daemon_started",
                         f"daemon started (dry_run={self.dry_run})",
                         {"dry_run": self.dry_run, "poll_seconds": poll_seconds,
                          "telemetry_seconds": telemetry_seconds})
        ticks = 0
        last_control = 0.0
        last_telem = 0.0
        try:
            while True:
                loop_now = asyncio.get_event_loop().time()
                due = loop_now - last_control >= poll_seconds
                telem_due = loop_now - last_telem >= telemetry_seconds
                try:
                    if due:
                        await self.control_tick()
                        ticks += 1
                        last_telem = loop_now
                    elif await self.command_tick():
                        last_telem = loop_now
                    elif self._hold_look_due():
                        await self.hold_tick()
                    elif self._off_look_due():
                        await self.off_tick()
                    elif telem_due:
                        # fast, decoupled telemetry refresh so the dashboard never shows
                        # sensor data older than telemetry_seconds
                        await self.telemetry_tick()
                        last_telem = loop_now
                    self._consec_errors = 0
                    self._recent_errors = []
                except Exception as exc:
                    # A transient device/cloud error (timeout, token refresh, 5xx) must NOT
                    # kill the 24/7 loop. Log, surface a degraded snapshot so the dashboard
                    # shows the problem, hold (the device keeps its last safe command), and
                    # back off so we don't hammer a failing API.
                    self._consec_errors += 1
                    self._recent_errors = (self._recent_errors + [repr(exc)])[-_MAX_RECENT_ERRORS:]
                    self._log(f"tick error #{self._consec_errors}: {exc!r}; holding")
                    cat, sev = _classify_tick_error(exc)
                    self._emit_event(cat, sev, "tick_error", repr(exc),
                                     {"consec_errors": self._consec_errors})
                    try:
                        bridge.write_runtime_state(
                            self.repo.conn, self._snapshot(None, None, error=repr(exc)))
                    except Exception:
                        pass
                    try:
                        self.blackbox.dump_crash()   # preserve the ~200 ticks before this error
                    except Exception:
                        pass
                    await asyncio.sleep(min(30.0, command_poll_seconds * min(self._consec_errors, 8)))
                finally:
                    if due:
                        last_control = loop_now
                # Liveness heartbeat for the self-diagnosis battery (see run_daemon.py's sync
                # loop for the same touch — kept independent of the runtime_state DB write so a
                # DB hiccup can't also blind the "is the daemon alive" check).
                bridge.write_heartbeat("daemon")
                _arm_wedge_dump()            # progress: push the stack-dump deadline out
                if max_ticks is not None and ticks >= max_ticks:
                    break
                if shutdown_event is not None and shutdown_event.is_set():
                    break
                await asyncio.sleep(command_poll_seconds)
        finally:
            self._hb_stop.set()
            self._emit_event("lifecycle", "info", "daemon_stopping",
                             "daemon stopping; device client closing")
            try:
                self.blackbox.dump_latest()   # clean-shutdown pre-history snapshot
            except Exception:
                pass
            await self.client.close()
            self._log("sleepctl dashboard LIVE daemon stopped; device client closed.")

    def _heartbeat_thread(self) -> None:
        """Write .run/daemon.heartbeat every ~5s from a dedicated OS thread — immune to the asyncio
        event loop being blocked by a synchronous call, so the watchdog's liveness signal stays
        fresh through any long/blocking operation (self-test, hung cloud request)."""
        _write_daemon_heartbeat()   # beat once immediately (covers a slow connect())
        while not self._hb_stop.wait(5.0):
            _write_daemon_heartbeat()
