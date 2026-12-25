"""The Pod applies the phase levels WE stored on it, on its own. They have to follow our level.

2026-12-23 21:28: parked at 30 by the hourly check, ours 12 since, and the Pod jumped the bed
to 30 -- reported as "something else is driving it".
"""
from datetime import timedelta

from test_bed_delivery_daemon import Bed, _run, _setup


def _world(monkeypatch, level=30):
    bed = Bed(level)
    d, repo, clock, tick = _setup(monkeypatch, bed)
    d._last_commanded_level = level
    d._our_levels = [(level, clock.t)]
    parked, store = [], {"v": None}

    async def park(lv):
        before = store["v"]
        parked.append(lv)
        changed = before is None or abs(before - lv) > 2
        if changed:
            store["v"] = lv
        return {"changed": changed, "level": lv,
                "before": {k: before for k in ("bedTimeLevel", "initialSleepLevel",
                                               "finalSleepLevel")}}
    d.client.park_phase_levels = park
    logs = []
    d._log = lambda m, *a, **k: logs.append(m)
    _run(d._park_phase_levels("hourly check"))
    return d, bed, clock, parked, store, logs


def _move(d, clock, level):
    d._last_commanded_level = level
    d._last_command_at = clock.t


def test_the_parked_level_follows_ours_rate_limited(monkeypatch):
    d, bed, clock, parked, store, logs = _world(monkeypatch)
    _move(d, clock, 12)
    clock.on(60)
    _run(d._keep_phase_levels_current())
    assert parked == [30]                       # inside the 5 minutes: not yet
    clock.on(300)
    _run(d._keep_phase_levels_current())
    assert parked == [30, 12]
    _move(d, clock, 10)                         # two levels: not worth a write
    clock.on(600)
    _run(d._keep_phase_levels_current())
    assert parked == [30, 12]


def test_a_waiting_tap_goes_first(monkeypatch):
    from app import bridge
    d, bed, clock, parked, store, logs = _world(monkeypatch)
    _move(d, clock, 12)
    clock.on(600)
    bridge.enqueue_command(d.repo.conn, "set_temp", {"target_f": 70})
    _run(d._keep_phase_levels_current())
    assert parked == [30]
    d.repo.conn.execute("DELETE FROM commands")
    d.repo.conn.commit()


def test_after_a_hold_ends_the_parked_level_follows_the_controller(monkeypatch):
    d, bed, clock, parked, store, logs = _world(monkeypatch, level=-58)
    _move(d, clock, -20)                        # the hold is over; the controller's level
    clock.on(3600)
    _run(d._keep_phase_levels_current())
    assert store["v"] == -20


def test_our_own_parked_value_is_named_and_put_back_at_once(monkeypatch):
    d, bed, clock, parked, store, logs = _world(monkeypatch)
    _move(d, clock, 12)
    bed.target = 12
    clock.on(120)
    bed.status = lambda: {"online": True, "side": "right", "side_on": True,
                          "device_target_level": bed.target,
                          "external_schedule": {"activity": "schedule",
                                                "target_level": bed.target}}
    d.client.device_status = bed.status
    bed.target = 30                             # the Pod applies what we stored
    writes = len(bed.writes)
    assert _run(d._guard_pod(bed.frame(), clock.t)) is True      # first look, no waiting
    assert bed.writes[writes:] == [12]
    assert parked[-1] == 12                     # and the stored value is brought up to date
    assert any("parked on it earlier" in m for m in logs)
    assert not any("something else is driving it" in m for m in logs)
    assert d.events_seen[-1] == "parked_level_reapplied"
    g = d._pod_guard_summary()
    assert g["last_was_parked"] and g["parked_reasserts_24h"] == 1
    # the Pod is slow to hear of the new one: the replaced value is still ours, not a person
    bed.target = 30
    clock.on(60)
    _run(d._guard_pod(bed.frame(), clock.t))
    assert d._user_override is None and bed.writes[-1] == 12
