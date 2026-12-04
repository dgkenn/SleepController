"""Wake prevention: sustained signals only, a learned warm dose that ADDS to the phase schedule,
timed by the bed's measured reach time plus the skin lag, judged acted vs withheld at 45 min."""

import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

from sleepctl.config import AppConfig
from sleepctl.controller import controller as C
from sleepctl.controller.controller import SleepController
from sleepctl.controller.thermal_latency import POD3_MEASURED_CALIBRATION as CAL
from sleepctl.controller.thermal_latency import ThermalLatencyModel
from sleepctl.learning import prevention
from sleepctl.models import NightObjective, ThermalIntent


def _sustain(ctrl, cfg, raw, anticipatory=False):
    """Run the controller's sustain block exactly as written."""
    src = open(C.__file__).read()
    start = src.index("                raw_vote = risk.preempt")
    end = src.index("                    evidence_backed = False\n", start) + len(
        "                    evidence_backed = False\n")
    body = "\n".join(line[16:] for line in src[start:end].splitlines())
    risk = SimpleNamespace(preempt=raw, reasons=["anticipatory_cycle"] if anticipatory else [])
    env = {"self": ctrl, "cfg": cfg, "risk": risk,
           "precursor": SimpleNamespace(should_preempt=False),
           "arousal": SimpleNamespace(level=None), "frame": SimpleNamespace(stage=None),
           "ArousalLevel": SimpleNamespace(MICRO=object()), "SleepStage": C.SleepStage,
           "evidence_backed": raw}
    exec(body, env)
    return ctrl._preempt_cool


def test_a_one_tick_blip_does_not_move_the_bed_but_sustained_restlessness_does():
    cfg = AppConfig.default()
    ctrl = SleepController(cfg)
    assert _sustain(ctrl, cfg, True) is False            # 1 of 1
    assert _sustain(ctrl, cfg, False) is False
    assert _sustain(ctrl, cfg, True) is False            # 2 of 3
    assert _sustain(ctrl, cfg, True) is True             # 3 of 4: sustained


def test_a_predicted_window_starts_at_once():
    cfg = AppConfig.default()
    ctrl = SleepController(cfg)
    assert _sustain(ctrl, cfg, True, anticipatory=True) is True


def test_the_dose_adds_to_the_late_warmth_up_to_a_ceiling():
    cfg = AppConfig.default()
    ctrl = SleepController(cfg)
    th = ctrl.thermal
    n = th.profile.neutral_f
    th.phase_offset_f = 1.0
    th.settle_additive = False
    rescue = th.target_for(ThermalIntent.SETTLE_COOL, NightObjective.OPTIMIZE, hot_sleeper=False,
                           settle_nudge_f=1.0)
    th.settle_additive = True
    pre = th.target_for(ThermalIntent.SETTLE_COOL, NightObjective.OPTIMIZE, hot_sleeper=False,
                        settle_nudge_f=1.0)
    assert abs(rescue - (n + 1.0)) < 1e-6                 # the larger of the two
    assert abs(pre - (n + 2.0)) < 1e-6                    # added
    th.phase_offset_f = 2.0
    capped = th.target_for(ThermalIntent.SETTLE_COOL, NightObjective.OPTIMIZE, hot_sleeper=False,
                           settle_nudge_f=1.5)
    assert abs(capped - (n + cfg.tunables.preempt_max_total_f)) < 1e-6


def test_each_episode_draws_its_dose_from_the_learned_policy_reproducibly():
    cfg = AppConfig.default()
    ctrl = SleepController(cfg)
    assert ctrl._episode_dose(datetime(2026, 12, 3, 3, 0), cfg) is None    # no policy yet
    ctrl.preempt_dose_policy = {0.5: (2.0, 30.0), 1.0: (40.0, 2.0), 1.5: (2.0, 30.0)}
    t = datetime(2026, 12, 3, 3, 0)
    assert ctrl._episode_dose(t, cfg) == 1.0
    assert ctrl._episode_dose(t, cfg) == ctrl._episode_dose(t, cfg)
    ctrl._preempt_episode = {"act": True, "dose": 1.5}
    assert ctrl._preempt_nudge_f(cfg) == 1.5


def test_the_warmth_starts_early_by_the_beds_reach_time_and_the_skin_lag():
    cfg = AppConfig.default()
    ctrl = SleepController(cfg)
    ctrl.induction_latency = ThermalLatencyModel.from_rates(
        CAL["heat_levels_per_min"], CAL["cool_levels_per_min"], CAL["heat_lag_min"],
        CAL["cool_lag_min"])
    lead = ctrl._prevention_lead_min(cfg)
    assert cfg.tunables.thermal_response_lag_min + 3.0 < lead < 25.0
    assert C.PREEMPT_EVENT_HORIZON_MIN == 45.0


def _ledger():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE steer_events (maneuver TEXT, applied INT, caused_wake INT, dose_f REAL,"
              " ts TEXT, resolved INT, night_date TEXT)")
    c.execute("CREATE TABLE raw_samples (ts TEXT, wake_event INT)")
    return c


def test_the_policy_and_the_verdict_come_from_the_ledger():
    c = _ledger()
    t0 = datetime.now() - timedelta(days=2)
    rows = []
    for i in range(20):        # acted at +1.0: 2/20 woke; withheld: 10/20 woke; +0.5: 3/10 woke
        rows.append(("preempt", 1, int(i < 2), 1.0))
        rows.append(("preempt", 0, int(i < 10), None))
    rows += [("preempt", 1, int(i < 3), 0.5) for i in range(10)]
    for k, (m, a, w, d) in enumerate(rows):
        c.execute("INSERT INTO steer_events VALUES (?,?,?,?,?,1,NULL)",
                  (m, a, w, d, (t0 + timedelta(minutes=10 * k)).isoformat()))
    pol = prevention.dose_policy(c, [0.5, 1.0, 1.5])
    mean = {d: a / (a + b) for d, (a, b) in pol.items()}
    assert mean[1.0] > mean[0.5]
    s = prevention.summary(c)
    assert s["acted"] == 30 and s["withheld"] == 20
    assert s["verdict"] == "prevents awakenings"
    assert s["by_dose"]["+1.0"]["episodes"] == 20


def test_the_cover_under_the_body_is_not_read_as_running_warm():
    """2026-12-02: the Pod 3 read 79-86 F under the body all night; as comfort evidence it kept
    pre-emption on for 6.5 h and, a pre-empt warming this user, held the bed ~1.2 F warmer."""
    from sleepctl.controller.wake_risk import WakeRiskAssessor
    from sleepctl.models import SensorFrame, SleepStage
    now = datetime(2026, 12, 3, 2, 0)
    f = SensorFrame(timestamp=now, stage=SleepStage.LIGHT, heart_rate=55, movement=0.02,
                    bed_temp_f=84.0, presence=True)
    cfg = AppConfig.default()
    risk = WakeRiskAssessor(cfg).assess(f, [f] * 6, now, target_temp_f=71.7,
                                        sleep_hr_baseline=55, minutes_since_onset=180)
    assert "running_warm" not in risk.reasons
    cfg.tunables.bed_temp_comfort_signals = True
    risk = WakeRiskAssessor(cfg).assess(f, [f] * 6, now, target_temp_f=71.7,
                                        sleep_hr_baseline=55, minutes_since_onset=180)
    assert "running_warm" in risk.reasons


def test_a_heat_caused_preempt_never_warms():
    """Decided once, at the episode's start: a heat-held episode holds throughout, an acted one
    delivers its logged dose throughout (2026-12-04 break test: they used to switch mid-way)."""
    cfg = AppConfig.default()
    ctrl = SleepController(cfg)
    ctrl._preempt_episode = {"act": True, "dose": 1.5, "heat_hold": True}
    ctrl.last_wake_risk = SimpleNamespace(reasons=["hr_creep"])
    assert ctrl._preempt_nudge_f(cfg) == 0.0
    ctrl._preempt_episode = {"act": True, "dose": 1.5}
    ctrl.last_wake_risk = SimpleNamespace(reasons=["running_warm"])
    assert ctrl._preempt_nudge_f(cfg) == 1.5
    ctrl._preempt_episode = None                       # no episode: a heat sign still holds
    assert ctrl._preempt_nudge_f(cfg) == 0.0


def test_a_profile_that_tiles_the_night_does_not_anticipate():
    """22 'recurring' times, one every 30 min: no longer a moment, so no anticipatory window."""
    from sleepctl.controller.wake_risk import WakeProfile
    p = WakeProfile.evidence_default()
    p.awakening_minutes = [m for m in range(15, 1440, 30) if m >= 21 * 60 or m < 8 * 60]
    now = datetime(2026, 12, 4, 2, 10)
    eta, wtype = p.next_window_eta(now, minutes_since_onset=30)
    assert wtype != "recurring"
    p.awakening_minutes = [2 * 60 + 15, 4 * 60 + 45]      # two real clusters still count
    assert p.next_window_eta(now, minutes_since_onset=30) == (5.0, "recurring")
