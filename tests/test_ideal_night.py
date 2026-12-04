"""Tonight's ideal architecture from onset to the alarm, the deviation rules (band, persistence,
hysteresis), the staging trust gate, and the bounded deepen in scheduled mode."""

import json
import sqlite3
from datetime import datetime, timedelta

from sleepctl.benchmarks import NightMode, targets_for
from sleepctl.config import AppConfig
from sleepctl.controller.architecture import ArchitectureSteering
from sleepctl.controller.controller import SleepController
from sleepctl.controller.ideal_night import build_template
from sleepctl.controller.maintenance import MaintenanceRoutine
from sleepctl.models import NightObjective, SensorFrame, SleepStage, ThermalIntent


def _frame(ts, stage):
    return SensorFrame(timestamp=ts, stage=stage, stage_confidence=0.8, heart_rate=54, hrv=60,
                       respiratory_rate=14.0, movement=0.05, presence=True, bed_temp_f=70.0,
                       room_temp_f=67.0)


# ---- the template ----------------------------------------------------------------------------
def test_deep_is_front_loaded_in_absolute_time_and_rem_is_late():
    t = build_template(targets_for(NightMode.NORMAL), need_min=480)
    assert t.deep_by(10) == 0.0                         # no N3 in the first minutes
    assert t.rem_by(60) == 0.0                          # no REM before the first cycle ends
    # about half of a full night's deep by the end of cycle 1, about 80% by the end of cycle 2
    assert 0.4 <= t.deep_by(90) / t.deep_full_min <= 0.6
    assert 0.7 <= t.deep_by(180) / t.deep_full_min <= 0.9
    # under a third of REM in the first half of the night
    assert t.rem_by(240) / t.rem_full_min < 0.35
    assert abs(t.deep_by(480) - t.deep_full_min) < 1e-6
    assert abs(t.rem_by(480) - t.rem_full_min) < 1e-6


def test_the_alarm_truncates_rem_not_deep():
    tgt = targets_for(NightMode.NORMAL)
    full = build_template(tgt, need_min=480)
    short = build_template(tgt, need_min=480, available_min=300)   # alarm 5 h after onset
    # The curve itself does not depend on the alarm...
    assert short.deep_by(120) == full.deep_by(120)
    assert short.rem_by(200) == full.rem_by(200)
    # ...the alarm decides where it stops: most deep survives, about half the REM goes.
    s = short.summary()
    assert s["deep_kept_frac"] >= 0.85
    assert 0.35 <= s["rem_kept_frac"] <= 0.6
    assert s["cycles"] == round(300 / 90, 2)


def test_an_inflated_night_estimate_no_longer_inflates_the_deep_curve():
    """The plan is made when the alarm is set (early evening), so its estimate could be ~13 h.
    The deep curve must not grow with it."""
    s = ArchitectureSteering(AppConfig.default())
    tgt = targets_for(NightMode.NORMAL)
    a = s.build_template(tgt, available_min=420)
    b = s.build_template(tgt, available_min=790)
    assert a.deep_by(60) == b.deep_by(60)


def test_controller_uses_onset_to_alarm_as_the_night():
    ctrl = SleepController(AppConfig.default())
    ctrl.set_night_targets(targets_for(NightMode.NORMAL), est_sleep_min=790)
    onset = datetime(2026, 12, 2, 23, 40)
    ctrl._sleep_onset_time = onset
    wake = onset + timedelta(hours=7, minutes=10)
    assert abs(ctrl.available_sleep_min(wake) - 430) < 1e-6
    assert ctrl.ideal_night(wake)["night_min"] == 430
    assert ctrl.available_sleep_min(None) is None


# ---- deviation rules -------------------------------------------------------------------------
def test_small_deficits_are_noise_and_a_running_maneuver_has_hysteresis():
    s = ArchitectureSteering(AppConfig.default())
    tgt = targets_for(NightMode.NORMAL)
    kw = dict(est_sleep_min=420, rem_min_so_far=0.0, targets=tgt, risk_low=True)
    ideal = s.build_template(tgt, available_min=420).deep_by(70)
    # 8 min behind: inside the band -> hold
    d = s.evaluate(minutes_since_onset=70, deep_min_so_far=ideal - 8,
                   current_stage=SleepStage.LIGHT, **kw)
    assert d.maneuver == "hold"
    # the same 8 min while a maneuver runs: above half the band -> keep going, even on a REM flicker
    d = s.evaluate(minutes_since_onset=70, deep_min_so_far=ideal - 8,
                   current_stage=SleepStage.REM, latched=True, **kw)
    assert d.maneuver == "deepen"
    # under half the band -> it ends
    d = s.evaluate(minutes_since_onset=70, deep_min_so_far=ideal - 4,
                   current_stage=SleepStage.LIGHT, latched=True, **kw)
    assert d.maneuver != "deepen"


def test_no_deepening_after_cycle_two_even_on_a_long_night():
    s = ArchitectureSteering(AppConfig.default())
    tgt = targets_for(NightMode.RECOVERY)
    d = s.evaluate(minutes_since_onset=200, est_sleep_min=600, deep_min_so_far=0.0,
                   rem_min_so_far=0.0, current_stage=SleepStage.LIGHT, targets=tgt,
                   risk_low=True, available_min=600)
    assert d.maneuver != "deepen"


# ---- trust gate ------------------------------------------------------------------------------
def _ctrl_at_deficit(trusted: bool):
    cfg = AppConfig.default()
    assert cfg.tunables.stage_label_actuation is False
    ctrl = SleepController(cfg)
    ctrl.set_night_targets(targets_for(NightMode.NORMAL), est_sleep_min=420)
    onset = datetime(2026, 12, 2, 23, 0)
    ctrl._sleep_onset_time = onset
    ctrl.labels_trusted = trusted
    out = None
    for m in (50, 55, 61):
        now = onset + timedelta(minutes=m)
        out = ctrl._evaluate_steering(now, _frame(now, SleepStage.LIGHT), wake_detected=False,
                                      minutes_in_bed=m + 5)
    return ctrl, out


def test_untrusted_labels_shadow_only_and_trusted_labels_act():
    ctrl, out = _ctrl_at_deficit(trusted=False)
    assert out is False and ctrl._deepen_active is True       # judged and logged, not acted on
    ctrl, out = _ctrl_at_deficit(trusted=True)
    assert out is True


def test_scheduled_maintenance_honours_an_actuated_deepen_and_bounds_it():
    cfg = AppConfig.default()
    m = MaintenanceRoutine(cfg)
    f = _frame(datetime(2026, 12, 3, 0, 10), SleepStage.LIGHT)
    assert m.step(f, NightObjective.OPTIMIZE, deepen=True) is ThermalIntent.DEEP_BIAS_COOL
    assert m.step(f, NightObjective.OPTIMIZE, deepen=True, preempt_cool=True) \
        is ThermalIntent.SETTLE_COOL
    ctrl = SleepController(cfg)
    th = ctrl.thermal
    neutral = th.target_for(ThermalIntent.NEUTRAL, NightObjective.OPTIMIZE, hot_sleeper=False)
    deep = th.target_for(ThermalIntent.DEEP_BIAS_COOL, NightObjective.OPTIMIZE, hot_sleeper=False)
    assert neutral - cfg.tunables.steer_deepen_max_drop_f - 1e-6 <= deep <= neutral


def _consensus_conn(kappas):
    from sleepctl.learning import wearable_consensus as wc
    conn = sqlite3.connect(":memory:")
    wc.ensure_schema(conn)
    rep = {"nights": [{"night_date": f"2026-11-{i + 1:02d}", "kappa": {"ours~consensus": k}}
                      for i, k in enumerate(kappas)]}
    conn.execute("INSERT OR REPLACE INTO staging_consensus (id, report) VALUES (1, ?)",
                 (json.dumps(rep),))
    return conn


def test_staging_trust_gate():
    from sleepctl.learning.wearable_consensus import staging_trust
    assert staging_trust(sqlite3.connect(":memory:"))["trusted"] is False
    assert staging_trust(_consensus_conn([0.1, 0.2, 0.05]))["trusted"] is False
    assert staging_trust(_consensus_conn([0.5, 0.45, 0.6]))["trusted"] is True
    # only the latest 7 nights count: old good nights do not carry a bad recent run
    assert staging_trust(_consensus_conn([0.7] * 5 + [0.1] * 7))["trusted"] is False


def test_a_manual_night_logs_maneuvers_as_not_applied():
    ctrl, _ = _ctrl_at_deficit(trusted=True)
    ctrl.actuation_suspended = True
    ctrl.pending_steer_event = None          # the helper's own (auto-mode) evaluation
    ctrl._deepen_active = False
    onset = ctrl._sleep_onset_time
    now = onset + timedelta(minutes=62)
    assert ctrl._evaluate_steering(now, _frame(now, SleepStage.LIGHT), wake_detected=False,
                                   minutes_in_bed=67) is False
    # ...and not logged at all: in Manual the bed is not ours to steer, so there is no
    # shadow/control arm either (2026-12-03: 20 such events skewed the comparison)
    assert getattr(ctrl, "pending_steer_event", None) is None
