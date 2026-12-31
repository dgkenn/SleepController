"""Body movement from the nightstand phone's sonar echo, as a low-confidence staging input on
nights without wrist counts (sleepctl/signals/sonar_motion.py, learning.biosignals
recent_sonar_movement, controller.stage_evidence / deep_signature, ml.personal_stager).

All synthetic echoes: no recorded night, no personal numbers.
"""
import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from sleepctl.config import AppConfig
from sleepctl.controller import stage_prior as sp
from sleepctl.controller.controller import SleepController
from sleepctl.controller.deep_signature import DeepSignature
from sleepctl.controller.stage_evidence import adjust
from sleepctl.learning import biosignals as bs
from sleepctl.ml import personal_stager as ps
from sleepctl.models import ContextRecord, ControllerState, SensorFrame, SleepStage as S
from sleepctl.signals import sonar_motion as sm

NOW = datetime(2026, 12, 15, 3, 0, 0, tzinfo=timezone.utc)
T_NOW = NOW.timestamp()
RATE = 10.0


def _echo(seconds, moves=(), seed=0, noise=2e-4, amp=0.02, bpm=12.0, tone=True):
    """The demodulated echo: a fixed point (speaker + room) plus the sleeper's reflection,
    whose phase follows the breath; in ``moves`` = [(start_s, duration_s)] the body moves by
    centimetres and the phase spins."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    t = np.arange(n) / RATE
    ph = 0.6 * np.sin(2 * math.pi * bpm / 60.0 * t) + 0.4
    for start, dur in moves:
        a, b = int(start * RATE), min(n, int((start + dur) * RATE))
        spin = np.cumsum(rng.normal(0, 2.0, b - a))
        ph[a:b] += spin
        ph[b:] += spin[-1]
    if not tone:
        return rng.normal(0, noise, n), rng.normal(0, noise, n)
    return (0.30 + amp * np.cos(ph) + rng.normal(0, noise, n),
            0.20 + amp * np.sin(ph) + rng.normal(0, noise, n))


def _reading(seconds=1800, body_seen=True, **kw):
    i, q = _echo(seconds, **kw)
    return sm.summarize(sm.blocks(T_NOW - seconds, RATE, i, q), body_seen=body_seen)


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("CREATE TABLE rr_intervals (ts TEXT, rr_ms TEXT, n INTEGER, source TEXT)")
    return c


def _store(c, seconds=1800, end=T_NOW, **kw):
    i, q = _echo(seconds, **kw)
    t0 = end - seconds
    per = int(60 * RATE)                                    # the phone uploads a minute a chunk
    chunks = []
    for k in range(0, len(i), per):
        vals = np.column_stack([i[k:k + per], q[k:k + per]]).ravel().tolist()
        chunks.append({"kind": "sonar", "t0": t0 + k / RATE, "rate_hz": RATE, "channels": 2,
                       "values": vals, "source": "iphone"})
    for k in range(0, len(chunks), 50):
        bs.record_chunks(c, chunks[k:k + 50], now=NOW)


# ------------------------------------------------------------------ the signal
def test_a_still_sleeper_and_a_moving_one_separate():
    still = _reading()
    assert still["source"] == "phone_sonar" and still["confidence"] == 0.5
    assert still["index"] < 0.05 and still["moving_frac"] == 0.0
    assert still["last_move_age_s"] is None and still["still_s"] >= 1700
    assert sm.restless(still, T_NOW) is False and sm.still(still, T_NOW) is True

    turn = _reading(moves=((1770, 6),))                     # a turn 25 s ago
    assert turn["index"] > 5 * max(still["index"], 0.01)
    assert turn["last_move_age_s"] <= 30 and turn["still_s"] <= 30
    assert sm.restless(turn, T_NOW) is True and sm.still(turn, T_NOW) is False

    tossing = _reading(moves=tuple((s, 5) for s in range(1500, 1800, 40)))
    assert tossing["moving_frac"] > 0.2 and tossing["index"] > turn["index"]


def test_a_movement_ages_out_restless_first_then_still():
    mv = _reading(moves=((1550, 6),))                       # a turn ~4 min ago
    assert sm.restless(mv, T_NOW) is False                  # past the 2 min of "restless"
    assert sm.still(mv, T_NOW) is False                     # not yet 5 still minutes
    old = _reading(moves=((1200, 6),))                      # ~10 min ago
    assert sm.still(old, T_NOW) is True and old["still_s"] >= 300


def test_breathing_however_deep_is_not_movement():
    for depth in (0.6, 2.0, 4.0):
        n = 18000
        t = np.arange(n) / RATE
        rng = np.random.default_rng(3)
        ph = depth * np.sin(2 * math.pi * 16.0 / 60.0 * t) + 0.4
        i = 0.30 + 0.02 * np.cos(ph) + rng.normal(0, 2e-4, n)
        q = 0.20 + 0.02 * np.sin(ph) + rng.normal(0, 2e-4, n)
        mv = sm.summarize(sm.blocks(T_NOW - 1800, RATE, i, q), body_seen=True)
        assert mv["moving_frac"] == 0.0 and mv["last_move_age_s"] is None, depth


def test_stillness_is_only_vouched_for_when_the_echo_sees_the_body():
    room = _reading(body_seen=False)                        # a tone, a still room, no breathing
    assert sm.still(room, T_NOW) is None and sm.restless(room, T_NOW) is False
    # a movement is believed either way (it can only doubt deep sleep)
    assert sm.still(_reading(body_seen=False, moves=((1770, 6),)), T_NOW) is False


def test_no_tone_too_little_stale_or_garbage_says_nothing():
    assert _reading(tone=False) is None                     # the microphone hears no tone
    assert _reading(seconds=60) is None                     # under two minutes of blocks
    mv = _reading()
    assert sm.fresh(mv, T_NOW) and not sm.fresh(mv, T_NOW + 600)
    assert sm.restless(mv, T_NOW + 600) is None and sm.still(mv, T_NOW + 600) is None
    assert sm.blocks(T_NOW, RATE, "x", None) == []
    assert sm.blocks(T_NOW, 0, [1, 2], [3, 4]) == []
    assert sm.blocks(float("nan"), RATE, [0.1] * 200, [0.1] * 200) == []
    assert sm.blocks(T_NOW, RATE, [float("nan")] * 200, [0.1] * 200) == []
    assert sm.summarize(None) is None and sm.summarize([]) is None
    assert sm.summarize([(1, 2, float("nan"), 3)] * 50) is None
    assert sm.summarize([("a", "b", "c", "d")] * 50) is None
    for bad in (None, {}, [], "x", {"t": "x"}, {"t": T_NOW}, {"t": T_NOW, "source": "wrist"},
                {"t": T_NOW, "source": "phone_sonar", "last_move_age_s": "x"}):
        assert sm.restless(bad, T_NOW) is None or sm.restless(bad, T_NOW) is False
        assert sm.still(bad, T_NOW) is None
        assert sm.restless(bad, "x") is None and sm.still(bad, None) is None


# ------------------------------------------------------------------ from the stored chunks
def test_stored_sonar_gives_a_movement_reading_with_breathing_seen():
    c = _conn()
    _store(c)
    mv = bs.recent_sonar_movement(c, now=T_NOW)
    assert mv and mv["source"] == "phone_sonar" and mv["body_seen"] is True
    assert sm.still(mv, T_NOW) is True and sm.restless(mv, T_NOW) is False
    # the caller's own sonar breathing window is taken as given
    br = bs.recent_breathing(c, now=T_NOW)
    assert br and br["source"] == "sonar"
    assert bs.recent_sonar_movement(c, now=T_NOW, breathing=br)["body_seen"] is True

    c2 = _conn()
    _store(c2, moves=((1760, 8),))
    mv2 = bs.recent_sonar_movement(c2, now=T_NOW)
    assert sm.restless(mv2, T_NOW) is True and mv2["index"] > mv["index"]


def test_no_sonar_stale_sonar_or_a_hole_says_nothing_wrong():
    c = _conn()
    assert bs.recent_sonar_movement(c, now=T_NOW) is None            # nothing stored
    _store(c, end=T_NOW - 900)                                       # the sonar stopped 15 min ago
    assert bs.recent_sonar_movement(c, now=T_NOW) is None
    # a hole in the uploads is not stillness: the still stretch restarts after it
    c2 = _conn()
    _store(c2, seconds=900, end=T_NOW - 600)
    _store(c2, seconds=240, end=T_NOW, seed=5)
    mv = bs.recent_sonar_movement(c2, now=T_NOW)
    assert mv is not None and mv["still_s"] <= 245
    assert sm.still(mv, T_NOW) is None


def test_garbage_chunks_never_raise():
    c = _conn()
    bs.ensure_schema(c)
    rows = [(T_NOW - 300, "sonar", "a", RATE, 2, 4, "not json", "{}"),
            (T_NOW - 240, "sonar", "b", RATE, 2, 3, json.dumps([1, 2, 3]), "{}"),
            (T_NOW - 180, "sonar", "c", 0.0, 2, 4, json.dumps([1, 2, 3, 4]), "{}"),
            (T_NOW - 120, "sonar", "d", RATE, 1, 4, json.dumps([1, 2, 3, 4]), "{}"),
            (T_NOW - 60, "sonar", "e", RATE, 2, 4, json.dumps(["x", None, {}, 4]), "{}"),
            (T_NOW - 30, "sonar", "f", None, None, None, json.dumps({"a": 1}), None)]
    c.executemany("INSERT INTO signal_chunks (t0, kind, source, rate_hz, channels, n, data, meta) "
                  "VALUES (?,?,?,?,?,?,?,?)", rows)
    assert bs.recent_sonar_movement(c, now=T_NOW) is None
    assert bs.recent_sonar_movement(sqlite3.connect(":memory:"), now=T_NOW) is None
    assert bs.recent_sonar_movement(None, now=T_NOW) is None
    assert bs.recent_sonar_movement(c, now="x") is None


# ------------------------------------------------------------------ staging: evidence
def _mv(last_move_age_s=None, still_s=1800.0, body_seen=True, age=20.0, now=None):
    t = (now.timestamp() if now is not None else T_NOW) - age
    return {"t": t, "index": 0.3 if last_move_age_s is not None else 0.01,
            "moving_frac": 0.1 if last_move_age_s is not None else 0.0,
            "last_move_age_s": last_move_age_s,
            "still_s": still_s if last_move_age_s is None else last_move_age_s,
            "body_seen": body_seen, "quality": 1.0, "n_blocks": 360,
            "source": "phone_sonar", "confidence": 0.5}


LOCAL = datetime(2026, 12, 15, 3, 0, 0)

GARBAGE = (None, {}, [], "x", 7, {"t": "x"}, {"t": None, "source": "phone_sonar"},
           {"source": "phone_sonar"}, {"t": 0, "source": "phone_sonar", "last_move_age_s": 1})


def test_a_sonar_movement_doubts_an_unsure_deep_and_nothing_else():
    restless = _mv(last_move_age_s=30.0, now=LOCAL)
    st, conf, src = adjust((S.DEEP, 0.5, "ov"), [], None, LOCAL, sonar_movement=restless)
    assert st is S.LIGHT and conf == 0.5 and src == "ov+sonar_movement"
    # a sure deep, and every other label, is left exactly alone
    for est in ((S.DEEP, 0.9, "ov"), (S.LIGHT, 0.5, "ov"), (S.REM, 0.4, "ov"),
                (S.AWAKE, 0.4, "ov"), (S.LIGHT, 0.9, "ov")):
        assert adjust(est, [], None, LOCAL, sonar_movement=restless) == adjust(est, [], None, LOCAL)
    # a still echo, or a movement that has aged out, changes nothing
    for mv in (_mv(now=LOCAL), _mv(last_move_age_s=200.0, now=LOCAL),
               _mv(last_move_age_s=30.0, age=600.0, now=LOCAL)):
        assert adjust((S.DEEP, 0.5, "ov"), [], None, LOCAL, sonar_movement=mv)[0] is S.DEEP


def test_sonar_movement_never_makes_awake():
    for mv in (_mv(last_move_age_s=0.0, now=LOCAL), _mv(last_move_age_s=30.0, now=LOCAL),
               _mv(now=LOCAL), _mv(body_seen=False, now=LOCAL)):
        mv = dict(mv, index=1.0, moving_frac=1.0)
        for stage in (S.LIGHT, S.DEEP, S.REM, S.UNKNOWN):
            for conf in (0.1, 0.5, 0.65, 0.9):
                out = adjust((stage, conf, "ov"), [], None, LOCAL, sonar_movement=mv)
                assert out[0] is not S.AWAKE
        # and an awake label is never touched by it either way
        assert adjust((S.AWAKE, 0.5, "ov"), [], None, LOCAL, sonar_movement=mv) == \
            adjust((S.AWAKE, 0.5, "ov"), [], None, LOCAL)


def test_garbage_sonar_leaves_the_evidence_step_identical():
    ests = [(S.DEEP, 0.5, "ov"), (S.LIGHT, 0.6, "ov"), (S.REM, 0.4, "ov"), (S.AWAKE, 0.4, "ov")]
    for bad in GARBAGE:
        for est in ests:
            assert adjust(est, [], None, LOCAL, sonar_movement=bad) == adjust(est, [], None, LOCAL)


# ------------------------------------------------------------------ staging: the deep signature
def _blind_frame(ts, hr=52.0, movement=None):
    """A night without the Watch: a (Pod) heart rate, no wrist counts."""
    return SensorFrame(timestamp=ts, heart_rate=hr, movement=movement, presence=True)


def _breath(ts):
    return {"t": ts.timestamp(), "cv": 0.06, "rate_bpm": 13.0, "source": "sonar"}


def test_sonar_stillness_stands_in_for_the_wrist_in_the_deep_signature():
    cfg, t = AppConfig(), LOCAL
    u = t.timestamp()
    base = DeepSignature().assess(_blind_frame(t), [], cfg, 55.0, None, _breath(t), now_unix=u)
    assert base["still"] is None and not base["deep"]            # today: nothing measures stillness
    sig = DeepSignature().assess(_blind_frame(t), [], cfg, 55.0, None, _breath(t), now_unix=u,
                                 sonar=_mv(now=t))
    assert sig["still"] is True and sig["deep"] and sig["still_source"] == "phone_sonar"
    ds = DeepSignature()
    st, conf, _ = ds.apply((S.LIGHT, 0.6, "ov"), sig)
    assert st is S.DEEP and conf == 0.5                           # the same moderate confidence
    # a movement in the last 5 min: not still, no upgrade
    moved = DeepSignature().assess(_blind_frame(t), [], cfg, 55.0, None, _breath(t), now_unix=u,
                                   sonar=_mv(last_move_age_s=100.0, now=t))
    assert moved["still"] is False and not moved["deep"]
    # a still echo that shows no breathing vouches for nothing
    room = DeepSignature().assess(_blind_frame(t), [], cfg, 55.0, None, _breath(t), now_unix=u,
                                  sonar=_mv(body_seen=False, now=t))
    assert room["still"] is None and not room["deep"]
    # stillness alone is still not deep: heart rate above baseline
    hi = DeepSignature().assess(_blind_frame(t, hr=62.0), [], cfg, 55.0, None, _breath(t),
                                now_unix=u, sonar=_mv(now=t))
    assert not hi["deep"]


def test_the_beds_own_movement_index_outranks_the_echo():
    cfg, t = AppConfig(), LOCAL
    u = t.timestamp()
    calm = [_blind_frame(t - timedelta(minutes=k), movement=0.0) for k in range(6, 0, -1)]
    f = _blind_frame(t, movement=0.0)
    a = DeepSignature().assess(f, calm, cfg, 55.0, None, _breath(t), now_unix=u)
    b = DeepSignature().assess(f, calm, cfg, 55.0, None, _breath(t), now_unix=u,
                               sonar=_mv(last_move_age_s=20.0, now=t))
    assert a["still"] is True and b["still"] is True and a["deep"] == b["deep"]
    busy = [_blind_frame(t - timedelta(minutes=k), movement=0.5) for k in range(6, 0, -1)]
    g = _blind_frame(t, movement=0.5)
    c = DeepSignature().assess(g, busy, cfg, 55.0, None, _breath(t), now_unix=u, sonar=_mv(now=t))
    assert c["still"] is False and not c["deep"]


def test_garbage_or_stale_sonar_leaves_the_deep_signature_identical():
    cfg, t = AppConfig(), LOCAL
    u = t.timestamp()
    frames = (_blind_frame(t), _blind_frame(t, movement=0.0), _blind_frame(t, hr=None))
    for bad in GARBAGE + (_mv(age=900.0, now=t),):
        for f in frames:
            a = DeepSignature().assess(f, [], cfg, 55.0, None, _breath(t), now_unix=u)
            b = DeepSignature().assess(f, [], cfg, 55.0, None, _breath(t), now_unix=u, sonar=bad)
            assert a == b
    # no clock: nothing is taken from it
    a = DeepSignature().assess(frames[0], [], cfg, 55.0, None, _breath(t))
    b = DeepSignature().assess(frames[0], [], cfg, 55.0, None, _breath(t), sonar=_mv(now=t))
    assert a == b


def test_weak_prior_takes_a_sonar_movement_like_a_toss_and_turn():
    p = {"awake": 0.05, "light": 0.5, "deep": 0.3, "rem": 0.15}
    plain = sp.weak_evidence(dict(p))
    assert sp.weak_evidence(dict(p), sonar_restless=False) == plain
    r = sp.weak_evidence(dict(p), sonar_restless=True)
    assert abs(r["deep"] - plain["deep"] / 2) < 1e-9
    assert abs(r["awake"] - plain["awake"]) < 1e-12          # never a word on awake
    assert abs(sum(r.values()) - 1.0) < 1e-9 and r["light"] > plain["light"]
    # even a prior that is nearly awake stays exactly as awake as it was
    edge = {"awake": 0.49, "light": 0.01, "deep": 0.45, "rem": 0.05}
    assert abs(sp.weak_evidence(dict(edge), sonar_restless=True)["awake"]
               - sp.weak_evidence(dict(edge))["awake"]) < 1e-12
    # the bed's own word stands when it has one
    assert sp.weak_evidence(dict(p), movement=0.5, sonar_restless=True) == \
        sp.weak_evidence(dict(p), movement=0.5)


# ------------------------------------------------------------------ the controller
ENTRY = datetime(2026, 12, 6, 23, 0)
WAKE = datetime(2026, 12, 7, 7, 0)


def _ctl():
    c = SleepController(AppConfig())
    c.thermal.set_measured_neutral(81.0)
    c.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0, "neutral_f": 81.0}
    c.autopilot_offsets = {"early": -0.5, "middle": 0.0, "late": 1.0}
    c.assumed_onset_latency_min = 20.0
    c._last_target_f = 81.0
    return c


def _night(sonar=None, hr=True, minutes=240):
    """A night without wrist counts; ``sonar(t)`` -> the reading handed in at each tick.
    ``hr``: a heart rate (the Pod's) the stager reads, else nothing at all (the blind curve)."""
    c = _ctl()
    ctx = ContextRecord(date="2026-12-06", required_wake_time=WAKE)
    out, recent, t = [], [], ENTRY
    while t <= ENTRY + timedelta(minutes=minutes):
        if hr:
            f = SensorFrame(timestamp=t, heart_rate=55.0, hrv=40.0, respiratory_rate=13.0,
                            presence=True, data_age_seconds=5.0)
        else:
            f = SensorFrame(timestamp=t, presence=True, data_age_seconds=5.0)
        c.note_sonar_movement(sonar(t) if sonar else None)
        d = c.decide(f, ctx, recent[-30:], t)
        out.append((f, d))
        recent.append(f)
        t += timedelta(minutes=1)
    return c, out


@pytest.fixture()
def unsure_deep(monkeypatch):
    """A live stager that answers an unsure DEEP every tick: the label the echo may doubt."""
    from sleepctl.controller import controller as ctl_mod
    monkeypatch.setattr(ctl_mod, "estimate_sleep_stage", lambda frame, *a, **k: sp.Est(
        S.DEEP, 0.5, "openvitals", {"awake": 0.05, "light": 0.3, "deep": 0.5, "rem": 0.15}))


def test_note_sonar_movement_takes_only_a_labelled_reading():
    c = _ctl()
    c.note_sonar_movement(_mv())
    assert c._sonar_movement["source"] == "phone_sonar"
    for bad in GARBAGE + ({"t": T_NOW, "source": "apple_watch", "index": 1.0},):
        c.note_sonar_movement(bad)
        mv = c._sonar_movement
        # unlabelled -> dropped; labelled but broken -> kept, and says nothing anywhere
        assert mv is None or (mv.get("source") == "phone_sonar" and not sm.fresh(mv, T_NOW))
    c.note_sonar_movement({"t": T_NOW, "source": "apple_watch", "index": 1.0})
    assert c._sonar_movement is None


def _thrash(t):
    return dict(_mv(last_move_age_s=0.0, now=t), index=1.0, moving_frac=1.0)


def test_a_thrashing_sonar_never_wakes_ends_or_pauses_the_night(unsure_deep):
    """The worst case: the echo reports violent movement every tick all night. The night's
    states, onset, awakenings and bed-exit are those of the same night without it, no tick is
    AWAKE that was not AWAKE without it, and the frame's movement is what the bed gave."""
    for hr in (True, False):
        c0, base = _night(None, hr=hr)
        c1, got = _night(_thrash, hr=hr)
        assert [d.state for _, d in got] == [d.state for _, d in base]
        assert c0.sleep_onset_time is not None and c1.sleep_onset_time == c0.sleep_onset_time
        assert getattr(c1, "wake_causes", []) == getattr(c0, "wake_causes", [])
        assert [d.log_payload.get("wake_detected") for _, d in got] == \
            [d.log_payload.get("wake_detected") for _, d in base]
        assert c1.sm.state is ControllerState.MAINTENANCE and c0.sm.state is c1.sm.state
        changed = 0
        for (f1, d1), (f0, d0) in zip(got, base):
            assert f1.stage is not S.AWAKE or f0.stage is S.AWAKE
            assert d1.log_payload.get("bed_exit") == d0.log_payload.get("bed_exit")
            assert f1.movement == f0.movement
            assert not getattr(f1, "activity_history", None)
            changed += f1.stage is not f0.stage
            if f1.stage is not f0.stage:                # the only thing it may do: doubt deep
                assert (f0.stage, f1.stage) == (S.DEEP, S.LIGHT)
        if hr:
            assert changed > 50                         # it did speak, on the stage alone
            assert any("+sonar_movement" in str(d.log_payload.get("stage_source"))
                       for _, d in got)
            pl = got[-1][1].log_payload["sonar_movement"]
            assert pl["source"] == "phone_sonar" and pl["restless"] is True
            assert base[-1][1].log_payload["sonar_movement"] is None


def test_garbage_sonar_leaves_the_whole_night_identical(unsure_deep):
    for hr in (True, False):
        _, base = _night(None, hr=hr, minutes=150)
        for bad in ({"t": "x", "source": "phone_sonar"}, "x",
                    {"t": 0.0, "source": "phone_sonar", "last_move_age_s": 0.0, "index": 1.0}):
            _, got = _night(lambda t, bad=bad: bad, hr=hr, minutes=150)
            for (f1, d1), (f0, d0) in zip(got, base):
                assert (f1.stage, f1.stage_confidence, d1.state, d1.target_temp_f,
                        d1.target_level, d1.action, d1.thermal_intent) == \
                    (f0.stage, f0.stage_confidence, d0.state, d0.target_temp_f,
                     d0.target_level, d0.action, d0.thermal_intent)
                assert d1.log_payload.get("stage_source") == d0.log_payload.get("stage_source")
                assert d1.log_payload["sonar_movement"] is None


# ------------------------------------------------------------------ the personal stager's log
def _feat_frame(mv):
    f = SensorFrame(timestamp=LOCAL, heart_rate=55.0, presence=True)
    f.stage_ctx = {"now_unix": LOCAL.timestamp(), "sonar_movement": mv}
    return f


def test_the_personal_stager_logs_it_with_a_missing_flag():
    # features are only ever added at the end (older rows are read by position)
    assert ps.FEATURE_NAMES[-8:] == ["sonar_move", "sonar_moving_frac", "sonar_still_min",
                                     "sonar_move_missing",
                                     "bed_p_awake", "bed_p_light", "bed_p_deep", "bed_p_rem"]
    assert ps.FEATURE_VERSION == 1
    cfg = AppConfig()
    feats, _ = ps.compute_epoch(_feat_frame(_mv(last_move_age_s=30.0, now=LOCAL)), 55.0, [], cfg)
    assert feats["sonar_move"] == 0.3 and feats["sonar_move_missing"] == 0.0
    assert feats["sonar_moving_frac"] == 0.1 and feats["sonar_still_min"] == 0.5
    # absent (the Watch is measuring), stale or garbage: the flag alone
    for mv in (None, _mv(age=900.0, now=LOCAL), {"t": "x"}, "x", {"t": LOCAL.timestamp()},
               {"t": LOCAL.timestamp(), "source": "phone_sonar", "index": "x"}):
        feats, _ = ps.compute_epoch(_feat_frame(mv), 55.0, [], cfg)
        assert feats["sonar_move_missing"] == 1.0
        assert feats["sonar_move"] is None and feats["sonar_still_min"] is None
    inv = {s["signal"]: s for s in ps.inventory()}
    assert inv["Phone sonar movement"]["logged"] and inv["Phone sonar movement"]["features"] == 4


@pytest.mark.parametrize("first_new", ["sonar_move", "bed_p_awake"])
def test_rows_and_models_from_before_the_new_features_still_read_the_same(first_new):
    old_names = ps.FEATURE_NAMES[:ps.FEATURE_NAMES.index(first_new)]
    row = json.dumps([1.0] * len(old_names))
    vals = ps._row_values(row, 1)                                 # a row logged before today
    assert set(vals) == set(old_names) and vals.get(first_new) is None
    rng = np.random.default_rng(0)
    X = rng.normal(0, 1, (200, len(old_names)))
    y = (X[:, 0] > 0).astype(int)
    model = ps.fit_model(X, y, old_names)                         # a model fitted before today
    base = {n: float(v) for n, v in zip(old_names, X[0])}
    with_sonar = dict(base, sonar_move=1.0, sonar_moving_frac=1.0, sonar_still_min=0.0,
                      sonar_move_missing=0.0) if first_new == "sonar_move" else dict(base)
    with_sonar.update(bed_p_awake=0.7, bed_p_light=0.1, bed_p_deep=0.1, bed_p_rem=0.1)
    assert ps.predict_proba(with_sonar, model) == ps.predict_proba(base, model)
