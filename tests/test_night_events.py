"""Night sensors (docs/NIGHT_SENSORS.md): the nightstand phone's events, and how the controller
and the learners use them."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from sleepctl.config import AppConfig
from sleepctl.controller.controller import SleepController
from sleepctl.learning import autopilot as ap
from sleepctl.learning import night_events as ne
from sleepctl.models import ContextRecord, ControllerState, SensorFrame, SleepStage


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    ne.ensure_schema(c)
    return c


def _u(d: datetime) -> float:
    return d.astimezone().timestamp() if d.tzinfo is None else d.timestamp()


# ------------------------------------------------------------------------------- the store
def test_record_keeps_known_kinds_and_skips_junk():
    c = _conn()
    now = datetime.now(timezone.utc)
    out = ne.record(c, [
        {"t": now.timestamp() - 60, "kind": "snore", "conf": 0.9},
        {"t": now.timestamp() - 30, "kind": "noise_spike", "value": -12.5},
        {"t": now.timestamp(), "kind": "pickup"},
        {"t": now.timestamp(), "kind": "voice_recording"},            # not a kind
        {"t": now.timestamp() + 86400, "kind": "snore"},             # future
        {"t": "nope", "kind": "cough"},
        "garbage",
    ], now=now)
    assert out["stored"] == 3 and out["skipped"] == 4
    assert c.execute("SELECT COUNT(*) FROM night_events").fetchone()[0] == 3


def test_an_awakening_right_after_a_sound_is_explained_and_dropped():
    c = _conn()
    t0 = datetime(2026, 12, 13, 2, 0)                    # naive local, like raw_samples
    ne.record(c, [{"t": _u(t0) - 60, "kind": "noise_spike", "value": -10}],
              now=datetime(2026, 12, 13, 8, 0).astimezone())
    wakes = [t0.isoformat(), (t0 + timedelta(hours=1)).isoformat()]
    assert ne.drop_explained(c, wakes) == [wakes[1]]
    # an aware timestamp of the same instant is explained too
    assert ne.drop_explained(c, [t0.astimezone()]) == []


def test_summary_and_recent():
    c = _conn()
    now = datetime.now().astimezone()
    ne.record(c, [{"t": now.timestamp() - i * 60, "kind": "snore"} for i in range(5)]
              + [{"t": now.timestamp() - 30, "kind": "pickup"}], now=now)
    nd = (datetime.now() - timedelta(hours=12)).date().isoformat()
    assert ne.night_summary(c)[nd]["snore"] == 5
    rec = ne.recent(c, minutes=10)
    assert any(e["kind"] == "pickup" for e in rec)
    assert all(e["ts"].tzinfo is None for e in rec)        # the daemon's local clock


# ------------------------------------------------------------------- learners skip noise
def test_autopilot_does_not_score_an_awakening_a_sound_explains():
    c = _conn()
    c.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT)")
    c.execute("CREATE TABLE events (ts TEXT, code TEXT, data TEXT)")
    ap.ensure_schema(c)
    onset = datetime(2026, 12, 12, 23, 0)
    t = onset
    for _ in range(40):
        c.execute("INSERT INTO health_sleep VALUES (?,?, 'core', 'Apple Watch')",
                  (t.isoformat(), (t + timedelta(minutes=11)).isoformat()))
        t += timedelta(minutes=11.25)
    wake = datetime(2026, 12, 13, 2, 0)
    c.execute("INSERT INTO health_sleep VALUES (?,?, 'awake', 'Apple Watch')",
              (wake.isoformat(), (wake + timedelta(minutes=4)).isoformat()))
    rec = {"offsets": {"early": 0, "middle": 0, "late": 1}, "context": "mild"}
    before = {r[1]: r[5] for r in ap.score_night(c, "2026-12-12", rec, lag_min=30.0)}
    assert sum(before.values()) == 1
    ne.record(c, [{"t": _u(wake) - 90, "kind": "noise_spike", "value": -8}],
              now=datetime(2026, 12, 13, 9, 0).astimezone())
    after = {r[1]: r[5] for r in ap.score_night(c, "2026-12-12", rec, lag_min=30.0)}
    assert sum(after.values()) == 0


# ------------------------------------------------------------------------ the controller
BAND = {"cool_edge_f": 79.0, "warm_edge_f": 84.0, "neutral_f": 81.0}


def _ctl():
    cfg = AppConfig()
    c = SleepController(cfg)
    c.thermal.set_measured_neutral(81.0)
    c.comfort_profile = dict(BAND)
    return c


def _asleep(ts):
    return SensorFrame(timestamp=ts, stage=SleepStage.LIGHT, stage_confidence=0.7,
                       heart_rate=56.0, hrv=45.0, respiratory_rate=13.0, movement=0.01,
                       presence=True, data_age_seconds=5.0)


def _run(c, t0, minutes, events=()):
    ctx = ContextRecord(date="2026-12-12", required_wake_time=t0 + timedelta(hours=7))
    recent, out = [], []
    for m in range(minutes):
        t = t0 + timedelta(minutes=m)
        c.note_night_events([e for e in events if e["ts"] <= t])
        f = _asleep(t)
        out.append(c.decide(f, ctx, recent[-30:], t))
        recent.append(f)
    return out


def test_a_phone_pickup_is_an_awakening_at_once():
    c = _ctl()
    t0 = datetime(2026, 12, 13, 2, 0)
    c.restore_session_state("maintenance", t0 - timedelta(hours=3), {"deep_min": 30.0})
    ds = _run(c, t0, 4, events=[{"ts": t0 + timedelta(minutes=2), "kind": "pickup"}])
    assert ds[1].state is ControllerState.MAINTENANCE
    assert ds[2].state is ControllerState.WAKE_RECOVERY
    assert c.last_wake_cause == "phone"


def test_a_noise_awakening_gets_warmth_but_does_not_raise_tonights_floor():
    c = _ctl()
    t0 = datetime(2026, 12, 13, 2, 0)
    c.restore_session_state("maintenance", t0 - timedelta(hours=3), {"deep_min": 30.0})
    c._last_target_f = 81.0
    ev = [{"ts": t0 + timedelta(minutes=1), "kind": "noise_spike"},
          {"ts": t0 + timedelta(minutes=2), "kind": "pickup"}]
    _run(c, t0, 4, events=ev)
    assert c.last_wake_cause == "noise"
    assert c.session_floor_f is None


def test_a_cold_awakening_still_raises_the_floor():
    c = _ctl()
    t0 = datetime(2026, 12, 13, 2, 0)
    c.restore_session_state("maintenance", t0 - timedelta(hours=3), {"deep_min": 30.0})
    c._last_target_f = 81.0
    _run(c, t0, 4, events=[{"ts": t0 + timedelta(minutes=2), "kind": "pickup"}])
    assert c.last_wake_cause == "phone"
    assert c.session_floor_f == 81.0


def test_with_no_heart_rate_a_pickup_still_brings_the_warm_rescue():
    c = _ctl()
    c.autopilot_offsets = {"early": 0.0, "middle": 0.0, "late": 0.0}
    t0 = datetime(2026, 12, 13, 2, 0)
    c.restore_session_state("maintenance", t0 - timedelta(hours=3), {"deep_min": 30.0})
    c._bed_entry_time = t0 - timedelta(hours=3, minutes=20)
    c._last_target_f = 81.0
    ctx = ContextRecord(date="2026-12-12", required_wake_time=t0 + timedelta(hours=6))
    blind = lambda t: SensorFrame(timestamp=t, presence=None, data_age_seconds=5.0)
    c.note_night_events([])
    c.decide(blind(t0), ctx, [], t0)
    base = c._last_target_f
    t1 = t0 + timedelta(minutes=1)
    c.note_night_events([{"ts": t1, "kind": "pickup"}])
    ds = [c.decide(blind(t1 + timedelta(minutes=m)), ctx, [], t1 + timedelta(minutes=m))
          for m in range(4)]
    assert c.last_wake_cause == "phone"
    assert ds[-1].target_temp_f > base


def test_airway_report_uses_the_phone_for_snoring(tmp_path):
    import sqlite3
    from datetime import datetime, timedelta
    from sleepctl.learning import airway, night_events
    conn = sqlite3.connect(":memory:")
    onset = datetime(2026, 12, 14, 0, 0)
    evs = [{"t": (onset + timedelta(minutes=m)).timestamp(), "kind": "noise_level", "value": -60}
           for m in range(0, 300, 1)]
    evs += [{"t": (onset + timedelta(minutes=60, seconds=8 * k)).timestamp(), "kind": "snore",
             "conf": 0.8} for k in range(150)]                       # 20 min of snoring
    evs += [{"t": (onset + timedelta(minutes=120 + k)).timestamp(), "kind": "cough", "conf": 0.9}
            for k in range(3)]
    night_events.record(conn, evs, source="iphone", now=(onset + timedelta(hours=6)).astimezone())
    got = airway._phone_sounds(conn, onset.timestamp(), (onset + timedelta(hours=5)).timestamp())
    assert got == {"snores": 150, "coughs": 3, "spikes": 0}
    assert airway._snore_source(None, 150) == "phone"
    assert airway._snore_source(1200, 150) == "pod"
    quiet = airway._phone_sounds(conn, (onset - timedelta(days=1)).timestamp(),
                                 (onset - timedelta(hours=20)).timestamp())
    assert quiet == {"snores": None, "coughs": None, "spikes": None}


# ------------------------------------------- 2026-12-13: a hand on the dial in the night
def test_turning_the_bed_up_in_the_night_is_a_cold_awakening():
    c = _ctl()
    t0 = datetime(2026, 12, 13, 2, 0)
    c.restore_session_state("maintenance", t0 - timedelta(hours=3), {"deep_min": 30.0})
    c._last_target_f = 81.0
    _run(c, t0, 1)
    assert c.note_manual_awakening(t0 + timedelta(seconds=30), warmer=True) is True
    ds = _run(c, t0 + timedelta(minutes=1), 3)
    assert ds[0].state is ControllerState.WAKE_RECOVERY
    assert c.last_wake_cause == "too_cold"
    assert [w["cause"] for w in c.wake_causes] == ["too_cold"]
    assert c.session_floor_f == 81.0            # read as cold, like any cold awakening


def test_turning_the_bed_down_in_the_night_is_a_warm_awakening_and_is_not_warmed():
    c = _ctl()
    t0 = datetime(2026, 12, 13, 2, 0)
    c.restore_session_state("maintenance", t0 - timedelta(hours=3), {"deep_min": 30.0})
    c._last_target_f = 81.0
    _run(c, t0, 1)
    c.note_manual_awakening(t0 + timedelta(seconds=30), warmer=False)
    _run(c, t0 + timedelta(minutes=1), 3)
    assert c.last_wake_cause == "too_warm"
    assert c.session_floor_f is None            # no floor raised against their own cooling
    assert c._recovery_warm == 0.0


def test_a_change_while_falling_asleep_is_not_an_awakening():
    c = _ctl()
    t0 = datetime(2026, 12, 13, 23, 0)
    c.restore_session_state("induction", t0 - timedelta(minutes=10), {})
    assert c.note_manual_awakening(t0, warmer=True) is False
    assert not getattr(c, "wake_causes", [])


def test_the_morning_why_names_the_temperature_awakenings(tmp_path):
    import json
    import sqlite3
    from sleepctl.learning import morning
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, "
                 "severity TEXT, code TEXT, message TEXT, data TEXT)")
    lo, hi = morning.night_window("2026-12-13")
    at = (lo + (hi - lo) / 2).isoformat()
    conn.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES (?,?,?,?,?,?)",
                 (at, "sleep", "info", "awakening", "awakening (too_warm)",
                  json.dumps({"at": at, "cause": "too_warm"})))
    out = morning.why(conn, "2026-12-13")
    assert "feeling warm" in out["sentence"]


def test_a_bathroom_trip_is_an_awakening_but_not_a_cold_one():
    c = _ctl()
    t0 = datetime(2026, 12, 14, 3, 0)
    c.restore_session_state("maintenance", t0 - timedelta(hours=4), {"deep_min": 40.0})
    c._last_target_f = 81.0
    _run(c, t0, 1)
    assert c.note_declared_awakening(t0 + timedelta(seconds=20), "bathroom") is True
    _run(c, t0 + timedelta(minutes=1), 3)
    assert c.last_wake_cause == "bathroom"
    assert c.session_floor_f is None            # not read as a cold awakening


def test_an_unknown_declared_cause_counts_as_unexplained():
    c = _ctl()
    t0 = datetime(2026, 12, 14, 3, 0)
    c.restore_session_state("maintenance", t0 - timedelta(hours=4), {"deep_min": 40.0})
    _run(c, t0, 1)
    c.note_declared_awakening(t0 + timedelta(seconds=20), "dragons")
    _run(c, t0 + timedelta(minutes=1), 2)
    assert c.last_wake_cause == "unexplained"
