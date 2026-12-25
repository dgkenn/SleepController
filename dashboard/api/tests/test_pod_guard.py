"""Exclusive control: the daemon writes its level back over anything else that sets the bed.

The Eight Sleep app's schedule cannot be disabled through the API on this account (403), so
the only defence that always works is to notice the device's accepted target disagreeing with
ours and re-assert ours -- every time, within about a minute, while the Settings toggle is on.
"""
import asyncio
import json
from datetime import datetime, timedelta

from sleepctl.models import SensorFrame, SleepStage

from test_live_daemon import _daemon


def _run(coro):
    loop = asyncio.new_event_loop()      # closed here, not whenever the collector gets to it
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _frame(target_level):
    return SensorFrame(timestamp=datetime.now(), stage=SleepStage.LIGHT, heart_rate=60.0,
                       presence=None, target_level=target_level, device_level=target_level,
                       data_age_seconds=5.0)


durations = []


def _armed(commanded=-58, ago_s=600):
    d, client, repo = _daemon()
    writes = []
    durations.clear()
    # The daemon fixture shares one database across the file; the toggle test below writes
    # pod_guard=false into it, so every test starts from the shipped default.
    repo.conn.execute("DELETE FROM settings_kv WHERE key='pod_guard'")
    repo.conn.execute("DELETE FROM settings_kv WHERE key='pod_our_levels'")
    repo.conn.execute("DELETE FROM settings_kv WHERE key='auto_max_f'")
    repo.conn.commit()
    d._guard_enabled_cache = None
    d._our_levels = []

    async def set_heating_level(level, duration_s=0):
        writes.append(level)
        durations.append(duration_s)

    client.set_heating_level = set_heating_level
    d.power_on, d.paused, d.away, d.mode = True, False, False, "auto"
    d._last_commanded_level = commanded
    d._last_command_at = datetime.now() - timedelta(seconds=ago_s)
    return d, repo, writes


def test_a_foreign_accepted_target_with_no_schedule_is_the_user_and_is_honoured():
    """Before 2026-09-20 this case was re-asserted. The night showed who moves the accepted
    target when no schedule is driving: the person in the bed, who was cold."""
    d, repo, writes = _armed()
    now = datetime.now()
    assert _run(d._guard_pod(_frame(-30), now)) is False
    assert writes == []
    assert d._last_commanded_level == -30
    s = d._pod_guard_summary()
    assert s["enabled"] is True and s["reasserts_24h"] == 0 and s["user_overrides_24h"] == 1


def test_agreement_resets_the_streak():
    d, repo, writes = _armed()
    now = datetime.now()
    _run(d._guard_pod(_frame(-30), now))
    _run(d._guard_pod(_frame(-57), now + timedelta(seconds=60)))     # back in agreement
    assert _run(d._guard_pod(_frame(-30), now + timedelta(seconds=120))) is False
    assert writes == []


def test_our_own_fresh_command_is_given_time_to_settle():
    d, repo, writes = _armed(ago_s=10)
    now = datetime.now()
    for k in range(3):
        _run(d._guard_pod(_frame(-30), now + timedelta(seconds=k)))
    assert writes == []


def test_the_settings_toggle_turns_the_guard_off():
    d, repo, writes = _armed()
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES ('pod_guard', ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(False),))
    repo.conn.commit()
    d._guard_enabled_cache = None
    now = datetime.now()
    for k in range(3):
        _run(d._guard_pod(_frame(-30), now + timedelta(seconds=60 * k)))
    assert writes == []
    assert d._pod_guard_summary()["enabled"] is False


def test_reasserts_are_rate_limited():
    d, repo, writes = _armed()
    now = datetime.now()
    for k in range(6):                       # six disagreeing reads a minute apart
        _run(d._guard_pod(_frame(-30), now + timedelta(seconds=60 * k)))
    assert len(writes) <= 3


def test_the_default_setting_is_on(auth_client):
    r = auth_client.get("/settings")
    assert r.status_code == 200
    assert r.json()["defaults"]["pod_guard"] is True


def test_the_conflict_check_reports_the_guard():
    from app import diagnostics
    c = diagnostics._check_external_conflict(
        None, {"pod_guard": {"enabled": True, "reasserts_24h": 4,
                             "last_observed_level": -30, "last_commanded_level": -58}},
        history=[])
    assert c["status"] == "warn"
    assert "overrode 4" in c["detail"]
    c = diagnostics._check_external_conflict(None, {"pod_guard": {"enabled": False, "reasserts_24h": 0}},
                                             history=[])
    assert "OFF" in c["detail"]


# ------------------------------------------------------- 2026-09-20: the schedule takeover
def _schedule(d, target, activity="schedule"):
    """The device's own session, as device_status reports it: "schedule" is the app's bedtime
    schedule (fought); "temperatureControl" is a person setting a temperature (honoured)."""
    d._safe_device_status = lambda: {"external_schedule": {
        "activity": activity, "target_level": target, "active": True}}


def test_the_schedule_register_is_watched_even_right_after_our_own_write():
    """01:03-04:25: the accepted target kept echoing our -58 while the schedule's target read -3
    and the water followed it. The old guard compared only the accepted target and saw peace."""
    d, repo, writes = _armed(commanded=-58, ago_s=10)      # we wrote 10 s ago
    _schedule(d, -3)
    now = datetime.now()
    assert _run(d._guard_pod(_frame(-58), now)) is False              # read 1
    assert _run(d._guard_pod(_frame(-58), now + timedelta(seconds=60))) is True
    assert writes == [-58]
    s = d._pod_guard_summary()
    assert s["reasserts_24h"] == 1 and s["last_observed_level"] == -3


def test_a_schedule_honouring_our_level_is_not_a_fight():
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    _schedule(d, -57)
    now = datetime.now()
    for k in range(3):
        _run(d._guard_pod(_frame(-58), now + timedelta(seconds=60 * k)))
    assert writes == []


def test_every_write_is_a_timed_override_not_a_bare_level_set():
    """A bare currentLevel set is what the schedule supersedes; the timed override is the
    app's own mechanism for beating its schedule."""
    d, repo, writes = _armed()
    _run(d._set_level(-58))
    assert writes == [-58]
    assert durations == [7200]


def test_a_long_hold_is_renewed_before_the_override_lapses():
    """The controller only writes when its target changes; a 3-hour hold would let the
    schedule back in once the override expired."""
    d, repo, writes = _armed(commanded=-58, ago_s=7200 // 2 + 5)
    now = datetime.now()
    _run(d._guard_pod(_frame(-58), now))
    assert writes == [-58]
    assert durations == [7200]


# ------------------------------------------------- 2026-09-20 01:03: the user's own hand
def test_a_manual_change_from_the_phone_is_honoured_not_fought():
    """The user woke cold at 68F and set 80F. Writing 68F back every two minutes would have
    fought them all night."""
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    _schedule(d, -3, activity="temperatureControl")
    now = datetime.now()
    assert _run(d._guard_pod(_frame(-58), now)) is False
    assert writes == [], "the guard wrote our level back over the user's"
    assert d._last_commanded_level == -3            # we hold THEIR level now
    assert d._user_override_active(now + timedelta(minutes=30))
    assert not d._user_override_active(now + timedelta(minutes=61))
    s = d._pod_guard_summary()
    assert s["user_overrides_24h"] == 1 and s["reasserts_24h"] == 0


def _in_session(d):
    from datetime import datetime as _dt, timedelta as _td
    d.cycle.controller.restore_session_state("maintenance", _dt.now() - _td(hours=2), {"deep_min": 10.0})


def test_a_warmer_override_raises_tonights_floor_a_degree_above_where_they_were():
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = None     # no warm-edge cap in this test
    _schedule(d, -3, activity="temperatureControl")
    _run(d._guard_pod(_frame(-58), datetime.now()))
    from sleepctl.controller.calibration import level_to_fahrenheit
    from sleepctl.controller.thermal import default_level_to_f
    prior = default_level_to_f(-58)
    chosen = level_to_fahrenheit(-3)
    # at least a degree above what they fled, and halfway to what they chose
    assert d.cycle.controller.session_floor_f == max(prior + 1.0, prior + 0.5 * (chosen - prior))
    assert d.cycle.controller.session_floor_f > prior + 1.0
    assert d.cycle.controller.session_ceiling_f is None


def test_a_cooler_override_lowers_tonights_ceiling():
    d, repo, writes = _armed(commanded=-20, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = None   # the plain rule (no comfort range to stop at)
    _schedule(d, -60, activity="temperatureControl")
    _run(d._guard_pod(_frame(-20), datetime.now()))
    from sleepctl.controller.thermal import default_level_to_f
    # Changed 2026-12-23: was a degree under the temperature fled. That left the bed almost
    # where the sleeper had fled from; now halfway to what they chose (never under the floor).
    fled, chosen = default_level_to_f(-20), default_level_to_f(-60)
    floor = d.cfg.tunables.maintenance_floor_f
    assert d.cycle.controller.session_ceiling_f == max(floor, min(fled - 1.0,
                                                                  (fled + chosen) / 2.0))


def test_a_cooler_override_is_not_stopped_at_the_cool_edge():
    """2026-12-06: six cooler steps walked tonight's ceiling to 58 F."""
    d, repo, writes = _armed(commanded=-5, ago_s=600)     # ~79.6 F
    _in_session(d)
    d.cycle.controller.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0}
    _schedule(d, -20, activity="temperatureControl")      # ~76.3 F: honoured (inside margin)
    _run(d._guard_pod(_frame(-5), datetime.now()))
    assert d._user_override["level"] == -20
    # Changed 2026-12-23: the ceiling stopped at the cool edge (79.0). With a band learned too
    # warm that cancelled deliberate cooling; halfway (below) is what now limits the walk down.
    from sleepctl.controller.thermal import default_level_to_f
    fled, chosen = default_level_to_f(-5), default_level_to_f(-20)
    assert d.cycle.controller.session_ceiling_f == min(fled - 1.0, (fled + chosen) / 2.0)
    assert d.cycle.controller.session_ceiling_f < 79.0


def test_the_accepted_target_moving_with_no_schedule_is_also_the_user():
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    now = datetime.now()
    _run(d._guard_pod(_frame(-3), now))               # accepted target -3, no schedule active
    assert writes == []
    assert d._last_commanded_level == -3


def test_the_schedule_is_still_fought_after_a_user_override_expires():
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    _schedule(d, -3, activity="schedule")
    now = datetime.now()
    _run(d._guard_pod(_frame(-58), now))
    assert _run(d._guard_pod(_frame(-58), now + timedelta(seconds=60))) is True
    assert writes == [-58]


# ------------------------------------------------------------- 2026-09-20 05:48, after the deploy
# The daemon restarted on a deploy, wrote 69F over the 80F the user had set, then saw its own
# timed override come back through the register as "temperatureControl" and adopted it as a
# second manual change -- moving tonight's ceiling to 79F in the middle of the morning.

def test_our_own_timed_override_echoed_by_the_register_is_not_the_user():
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    now = datetime.now()
    d._our_levels = [(-54, now - timedelta(minutes=2))]        # we wrote -54 two minutes ago
    d._last_commanded_level = -3                              # ...while holding the user's -3
    _schedule(d, -54, activity="temperatureControl")
    d._user_override = {"level": -3, "prior_level": -54, "until": now + timedelta(minutes=50)}
    assert _run(d._guard_pod(_frame(-54), now)) is False
    assert d._user_override is None                          # the hold ended...
    assert d._last_commanded_level == -54                    # ...and ours is what is on the bed
    assert writes == []
    assert d._pod_guard_summary()["user_overrides_24h"] == 0


def test_the_first_look_after_a_restart_adopts_a_manual_level_before_writing():
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    d._last_commanded_level = None                           # fresh process: nothing of ours yet
    _schedule(d, -3, activity="temperatureControl")
    now = datetime.now()
    assert _run(d._guard_pod(_frame(-3), now)) is False
    assert d._user_override_active(now + timedelta(minutes=30))
    assert d._last_commanded_level == -3
    assert writes == []
    # held, but not counted as the user's hand: it may be our own previous override
    assert d._pod_guard_summary()["user_overrides_24h"] == 0


def test_a_daytime_manual_level_moves_no_bounds():
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    assert not d._session_running()
    _schedule(d, -3, activity="temperatureControl")
    _run(d._guard_pod(_frame(-58), datetime.now()))
    assert d._user_override_active(datetime.now() + timedelta(minutes=1))
    assert d.cycle.controller.session_floor_f is None
    assert d.cycle.controller.session_ceiling_f is None


def test_a_new_session_starts_with_clean_bounds_and_no_hold():
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    _in_session(d)
    _schedule(d, -3, activity="temperatureControl")
    _run(d._guard_pod(_frame(-58), datetime.now()))
    assert d.cycle.controller.session_floor_f is not None
    d._start_induce()
    assert d._user_override is None
    assert d.cycle.controller.session_floor_f is None
    assert d.cycle.controller.session_ceiling_f is None


def test_nothing_is_written_while_no_session_is_running():
    """By day the bed is the user's: the daemon neither writes nor guards it."""
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    d.cycle.pending_level = lambda decision, frame, now: -40      # the controller wants -40
    d._session_running = lambda: False
    _run(d.control_tick())
    _run(d.control_tick())
    assert writes == []
    d._session_running = lambda: True
    _run(d.control_tick())
    assert writes == [-40]


def test_the_conflict_check_is_informational_while_a_manual_level_is_honoured():
    from app import diagnostics
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    extra = {"device": {"external_schedule": {"activity": "temperatureControl", "target_level": -3, "active": True}},
             "pod_guard": {"enabled": True, "reasserts_24h": 0, "user_override_active": True,
                           "user_override_level": -3}}
    fake = {"status": "external_setpoint_conflict", "reason": "device -3 vs ours -54"}
    import sleepctl.diagnostics_thermal as dt
    orig = dt.detect_external_conflict
    dt.detect_external_conflict = lambda device, history: fake
    try:
        c = diagnostics._check_external_conflict(repo, extra, history=[])
    finally:
        dt.detect_external_conflict = orig
    assert c["status"] == "info" and "set by hand" in c["detail"]


def test_our_writes_survive_a_restart_so_the_first_look_does_not_adopt_them():
    """2026-09-20 06:08: the restarted daemon met its own -54 override on the bed and adopted it
    as a hand on the phone."""
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    _run(d._set_level(-54))                                  # written and persisted
    from test_live_daemon import _daemon
    d2, client2, repo2 = _daemon()                            # a fresh process on the same DB
    assert any(l == -54 for l, _ in d2._our_levels)
    d2.power_on, d2.paused, d2.away, d2.mode = True, False, False, "auto"
    d2._last_commanded_level = None
    _schedule(d2, -54, activity="temperatureControl")
    _run(d2._guard_pod(_frame(-54), datetime.now()))
    assert getattr(d2, "_user_override", None) is None
    repo.conn.execute("DELETE FROM settings_kv WHERE key='pod_our_levels'")
    repo.conn.commit()


def test_the_thermal_stall_warning_is_silent_outside_a_session():
    d, repo, writes = _armed(commanded=-58, ago_s=600)
    logs = []
    d._log = lambda msg: logs.append(msg)
    d._session_running = lambda: False

    class _Th:
        state, reason = "stalled", "moved the WRONG WAY"
    d.thermal.status = lambda now: _Th()
    d._thermal_state = "ok"
    d._record_thermal(_frame(-58), datetime.now())
    assert not any("WRONG WAY" in m for m in logs)


def test_hot_flash_mode_is_kept_off_by_the_guard():
    """2026-12-01/02: Eight Sleep's Hot Flash mode (delta -100) walked the bed to its coldest six
    times. The guard switches it off at most hourly, in any mode."""
    d, repo, writes = _armed()
    calls = []

    class _HF:
        enabled = True

    async def set_hot_flash(enabled):
        calls.append(enabled)
        changed = _HF.enabled != enabled
        _HF.enabled = enabled
        return changed

    d.client.set_hot_flash = set_hot_flash
    d._guard_hot_flash_at = None
    now = datetime.now()
    _run(d._guard_pod(_frame(-58), now))
    assert calls == [False] and _HF.enabled is False
    _run(d._guard_pod(_frame(-58), now + timedelta(minutes=10)))
    assert calls == [False]                                   # not again within the hour
    _run(d._guard_pod(_frame(-58), now + timedelta(minutes=61)))
    assert calls == [False, False]
    assert d._pod_guard_summary()["mode"] == "auto"


# ------------------------------------------- 2026-12-03: the Pod 3 calls everything "schedule"
def test_on_the_pod3_a_change_that_is_not_a_phase_level_is_the_user(monkeypatch):
    """The Pod 3 reports a person's change in the Eight Sleep app as activity "schedule" too.
    With its own phase levels parked at ours (-49), a target of -20 is not the Pod's phase:
    a person set it, and it is honoured."""
    d, repo, writes = _armed(commanded=-49, ago_s=600)
    monkeypatch.setattr(d, "_eight_phase_levels", [-49, -49, -49], raising=False)
    _schedule(d, -20)
    now = datetime.now()
    assert _run(d._guard_pod(_frame(-49), now)) is False
    assert writes == [] and d._last_commanded_level == -20
    assert d._user_override_active(now + timedelta(minutes=30))
    _forget_our_levels(repo)


def test_on_the_pod3_its_own_phase_level_is_still_put_back(monkeypatch):
    """00:19 smart:initial -> -20 while the phase levels were still the app's (-20 / +20)."""
    d, repo, writes = _armed(commanded=-44, ago_s=600)
    monkeypatch.setattr(d, "_eight_phase_levels", [50, -20, 20], raising=False)
    _schedule(d, -20)
    now = datetime.now()
    _run(d._guard_pod(_frame(-44), now))
    assert _run(d._guard_pod(_frame(-44), now + timedelta(seconds=60))) is True
    assert writes == [-44]
    _forget_our_levels(repo)


def _forget_our_levels(repo):
    """The database is shared with later test files: our written levels must not linger."""
    repo.conn.execute("DELETE FROM settings_kv WHERE key='pod_our_levels'")
    repo.conn.commit()


# ------------------------------------------------ 2026-12-04 break test: the manual hold
def test_a_manual_hold_survives_a_restart(monkeypatch):
    d, repo, writes = _armed(commanded=-51, ago_s=600)
    monkeypatch.setattr(d, "_eight_phase_levels", [-51, -51, -51], raising=False)
    _schedule(d, -21)
    now = datetime.now()
    _run(d._guard_pod(_frame(-51), now))
    assert d._user_override_active(now)
    d2, _, _ = _daemon()
    d2._restore_user_override(now + timedelta(minutes=5))
    assert d2._user_override_active(now + timedelta(minutes=5))
    assert d2._last_commanded_level == -21
    d2._restore_user_override(now + timedelta(minutes=61))     # expired: nothing restored again
    d._user_override = None                                     # clears the saved hold
    d3, _, _ = _daemon()
    d3._restore_user_override(now)
    assert not d3._user_override_active(now)
    _forget_our_levels(repo)


def test_the_pods_phase_change_does_not_end_a_manual_hold(monkeypatch):
    d, repo, writes = _armed(commanded=-51, ago_s=600)
    monkeypatch.setattr(d, "_eight_phase_levels", [-51, -51, -51], raising=False)
    _schedule(d, -26)
    now = datetime.now()
    _run(d._guard_pod(_frame(-51), now))                 # the person sets -26
    assert d._user_override_active(now)
    _schedule(d, -51)                                   # the Pod applies its phase level
    _run(d._guard_pod(_frame(-26), now + timedelta(minutes=10)))
    assert _run(d._guard_pod(_frame(-26), now + timedelta(minutes=11))) is True
    assert d._user_override_active(now + timedelta(minutes=11)) and writes[-1] == -26
    d._user_override = None
    _forget_our_levels(repo)


def test_the_side_switched_off_is_not_learned_as_wanting_it_cooler():
    """2026-12-04 06:37: the alarm's dismissal switched the side off; it was adopted as a
    "cooler" hand (ceiling lowered, read by the learners) and 18 s later the user, cold,
    set 90.5 F."""
    d, repo, writes = _armed(commanded=31, ago_s=600)
    _in_session(d)
    d._safe_device_status = lambda: {"side_on": False, "external_schedule": {
        "activity": "off", "target_level": 0, "active": True}}
    d.events = []
    d._emit_event = lambda cat, sev, code, msg, data=None: d.events.append(code)
    _run(d._guard_pod(_frame(31), datetime.now()))
    assert d.cycle.controller.session_ceiling_f is None          # no "cooler" bound
    assert "user_override_adopted" not in d.events and "pod_side_off" in d.events
    assert d._user_override and d._user_override.get("side_off") is True
    assert writes == []                                           # left off, not fought


def test_in_manual_a_hand_on_the_pod_becomes_the_manual_temperature():
    """2026-12-03: in Manual the 30-min keepalive wrote 76.5 F back over the user's +30 and
    +40 on the Pod, mid-hold."""
    d, repo, writes = _armed(commanded=-19, ago_s=600)
    _in_session(d)
    d.mode, d.manual_target_f = "manual", 76.5
    _schedule(d, 30, activity="temperatureControl")
    _run(d._guard_pod(_frame(-19), datetime.now()))
    assert d._user_override and d._user_override["level"] == 30
    writes.clear()
    d._manual_written = (-19, 0.0)                                # keepalive long overdue
    _run(d._set_manual_level())
    assert writes == []                                           # not written back over
    from sleepctl.controller.calibration import level_to_fahrenheit
    assert abs(d.manual_target_f - level_to_fahrenheit(30)) < 0.11


def test_a_burst_of_accidental_web_taps_is_limited_and_capped():
    """2026-12-05 01:25: seven "+" from a phone's web dashboard in 12 s held the bed at 99 F
    for an hour. The guard stays for the web dashboard."""
    d, repo, writes = _armed(commanded=-9, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = {"neutral_f": 76.5, "cool_edge_f": 74.5,
                                          "warm_edge_f": 81.0}
    d.last_target_f = 78.5
    d._app_nudge_log = []
    for _ in range(7):
        _run(d._app_override({"delta_f": 3.2, "source": "web"}, "nudge_temp"))
    from sleepctl.controller.calibration import level_to_fahrenheit
    held_f = d._user_override.get("target_f")
    assert held_f is not None and held_f <= 78.5 + d.APP_NUDGE_BURST_MAX_F + 0.01
    assert held_f <= 81.0 + d.APP_NIGHT_OVER_WARM_F
    assert len(writes) <= 2
    assert level_to_fahrenheit(writes[-1]) <= 85.1
    # tonight's floor never climbs above the comfort range's warm edge
    assert (d.cycle.controller.session_floor_f or 0) <= 81.0 + 1e-9


def test_a_web_set_temp_is_still_capped_at_night_in_auto():
    d, repo, writes = _armed(commanded=-19, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = {"neutral_f": 76.5, "warm_edge_f": 81.0}
    _run(d._app_override({"target_f": 104.0, "source": "web"}, "set_temp"))
    assert d._user_override["target_f"] == 85.0


# ------------------------------------------- 2026-12-15: the app's manual changes are exact
def test_batched_app_taps_are_applied_whole_not_dropped():
    """The app sends three quick taps as one +9.6 F request; the burst limit (7 F) used to
    drop it whole. From the app or the Watch it is applied exactly."""
    d, repo, writes = _armed(commanded=-9, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = {"neutral_f": 76.5, "cool_edge_f": 74.5,
                                          "warm_edge_f": 81.0}
    d.last_target_f = 78.5
    d._app_nudge_log = []
    _run(d._app_override({"delta_f": 9.6}, "nudge_temp"))
    assert abs(d._user_override["target_f"] - 88.1) < 0.01
    _run(d._app_override({"delta_f": 9.6}, "nudge_temp"))         # and again at once
    assert abs(d._user_override["target_f"] - 97.7) < 0.01
    assert len(writes) == 2


def test_app_taps_during_a_night_count_from_where_the_apps_dial_started():
    """2026-12-17: the app's dial showed -40 (72 F) and two taps asked for -20 (+4.33 F); the
    bed went to the controller's last target + 4.33 instead, and the app never saw -20."""
    d, repo, writes = _armed(commanded=-40, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = {"neutral_f": 76.5, "warm_edge_f": 81.0}
    d.last_target_f = 69.0                       # the controller's target, not what the dial showed
    d._app_nudge_log = []
    _run(d._app_override({"delta_f": 4.33, "from_f": 72.0}, "nudge_temp"))
    assert abs(d._user_override["target_f"] - 76.33) < 0.01
    # without from_f (an older app, the web dashboard): the old base, as before
    d2, _, _ = _armed(commanded=-40, ago_s=600)
    _in_session(d2)
    d2.cycle.controller.comfort_profile = {"neutral_f": 76.5, "warm_edge_f": 81.0}
    d2.last_target_f = 69.0
    d2._app_nudge_log = []
    _run(d2._app_override({"delta_f": 4.33}, "nudge_temp"))
    assert abs(d2._user_override["target_f"] - 73.33) < 0.01


def test_a_warm_choice_from_the_app_is_not_capped():
    d, repo, writes = _armed(commanded=-19, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = {"neutral_f": 76.5, "warm_edge_f": 81.0}
    _run(d._app_override({"target_f": 104.0}, "set_temp"))
    assert d._user_override["target_f"] == 104.0
    _run(d._app_override({"target_f": 120.0}, "set_temp"))         # the bed's own range still
    assert d._user_override["target_f"] == 110.0


# ------------------------------------------- 2026-12-06: max cold from outside our app
def test_an_outside_change_to_max_cold_at_night_is_refused():
    """03:34-03:46 the Pod was stepped to -99 off a 97 F bed; the user did not do it."""
    d, repo, writes = _armed(commanded=1, ago_s=600)
    _in_session(d)
    # "ours" is 1 (81 F), above Auto's 78 F limit: off here, this is about the refusal
    repo.conn.execute("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('auto_max_f', '0')")
    repo.conn.commit()
    d.cycle.controller.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0}
    d._eight_phase_levels = [1, 1, 1]
    _schedule(d, -99)
    assert _run(d._guard_pod(_frame(-99), datetime.now())) is True
    assert writes == [1]                                  # ours written straight back
    assert getattr(d, "_user_override", None) is None     # not adopted
    assert d.cycle.controller.session_ceiling_f is None   # and not learned as "cooler"


def test_a_milder_outside_change_is_still_honoured():
    d, repo, writes = _armed(commanded=1, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0}
    d._eight_phase_levels = [1, 1, 1]
    _schedule(d, -12)                                     # ~77.7 F, inside the 4 F margin
    assert _run(d._guard_pod(_frame(-12), datetime.now())) is False
    assert writes == [] and d._user_override["level"] == -12


def test_an_outside_cold_change_by_day_is_honoured():
    d, repo, writes = _armed(commanded=1, ago_s=600)       # no session running
    d.cycle.controller.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0}
    d._eight_phase_levels = [1, 1, 1]
    _schedule(d, -99)
    assert _run(d._guard_pod(_frame(-99), datetime.now())) is False
    assert d._user_override["level"] == -99


def test_an_outside_cold_change_just_after_the_night_is_refused():
    """2026-12-15: the night ended 07:21; at 07:40 the Eight Sleep schedule's morning phase set
    -86 (about 62 F) and, the session being over, it was honoured with the sleeper still in bed."""
    d, repo, writes = _armed(commanded=1, ago_s=600)
    d.cycle.controller.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0}
    d._eight_phase_levels = [1, 1, 1]
    now = datetime.now()
    # "ours" is 1 (81 F), above Auto's 78 F limit: off here, this is about the refusal
    repo.conn.execute("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('auto_max_f', '0')")
    repo.conn.commit()
    d._session_running = lambda: True
    assert d._cold_guard_window(now - timedelta(minutes=19))     # the night, still running
    d._session_running = lambda: False
    _schedule(d, -86)
    assert _run(d._guard_pod(_frame(-86), now)) is True
    assert writes == [1]
    assert getattr(d, "_user_override", None) is None


def test_an_outside_cold_change_hours_after_the_night_is_honoured():
    d, repo, writes = _armed(commanded=1, ago_s=600)
    d.cycle.controller.comfort_profile = {"cool_edge_f": 79.0, "warm_edge_f": 84.0}
    d._eight_phase_levels = [1, 1, 1]
    now = datetime.now()
    d._session_running = lambda: True
    d._cold_guard_window(now - timedelta(hours=3))
    d._session_running = lambda: False
    _schedule(d, -99)
    assert _run(d._guard_pod(_frame(-99), now)) is False
    assert d._user_override["level"] == -99


# ------------------------------------------- 2026-12-13 21:5x: the app's +/- did nothing
def test_an_app_tap_onto_a_level_we_wrote_earlier_is_still_held():
    """Two "+" taps both logged "80.7F held 60 min", yet nothing was held: the level had been
    written by the controller in the last 2 h, so the adoption took the app's own instruction
    for the bed echoing us, never set the hold, and the next tick wrote the bed back."""
    d, repo, writes = _armed(commanded=-9, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = {"neutral_f": 80.0, "warm_edge_f": 86.0}
    d.last_target_f = 78.5
    d._app_nudge_log = []
    now = d.client.now()
    lv = int(d.cycle.controller.thermal.to_level(80.7))
    d._our_levels = [(lv, now - timedelta(minutes=30))]
    _run(d._app_override({"delta_f": 2.2}, "nudge_temp"))
    assert d._user_override_active(now)
    assert d._user_override["level"] == lv
    assert abs(d._user_override["target_f"] - 80.7) < 0.01
    # a second "+" builds on the held 80.7, not the controller's 78.5 again
    _run(d._app_override({"delta_f": 2.2}, "nudge_temp"))
    assert abs(d._user_override["target_f"] - 82.9) < 0.01


def test_dry_run_makes_the_client_itself_read_only():
    """The daemon's dry-run reaches the client, so a write path that forgets its own dry-run
    check still cannot touch the Pod (the PC / cloud hand-over relies on it)."""
    d, repo, writes = _armed(commanded=-9, ago_s=600)

    class _C:
        read_only = False

    c = _C()
    d.client = c
    d.dry_run = True
    assert c.read_only is True and d.dry_run is True
    d.dry_run = False
    assert c.read_only is False


def test_a_night_tap_is_an_awakening_a_wake_marker_and_a_learning_record():
    """2026-12-13: middle-of-the-night changes must reach the learners as a hard wake signal."""
    import json as _json
    d, repo, writes = _armed(commanded=-9, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = {"neutral_f": 80.0, "warm_edge_f": 86.0}
    d.last_target_f = 78.5
    d._app_nudge_log = []
    repo.conn.execute("DELETE FROM events WHERE code='marker_vs_stage'")
    repo.conn.commit()
    n_before = repo.conn.execute(
        "SELECT COUNT(*) FROM actions WHERE action_name='manual_override'").fetchone()[0]
    _run(d._app_override({"delta_f": 2.2}, "nudge_temp"))
    assert d.cycle.controller._manual_awake["cause"] == "too_cold"
    rows = repo.conn.execute("SELECT data FROM events WHERE code='marker_vs_stage'").fetchall()
    assert len(rows) == 1
    data = _json.loads(rows[0][0])
    assert data["kind"] == "manual_change" and data["declared_awake"] is True
    n_after = repo.conn.execute(
        "SELECT COUNT(*) FROM actions WHERE action_name='manual_override'").fetchone()[0]
    assert n_after == n_before + 1


def test_an_absolute_set_from_the_app_is_not_logged_twice():
    d, repo, writes = _armed(commanded=-9, ago_s=600)
    _in_session(d)
    d.cycle.controller.comfort_profile = {"neutral_f": 80.0, "warm_edge_f": 86.0}
    n_before = repo.conn.execute(
        "SELECT COUNT(*) FROM actions WHERE action_name='manual_override'").fetchone()[0]
    _run(d._app_override({"target_f": 82.0}, "set_temp"))
    n_after = repo.conn.execute(
        "SELECT COUNT(*) FROM actions WHERE action_name='manual_override'").fetchone()[0]
    assert n_after == n_before          # POST /tonight/temp files its own record


def test_the_readonly_file_hands_the_bed_over_and_back(tmp_path, monkeypatch):
    """PC <-> cloud hand-over: .run/readonly makes this daemon (and its client) read-only at
    the next command poll, and removing it restores the setting it started with."""
    d, repo, writes = _armed(commanded=-9, ago_s=600)

    class _C:
        read_only = False

    d.client = _C()
    d.dry_run = False
    if hasattr(d, "_started_dry_run"):
        del d._started_dry_run
    monkeypatch.setenv("SLEEPCTL_DB", str(tmp_path / "sleepctl.db"))
    (tmp_path / ".run").mkdir()
    d._apply_readonly_switch()
    assert d.dry_run is False
    (tmp_path / ".run" / "readonly").write_text("handed over")
    d._apply_readonly_switch()
    assert d.dry_run is True and d.client.read_only is True
    (tmp_path / ".run" / "readonly").unlink()
    d._apply_readonly_switch()
    assert d.dry_run is False and d.client.read_only is False
