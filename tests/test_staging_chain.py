"""The live staging chain additions (2026-12-15): never unknown in session, late Eight Sleep
backfill + nowcast, the deep under-call, personal transitions, probabilities for steering.

All synthetic: no recorded night, no personal numbers.
"""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from sleepctl.config import AppConfig
from sleepctl.controller import stage_prior as sp
from sleepctl.controller.architecture import SteerDecision
from sleepctl.controller.controller import SleepController
from sleepctl.controller.deep_signature import DeepSignature, rmssd
from sleepctl.controller.stage_evidence import adjust
from sleepctl.models import ContextRecord, ControllerState, SensorFrame, SleepStage

ENTRY = datetime(2026, 12, 6, 23, 0)
WAKE = datetime(2026, 12, 7, 7, 0)


def _ctl(**tun):
    cfg = AppConfig()
    for k, v in tun.items():
        setattr(cfg.tunables, k, v)
    c = SleepController(cfg)
    c.thermal.set_measured_neutral(81.0)
    c.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0, "neutral_f": 81.0}
    c.autopilot_offsets = {"early": -0.5, "middle": 0.0, "late": 1.0}
    c.assumed_onset_latency_min = 20.0
    c._last_target_f = 81.0
    return c


def _blind(ts):
    return SensorFrame(timestamp=ts, presence=True, data_age_seconds=5.0)


def _run(c, start, until, frame=_blind, step_min=1.0):
    ctx = ContextRecord(date="2026-12-06", required_wake_time=WAKE)
    out, recent, t = [], [], start
    while t <= until:
        f = frame(t)
        out.append((f, c.decide(f, ctx, recent[-30:], t)))
        recent.append(f)
        t += timedelta(minutes=step_min)
    return out


# ------------------------------------------------------------------ #2 never unknown in session
def test_two_hours_without_heart_rate_after_onset_are_staged_weakly():
    c = _ctl()
    out = _run(c, ENTRY, ENTRY + timedelta(minutes=150))
    onset = c.sleep_onset_time
    assert onset is not None
    after = [(f, d) for f, d in out if f.timestamp >= onset + timedelta(minutes=1)
             and d.state is ControllerState.MAINTENANCE]
    assert len(after) > 100
    for f, d in after:
        assert f.stage is not SleepStage.UNKNOWN
        assert f.stage_confidence <= sp.WEAK_CONF_CAP
        assert d.log_payload["stage_source"] == "prior"
        assert d.log_payload["stage_chain"]["weak"] is True
    stages = {f.stage for f, _ in after}
    assert SleepStage.DEEP in stages and SleepStage.LIGHT in stages
    # deep accrued from the prior: the steering's deficit no longer counts it as missing
    assert c._arch_deep_min > 10.0


def test_before_onset_and_out_of_bed_stay_unknown():
    c = _ctl()
    out = _run(c, ENTRY, ENTRY + timedelta(minutes=15))
    assert all(f.stage is SleepStage.UNKNOWN for f, _ in out)
    c2 = _ctl()
    _run(c2, ENTRY, ENTRY + timedelta(minutes=60))
    t = ENTRY + timedelta(minutes=61)
    f = SensorFrame(timestamp=t, presence=False, data_age_seconds=5.0)
    c2.decide(f, ContextRecord(date="2026-12-06", required_wake_time=WAKE), [], t)
    assert f.stage is SleepStage.UNKNOWN


def test_the_weak_stage_changes_no_temperature():
    a, b = _ctl(), _ctl(stage_prior_fill=False)
    oa = _run(a, ENTRY, ENTRY + timedelta(minutes=180))
    ob = _run(b, ENTRY, ENTRY + timedelta(minutes=180))
    assert [d.target_temp_f for _, d in oa] == [d.target_temp_f for _, d in ob]
    assert [d.thermal_intent for _, d in oa] == [d.thermal_intent for _, d in ob]
    assert any(f.stage is SleepStage.UNKNOWN for f, _ in ob[30:])


def test_weak_frames_are_masked_for_actuation():
    c = _ctl()
    f = SensorFrame(timestamp=ENTRY, stage=SleepStage.DEEP, stage_confidence=0.3)
    f.stage_weak = True
    m = c._weak_masked(f)
    assert m.stage is SleepStage.UNKNOWN and f.stage is SleepStage.DEEP


# ------------------------------------------------------------------ #1 backfill + nowcast
def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


def test_late_eight_sleep_segments_backfill_the_architecture():
    c = _ctl()
    _run(c, ENTRY, ENTRY + timedelta(minutes=100))
    onset = c.sleep_onset_time
    before = (c._arch_deep_min, c._arch_rem_min, c._arch_light_min)
    # Eight Sleep, 35 min late: light 0-15, deep 15-55 after onset (local naive -> aware)
    segs = [{"start": _iso((onset + timedelta(minutes=0)).astimezone()),
             "end": _iso((onset + timedelta(minutes=15)).astimezone()), "stage": "light"},
            {"start": _iso((onset + timedelta(minutes=15)).astimezone()),
             "end": _iso((onset + timedelta(minutes=55)).astimezone()), "stage": "deep"}]

    def frame(ts):
        f = _blind(ts)
        f.pod_stage_segments = segs
        return f
    _run(c, ENTRY + timedelta(minutes=101), ENTRY + timedelta(minutes=101), frame=frame)
    assert c.last_backfill is not None
    # 0-55 min after onset now reads Eight Sleep's: 40 min deep, 15 light (within rounding)
    total = c._arch_deep_min + c._arch_rem_min + c._arch_light_min
    assert abs(total - (sum(before) + 1.0)) < 2.0          # replaced, not added on top
    led = [v for k, v in c._stage_ledger.items()
           if (onset + timedelta(minutes=16)).timestamp() // 60 <= k
           < (onset + timedelta(minutes=54)).timestamp() // 60]
    assert led and all(set(cell) == {"deep"} for cell in led)


def test_nowcast_continues_the_cycle_from_a_late_stage():
    h = sp.PodStageHistory()
    onset = datetime(2026, 12, 6, 23, 20)
    segs = [{"start": onset, "end": onset + timedelta(minutes=20), "stage": "light"},
            {"start": onset + timedelta(minutes=20), "end": onset + timedelta(minutes=60),
             "stage": "deep"}]
    h.ingest(segs, onset)
    # 5 min after the deep run was last seen it is most likely still deep
    p, age = sp.nowcast(h, onset + timedelta(minutes=65), onset)
    assert sp.argmax(p) == "deep" and age == pytest.approx(5.0)
    # 40 min later the deep bout has most likely ended: the cycle prior takes over
    p2, _ = sp.nowcast(h, onset + timedelta(minutes=100), onset)
    assert p2["deep"] < p["deep"]
    assert sp.argmax(p2) in ("light", "rem")
    # too old: nothing
    assert sp.nowcast(h, onset + timedelta(minutes=300), onset) is None


def test_rem_bout_anchors_the_next_cycle():
    h = sp.PodStageHistory()
    onset = datetime(2026, 12, 6, 23, 0)
    h.ingest([{"start": onset + timedelta(minutes=70), "end": onset + timedelta(minutes=85),
               "stage": "rem"}], onset)
    anchor, k = h.cycle_anchor(onset)
    assert anchor == onset + timedelta(minutes=85) and k == 1


def test_nowcast_is_used_without_heart_rate_and_fused_with_it():
    c = _ctl()
    _run(c, ENTRY, ENTRY + timedelta(minutes=60))
    onset = c.sleep_onset_time
    segs = [{"start": onset, "end": onset + timedelta(minutes=30), "stage": "deep"}]

    def frame(ts):
        f = _blind(ts)
        f.pod_stage_segments = segs
        return f
    out = _run(c, ENTRY + timedelta(minutes=61), ENTRY + timedelta(minutes=62), frame=frame)
    f, d = out[-1]
    assert d.log_payload["stage_source"] == "nowcast"
    assert f.stage_confidence <= sp.WEAK_CONF_CAP
    # fusion: a live stager that leans light by a little is pulled to deep by a fresh nowcast
    live = {"awake": 0.05, "light": 0.5, "deep": 0.4, "rem": 0.05}
    nc = {"awake": 0.0, "light": 0.1, "deep": 0.85, "rem": 0.05}
    fused = sp.fuse(live, nc, 1.0)
    assert sp.argmax(fused) == "deep" and fused["awake"] == pytest.approx(0.05)
    assert sp.fuse(live, nc, 0.0) == live


def test_ingest_replaces_a_restaged_stretch():
    h = sp.PodStageHistory()
    t0 = datetime(2026, 12, 6, 23, 0)
    h.ingest([{"start": t0, "end": t0 + timedelta(minutes=30), "stage": "light"}])
    new = h.ingest([{"start": t0, "end": t0 + timedelta(minutes=10), "stage": "light"},
                    {"start": t0 + timedelta(minutes=10), "end": t0 + timedelta(minutes=30),
                     "stage": "deep"}])
    assert len(h.segments) == 2 and len(new) == 2
    assert h.ingest([{"start": t0, "end": t0 + timedelta(minutes=10), "stage": "light"},
                     {"start": t0 + timedelta(minutes=10), "end": t0 + timedelta(minutes=30),
                      "stage": "deep"}]) == []


# ------------------------------------------------------------------ #6 deep under-call
def test_class_prior_shift_lifts_deep_only_where_the_stager_gives_it_mass():
    target = {"light": 0.61, "deep": 0.17, "rem": 0.22}
    model = {"light": 0.85, "deep": 0.04, "rem": 0.11}
    p = {"awake": 0.1, "light": 0.6, "deep": 0.25, "rem": 0.05}
    q = sp.prior_shift(p, target, model)
    assert sp.argmax(q) == "deep" and q["awake"] == pytest.approx(0.1)
    weak = {"awake": 0.1, "light": 0.8, "deep": 0.05, "rem": 0.05}
    assert sp.argmax(sp.prior_shift(weak, target, model)) == "light"


def test_context_priors_are_bounded():
    m = sp.context_multipliers(now=datetime(2026, 12, 7, 5, 0), minutes_since_onset=60,
                               sleep_debt_min=500, caffeine=True, alcohol=True, bed_temp_f=99)
    assert all(0.7 <= v <= 1.3 for v in m.values())
    assert m["rem"] < 1.0                     # alcohol early outweighs the morning REM lift


def _rr(t_end, n=400, jitter=40.0):
    out, t = [], t_end - n
    import math
    for i in range(n):
        out.append((t + i, 1000.0 + jitter * math.sin(i * 1.3)))
    return out


def _deep_frame(ts, hr=52.0, counts=0.5):
    f = SensorFrame(timestamp=ts, heart_rate=hr, movement=0.01, presence=True)
    u = ts.timestamp()
    f.activity_units = "counts"
    f.activity_history = [(u - i * 5, counts) for i in range(60)]
    f.rr_history = _rr(u)
    return f


def test_deep_signature_upgrades_light_with_moderate_confidence():
    cfg = AppConfig()
    ds = DeepSignature()
    ds._rmssd = [20.0] * 10                   # tonight so far: lower vagal tone
    t = datetime(2026, 12, 7, 0, 30)
    f = _deep_frame(t)
    sig = ds.assess(f, [], cfg, hr_base=55.0, hrv_base=None,
                    breathing={"t": t.timestamp(), "cv": 0.06}, now_unix=t.timestamp())
    assert sig["deep"] and sig["still"] and sig["hr_low"]
    st, conf, src = ds.apply((SleepStage.LIGHT, 0.6, "openvitals"), sig)
    assert st is SleepStage.DEEP and conf == 0.5 and src == "openvitals"
    assert ds.last_applied == "deep_signature"
    # moving, or HR above baseline, or off the arm: no upgrade
    assert not ds.assess(_deep_frame(t, counts=12.0), [], cfg, 55.0, None, None)["deep"]
    assert not ds.assess(_deep_frame(t, hr=60.0), [], cfg, 55.0, None, None)["deep"]
    g = _deep_frame(t)
    g.wearable_off_arm = True
    assert not ds.assess(g, [], cfg, 55.0, None, None)["deep"]


def test_no_signature_without_a_vagal_or_breathing_marker():
    cfg = AppConfig()
    ds = DeepSignature()
    t = datetime(2026, 12, 7, 0, 30)
    f = _deep_frame(t)
    f.rr_history = None
    assert not ds.assess(f, [], cfg, 55.0, None, None)["deep"]


def test_rmssd_and_steady_rem_doubt():
    assert rmssd(_rr(1000.0)) > 10.0
    cfg = AppConfig()
    ds = DeepSignature()
    t = datetime(2026, 12, 7, 3, 0)
    f = SensorFrame(timestamp=t, heart_rate=56.0, movement=0.0)
    f.hr_history = [(t.timestamp() - i * 10, 56.0 + (0.1 if i % 2 else 0.0)) for i in range(30)]
    sig = ds.assess(f, [], cfg, 60.0, None, {"t": t.timestamp(), "cv": 0.05}, t.timestamp())
    assert sig["rem_doubt"]
    assert ds.apply((SleepStage.REM, 0.5, "model"), sig)[0] is SleepStage.LIGHT
    assert ds.apply((SleepStage.REM, 0.7, "model"), sig)[0] is SleepStage.REM


def test_evidence_snoring_doubts_rem_and_a_disturbance_doubts_deep():
    now = datetime(2026, 12, 7, 2, 0)
    snore = [{"kind": "snore", "ts": now - timedelta(seconds=30)}]
    assert adjust((SleepStage.REM, 0.5, "m"), snore, None, now)[0] is SleepStage.LIGHT
    cough = [{"kind": "cough", "ts": now - timedelta(seconds=30)}]
    assert adjust((SleepStage.DEEP, 0.5, "m"), cough, None, now)[0] is SleepStage.LIGHT
    assert adjust((SleepStage.LIGHT, 0.5, "m"), cough, None, now)[0] is SleepStage.LIGHT


# ------------------------------------------------------------------ #7 personal transitions
def _consensus_db(nights: int):
    from sleepctl.learning.wearable_consensus import ensure_schema
    conn = sqlite3.connect(":memory:")
    ensure_schema(conn)
    # each night: 100-min cycles (light 40 / deep 25 / light 15 / rem 20 min) x 4
    pattern = ["light"] * 80 + ["deep"] * 50 + ["light"] * 30 + ["rem"] * 40
    rows = []
    for n in range(nights):
        base = 1_800_000_000 + n * 86400
        seq = pattern * 4
        for i, st in enumerate(seq):
            rows.append((f"2026-11-{n + 1:02d}", base + 30 * i, "x", 30.0, st, 0.9))
    conn.executemany("INSERT INTO consensus_hypnogram (night_date, epoch_unix, epoch_ts, epoch_s, "
                     "stage, confidence) VALUES (?,?,?,?,?,?)", rows)
    conn.commit()
    return conn


def test_personal_transitions_shrink_and_switch_after_enough_nights():
    from sleepctl.learning.personal_staging import MIN_NIGHTS, POP_TRANS, learn, load, refresh
    few = learn(_consensus_db(MIN_NIGHTS - 1))
    assert few["in_use"] == "population" and few["cycle_min"] == 90.0
    assert few["trans"] == [list(r) for r in POP_TRANS]
    many = learn(_consensus_db(MIN_NIGHTS + 3))
    assert many["in_use"] == "personal"
    assert 90.0 < many["cycle_min"] < 100.0          # 100-min cycles, shrunk toward 90
    # shares move toward the synthetic 25% deep, but stay shrunk toward the norm
    assert 0.17 < many["shares"]["deep"] < 0.25
    # a row is a blend: deep->deep stays between population and the synthetic 49/50
    assert POP_TRANS[2][2] < many["trans"][2][2] < 0.99
    conn = _consensus_db(MIN_NIGHTS + 3)
    prof = refresh(conn)
    assert load(conn)["in_use"] == prof["in_use"] == "personal"


def test_personal_profile_reaches_the_bout_model():
    trans = [[0.9, 0.1, 0, 0], [0.01, 0.97, 0.01, 0.01], [0, 0.02, 0.98, 0], [0, 0.05, 0, 0.95]]
    assert sp.bout_minutes("deep", trans) == pytest.approx(25.0)
    assert sp.bout_minutes("deep", None, cycle_index=1) == sp.DEFAULT_BOUT_MIN["deep"]


# ------------------------------------------------------------------ #8 probabilities -> steering
def test_est_is_a_backwards_compatible_tuple():
    e = sp.Est(SleepStage.LIGHT, 0.6, "model", {"wake": 0.1, "light": 0.6, "deep": 0.2, "rem": 0.1})
    stage, conf, src = e
    assert e == (SleepStage.LIGHT, 0.6, "model")
    assert e.probs["awake"] == pytest.approx(0.1)
    r = sp.reconcile(e.probs, SleepStage.DEEP, 0.5)
    assert sp.argmax(r) == "deep"
    assert sp.reconcile(None, SleepStage.DEEP, 0.5) is None


def _steer(maneuver):
    return SteerDecision(maneuver, 20.0, 0.0, 0.2, False, True, "x")


def test_steering_is_gated_by_probabilities_and_never_strengthened():
    c = _ctl()
    cfg = c.cfg
    f = SensorFrame(timestamp=ENTRY, stage=SleepStage.LIGHT, stage_confidence=0.5)
    # no probabilities: untouched
    assert c._gate_steer_by_probs(_steer("deepen"), f, cfg).maneuver == "deepen"
    assert c._deepen_scale(f, True, cfg) == 1.0
    f.stage_probs = {"awake": 0.1, "light": 0.45, "deep": 0.3, "rem": 0.15}
    assert c._gate_steer_by_probs(_steer("deepen"), f, cfg).maneuver == "hold"
    f.stage_probs = {"awake": 0.05, "light": 0.8, "deep": 0.1, "rem": 0.05}
    assert c._gate_steer_by_probs(_steer("deepen"), f, cfg).maneuver == "deepen"
    assert c._deepen_scale(f, True, cfg) == 1.0
    f.stage_probs = {"awake": 0.05, "light": 0.56, "deep": 0.3, "rem": 0.09}
    assert 0.7 < c._deepen_scale(f, True, cfg) < 1.0
    # defend needs its own stage probable
    g = SensorFrame(timestamp=ENTRY, stage=SleepStage.DEEP, stage_confidence=0.5)
    g.stage_probs = {"awake": 0.05, "light": 0.5, "deep": 0.4, "rem": 0.05}
    assert c._gate_steer_by_probs(_steer("defend_deep"), g, cfg).maneuver == "hold"
    assert c._maintenance_frame(g, cfg).stage is SleepStage.UNKNOWN
    g.stage_probs = {"awake": 0.05, "light": 0.2, "deep": 0.7, "rem": 0.05}
    assert c._maintenance_frame(g, cfg) is g


def test_deepen_scale_only_moves_the_cool_toward_neutral():
    from sleepctl.models import NightObjective, ThermalIntent
    c = _ctl()
    obj = NightObjective.MAX_RECOVERY if hasattr(NightObjective, "MAX_RECOVERY") else list(NightObjective)[0]
    full = c.thermal.target_for(ThermalIntent.DEEP_BIAS_COOL, obj, True, 81.0)
    c.thermal.deepen_scale = 0.5
    half = c.thermal.target_for(ThermalIntent.DEEP_BIAS_COOL, obj, True, 81.0)
    c.thermal.deepen_scale = 1.0
    neutral = c.thermal.target_for(ThermalIntent.NEUTRAL, obj, True, 81.0)
    assert full <= half <= max(neutral, full)


def test_probabilities_are_on_the_decision_with_a_live_stager(monkeypatch):
    from sleepctl.controller import controller as ctl_mod

    def fake(frame, *a, **k):
        return sp.Est(SleepStage.LIGHT, 0.55, "openvitals",
                      {"awake": 0.05, "light": 0.55, "deep": 0.3, "rem": 0.1})
    monkeypatch.setattr(ctl_mod, "estimate_sleep_stage", fake)
    c = _ctl()

    def live(ts):
        return SensorFrame(timestamp=ts, heart_rate=55.0, hrv=40.0, respiratory_rate=13.0,
                           movement=0.02, presence=True, data_age_seconds=5.0)
    out = _run(c, ENTRY, ENTRY + timedelta(minutes=10), frame=live)
    f, d = out[-1]
    probs = d.log_payload["stage_chain"]["probs"]
    assert probs and abs(sum(probs.values()) - 1.0) < 0.01
    assert d.log_payload["stage_chain"]["weak"] is False
    assert sp.argmax(probs) == sp.stage_key(f.stage)


def test_the_adapter_hands_over_the_sessions_stages():
    from sleepctl.adapters.eightsleep_direct import EightSleepDirectClient
    client = object.__new__(EightSleepDirectClient)
    days = [{"day": "2026-12-07", "sessions": [{
        "ts": "2026-12-07T04:00:00Z",
        "stages": [{"stage": "light", "duration": 600}, {"stage": "deep", "duration": 1200}],
        "timeseries": {}}]}]
    phys = client._extract_latest_physiology(days)
    segs = phys["stage_segments"]
    assert [s["stage"] for s in segs] == ["light", "deep"]
    h = sp.PodStageHistory()
    assert len(h.ingest(segs)) == 2 and h.last()[2] == "deep"


def test_a_weak_stage_is_not_stored_as_a_measurement():
    from sleepctl.storage.repository import Repository
    repo = Repository(":memory:")
    f = SensorFrame(timestamp=ENTRY, stage=SleepStage.DEEP, stage_confidence=0.3, presence=True)
    f.stage_weak = True
    repo.log_sample(f, "maintenance", False, "2026-12-06")
    g = SensorFrame(timestamp=ENTRY + timedelta(minutes=1), stage=SleepStage.DEEP,
                    stage_confidence=0.6, presence=True)
    repo.log_sample(g, "maintenance", False, "2026-12-06")
    rows = repo.conn.execute("SELECT stage, stage_confidence FROM raw_samples ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("unknown", None), ("deep", 0.6)]
