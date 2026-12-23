"""Dashboard control daemon.

Owns the device. It (1) applies pending override commands from the API on a fast poll so
manual temperature changes feel realtime, (2) runs one sense->decide->act cycle via the
sleepctl ControlCycle on a slower cadence, and (3) writes a runtime_state snapshot the
API/SSE reads. Emergency stop / power / away / mode / manual-temp overrides are honored here
so the API never touches the device directly. Runs against the simulator by default (no Pod
needed) or the live Eight Sleep client.

Control surface (matches the official Eight Sleep app):
  power_on/power_off  - turn the side on/off
  away_on/away_off    - travel/away mode
  prime               - prime the Pod water
  set_temp/nudge_temp - manual temperature (absolute or +/- realtime adjust)
  set_mode            - auto | manual | view
  set_wake/clear_wake - smart wake alarm (time + window + vibration + thermal)
  start/pause/resume/stop/safe_default
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta

# make sleepctl + dashboard.api importable when run as a script
sys.path.insert(0, "/app")
sys.path.insert(0, "/app/dashboard/api")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api"))

from sleepctl.adapters.simulator import SimulatorActuator, SimulatorSource  # noqa: E402
from sleepctl.config import AppConfig  # noqa: E402
from sleepctl.controller.controller import SleepController  # noqa: E402
from sleepctl.loop.cycle import ControlCycle  # noqa: E402
from sleepctl.models import ContextRecord, ControllerState  # noqa: E402


def _write_daemon_heartbeat() -> None:
    """Touch .run/daemon.heartbeat so the watchdog detects liveness by a FILE (mtime), not an
    unreliable process query that flaps in the scheduled-task context."""
    try:
        db = os.environ.get("SLEEPCTL_DB", "")
        root = os.path.dirname(db) if db else os.getcwd()
        run = os.path.join(root, ".run")
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "daemon.heartbeat"), "w") as fh:
            fh.write(str(time.time()))
    except Exception:
        pass

import command_spec as cs  # noqa: E402
from app import bridge  # noqa: E402
from app.db import get_repo  # noqa: E402
from sleepctl.diagnostics_blackbox import BlackBoxRecorder  # noqa: E402
from sleepctl.storage.backup import maybe_run_backup  # noqa: E402

# How far a single +/- nudge moves the target, and the manual temp clamp (water °F).
NUDGE_STEP_DEFAULT_F = 1.0
TEMP_MIN_F, TEMP_MAX_F = cs.TEMP_MIN_F, cs.TEMP_MAX_F


def _classify_tick_error(exc: BaseException) -> tuple:
    """(category, severity) for a tick exception: cloud-flavored errors (RequestError/504/
    timeout — the common transient Eight Sleep API hiccups) are downgraded to a 'cloud'/'warn'
    event; everything else is a plain 'error'/'error' event."""
    msg = repr(exc)
    if any(s in msg for s in ("RequestError", "504", "timeout", "Timeout")):
        return "cloud", "warn"
    return "error", "error"


def _parse_wake_dt(wake_time):
    """'HH:MM' -> the next datetime it occurs, or None if malformed (so a bad command from the UI
    degrades gracefully instead of crashing the command loop)."""
    try:
        hh, mm = (int(x) for x in str(wake_time).split(":"))
        if not (0 <= hh < 24 and 0 <= mm < 60):
            return None
        now = datetime.now()
        wake = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return wake + timedelta(days=1) if wake <= now else wake
    except Exception:
        return None


class DashboardDaemon:
    def __init__(self, simulate: bool = True, poll_seconds: float = 30.0,
                 command_poll_seconds: float = 1.0) -> None:
        self.cfg = AppConfig.default()
        self.repo = get_repo()
        controller = SleepController(self.cfg, setpoints=self.repo.latest_setpoints())
        # Attach the learned awakening phenotype so proactive sleep-maintenance is personalised.
        try:
            from sleepctl.learning.lead_time import build_lead_time_profile
            from sleepctl.ml.wake_profile import build_wake_profile
            controller.set_wake_profile(
                build_wake_profile(self.repo),
                lead_profile=build_lead_time_profile(self.repo))
        except Exception as exc:
            print(f"wake-profile load skipped: {exc}", flush=True)
        self.cycle = ControlCycle(self.cfg, self.repo, controller)
        self.poll_seconds = poll_seconds
        self.command_poll_seconds = command_poll_seconds
        self.mode = "auto"
        self.paused = False
        self.power_on = True
        self.away = False
        self.wake = None  # {"wake_time","window_min","vibration_power","thermal_level"}
        self.manual_target_f = None
        self.last_target_f = None  # last effective target (for relative nudges)
        self.session_mode = "night"   # night | induce | nap
        self.nap_plan = None          # NapPlan.to_dict() when a nap session is active
        self.nap_deadline = None      # datetime the nap should end (current operative deadline)
        # Time-anchoring bookkeeping for the active nap (see sleepctl.controller.nap): the actual
        # NapPlan object (internal, so it can be re-planned once onset is known), when the button
        # was pressed (duration-nap fallback math), the immutable hard wake-by deadline (wake-by
        # requests only), and whether the one-time re-plan-on-onset already ran this session.
        self._nap_plan_obj = None
        self.nap_start = None
        self.nap_hard_deadline = None
        self._nap_replanned = False
        # "Help me fall asleep" surfaced constraint when a wake deadline leaves little sleep
        # opportunity remaining (see ``_apply_induce_deadline_awareness``); None otherwise.
        self._induce_note = None
        self.efficacy_arm = None      # tonight's standing efficacy-trial arm, if enabled
        self.efficacy_trial_arm = None  # tonight's randomized efficacy MICRO-trial arm, if any
        self.simulate = simulate
        if simulate:
            self.source = SimulatorSource("normal", seed=7,
                                          start=datetime.now() - timedelta(minutes=1))
            self.actuator = SimulatorActuator(self.source)
        # Phone/independent-sensor fusion (same as the live daemon): the API writes the latest
        # iPhone-accelerometer sample to the bridge; overlay its sub-minute movement here too, so
        # the simulator path can demonstrate the phone feed end-to-end.
        self.wearable = None
        self._phone_fused = False
        self.hue_driver = None             # Philips Hue dawn-light driver (best-effort)
        self._deepen_policy = None         # learned deepening-response policy (do-no-harm gate)
        self._pending_wake = None          # captured wake conditions, flushed to wake_log at close
        self._wake_last_stage = None
        self._wake_base_window = self.cfg.tunables.wake_window_min  # learned per-user window base
        self._wake_thermal_f = self.cfg.tunables.wake_ramp_temp_f   # tonight's wake-ramp temp
        self._prev_state = ControllerState.IDLE   # for structured state-transition events
        if os.environ.get("SLEEPCTL_PHONE_SENSOR", "1") not in ("0", "false", "off"):
            try:
                from sleepctl.adapters.bcg import BridgeWearableSource
                self.wearable = BridgeWearableSource(self.repo)
            except Exception as exc:
                print(f"phone-sensor fusion disabled: {exc}", flush=True)
        self.context = ContextRecord(date=datetime.now().date().isoformat())
        self._apply_efficacy_arm()
        self._last_history_ts = 0.0        # monotonic clock: throttles state_history writes
        self._last_applied_commands: list = []
        self.blackbox = BlackBoxRecorder(bridge.run_dir())   # crash pre-history ring buffer

    def _apply_efficacy_arm(self) -> None:
        """Standing "does the controller help?" efficacy trial (opt-in, default OFF): assign
        tonight CONTROLLED vs a do-no-harm HELD baseline and, on a HELD night, force a neutral
        setpoint + disable experimental steering/preemption via EXISTING controller setters.
        Mirrors the live daemon's ``_attach_profiles`` hook (see live_daemon.py)."""
        try:
            from sleepctl.eval.efficacy import apply_efficacy_arm
            base = self.cycle.controller.thermal.profile
            prof, info = apply_efficacy_arm(
                self.repo, self.cfg, self.cycle.controller,
                datetime.now().date().isoformat(), base)
            self.cycle.controller.set_setpoints(prof)
            self.efficacy_arm = info
            if info:
                print(f"efficacy trial: tonight is {info['arm']}", flush=True)
        except Exception as exc:
            print(f"efficacy-trial apply skipped: {exc}", flush=True)

    def _apply_efficacy_micro_trial(self) -> None:
        """Randomized efficacy MICRO-trial (on by default, conservative): once tonight's night
        TYPE is known (see ``_apply_night_type``, which runs first), assign 'active' vs 'sham'
        -- eligibility-gated so short/recovery/nap nights ALWAYS run active -- and on a sham
        night force a neutral hold via the EXISTING controller setters, same do-no-harm pattern
        as the standing trial above. Applied AFTER the standing trial so a HELD night from that
        (older, coarser) system still wins if both are ever enabled at once; a SHAM night here
        is equally conservative either way."""
        try:
            from sleepctl.ml.efficacy_trial import apply_trial_arm
            base = self.cycle.controller.thermal.profile
            context = {"night_type": self.context.night_type, "session_mode": self.session_mode}
            prof, info = apply_trial_arm(
                self.repo, self.cfg, self.cycle.controller,
                datetime.now().date().isoformat(), context, base)
            self.cycle.controller.set_setpoints(prof)
            self.efficacy_trial_arm = info
            print(f"efficacy micro-trial: tonight is {info['arm']} "
                 f"(eligible={info['eligible']})", flush=True)
        except Exception as exc:
            print(f"efficacy micro-trial apply skipped: {exc}", flush=True)

    # ---------------------------------------------------------------- commands
    def _clamp_temp(self, f: float) -> float:
        return cs.clamp_temp(f)

    def _emit_event(self, category: str, severity: str, code: str, message: str,
                    data: dict = None) -> None:
        """Best-effort structured event log entry (see ``sleepctl.storage.repository.
        Repository.log_event``). Never allowed to break the control loop."""
        try:
            self.repo.log_event(category, severity, code, message, data)
        except Exception:
            pass

    def _apply_night_type(self, hint: str) -> None:
        """Compute tonight's plan and push the night mode into the controller context so
        its objective (OPTIMIZE / DAMAGE_CONTROL / RECOVERY) follows the schedule."""
        try:
            from sleepctl.benchmarks import NightMode
            from sleepctl.controller.sleep_plan import plan_night
            recent = self.repo.recent_nights(14)
            plan = plan_night(datetime.now(), self.context.required_wake_time, recent,
                              hint=hint, repo=self.repo)
            self.context.night_type = plan.mode.value
            self.context.is_short_sleep_day = plan.mode == NightMode.CONSTRAINED
            self.context.sleep_opportunity_min = plan.sleep_opportunity_min
            # Hand tonight's PERSONALIZED ideal architecture to the in-night steerer so it chases
            # the same deep/REM curve the plan/dashboard show.
            self.cycle.controller.set_night_targets(plan.targets, plan.est_sleep_min)
        except Exception as exc:
            print(f"night-type planning skipped: {exc}", flush=True)
        # Night TYPE is only known now (plan_night just classified it) -- the randomized
        # efficacy micro-trial's eligibility gate needs that, so it is applied here rather than
        # at daemon start-up (unlike the older standing trial above, which doesn't gate on type).
        self._apply_efficacy_micro_trial()

    def _apply_commands(self) -> bool:
        """Apply all pending commands. Returns True if any device-affecting change occurred."""
        changed = False
        self._last_applied_commands = []   # reset each call; read by the blackbox recorder
        while True:
            cmd = bridge.next_pending_command(self.repo.conn)
            if cmd is None:
                break
            t, p = cmd["type"], cmd["payload"]
            changed = True
            self._last_applied_commands.append(t)
            if t == "stop":
                cs.apply_stop_state(self)
                if self.simulate:
                    self.actuator.set_level(0)
            elif t == "pause":
                cs.apply_pause(self)
            elif t in ("start", "resume"):
                cs.apply_start_or_resume(self)
            elif t == "power_off":
                cs.apply_power_off_state(self)
                if self.simulate:
                    self.actuator.set_level(0)
            elif t == "power_on":
                cs.apply_power_on_state(self)
            elif t == "away_on":
                cs.apply_away_on_state(self)
                if self.simulate:
                    self.actuator.set_level(0)
            elif t == "away_off":
                cs.apply_away_off_state(self)
            elif t == "prime":
                # simulator: no-op (water priming is a device routine); live client primes.
                pass
            elif t == "set_sides":
                pass        # one simulated side; the live client sets the other one
            elif t == "safe_default":
                cs.apply_safe_default_state(self)
                self.repo.save_setpoints(self.cfg.default_setpoints())
            elif t == "set_mode":
                cs.apply_set_mode(self, p)
            elif t == "set_temp":
                cs.apply_set_temp(self, p)
            elif t == "nudge_temp":
                cs.apply_nudge_temp(self, p)
            elif t == "set_wake":
                self.wake = cs.build_wake_dict(self.cfg, p)
                wake = _parse_wake_dt(p.get("wake_time"))
                if wake is None:
                    # malformed wake time -> ignore this command rather than crash the loop
                    print(f"set_wake ignored: bad wake_time {p.get('wake_time')!r}", flush=True)
                    self.wake = None
                    bridge.mark_applied(self.repo.conn, cmd["id"])
                    continue
                # Gym advisor wires into the alarm: a GO call moves the deadline earlier.
                normal_wake = wake
                try:
                    from app import services
                    wake = services.gym_effective_wake(self.repo, wake)
                except Exception as exc:
                    print(f"gym wake adjust skipped: {exc}", flush=True)
                self.context.required_wake_time = wake
                # Drive the controller objective from the night mode (work/recovery/auto).
                self._apply_night_type(p.get("night_type") or "auto")
                # Choose an appropriate smart-wake window for this night (wide when rested,
                # narrow when sleep is scarce) and feed it to the orchestrator.
                try:
                    from sleepctl.controller.wake_orchestrator import choose_wake_window
                    explicit = p.get("window_min")
                    if explicit and int(explicit) > 0:       # user override from the picker
                        win = int(explicit)
                    else:                                      # Auto: choose for this night
                        win = choose_wake_window(self.context.night_type,
                                                 self.cycle.controller.wake_debt_min,
                                                 gym_go=wake < normal_wake,
                                                 base=self._wake_base_window)
                    self.cycle.controller.set_wake_window(win)
                    self.wake["window_min"] = win
                except Exception as exc:
                    print(f"wake window selection skipped: {exc}", flush=True)
            elif t == "clear_wake":
                cs.apply_clear_wake(self)
            elif t == "induce_sleep":
                self._start_induce()
            elif t == "start_nap":
                self._start_nap(p.get("duration_min"), p.get("wake_time"))
            elif t == "end_session":
                self._end_session()
            elif t == "self_test":
                self._simulated_self_test(p.get("mode", "full"))
            elif t == "self_test_cancel":
                pass
            elif t == "comfort_cal_start":
                self._comfort_start(p)
            elif t == "comfort_cal_rate":
                self._comfort_rate(p.get("rating"))
            elif t == "comfort_cal_cancel":
                self._comfort_cancel()
            # A device command actually applied: log it to the structured event log (the "what
            # happened and when" query surface). Best-effort, never raises.
            if t in ("prime", "power_on", "power_off", "away_on", "away_off",
                    "set_temp", "stop", "self_test"):
                self._emit_event("device", "info", t, f"device command applied: {t}", p)
            bridge.mark_applied(self.repo.conn, cmd["id"])
        return changed

    def _comfort_start(self, p: dict) -> None:
        from sleepctl.controller.comfort import ComfortCalibration, steps_around
        steps = p.get("steps_f") or steps_around(self.cycle.controller.thermal.profile.neutral_f)
        self.comfort = ComfortCalibration(steps_f=[float(s) for s in steps])
        self._comfort_result = None
        self.power_on, self.paused, self.mode = True, False, "manual"
        self.manual_target_f = self.comfort.current_target_f()

    def _comfort_rate(self, rating) -> None:
        c = getattr(self, "comfort", None)
        if c is None or rating is None:
            return
        c.rate(int(rating))
        if c.done:
            prof = c.finalize()
            self._comfort_result = prof.to_dict()
            try:
                self.repo.save_comfort_profile(self._comfort_result)
                if prof.neutral_f is not None:
                    self.cycle.controller.thermal.profile.neutral_f = float(prof.neutral_f)
            except Exception as exc:
                print(f"comfort save skipped: {exc}", flush=True)
            self.comfort = None
            self.mode = "auto"
        else:
            self.manual_target_f = c.current_target_f()

    def _comfort_cancel(self) -> None:
        if getattr(self, "comfort", None) is not None:
            self.comfort.cancel()
        self.comfort = None
        self.power_on, self.paused = False, True

    def _comfort_snapshot(self):
        c = getattr(self, "comfort", None)
        if c is not None:
            return c.progress()
        res = getattr(self, "_comfort_result", None)
        return {"running": False, "cancelled": False, "result": res} if res else None

    def _simulated_self_test(self, mode: str) -> None:
        """Simulator stand-in for the on-bed battery: exercises the command + result surface so
        the dashboard's bed-test card works in simulator mode. Thermal/water are INFO (no real
        device to validate); sensing reflects the current simulated frame."""
        self._emit_event("self_test", "info", "self_test_start",
                         f"self-test starting (mode={mode})", {"mode": mode})
        frame, _ = self._read()
        checks = [
            {"name": "connectivity", "passed": True, "detail": "simulator (healthy)", "metrics": {}},
            {"name": "presence", "passed": bool(frame.presence),
             "detail": "bed detects you in it" if frame.presence else "no presence (simulated)",
             "metrics": {}},
            {"name": "heart_rate", "passed": frame.heart_rate is not None,
             "detail": f"{frame.heart_rate:.0f} bpm" if frame.heart_rate is not None else "n/a",
             "metrics": {}},
            {"name": "thermal_response", "passed": None,
             "detail": "simulated — command path exercised, but no real thermal mass",
             "metrics": {}},
            {"name": "safe_off", "passed": True, "detail": "side powered OFF", "metrics": {}},
        ]
        self._self_test_report = {
            "mode": mode, "running": False, "aborted": False, "phase": "done",
            "started": None, "finished": None, "overall_passed": True,
            "n_fail": 0, "checks": checks, "calibration": None, "simulated": True,
        }
        try:
            bridge.write_self_test(self.repo.conn, self._self_test_report)
        except Exception:
            pass
        self._emit_event("self_test", "info", "self_test_end",
                         f"self-test done (overall_passed={self._self_test_report['overall_passed']})",
                         {"mode": mode,
                          "overall_passed": self._self_test_report["overall_passed"]})

    # ---------------------------------------------------------- onset / nap sessions
    def _start_induce(self) -> None:
        """'Make me tired': run the onset-induction (warm->cool) cascade now."""
        self.session_mode = "induce"
        self.mode, self.power_on, self.paused, self.away = "auto", True, False, False
        self.nap_plan, self.nap_deadline = None, None
        self._nap_plan_obj, self.nap_start = None, None
        self.nap_hard_deadline, self._nap_replanned = None, False
        self._induce_note = None
        self._apply_induce_deadline_awareness()
        self.cycle.controller.set_session("induce", keep_light=False)

    def _apply_induce_deadline_awareness(self) -> None:
        """'Help me fall asleep' must know how much sleep opportunity is actually left. If a wake
        deadline is set and the opportunity remaining RIGHT NOW (not whatever ``plan_night``
        computed back when the alarm was set) is short, route tonight onto the EXISTING
        short-night/DAMAGE_CONTROL compression path (``InductionRoutine`` halves the warm-opener
        phase — see induction.py) so a slow, luxurious cascade doesn't eat the little time left.
        Reuses the same classification the controller already understands
        (``context.is_short_sleep_day`` -> ``NightObjective.DAMAGE_CONTROL``); invents nothing
        new. Best-effort: never raises."""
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
                print(f"induce: {self._induce_note}", flush=True)
                self._emit_event(
                    "induction", "info", "induce_deadline_constrained", self._induce_note,
                    {"remaining_min": round(remaining_min, 1)})
        except Exception as exc:
            print(f"induce deadline-awareness skipped: {exc}", flush=True)

    def _start_nap(self, duration_min=None, wake_time=None) -> None:
        from sleepctl.controller.nap import NapRequestKind, NapStrategy, fallback_deadline, nap_strategy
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
            # fallback cap guards the "never actually falls asleep" case.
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
        # wake-by the deadline; smart wake catches a light-sleep moment inside the window.
        self.context.required_wake_time = deadline
        self.cycle.controller.set_session(ctrl_mode, keep_light=plan.keep_light)

    def _maybe_replan_nap(self) -> None:
        """Once sleep onset is CONFIRMED, re-plan the active nap against the TRUE sleep window
        instead of the press-time estimate — see live_daemon._maybe_replan_nap (mirrored here for
        the simulator daemon) and sleepctl.controller.nap for the full rationale. Best-effort."""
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
                self.nap_deadline = min(self.nap_hard_deadline, planned_wake)
            else:
                self.nap_deadline = planned_wake
            self.context.required_wake_time = self.nap_deadline
            self.cycle.controller.update_nap_keep_light(new_plan.keep_light)
            print(f"nap replanned on confirmed onset: {new_plan.headline} "
                 f"(realized_sleep_min={new_plan.realized_sleep_min}, "
                 f"deadline={self.nap_deadline.isoformat()})", flush=True)
            self._emit_event("nap", "info", "nap_replanned", new_plan.headline, new_plan.to_dict())
        except Exception as exc:
            print(f"nap replan skipped: {exc}", flush=True)

    def _end_session(self) -> None:
        self.session_mode = "night"
        self.nap_plan, self.nap_deadline = None, None
        self._nap_plan_obj, self.nap_start = None, None
        self.nap_hard_deadline, self._nap_replanned = None, False
        self._induce_note = None
        self.context.required_wake_time = None
        self.cycle.controller.set_session("night", keep_light=False)

    # ---------------------------------------------------------------- snapshot
    def _sim_device_level(self, target_f):
        """Simulated device readback: the level the sim 'device' accepted (0 when powered off)."""
        if not self.power_on:
            return 0
        if target_f is None:
            return None
        try:
            return self.cycle.controller.thermal.to_level(float(target_f))
        except Exception:
            return None

    def _snapshot(self, decision, frame) -> dict:
        target = decision.target_temp_f if decision else None
        if self.mode == "manual" and self.manual_target_f is not None:
            target = self.manual_target_f
        if target is not None:
            self.last_target_f = target
        mode = "paused" if self.paused else self.mode
        if self.away:
            mode = "away"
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
            "extra": {
                "manual_target_f": self.manual_target_f,
                "power_on": self.power_on,
                "away": self.away,
                "bed_presence": frame.presence if frame else None,
                "phone_fused": self._phone_fused,
                "wake_action": (decision.log_payload or {}).get("wake_action") if decision else None,
                "wake": self.wake,
                "session_mode": self.session_mode,
                "nap": self.nap_plan,
                "nap_deadline": self.nap_deadline.isoformat() if self.nap_deadline else None,
                "induce_note": self._induce_note,
                # Simulated device readback (the sim "device" instantly accepts the commanded
                # level; the LIVE daemon supplies the Pod's real readings). Lets the round-trip
                # verifier exercise its full flow against the simulator.
                "live": False,
                "device_level": self._sim_device_level(target),
                "device_target_level": self._sim_device_level(target),
                # device health + the high-leverage feature state (simulator values here;
                # the live daemon supplies real device readings).
                "device": {"online": True, "has_water": True, "priming": False,
                           "needs_priming": False, "temp_available": True, "simulated": True,
                           "alarm": ({"enabled": True, "time": (self.wake or {}).get("wake_time")}
                                     if self.wake else {"enabled": False, "time": None})},
                "thermal_health": {"state": "ok", "responding": True,
                                   "reason": "simulator", "device_level": None,
                                   "target_level": None, "gap": None},
                "preemption": self.cycle.controller.preemption_summary(),
                "steering": self.cycle.controller.steering_summary(),
                "data_quality": self.cycle.controller.data_quality_summary(),
                "guardrail": self.cycle.controller.guardrail_summary(),
                "self_test": getattr(self, "_self_test_report", None),
                "comfort_cal": self._comfort_snapshot(),
                "efficacy_arm": self.efficacy_arm,
            },
        }

    # ---- diagnostics: 48h state-history trend + black-box crash pre-history --------------
    def _record_state_history(self, snapshot: dict) -> None:
        """Append a throttled (~60s) copy of ``snapshot`` to ``state_history`` (see
        ``Repository.record_state_snapshot``) so /diag/history has a real trend, not just the
        latest instant. Best-effort: a DB hiccup here must never affect the control loop."""
        now = time.monotonic()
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
        nightly close-out seam. Filename-timestamp-gated so it's safe to call more than once/night and
        survives daemon restarts. Best-effort: never allowed to break the control loop."""
        try:
            path = maybe_run_backup(self.repo.path)
            if path:
                self._emit_event("backup", "info", "db_backup", "rotating DB backup written",
                                 {"path": path})
        except Exception as exc:
            print(f"db backup skipped: {exc}", flush=True)

    def _check_failure_alerts(self) -> None:
        """Nighttime failure push: an offline bed, empty reservoir, wedged command queue, or a
        stalled control loop should page the phone before the user finds out by being
        uncomfortable at 3am -- see ``app.services.check_and_alert_failures`` for the detection +
        live/night gating + per-condition hourly rate limit. Called once per control tick (this
        sim daemon's ``extra.live`` is always False, so the gate keeps simulated failures from
        ever paging a phone). Best-effort: a push/DB hiccup here must never affect the control
        loop."""
        try:
            from app import services
            services.check_and_alert_failures(self.repo)
        except Exception as exc:
            print(f"failure-alert check skipped: {exc}", flush=True)

    # ---------------------------------------------------------------- cycles
    def _read(self):
        frame = self.source.read_frame()
        now = self.source.now()
        # Presence-gated phone fusion: overlay the iPhone's sub-minute movement while in bed.
        self._phone_fused = False
        if self.wearable is not None and frame.presence is not False:
            try:
                from sleepctl.adapters.wearable import fuse_sample
                self._phone_fused = fuse_sample(frame, self.wearable.read_sample())
            except Exception as exc:
                print(f"wearable fusion skipped: {exc}", flush=True)
        return frame, now

    def _refresh_calendar_wake(self) -> None:
        """Calendar-driven auto-wake (mirrors the gym advisor's effective-wake pattern in
        `_apply_commands`'s set_wake handling): only when the user has NOT set tonight's wake by
        hand (self.wake is None) does the next work-calendar shift get to arm a morning alarm.
        Manual wake ALWAYS wins — this never touches required_wake_time once self.wake is set.
        Night shifts get no morning alarm here (calendar_effective_wake returns None for those);
        the shift planner's banking/anchor-sleep guidance covers them instead."""
        if self.wake is not None:
            return
        try:
            from app import services
            auto_wake = services.calendar_effective_wake(self.repo)
            if auto_wake is not None:
                self.context.required_wake_time = auto_wake
        except Exception as exc:
            print(f"calendar auto-wake skipped: {exc}", flush=True)

    def control_tick(self) -> None:
        """Full sense->decide->act cycle plus a fresh snapshot."""
        self._apply_commands()
        self._refresh_hue()
        self._refresh_calendar_wake()
        frame, now = self._read()
        decision = None
        if self.power_on and not self.paused and not self.away:
            decision = self.cycle.decide(frame, self.context, now)
            self._maybe_replan_nap()
            if self.mode == "manual" and self.manual_target_f is not None:
                level = self.cycle.controller.thermal.to_level(self.manual_target_f)
                self.actuator.set_level(level)
            elif self.mode == "auto":
                level = self.cycle.pending_level(decision, frame, now)
                if level is not None:
                    self.actuator.set_level(level)
                alarm = self.cycle.pending_alarm()
                if alarm is not None:
                    self.actuator.set_alarm(alarm.time, alarm.vibration_power, alarm.thermal_level)
            self.cycle.log(frame, decision, now)
            transitioned = decision.state != self._prev_state
            if transitioned:
                self._emit_event("state", "info", "state_transition",
                                 f"{self._prev_state.value} -> {decision.state.value}",
                                 {"from": self._prev_state.value, "to": decision.state.value})
                self._prev_state = decision.state
            # When a night ends (back to IDLE), resolve pre-cool efficacy and refresh the
            # learned wake + lead-time profiles so prevention improves night over night.
            self._capture_wake(decision, frame, now)
            if decision is not None and decision.state.value.lower() == "idle":
                # ``transitioned`` gates the nightly-close-out event to fire once, on the
                # tick that actually left the prior (non-idle) state — not every idle tick.
                self._refresh_profiles(nightly_close_out=transitioned)
        self._drive_dawn(decision)        # push the dawn light level to Hue (best-effort)
        snapshot = self._snapshot(decision, frame)
        bridge.write_runtime_state(self.repo.conn, snapshot)
        self._record_state_history(snapshot)
        self.blackbox.record(self._blackbox_entry(decision, frame))
        self._check_failure_alerts()
        # A nap's deadline is checked LAST, after this tick's decide() already ran with the
        # deadline still armed — so the tick that first crosses it still gets a full wake_orch
        # pass (guaranteed "fire" action, should_wake=True) instead of losing it to an
        # end-of-session reset that would wipe required_wake_time out from under this same tick.
        if self.nap_deadline is not None and datetime.now() >= self.nap_deadline:
            self._end_session()

    def _refresh_profiles(self, nightly_close_out: bool = False) -> None:
        if nightly_close_out:
            # Sim daemon has no NightlyUpdater (see live_daemon._maybe_close_out) — this
            # idle-transition refresh is its closest analog to a "night ended" close-out.
            self._emit_event("nightly", "info", "nightly_close_out",
                             "nightly close-out ran (profiles refreshed)")
            self.repo.prune_events()  # housekeeping: cap event-log growth, once/night
            self._maybe_backup()      # rotating DB backup: once/day, gated on-disk (survives restarts)
        self._flush_wake_log()            # persist last night's wake conditions first
        try:
            from sleepctl.learning.lead_time import build_lead_time_profile
            from sleepctl.ml.wake_profile import build_wake_profile
            self.cycle.controller.set_wake_profile(
                build_wake_profile(self.repo),
                lead_profile=build_lead_time_profile(self.repo))
            from sleepctl.benchmarks import sleep_debt_min
            self.cycle.controller.wake_debt_min = sleep_debt_min(self.repo.recent_nights(14))
            # Learned maintenance settle-nudge direction (closes the maintenance loop).
            from sleepctl.learning.settle import learn_settle_nudge
            self.cycle.controller.set_settle_nudge(learn_settle_nudge(self.repo, self.cfg))
            mode = self._learn_mode()        # constraint-aware: learn for tonight's night-type
            # Personalize the alarm to YOUR grogginess curve (window + lift bar), per night-type.
            from sleepctl.learning.wake_tuning import learn_wake_tuning, wake_tuning_records
            tuning = learn_wake_tuning(wake_tuning_records(self.repo),
                                       base_window=self.cfg.tunables.wake_window_min, mode=mode)
            self.cycle.controller.wake_orch.cfg.p_wake_liftable = tuning.p_wake_liftable
            self._wake_base_window = tuning.window_min
            # Personalized THERMAL wake maneuver (warm vs cool) + tonight's exploration jitter.
            from sleepctl.learning.thermal_wake import (
                learn_thermal_wake, next_wake_f, thermal_wake_records)
            tw = learn_thermal_wake(thermal_wake_records(self.repo),
                                    base_f=self.cfg.tunables.wake_ramp_temp_f, mode=mode)
            self._wake_thermal_f = next_wake_f(tw.wake_f, datetime.now().timetuple().tm_yday)
            self.cycle.controller.set_wake_ramp_f(self._wake_thermal_f)
            # Personalized ONSET maneuver: learn the warm nudge that gets YOU to sleep fastest
            # (per night-type), with exploration. Closes the going-to-sleep loop.
            from sleepctl.learning.onset_tuning import (
                learn_onset, next_onset_warm_f, onset_records)
            ons = learn_onset(onset_records(self.repo),
                              base_f=self.cfg.tunables.onset_warm_nudge_f, mode=mode)
            self._onset_warm_f = next_onset_warm_f(ons.onset_warm_f,
                                                   datetime.now().timetuple().tm_yday)
            self.cycle.controller.set_onset_warm(self._onset_warm_f)
            # Deepening-response: learn whether cool-to-deepen actually works for YOU (vs the
            # natural base rate, via the n-of-1 control nights) and whether it ever wakes you.
            # Gate tonight's actuation on that, and schedule act/observe so the lift stays fresh.
            from sleepctl.learning.deepening import (
                deepening_records, learn_deepening, next_steer_mode)
            self._deepen_policy = learn_deepening(deepening_records(self.repo), mode=mode)
            steer_mode = next_steer_mode(self._deepen_policy,
                                         datetime.now().timetuple().tm_yday)
            self.cycle.controller.set_steer_policy(
                actuate=self._deepen_policy.enabled and steer_mode == "act")
            # Personalized awakening prediction: learn the sensor trajectory that precedes YOUR
            # awakenings and tune the precursor detector to it (earlier, more accurate pre-emption).
            from sleepctl.learning.wake_causation import awakening_precursor_profile
            self._precursor_profile = awakening_precursor_profile(self.repo)
            self.cycle.controller.set_precursor_profile(self._precursor_profile)
        except Exception as exc:
            print(f"profile refresh skipped: {exc}", flush=True)
        # Re-assign/apply tonight's efficacy-trial arm now that a new night is starting (mirrors
        # the live daemon re-attaching profiles after each night ends).
        self._apply_efficacy_arm()

    def _learn_mode(self):
        """Tonight's night-mode for constraint-aware learning ('constrained'|'recovery'|'normal'),
        or None to pool across modes when the mode isn't set yet."""
        nt = (getattr(self.context, "night_type", None) or "").lower()
        return nt if nt in ("constrained", "recovery", "normal") else None

    def _refresh_hue(self) -> None:
        """(Re)build the Hue dawn driver from the stored config and toggle the orchestrator's
        light ramp accordingly. Cheap; rebuilds only when the config actually changes."""
        try:
            from app import services
            c = services._get_hue_config(self.repo)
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
            print(f"hue refresh skipped: {exc}", flush=True)

    def _drive_dawn(self, decision) -> None:
        if not self.hue_driver:
            return
        la = (decision.log_payload or {}).get("wake_action") if decision else None
        try:
            if la is None:                       # outside the wake window -> everything off
                self.hue_driver.set_level(0.0)
                self.hue_driver.set_therapy(False)
            else:
                self.hue_driver.set_level(float(la.get("light_level", 0.0)))   # sunrise ramp
                self.hue_driver.set_therapy(bool(la.get("should_wake")))       # therapy at wake
        except Exception as exc:
            print(f"hue drive skipped: {exc}", flush=True)

    def _capture_wake(self, decision, frame, now) -> None:
        """Record how the user was woken (stage, how early, forced) for the grogginess learner."""
        if decision is None or frame is None:
            return
        la = (decision.log_payload or {}).get("wake_action")
        if not la:
            return
        st = frame.stage.value if getattr(frame, "stage", None) else None
        if st and st.lower() not in ("awake", "unknown"):
            self._wake_last_stage = st                         # last sleep stage before surfacing
        # Capture at the moment of confirmation — the first "post_wake" (light dose held) or
        # "done" tick — NOT after the post-wake hold, so minutes_early/forced reflect the real
        # wake instant.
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
                "onset_warm_f": getattr(self, "_onset_warm_f", None),
                "night_type": getattr(self.context, "night_type", None)}

    def _flush_wake_log(self) -> None:
        if not self._pending_wake:
            return
        try:
            nights = self.repo.recent_nights(1)
            date = nights[-1].date if nights else datetime.now().date().isoformat()
            bridge.write_wake_log(self.repo.conn, {"date": date, **self._pending_wake})
        except Exception as exc:
            print(f"wake log skipped: {exc}", flush=True)
        finally:
            self._pending_wake, self._wake_last_stage = None, None

    def command_tick(self) -> None:
        """Fast path: apply queued overrides and, when one lands, actuate + snapshot now so
        manual temperature / power changes are reflected within ~1s (realtime feel)."""
        if not self._apply_commands():
            return
        frame, now = self._read()
        decision = None
        if self.power_on and not self.paused and not self.away:
            decision = self.cycle.decide(frame, self.context, now)
            self._maybe_replan_nap()
            if self.mode == "manual" and self.manual_target_f is not None:
                self.actuator.set_level(self.cycle.controller.thermal.to_level(self.manual_target_f))
        snapshot = self._snapshot(decision, frame)
        bridge.write_runtime_state(self.repo.conn, snapshot)
        self._record_state_history(snapshot)
        self.blackbox.record(self._blackbox_entry(decision, frame))

    # backward-compatible alias
    def tick(self) -> None:
        self.control_tick()

    def run(self, max_ticks=None) -> None:
        ticks = 0
        last_control = 0.0
        _write_daemon_heartbeat()   # first beat immediately so the watchdog sees us alive at once
        self._emit_event("lifecycle", "info", "daemon_started",
                         f"daemon started (simulate={self.simulate})",
                         {"simulate": self.simulate, "poll_seconds": self.poll_seconds})
        try:
            while True:
                _write_daemon_heartbeat()   # reliable file-based liveness signal for the watchdog
                now = time.monotonic()
                try:
                    if now - last_control >= self.poll_seconds:
                        self.control_tick()
                        last_control = now
                        ticks += 1
                    else:
                        self.command_tick()
                except Exception as exc:  # keep the daemon alive; surface via stale state
                    print(f"daemon tick error: {exc}", flush=True)
                    cat, sev = _classify_tick_error(exc)
                    self._emit_event(cat, sev, "tick_error", repr(exc))
                    self.blackbox.dump_crash()   # preserve the ~200 ticks leading up to this
                bridge.write_heartbeat("daemon")   # 2nd liveness signal for the diagnosis battery
                if max_ticks is not None and ticks >= max_ticks:
                    break
                time.sleep(self.command_poll_seconds)
        finally:
            self._emit_event("lifecycle", "info", "daemon_stopping", "daemon stopping")
            self.blackbox.dump_latest()   # clean-shutdown pre-history snapshot


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def main() -> None:
    # Windows stdout/stderr default to the cp1252 code page, which cannot encode the emoji /
    # degree symbols this daemon logs (e.g. "⚠", "°"). An unencodable log line raised
    # UnicodeEncodeError and killed the control loop — and then its crash handler logged the
    # exception repr (which still contained the offending char) and died too, crash-looping the
    # whole daemon every few minutes. Force UTF-8 with errors="replace" so a log line can never
    # crash the process, regardless of the console/redirect code page.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    # Beat from the first moment, from a thread of its own: start-up (profile loading, the
    # device connect) can take minutes, and a daemon that only beat once its loop ran was killed
    # by the watchdog after 45 s and failed every smoke test, so no build could stay deployed
    # (2026-09-25). A live process is what the heartbeat proves; whether the loop makes progress
    # is judged separately (runtime_state ticks), with a start-up allowance.
    import threading

    def _startup_beats() -> None:
        while True:
            _write_daemon_heartbeat()
            time.sleep(10)

    threading.Thread(target=_startup_beats, name="daemon-process-heartbeat", daemon=True).start()
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true",
                    help="drive the REAL Eight Sleep Pod (default: simulator)")
    ap.add_argument("--dry-run", action="store_true",
                    help="live mode but read-only: log decisions, send no device commands")
    ap.add_argument("--poll-seconds", type=float, default=30.0,
                    help="control-cycle cadence (manual overrides apply faster)")
    ap.add_argument("--command-poll-seconds", type=float, default=1.0,
                    help="override-queue poll cadence (realtime temp control)")
    ap.add_argument("--telemetry-seconds", type=float, default=15.0,
                    help="fast decoupled sensor-telemetry refresh cadence (live mode)")
    ap.add_argument("--max-ticks", type=int, default=None)
    args = ap.parse_args()

    # Env toggles let docker-compose enable live mode without changing the command.
    live = args.live or _env_truthy("SLEEPCTL_LIVE")
    dry_run = args.dry_run or _env_truthy("SLEEPCTL_DRY_RUN")

    if not live:
        DashboardDaemon(simulate=True, poll_seconds=args.poll_seconds,
                        command_poll_seconds=args.command_poll_seconds).run(args.max_ticks)
        return

    # --- live: drive the real Pod via the async client ----------------------------
    import asyncio

    # Stamp runtime_state.updated once at process start. Until a watchdog running older code
    # restarts itself, it judges tick progress on this row, which still holds the PREVIOUS
    # process's last tick, and would kill this one 45 s in; the stamp gives it the watchdog's
    # usual 300 s to finish starting (2026-09-25). Nothing else in the row changes.
    try:
        from datetime import datetime as _dt, timezone as _tz

        from app.db import connect as _connect
        _c = _connect()
        _c.execute("UPDATE runtime_state SET updated = ? WHERE id = 1",
                   (_dt.now(_tz.utc).isoformat(),))
        _c.commit()
        _c.close()
    except Exception:
        pass

    from sleepctl.adapters.credentials import load_credentials
    from sleepctl.config import AppConfig
    from app.db import get_repo
    from live_daemon import LiveDashboardDaemon

    creds = load_credentials(os.environ.get("EIGHTSLEEP_CREDENTIALS") or None)
    # A free-sleep Pod (Pod 3+ run locally): FREESLEEP_URL=http://<pod>:3000 drives it on the
    # LAN instead of Eight Sleep's cloud -- no Eight Sleep login needed.
    _freesleep_url = (os.environ.get("FREESLEEP_URL") or "").strip()
    if _freesleep_url and not creds.is_complete():
        creds.email = creds.email or "free-sleep"
        creds.password = creds.password or "free-sleep"
    if not creds.is_complete():
        print("[daemon] live mode requires Eight Sleep credentials "
              "(EIGHTSLEEP_EMAIL / EIGHTSLEEP_PASSWORD). Falling back to simulator.",
              flush=True)
        DashboardDaemon(simulate=True, poll_seconds=args.poll_seconds,
                        command_poll_seconds=args.command_poll_seconds).run(args.max_ticks)
        return

    # EIGHTSLEEP_CLIENT=direct (default) uses the bespoke low-latency client; "pyeight"
    # (or a direct-client import/connect failure) falls back to the pyEight-backed one.
    # We connect it here (one extra asyncio.run) so a bad direct-client connect is caught
    # and swapped out BEFORE LiveDashboardDaemon.run() commits to it for the night.
    _eight_side = os.environ.get("EIGHTSLEEP_SIDE") or creds.side
    _daemon_ref: dict = {}

    async def _run_live():
        # Build/validate the client ON THE DAEMON'S OWN EVENT LOOP. Previously the pre-connect used
        # a SEPARATE ``asyncio.run(build_eightsleep_client(...))``, which created the aiohttp
        # ClientSession on a loop that was then CLOSED -- so the very first request inside the
        # daemon's loop raised ``RuntimeError: Event loop is closed`` and killed the control loop
        # silently (the heartbeat thread kept beating, so the watchdog never restarted it and the
        # bed went uncontrolled). Building the client in the same loop the daemon runs on fixes it.
        # build_eightsleep_client already does the direct->pyEight fallback internally; the outer
        # except here only covers a hard import failure of the direct client.
        # Every night's raw Eight Sleep live stream, kept privately next to the database (training
        # data for the bed-only stager; git-ignored, never published).
        _db = os.environ.get("SLEEPCTL_DB", "")
        os.environ.setdefault("SLEEPCTL_EIGHT_LIVE_DIR", os.path.join(
            os.path.dirname(os.path.abspath(_db)) if _db else os.getcwd(), "pod_live"))

        async def _build():
            if _freesleep_url:
                from sleepctl.adapters.freesleep import FreeSleepClient
                from app import services as _svc
                _raw_repo = get_repo()
                c = FreeSleepClient(
                    _freesleep_url, side=(_eight_side or "right"),
                    timezone_name=creds.timezone,
                    raw_reader=lambda: _svc.read_pod_raw_state(_raw_repo.conn))
                await c.connect()
                print(f"[daemon] driving the Pod locally through free-sleep at {_freesleep_url}",
                      flush=True)
                return c
            try:
                from sleepctl.adapters.eightsleep_direct import build_eightsleep_client
            except Exception as exc:  # hard import failure of the direct client only
                print(f"[daemon] eightsleep_direct unavailable ({exc!r}); using pyEight client.",
                      flush=True)
                from sleepctl.adapters.eightsleep_cloud import EightSleepClient
                c = EightSleepClient(
                    email=creds.email, password=creds.password, timezone=creds.timezone,
                    side=_eight_side, client_id=creds.client_id,
                    client_secret=creds.client_secret,
                )
                await c.connect()
                return c
            return await build_eightsleep_client(
                creds.email, creds.password, creds.timezone, _eight_side,
                creds.client_id, creds.client_secret,
            )

        client = await connect_eight_with_backoff(_build, _wait_state_writer(get_repo()))
        # Environmental pre-compensation: enable the weather feed unless explicitly disabled.
        weather = None
        if os.environ.get("SLEEPCTL_WEATHER", "1") not in ("0", "false", "off"):
            try:
                from sleepctl.adapters.weather import OpenMeteoWeather
                lat = float(os.environ.get("SLEEPCTL_LAT", "42.3601"))
                lon = float(os.environ.get("SLEEPCTL_LON", "-71.0589"))
                weather = OpenMeteoWeather(latitude=lat, longitude=lon)
            except Exception as exc:
                print(f"[daemon] weather pre-compensation disabled: {exc}", flush=True)
        # Phone/independent-sensor fusion: the API writes the latest iPhone-accelerometer-derived
        # sample to the bridge; the daemon overlays its sub-minute movement onto the Pod frame.
        repo = get_repo()
        wearable = None
        if os.environ.get("SLEEPCTL_PHONE_SENSOR", "1") not in ("0", "false", "off"):
            try:
                from sleepctl.adapters.bcg import BridgeWearableSource
                wearable = BridgeWearableSource(repo)
            except Exception as exc:
                print(f"[daemon] phone-sensor fusion disabled: {exc}", flush=True)
        cfg = AppConfig.default()
        # Simple mode is an opt-in switch (Settings key simple_control, read each minute); the
        # live bed runs the full system by default (2026-12-05: "I want all the other stuff").
        # Your bedtime curve (docs/BEDTIME_CURVE.md) is on for the live bed; Settings turns it off.
        cfg.tunables.bedtime_curve_enabled = True
        daemon = LiveDashboardDaemon(cfg, client, repo, dry_run=dry_run,
                                     weather=weather, wearable=wearable)
        _daemon_ref["d"] = daemon
        await daemon.run(poll_seconds=args.poll_seconds,
                         command_poll_seconds=args.command_poll_seconds,
                         telemetry_seconds=args.telemetry_seconds,
                         max_ticks=args.max_ticks)

    # Durable crash/exit journal: the watchdog overwrites daemon.log/.err on every restart, so a
    # crash-loop leaves no trace. Append the real reason (a clean loop-exit OR a full traceback)
    # to .run/daemon-crash.log, which the /diag endpoint surfaces remotely.
    try:
        asyncio.run(_run_live())
        _crash_journal("run() RETURNED cleanly (control loop ended unexpectedly)")
    except BaseException as exc:  # noqa: BLE001 - we re-raise; just want the reason on disk
        import traceback
        _crash_journal(f"run() raised {type(exc).__name__}:\n{traceback.format_exc()}")
        try:
            _d = _daemon_ref.get("d")
            if _d is not None:
                _d.blackbox.dump_crash()   # preserve the ~200 ticks leading up to this crash
        except Exception:
            pass
        raise


# ------------------------------------------------- Eight Sleep refusing the connection
# 2026-11-18: Eight Sleep answered 403 to /users/me on every start-up. The daemon raised, died,
# was restarted by the watchdog ~90 s later and signed in again -- a login every minute and a
# half, which is the pattern most likely to keep an account blocked -- and because the control
# loop never ticked, the deploy that happened to be installing failed its smoke test and was
# rolled back for a fault that was not its own. Now a refused connection is waited out in-process
# with a growing gap (1, 2, 4 ... capped at 20 min), the process stays alive, and runtime_state
# says plainly what it is waiting for.
EIGHT_RETRY_FIRST_S = 60.0
EIGHT_RETRY_MAX_S = 1200.0


def _wait_state_writer(repo):
    def write(exc: BaseException, retry_in_s: float, attempt: int) -> None:
        try:
            bridge.write_runtime_state(repo.conn, {
                "state": "waiting_for_eight_sleep", "daemon_alive": True,
                "extra": {"eight_sleep_error": repr(exc)[:240], "retry_in_s": int(retry_in_s),
                          "attempt": attempt},
            })
        except Exception:
            pass
    return write


async def connect_eight_with_backoff(build, on_wait=None, *, first_s: float = EIGHT_RETRY_FIRST_S,
                                     max_s: float = EIGHT_RETRY_MAX_S, beat_s: float = 30.0,
                                     max_attempts: int | None = None, sleep=None):
    """Return ``await build()``, retrying a failed connect with a doubling gap instead of raising.

    ``on_wait(exc, retry_in_s, attempt)`` is called at each failure and every ``beat_s`` while
    waiting, so runtime_state keeps advancing and the watchdog sees a live, explained daemon."""
    import asyncio
    sleep = sleep or asyncio.sleep
    delay = first_s
    attempt = 0
    while True:
        attempt += 1
        try:
            return await build()
        except Exception as exc:
            if max_attempts is not None and attempt >= max_attempts:
                raise
            print(f"[daemon] Eight Sleep refused the connection ({exc!r}); trying again in "
                  f"{int(delay)} s (attempt {attempt}). Staying up rather than restarting into "
                  "another sign-in.", flush=True)
            waited = 0.0
            while waited < delay:
                if on_wait is not None:
                    on_wait(exc, delay - waited, attempt)
                step = min(beat_s, delay - waited)
                await sleep(step)
                waited += step
            delay = min(delay * 2, max_s)


def _crash_journal(msg: str) -> None:
    try:
        from datetime import datetime
        db = os.environ.get("SLEEPCTL_DB", "")
        run = os.path.join(os.path.dirname(db) if db else ".", ".run")
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "daemon-crash.log"), "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().isoformat()}  {msg}\n")
    except Exception:
        pass


if __name__ == "__main__":
    main()
