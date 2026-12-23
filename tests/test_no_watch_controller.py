"""No-Watch mode in the controller: shadow by default, acting only when allowed, always bounded
(docs/NO_WATCH.md). A night with a quiet feed is exactly the learned curve of today."""
from datetime import datetime, timedelta

from sleepctl.config import AppConfig
from sleepctl.controller import no_watch as nw
from sleepctl.controller.controller import SleepController
from sleepctl.models import ContextRecord, ControllerState, SensorFrame

BAND = {"cool_edge_f": 79.0, "warm_edge_f": 84.0, "neutral_f": 81.0}
OFFSETS = {"early": -0.5, "middle": 0.0, "late": 1.0}
ENTRY = datetime(2026, 12, 6, 23, 0)
WAKE = datetime(2026, 12, 7, 7, 0)


def _ctl():
    c = SleepController(AppConfig())
    c.thermal.set_measured_neutral(81.0)
    c.comfort_profile = dict(BAND)
    c.autopilot_offsets = dict(OFFSETS)
    c.assumed_onset_latency_min = 20.0
    c._last_target_f = 81.0
    return c


def _epoch(t, kind="still"):
    base = dict(ts=t, n_s=60, moving_s=0, active_s=60, mean=0.003, present=True,
                breath_rate=14.0, breath_reg=0.5)
    if kind == "move":
        base.update(moving_s=9, mean=0.3, breath_rate=None, breath_reg=None)
    return nw.Epoch(**base)


def _run(c, minutes, kinds=None, acting=None, shared=False, start=ENTRY, feed=True):
    """Blind night (no heart rate); one live-feed epoch a minute following ``kinds``."""
    ctx = ContextRecord(date="2026-12-06", required_wake_time=WAKE)
    out = []
    for m in range(minutes):
        t = start + timedelta(minutes=m)
        if feed:
            k = (kinds(m) if callable(kinds) else (kinds or "still"))
            c.note_pod_live(_epoch(t, k), shared=shared, acting=acting)
        out.append(c.decide(SensorFrame(timestamp=t, presence=True, data_age_seconds=5.0),
                            ctx, [], t))
    return out


def _states(ds):
    return [(d.state, round(d.target_temp_f, 2)) for d in ds]


def test_shadow_changes_nothing_and_says_what_it_would_have_done():
    base = _run(_ctl(), 45, feed=False)
    c = _ctl()
    ds = _run(c, 45, kinds="still")                       # acting defaults to off
    assert _states(ds) == _states(base)
    assert c.sleep_onset_time == ENTRY + timedelta(minutes=20)
    ev = [e for e in c.curve_events if e["event"] == "no_watch_shadow_onset"]
    assert len(ev) == 1
    assert ev[0]["status"] == "asleep" and ev[0]["assumed"] == (ENTRY + timedelta(minutes=20)).isoformat()
    st = c.no_watch_status()
    assert st["acting"] == {"onset": False, "awake": False} and st["shadow"]["onset"]


def test_acting_leaves_induction_when_sleep_is_seen_and_stamps_that_onset():
    c = _ctl()
    ds = _run(c, 30, kinds="still", acting={"onset": True, "awake": False})
    assert c.sleep_onset_time == ENTRY + timedelta(minutes=nw.MIN_AFTER_ENTRY_MIN)
    assert c.onset_assumed and c.onset_source == "bed_sensors"
    first_maint = next(i for i, d in enumerate(ds) if d.state is ControllerState.MAINTENANCE)
    assert 10 <= first_maint < 20                          # before the assumed 20 min
    assert "bed's own sensors" in ds[first_maint].reason


def test_acting_never_goes_before_the_minimum_after_bed_entry():
    c = _ctl()
    _run(c, 30, kinds="still", acting={"onset": True, "awake": False})
    assert c.sleep_onset_time >= ENTRY + timedelta(minutes=nw.MIN_AFTER_ENTRY_MIN)


def test_clearly_awake_at_the_assumed_time_waits_but_never_past_the_margin():
    c = _ctl()
    ds = _run(c, 45, kinds="move", acting={"onset": True, "awake": False})
    first_maint = next(i for i, d in enumerate(ds) if d.state is ControllerState.MAINTENANCE)
    assert first_maint > 20                                # delayed beyond the assumed 20
    assert first_maint <= 20 + nw.LATE_MARGIN_MIN + 1      # ...but only by the margin
    assert c.sleep_onset_time <= ENTRY + timedelta(minutes=20 + nw.LATE_MARGIN_MIN)


def test_acting_with_a_dead_feed_is_exactly_todays_curve():
    base = _run(_ctl(), 45, feed=False)
    c = _ctl()
    ds = _run(c, 45, feed=False, acting={"onset": True, "awake": True})
    assert _states(ds) == _states(base)


def test_a_shared_bed_does_not_delay_onset_even_when_acting():
    base = _run(_ctl(), 45, feed=False)
    c = _ctl()
    ds = _run(c, 45, kinds="move", acting={"onset": True, "awake": True}, shared=True)
    assert [d.state for d in ds] == [d.state for d in base]
    assert c.sleep_onset_time == ENTRY + timedelta(minutes=20)


def _burst(m):
    return "move" if 60 <= m < 65 else "still"


def test_an_awakening_in_the_feed_brings_the_warm_rescue_when_acting():
    c = _ctl()
    ds = _run(c, 80, kinds=_burst, acting={"onset": True, "awake": True})
    warm = AppConfig().tunables.wake_recovery_warm_f
    after = [d for d, m in zip(ds, range(80)) if 65 <= m <= 70]
    before = [d for d, m in zip(ds, range(80)) if 45 <= m < 55]
    assert max(d.target_temp_f for d in after) >= min(d.target_temp_f for d in before) + 0.5 * warm
    assert c.wake_causes and c.wake_causes[-1]["cause"] == "unexplained"
    assert c.wake_causes[-1].get("via") == "bed_sensors"


def test_the_same_burst_in_shadow_changes_nothing_and_is_logged():
    base = _run(_ctl(), 80, feed=False)
    c = _ctl()
    ds = _run(c, 80, kinds=_burst)
    assert _states(ds) == _states(base)
    assert any(e["event"] == "no_watch_shadow_awakening" for e in c.curve_events)
    assert not getattr(c, "wake_causes", [])


def test_a_shared_bed_never_acts_on_movement_awakenings():
    base = _run(_ctl(), 80, feed=False)
    c = _ctl()
    ds = _run(c, 80, kinds=_burst, acting={"onset": False, "awake": True}, shared=True)
    assert _states(ds) == _states(base)
    assert not getattr(c, "wake_causes", [])


def test_live_heart_rate_still_takes_over_and_the_night_goes_on():
    c = _ctl()
    _run(c, 25, kinds="still", acting={"onset": True, "awake": True})
    t = ENTRY + timedelta(minutes=26)
    f = SensorFrame(timestamp=t, heart_rate=58.0, hrv=40.0, respiratory_rate=13.0, movement=0.02,
                    presence=True, data_age_seconds=5.0)
    d = c.decide(f, ContextRecord(date="2026-12-06", required_wake_time=WAKE), [], t)
    assert not c.curve_active and not d.reason.startswith("no live heart rate")
