"""No live heart rate: the night follows the learned curve instead of freezing (2026-12-06).

The Watch was off; the Pod's own vitals arrived 1 h 43 min after bed entry. Until then every
tick held the last command ("data stale"/"data quality low") and onset waited for data, so the
warm start never ended and none of the night's curve ran.
"""
from datetime import datetime, timedelta

from sleepctl.config import AppConfig
from sleepctl.controller.controller import SleepController
from sleepctl.models import ContextRecord, ControllerState, SensorFrame, SleepStage

BAND = {"cool_edge_f": 79.0, "warm_edge_f": 84.0, "neutral_f": 81.0}
ENTRY = datetime(2026, 12, 6, 23, 0)
WAKE = datetime(2026, 12, 7, 7, 0)
OFFSETS = {"early": -0.5, "middle": 0.0, "late": 1.0}


def _ctl(curve=True):
    cfg = AppConfig()
    cfg.tunables.curve_when_blind = curve
    c = SleepController(cfg)
    c.thermal.set_measured_neutral(81.0)
    c.comfort_profile = dict(BAND)
    c.autopilot_offsets = dict(OFFSETS)
    c.assumed_onset_latency_min = 20.0
    c._last_target_f = 81.0
    return c


def _blind(ts):
    """In bed, no heart rate (no Watch; the Pod's vitals not in yet)."""
    return SensorFrame(timestamp=ts, presence=True, data_age_seconds=5.0)


def _live(ts):
    return SensorFrame(timestamp=ts, stage=SleepStage.LIGHT, stage_confidence=0.7,
                       heart_rate=58.0, hrv=40.0, respiratory_rate=13.0, movement=0.02,
                       presence=True, data_age_seconds=5.0)


def _night(c, until, frame=_blind, start=ENTRY, wake=WAKE):
    ctx = ContextRecord(date="2026-12-06", required_wake_time=wake)
    out, recent, t = [], [], start
    while t <= until:
        f = frame(t)
        out.append(c.decide(f, ctx, recent[-30:], t))
        recent.append(f)
        t += timedelta(minutes=1)
    return out


def test_onset_is_assumed_at_the_usual_latency_and_the_night_moves_on():
    c = _ctl()
    ds = _night(c, ENTRY + timedelta(minutes=40))
    assert ds[0].state is ControllerState.INDUCTION
    assert c.onset_assumed
    assert c.sleep_onset_time == ENTRY + timedelta(minutes=20)
    assert ds[-1].state is ControllerState.MAINTENANCE
    assert "no live heart rate" in ds[-1].reason


def test_warm_start_then_the_learned_early_phase():
    c = _ctl()
    ds = _night(c, ENTRY + timedelta(minutes=19))
    curve = [d for d in ds if "no live heart rate" in d.reason]
    assert curve and all(d.target_temp_f > 81.0 for d in curve), "no warm start"
    ds = _night(c, ENTRY + timedelta(minutes=90), start=ENTRY + timedelta(minutes=20))
    assert abs(ds[-1].target_temp_f - 80.5) < 0.3          # 81 + early -0.5
    assert "early phase" in ds[-1].reason


def test_late_phase_warmth_arrives_without_any_data():
    c = _ctl()
    _night(c, ENTRY + timedelta(minutes=30))
    late = WAKE - timedelta(minutes=90)
    c.decide(_blind(late - timedelta(minutes=60)), ContextRecord(date="2026-12-06",
             required_wake_time=WAKE), [], late - timedelta(minutes=60))
    ds = _night(c, late, start=late - timedelta(minutes=59))
    assert ds[-1].state is ControllerState.MAINTENANCE
    assert ds[-1].target_temp_f >= 81.9                      # 81 + late +1


def test_live_heart_rate_takes_back_over():
    c = _ctl()
    _night(c, ENTRY + timedelta(minutes=40))
    assert c.curve_active
    t = ENTRY + timedelta(minutes=41)
    d = c.decide(_live(t), ContextRecord(date="2026-12-06", required_wake_time=WAKE), [], t)
    assert not c.curve_active
    assert not d.reason.startswith("no live heart rate")
    assert c.sleep_onset_time == ENTRY + timedelta(minutes=20)   # the phases stay put


def test_switched_off_it_holds_as_before():
    c = _ctl(curve=False)
    ds = _night(c, ENTRY + timedelta(minutes=40))
    assert not any("no live heart rate" in d.reason for d in ds)
    assert not c.onset_assumed


def test_curve_stays_inside_the_comfort_band_and_slew():
    c = _ctl()
    ds = _night(c, ENTRY + timedelta(minutes=120))
    step = AppConfig().tunables.max_step_f
    temps = [d.target_temp_f for d in ds]
    assert all(abs(b - a) <= step + 1e-6 for a, b in zip(temps, temps[1:]))
    asleep = [d.target_temp_f for d in ds if d.state is ControllerState.MAINTENANCE]
    assert asleep and min(asleep) >= 79.0 - 0.5 - 1e-6 and max(asleep) <= 84.5 + 1e-6


def test_a_chain_of_cooler_changes_cannot_drag_tonights_ceiling_to_the_cold():
    """2026-12-06: six cooler steps off a 97 F bed walked the ceiling to 58 F."""
    c = _ctl()
    for prior in (96.7, 65.0, 64.0, 62.0, 61.0, 59.0):
        c.note_user_override(prior, warmer=False)
    # Changed 2026-12-23: was == 79.0 (the cool edge). The band can be learned too warm and then
    # undid deliberate cooling; the ceiling is now halfway from the first temperature fled to
    # the coldest chosen: (96.7 + 58) / 2.
    assert abs(c.session_ceiling_f - 77.35) < 1e-9


# ------------------------------------------------------------------- the morning's learning
import json
import sqlite3

from sleepctl.learning import autopilot as ap


def _apple_night(c, onset, awake_at):
    c.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT)")
    c.execute("CREATE TABLE events (ts TEXT, code TEXT, data TEXT)")
    t = onset
    for _ in range(40):
        c.execute("INSERT INTO health_sleep VALUES (?,?, 'core', 'Eight Sleep')",
                  (t.isoformat(), (t + timedelta(minutes=11)).isoformat()))
        t += timedelta(minutes=11.25)
    for a in awake_at:
        c.execute("INSERT INTO health_sleep VALUES (?,?, 'awake', 'Eight Sleep')",
                  (a.isoformat(), (a + timedelta(minutes=4)).isoformat()))


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    ap.ensure_schema(c)
    return c


def test_the_curve_is_scored_from_the_onset_it_assumed():
    """The measured onset was 23:00, but the curve's phases ran from an assumed 00:00: an
    awakening at 03:20 (lag 30 min -> 02:50) fell in the curve's EARLY phase (00:00-03:00),
    though by the measured onset it would count against the middle."""
    c = _conn()
    _apple_night(c, datetime(2026, 12, 6, 23, 0), [datetime(2026, 12, 7, 3, 20)])
    rec = {"offsets": OFFSETS, "context": "mild",
           "assumed_onset": datetime(2026, 12, 7, 0, 0).isoformat()}
    by = {r[1]: r for r in ap.score_night(c, "2026-12-06", rec, lag_min=30.0)}
    assert by["early"][5] == 1 and by["middle"][5] == 0
    plain = {r[1]: r for r in ap.score_night(c, "2026-12-06", {"offsets": OFFSETS,
                                                                  "context": "mild"},
                                             lag_min=30.0)}
    assert plain["early"][5] == 0 and plain["middle"][5] == 1


def test_a_blind_night_waits_for_the_mornings_sleep_data():
    c = _conn()
    c.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT)")
    rec = {"offsets": OFFSETS, "maint_ticks": 400, "curve_ticks": 300}
    assert ap.is_curve_night(rec)
    assert ap.score_night(c, "2026-12-06", rec) is None


def test_ticks_and_assumed_onset_are_recorded_with_the_plan():
    c = _conn()
    c.execute("INSERT INTO settings_kv VALUES ('autopilot_plans', ?)",
              (json.dumps({"2026-12-06": {"offsets": OFFSETS}}),))
    for i in range(20):
        ap.note_tick(c, "2026-12-06", True, curve=i < 15)
    ap.note_assumed_onset(c, "2026-12-06", datetime(2026, 12, 7, 0, 0))
    rec = json.loads(c.execute("SELECT value FROM settings_kv WHERE key='autopilot_plans'"
                               ).fetchone()[0])["2026-12-06"]
    assert rec["maint_ticks"] == 20 and rec["curve_ticks"] == 15
    assert rec["assumed_onset"].startswith("2026-12-07T00:00")


def test_help_me_fall_asleep_starts_from_now_not_last_nights_entry():
    """2026-12-07 21:29: the forced induction kept the previous night's 21:37 entry, and the
    curve assumed sleep at 22:22 the day before -- one minute after getting in."""
    from datetime import datetime as _dt
    c = _ctl()
    c._bed_entry_time = _dt.now() - timedelta(hours=24)
    c._sleep_onset_time = _dt.now() - timedelta(hours=23)
    c.set_session("induce")
    assert c.sm.state is ControllerState.INDUCTION
    assert c._bed_entry_time is None and c._sleep_onset_time is None   # leftover cleared
    t = _dt.now()
    c.decide(_blind(t), ContextRecord(date="2026-12-07", required_wake_time=t +
                                      timedelta(hours=8)), [], t)
    assert c._bed_entry_time == t                                       # the session's own
    assert c.sm.state is ControllerState.INDUCTION


def test_a_leftover_entry_is_never_used_by_the_curve():
    c = _ctl()
    c.sm.state = ControllerState.INDUCTION
    c._bed_entry_time = ENTRY - timedelta(hours=24)       # yesterday's
    ds = _night(c, ENTRY + timedelta(minutes=12), start=ENTRY)
    assert ds[-1].state is ControllerState.INDUCTION      # not "asleep" a minute in
    assert c.sleep_onset_time is None or c.sleep_onset_time > ENTRY


def _no_presence(ts):
    """This account's Pod: no presence report at night, no heart rate."""
    return SensorFrame(timestamp=ts, presence=None, data_age_seconds=5.0)


def _blind_night(c, hours, start=ENTRY):
    """As 2026-12-09: no alarm armed (an armed alarm already keeps a session alive)."""
    _night(c, start + timedelta(minutes=2), start=start, wake=None)  # got in (Pod saw it)
    return _night(c, start + timedelta(hours=hours), frame=_no_presence,
                  start=start + timedelta(minutes=3), wake=None)


def test_a_heart_rate_less_night_is_not_abandoned_after_an_hour():
    """2026-12-09: no heart rate from 23:25; the abandon rule ended the session at 00:20 and
    the bed went back to the evening get-in hold with the sleeper in it."""
    c = _ctl()
    ds = _blind_night(c, 4)
    assert all(d.state is not ControllerState.IDLE for d in ds)
    assert ds[-1].state is ControllerState.MAINTENANCE


def test_an_afternoon_session_on_a_stray_reading_still_ends():
    c = _ctl()
    start = datetime(2026, 12, 6, 14, 0)
    c.sm.state = ControllerState.INDUCTION
    c._bed_entry_time = start
    ds = _night(c, start + timedelta(minutes=90), frame=_no_presence, start=start, wake=None)
    assert ds[-1].state is ControllerState.IDLE


def test_a_blind_session_ends_after_the_night_cap():
    c = _ctl()
    c.cfg.tunables.curve_session_max_h = 2.0
    ds = _blind_night(c, 3)
    assert ds[-1].state is ControllerState.IDLE
