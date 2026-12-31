"""Steering on where the night is heading (controller.look_ahead, learning.steer_skill,
learning.hand_pattern)."""
import json
import random
import sqlite3
from datetime import datetime, timedelta

import pytest

from sleepctl.controller import look_ahead as la
from sleepctl.controller.stage_prior import CLASSES
from sleepctl.learning import hand_pattern as hp
from sleepctl.learning import steer_skill as sk
from sleepctl.storage.repository import Repository

T0 = datetime(2026, 12, 20, 23, 0)
DEEP = {"awake": 0.02, "light": 0.06, "deep": 0.9, "rem": 0.02}
REM = {"awake": 0.02, "light": 0.06, "deep": 0.02, "rem": 0.9}


def _ahead(status="on", draw=0.9, randomise=False, windows=None):
    a = la.LookAhead(draw=lambda now, move: draw)
    a.policy = {m: {"status": status} for m in la.MOVES}
    a.policy["anticipate"]["windows"] = windows or []
    a.randomise = randomise
    return a


def _run(a, minutes, start=T0, **kw):
    out = []
    for i in range(int(minutes * 2) + 1):
        now = start + timedelta(seconds=30 * i)
        k = {n: (v(now) if callable(v) else v) for n, v in kw.items()}
        out.append((now, a.step(now, **k)))
    return out


# ------------------------------------------------------------------------- the forecast
def test_a_forecast_keeps_what_lasts_and_moves_the_rest_along_the_cycle():
    now = la.forecast(DEEP, 0.0, 30.0)
    assert now["deep"] == pytest.approx(0.9, abs=0.01)
    ahead = la.forecast(DEEP, 20.0, 30.0)
    far = la.forecast(DEEP, 60.0, 30.0)
    assert 0.2 < ahead["deep"] < now["deep"] and far["rem"] > ahead["rem"]
    for p in (now, ahead, far):
        assert sum(p.values()) == pytest.approx(1.0)
    assert la.forecast(None, 20.0, 30.0) is None
    assert la.forecast({"deep": float("nan")}, 20.0, 30.0) is None


def test_a_step_grows_with_the_probability():
    assert [round(la.step_share(p), 3) for p in (0.1, 0.3, 0.6, 0.9, 1.0)] == [0, 0, 0.5, 1, 1]


# ---------------------------------------------------------------------------- the moves
def test_watching_never_moves_the_bed_but_is_on_the_record():
    a = _ahead("watch", windows=[{"start_min": 720, "end_min": 760, "f": -1.0}])   # midnight
    got = _run(a, 120, probs=DEEP, stage="light", lead_min=20.0)
    assert {f for _, f in got} == {0.0}
    assert {e["maneuver"] for e in a.pending} >= {"anticipate"}
    assert all(e["applied"] == 0 and e["randomised"] == 0 for e in a.pending)


def test_your_usual_change_comes_before_you_reach_for_the_phone():
    a = _ahead(windows=[{"start_min": 900, "end_min": 940, "f": -1.2}])            # 03:00
    got = dict(_run(a, 480, lead_min=20.0))
    at = lambda h, m: got[datetime(2026, 12, 21, h, m)]
    assert at(2, 25) == 0.0                                     # not hours early
    assert at(2, 40) == pytest.approx(-1.2)                     # built up, with the lead to spare
    assert at(3, 30) == pytest.approx(-1.2)
    assert at(5, 0) == 0.0                                      # and over
    steps = [abs(b - c) for (_, b), (_, c) in zip(got.items(), list(got.items())[1:])]
    assert max(steps) <= la.RAMP_F_PER_MIN * 0.5 + 1e-3
    assert sum(e["maneuver"] == "anticipate" for e in a.pending) == 1


def test_an_awakening_comes_before_your_usual_change():
    a = _ahead(windows=[{"start_min": 670, "end_min": 750, "f": -1.2}])
    _run(a, 25)
    assert a.offset_f < -0.5
    _run(a, 15, start=T0 + timedelta(minutes=25), disturbed=True)
    assert a.offset_f == 0.0


def test_a_hand_on_the_dial_stops_everything_and_answers_the_window():
    hand = datetime(2026, 12, 21, 2, 50)
    a = _ahead(windows=[{"start_min": 900, "end_min": 940, "f": -1.2}])
    seen = _run(a, 480, lead_min=20.0,
                hand_at=lambda now: hand if now >= hand else None,
                hand_warmer=lambda now: False if now >= hand else None)
    assert any(f < 0 for t, f in seen if t < hand)
    assert all(f == 0.0 for t, f in seen if t >= hand)


@pytest.mark.parametrize("probs,warmer", [(DEEP, True), (REM, False)])
def test_never_against_your_latest_change(probs, warmer):
    hand = T0 - timedelta(hours=2)                              # long past the quiet time
    a = _ahead()
    assert {f for _, f in _run(a, 60, probs=probs, lead_min=5.0, hand_at=hand,
                               hand_warmer=warmer)} == {0.0}
    a = _ahead()
    assert any(f for _, f in _run(a, 60, probs=probs, lead_min=5.0, hand_at=hand,
                                  hand_warmer=not warmer))


def test_running_hot_is_never_warmed():
    assert {f for _, f in _run(_ahead(), 60, probs=REM, lead_min=5.0, anchor_min=80.0,
                               running_hot=True)} == {0.0}


@pytest.mark.parametrize("kw", [{"disturbed": True}, {"deepening": True}, {"suspended": True},
                                {"min_to_wake": 40.0}])
def test_a_forecast_yields(kw):
    a = _ahead()
    assert {f for _, f in _run(a, 60, probs=DEEP, lead_min=5.0, **kw)} == {0.0}
    assert not a.pending or "suspended" not in kw


def test_a_bed_that_is_not_ours_is_not_an_experiment():
    a = _ahead("trial", randomise=True, windows=[{"start_min": 660, "end_min": 700, "f": -1.0}])
    _run(a, 120, probs=DEEP, stage="deep", lead_min=5.0, suspended=True)
    assert a.pending == []


def test_a_trial_acts_only_on_its_own_night_and_on_half():
    a = _ahead("trial")
    _run(a, 60, probs=DEEP, lead_min=5.0)
    assert [e["applied"] for e in a.pending] == [0]              # another experiment's night
    acts = []
    for i in range(400):
        a = _ahead("trial", randomise=True)
        a._draw = la._draw
        a.step(T0 + timedelta(minutes=i), probs=DEEP, lead_min=5.0)
        _run(a, 6, start=T0 + timedelta(minutes=i), probs=DEEP, lead_min=5.0)
        acts += [e["applied"] for e in a.pending if e["maneuver"] == "ahead_deep"]
        assert all(e["randomised"] == 1 for e in a.pending)
    assert 0.42 < sum(acts) / len(acts) < 0.58


def test_deep_sleep_makes_a_planned_change_wait_but_not_forever():
    a = _ahead()
    held = [a.hold(T0 + timedelta(minutes=m), p_deep=0.85, stage="deep", move_f=0.8)
            for m in range(40)]
    assert held[:30] == [True] * 30 and not any(held[30:])
    a = _ahead()
    assert not a.hold(T0, p_deep=0.85, stage="deep", move_f=3.0)       # a big one goes through
    assert not a.hold(T0, p_deep=0.6, stage="deep", move_f=0.8)
    assert not a.hold(T0, p_deep=0.85, stage="deep", move_f=0.8, disturbed=True)
    assert not a.hold(T0, p_deep=0.85, stage="deep", move_f=0.8, hand_at=T0 - timedelta(minutes=5))
    assert not _ahead("watch").hold(T0, p_deep=0.85, stage="deep", move_f=0.8)


def test_nothing_random_breaks_the_bounds():
    rng = random.Random(4)
    for _ in range(150):
        a = _ahead(rng.choice(la.STATUSES), draw=rng.random(), randomise=rng.random() < .5,
                   windows=[{"start_min": rng.uniform(500, 1200), "end_min": rng.uniform(500, 1300),
                             "f": rng.uniform(-9, 9)}, {"bad": 1}])
        prev, now, hand, warmer = 0.0, T0, None, None
        for _ in range(300):
            now += timedelta(seconds=rng.choice([0, 30, 30, 30, 60, 600]))
            if rng.random() < 0.01:
                hand, warmer = now, rng.random() < .5
            p = None if rng.random() < .2 else {c: rng.random() for c in CLASSES}
            f = a.step(now, probs=p, stage=rng.choice([None, "deep", "light"]), lead_min=rng.uniform(5, 40),
                       anchor_min=rng.uniform(0, 500), hand_at=hand, hand_warmer=warmer,
                       disturbed=rng.random() < .1, deepening=rng.random() < .1,
                       running_hot=rng.random() < .1)
            assert abs(f) <= la.ANTICIPATE_MAX_F + 1e-9
            if hand is not None and now - hand < timedelta(minutes=la.HAND_QUIET_MIN):
                assert f == 0.0
            else:
                assert abs(f - prev) <= la.RAMP_F_PER_MIN * 5 + 1e-3
            prev = f
        json.dumps(a.summary())


# ------------------------------------------------------------------ your usual changes
def _nights(n):
    return [(datetime(2026, 12, 1) + timedelta(days=i)).date().isoformat() for i in range(n)]


def test_a_habit_is_found_and_chance_is_not():
    ns = _nights(14)
    rng = random.Random(1)
    habit = {n: [(900 + rng.uniform(-15, 15), -3.0)] if i % 4 else [] for i, n in enumerate(ns)}
    (w,) = hp.windows(ns, habit)
    assert w["f"] == -1.5 and 880 < w["start_min"] <= w["end_min"] < 920 and w["nights"] == 10
    seen = hp.hindcast(ns, habit)
    assert seen["asked"] >= 6 and seen["came"] >= 0.6 * seen["asked"]
    assert hp.windows(ns[:4], habit) == []
    mixed = {n: [(900.0, -3.0 if i % 2 else 3.0)] for i, n in enumerate(ns)}
    assert hp.windows(ns, mixed) == []


def test_changes_scattered_over_the_night_rarely_pass_the_exam():
    passed = 0
    for seed in range(60):
        rng = random.Random(seed)
        ns = _nights(14)
        ch = {n: [(rng.uniform(720, 1080), rng.choice([-2.0, 2.0]))] for n in ns}
        got = hp.hindcast(ns, ch)
        passed += got["asked"] >= sk.HINDCAST_MIN and got["came"] >= sk.HINDCAST_SHARE * got["asked"]
    assert passed <= 3


def _repo():
    return Repository(":memory:")


def test_changes_are_kept_after_their_events_are_gone():
    repo = _repo()
    at = datetime(2026, 12, 20, 3, 0)
    for m, frm, to in ((0, -40, -50), (2, -50, -58), (90, -58, -40)):
        repo.conn.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES "
                          "(?,'device','info','user_override_adopted','',?)",
                          ((at + timedelta(minutes=m)).isoformat(),
                           json.dumps({"observed_level": to, "commanded_level": frm,
                                       "warmer": to > frm})))
    hp.record(repo.conn, at + timedelta(hours=8))
    hp.record(repo.conn, at + timedelta(hours=9))
    repo.conn.execute("DELETE FROM events")
    rows = repo.conn.execute("SELECT night, noon_min, delta_f FROM hand_change_log ORDER BY ts").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("2026-12-19", 900.0), ("2026-12-19", 990.0)]
    assert rows[0][2] < 0 < rows[1][2]


# -------------------------------------------------------------------------- the exam
def _night_rows(rng, honest=True, acc=0.9, n=800, t0=1_800_000_000.0):
    truth, rows, stage = {}, [], "light"
    for i in range(n):
        if rng.random() < 0.03:
            stage = rng.choice(CLASSES)
        t = t0 + 30.0 * i
        truth[t] = stage
        right = rng.random() < acc
        said = stage if right else rng.choice([c for c in CLASSES if c != stage])
        top = acc if honest else 0.99
        p = {c: top if c == said else (1 - top) / 3 for c in CLASSES}
        rows.append((t, said, p, {"lead_min": 10.0, "forecast": {c: 0.5 * p[c] + 0.125 for c in CLASSES}}))
    return rows, truth


def _table(accs, honest=True):
    conn = sqlite3.connect(":memory:")
    conn.execute(sk.DDL)
    for i, acc in enumerate(accs):
        rows, truth = _night_rows(random.Random(i), honest, acc)
        conn.execute("INSERT INTO steer_skill VALUES (?,?,?)",
                     (f"2026-12-{i + 1:02d}", "x", json.dumps(sk.score(rows, truth))))
    return conn


def test_each_question_has_its_own_gate():
    conn = _table([0.9] * 5)
    assert all(v["trusted"] for v in sk.trust(conn).values())
    n = sk.load(conn)
    for _, d in n:
        d["kappa"]["deep"] = 0.1
    t = sk.trust(conn, n)
    assert t["awake"]["trusted"] and t["deep"]["trusted"] is False
    assert sk.trust(_table([0.9] * 2))["deep"]["trusted"] is None        # too few to say
    assert all(v["trusted"] is False for v in sk.trust(_table([0.3] * 6)).values())


def test_percentages_become_honest():
    boast = sk.calibration(_table([0.6] * 6, honest=False))
    p = sk.calibrate({"awake": 0.0, "light": 0.01, "deep": 0.99, "rem": 0.0}, boast)
    assert 0.5 < p["deep"] < 0.75 and sum(p.values()) == pytest.approx(1.0)
    fair = sk.calibration(_table([0.9] * 6))
    assert sk.calibrate(DEEP, fair)["deep"] == pytest.approx(0.9, abs=0.05)
    assert sk.calibration(_table([0.9])) == {} and sk.calibrate(DEEP, {}) == pytest.approx(DEEP)
    for pts in boast.values():
        assert [w for _, w in pts] == sorted(w for _, w in pts)


def test_a_forecast_is_judged_against_nothing_changes():
    f = sk.forecast_skill(sk.load(_table([0.9] * 4)))
    assert f["ok"] and f["skill"] > 0
    assert not sk.forecast_skill([])["ok"]


def _trial(repo, move, acted_ok, held_ok, n=12):
    for i in range(2 * n):
        applied = i % 2
        ts = T0 - timedelta(days=5) + timedelta(hours=i)
        rate = acted_ok if applied else held_ok
        good = (i // 2) < rate * n
        repo.conn.execute(
            "INSERT INTO steer_events (night_date, ts, maneuver, horizon_min, applied, deepened, "
            "succeeded, caused_wake, resolved, direction, randomised) VALUES (?,?,?,30,?,?,?,?,1,'hold',1)",
            ("2026-12-15", ts.isoformat(), move, applied, int(good), int(good), int(not good)))
    repo.conn.commit()


def test_a_move_goes_from_watching_to_trial_to_on_or_off(monkeypatch):
    def fresh():
        repo = _repo()
        repo.conn.execute(sk.DDL)
        return repo
    repo = fresh()
    assert {m["status"] for m in sk.policy(repo)["moves"].values()} == {"watch"}
    for i in range(5):
        rows, truth = _night_rows(random.Random(i))
        repo.conn.execute("INSERT INTO steer_skill VALUES (?,?,?)",
                          (f"2026-12-{i + 1:02d}", "x", json.dumps(sk.score(rows, truth))))
    st = {m: v["status"] for m, v in sk.policy(repo)["moves"].items()}
    assert st == {"anticipate": "watch", "ahead_deep": "trial", "ahead_rem": "trial",
                  "protect": "trial"}
    _trial(repo, "protect", acted_ok=0.9, held_ok=0.5)
    assert sk.policy(repo)["moves"]["protect"]["status"] == "on"
    repo.conn.execute("DELETE FROM steer_events")
    _trial(repo, "protect", acted_ok=0.4, held_ok=0.9)
    assert sk.policy(repo)["moves"]["protect"]["status"] == "off"
    out = json.dumps(sk.snapshot(repo))
    assert "start_min" not in out


def test_only_tossed_episodes_are_evidence():
    repo = _repo()
    _trial(repo, "protect", 0.9, 0.5)
    repo.conn.execute("UPDATE steer_events SET randomised = 0")
    assert sk.trial_rows(repo, "protect") == []


def test_an_episode_counts_in_the_arm_its_coin_chose():
    """A protect that acted moves nothing, and a small or cut-short move moves little: both were
    counted as untreated, so a move that made you reach for the phone counted FOR itself."""
    repo = _repo()
    _trial(repo, "protect", 0.9, 0.5, n=6)
    _trial(repo, "anticipate", 0.9, 0.5, n=6)
    for i in range(24 * 60 // 5):                      # the water never moved
        repo.conn.execute("INSERT INTO decisions (ts, night_date, state, target_temp_f) VALUES "
                          "(?,?,'maintenance',70.0)",
                          ((T0 - timedelta(days=5) + timedelta(minutes=5 * i)).isoformat(),
                           "2026-12-15"))
    for move in ("protect", "anticipate"):
        rows = sk.trial_rows(repo, move)
        assert sum(r["applied"] for r in rows) == 6 and len(rows) == 12, move
        assert all(r["delivered"] for r in rows if r["applied"])
    t = T0 - timedelta(days=5) + timedelta(hours=1)    # an episode that acted, cut short by hand
    repo.conn.execute(hp.DDL)
    repo.conn.execute("INSERT INTO hand_change_log (ts, night, noon_min, delta_f) VALUES (?,?,?,?)",
                      ((t + timedelta(minutes=5)).isoformat(), "2026-12-15", 700.0, -2.0))
    got = [r for r in sk.trial_rows(repo, "anticipate") if r["ts"] == t.isoformat()]
    assert got[0]["applied"] == 1 and got[0]["succeeded"] == 0


def test_the_morning_pass_scores_the_night_just_ended(monkeypatch):
    repo, asked = _repo(), []
    monkeypatch.setattr(sk, "ticks", lambda conn, night: asked.append(night) or [])
    monkeypatch.setattr(sk, "score", lambda rows, truth: None)
    sk.update(repo.conn, datetime(2026, 12, 21, 9, 0), truth={})
    assert asked[0] == "2026-12-20"
    asked.clear()
    sk.update(repo.conn, datetime(2026, 12, 20, 23, 0), truth={})     # tonight is still running
    assert asked[0] == "2026-12-19"


def test_garbage_in_the_log_is_survived():
    repo = _repo()
    for ts, payload in (("bad", "{}"), (T0.isoformat(), "not json"), (T0.isoformat(), None),
                        (T0.isoformat(), json.dumps({"stage": 3, "stage_chain": {"probs": {"deep": "x"}},
                                                     "look_ahead": {"forecast": []}}))):
        repo.conn.execute("INSERT INTO decisions (ts, night_date, state, log_payload) VALUES "
                          "(?,?,'maintenance',?)", (ts, "2026-12-20", payload))
    sk.ticks(repo.conn, "2026-12-20")
    sk.update(repo.conn, T0 + timedelta(days=1), truth={})
    sk.policy(repo)


# ------------------------------------------------------------- through the whole controller
def _night(policy, hands=(), probs=None, minutes=510, simple=False):
    """Bed at 22:00, wake at 07:00, a frame a minute. Returns (controller, {time: target})."""
    from test_thermal_schedule import _ctrl, _frame
    from sleepctl.controller.calibration import fahrenheit_to_level
    from sleepctl.models import ContextRecord, SleepStage
    c = _ctrl()
    c.cfg.tunables.simple_control = simple
    c.set_look_ahead(policy)
    if probs is not None:
        c._steer_probs = lambda frame: probs
    t0 = datetime(2026, 12, 20, 22, 0)
    ctx = ContextRecord(date="2026-12-20", required_wake_time=t0 + timedelta(hours=9))
    recent, got = [], {}
    for k in range(minutes):
        ts = t0 + timedelta(minutes=k)
        f = _frame(ts, stage=SleepStage.LIGHT if k > 25 else SleepStage.AWAKE,
                   hr=54.0 if k > 25 else 66.0, move=0.02)
        for at, f_to in hands:
            if ts == at:
                c.note_user_override(c._last_target_f, f_to > c._last_target_f,
                                     level=fahrenheit_to_level(f_to), now=ts)
        d = c.decide(f, ctx, recent, ts)
        recent = (recent + [f])[-60:]
        got[ts] = d.target_temp_f
        json.dumps(d.log_payload["look_ahead"])
    assert getattr(c, "look_ahead_error", None) is None
    return c, got


HABIT = {"moves": {"anticipate": {"status": "on", "windows": [
    {"start_min": 900, "end_min": 930, "f": -0.9}]}}}       # neutral 70, the night's floor is 69
AT = datetime(2026, 12, 21, 3, 10)


def test_whole_night_the_usual_change_reaches_the_water_and_goes_again():
    _, plain = _night(None)
    _, ahead = _night(HABIT)
    assert ahead[AT] == pytest.approx(plain[AT] - 0.9, abs=0.05)
    assert ahead[AT - timedelta(hours=2)] == plain[AT - timedelta(hours=2)]
    assert ahead[AT + timedelta(hours=2)] == pytest.approx(plain[AT + timedelta(hours=2)], abs=0.05)


def test_whole_night_the_floor_outranks_the_look_ahead():
    deep = {"moves": {"anticipate": {"status": "on", "windows": [
        {"start_min": 800, "end_min": 1000, "f": -9.0}]}}}
    c, got = _night(deep)
    assert min(f for t, f in got.items() if t.hour in (2, 3, 4)) == c.cfg.tunables.maintenance_floor_f


def test_whole_night_watching_changes_nothing_at_all():
    watch = {"moves": {"anticipate": {"status": "watch",
                                      "windows": HABIT["moves"]["anticipate"]["windows"]}}}
    assert _night(watch, probs=DEEP)[1] == _night(None, probs=DEEP)[1]


def test_whole_night_a_change_by_hand_is_never_undone_by_the_look_ahead():
    """Cooler, then warmer, at any moment around the window: every later target is what it would
    have been without the look-ahead for as long as the hand counts, and never against it."""
    on = {"moves": dict(HABIT["moves"], ahead_deep={"status": "on"}, ahead_rem={"status": "on"},
                        protect={"status": "on"})}
    for h, m, to in ((2, 20, 74.0), (2, 45, 66.0), (3, 20, 75.0)):
        hand = datetime(2026, 12, 21, h, m)
        _, plain = _night(None, hands=[(hand, to)], probs=REM)
        _, ahead = _night(on, hands=[(hand, to)], probs=REM)
        for t in plain:
            since = (t - hand).total_seconds() / 60.0
            if 5 <= since < la.HAND_QUIET_MIN:
                assert ahead[t] == pytest.approx(plain[t], abs=0.05), (hand, t)
            elif since >= la.HAND_QUIET_MIN:
                diff = ahead[t] - plain[t]
                assert diff >= -0.05 if to > 70 else diff <= 0.05, (hand, t)


def test_the_latest_change_is_remembered_when_the_morning_lets_go_of_the_cool_ones():
    """Warmer at 23:00, cooler at 02:00: the morning forgets the cooler one's ceiling, and the
    look-ahead then took "warmer" for your latest word."""
    c, _ = _night(HABIT, hands=[(datetime(2026, 12, 20, 23, 0), 76.0),
                                (datetime(2026, 12, 21, 2, 0), 66.0)], minutes=250)
    c.user_overrides = [x for x in c.user_overrides if x["warmer"]]     # _maybe_begin_morning
    assert c._latest_hand()["warmer"] is False
    saved = json.loads(json.dumps(c.bounds_state()))
    c.last_hand = None
    c.restore_bounds(saved)                                             # and across a restart
    assert c._latest_hand()["warmer"] is False and c._latest_hand()["at"].startswith("2026-12-21T02:00")
    seen = {}
    c.look_ahead.step = lambda now, **k: seen.update(k) or 0.0
    from test_thermal_schedule import _frame
    from sleepctl.models import SleepStage
    now = datetime(2026, 12, 21, 5, 0)
    c._look_ahead_tick(now, _frame(now, stage=SleepStage.LIGHT, hr=54.0, move=0.02), c.cfg, None,
                       disturbed=False)
    assert seen["hand_warmer"] is False and seen["hand_at"].hour == 2
    c._reset_session_bounds()
    assert c._latest_hand() is None                                     # tomorrow starts clean


def test_whole_night_simple_mode_is_untouched():
    c, simple = _night(HABIT, simple=True)
    assert simple == _night(None, simple=True)[1]
    assert c.look_ahead.pending == []


def test_a_trusted_awake_still_needs_a_second_witness():
    from test_thermal_schedule import _frame
    from sleepctl.controller.wake_detection import WakeDetector
    from sleepctl.models import SleepStage
    calm = [_frame(T0 + timedelta(minutes=i), SleepStage.LIGHT, 55.0) for i in range(9)]
    prev = _frame(T0 + timedelta(minutes=9), SleepStage.AWAKE, 55.0)
    d = WakeDetector()
    up = _frame(T0 + timedelta(minutes=10), SleepStage.AWAKE, 66.0)
    alone = _frame(T0 + timedelta(minutes=10), SleepStage.AWAKE, 55.0)
    assert d.evaluate(up, calm + [prev]) is None
    d.trust_awake = True
    assert d.evaluate(up, calm + [prev]) is not None
    assert d.evaluate(up, calm) is None                      # one tick is not enough
    assert d.evaluate(alone, calm + [prev]) is None


def test_one_experiment_a_night_over_many_nights():
    from sleepctl.learning import night_arbiter as na
    owners = [na.choose(n, na.OTHERS) for n in _nights(30)]
    assert set(owners) == set(na.OTHERS) and all(isinstance(o, str) for o in owners)
    # with your temperature still varying, one night in three is theirs, and each gets its turn
    all_nights = _nights(3 * len(na.OTHERS) * 2)
    owners = [na.choose(n, na.ALL) for n in all_nights]
    theirs = [o for o in owners if o in na.OTHERS]
    assert len(theirs) == len(all_nights) / 3 and set(theirs) == set(na.OTHERS)
    assert {o for o in owners if o not in na.OTHERS} == set(na.TEMPERATURE)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    for n in _nights(30):
        d = na.decide(conn, n, False, lambda: na.ALL)
        assert d["owner"] in na.ALL and set(d["held"]) == set(na.ALL) - {d["owner"]}
        assert not na.decide(conn, n, False, lambda: na.ALL)["new"]
