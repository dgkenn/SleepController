"""A whole simulated night in simple mode: flat at your temperature, warm start, alarm rise."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from sleepctl.models import SleepStage

from test_wake_night_e2e import (_clock, _cmd, _daemon, _run, _sleeper, Clock)  # noqa: F401


def _set(d, key, value):
    d.repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?,?) ON CONFLICT(key) "
                        "DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
    d.repo.conn.commit()


def test_a_simple_night_is_flat_then_rises_for_the_alarm():
    d = _daemon()
    _set(d, "simple_control", True)
    d._simple_cache = None
    assert d._simple() is True and d.cfg.tunables.simple_control is True
    _cmd(d, "set_wake", {"wake_time": "07:00", "vibration_power": 0})
    targets = {}
    while Clock.t < datetime(2026, 12, 4, 7, 1):
        if Clock.t.hour == 23:
            d.client.frame_fn = _sleeper(SleepStage.LIGHT)
        _run(d.control_tick())
        dec = d._last_decision
        if dec is not None:
            targets[Clock.t.strftime("%H:%M")] = (dec.state.value, round(dec.target_temp_f, 2))
        Clock.t = Clock.t + timedelta(minutes=1)
    n = round(float(d.cycle.controller.thermal.profile.neutral_f), 2)
    asleep = [f for hm, (st, f) in targets.items()
              if st in ("maintenance", "wake_recovery") and "01:00" <= hm <= "05:30"]
    assert asleep and set(asleep) == {n}                  # flat: nothing else moved it
    assert d.cycle.controller.autopilot_offsets is None
    rise = targets.get("06:59") or targets.get("06:58")
    assert rise and rise[1] > n                           # rising for the alarm
    assert rise[1] <= n + d.cfg.tunables.simple_wake_warm_f + 1e-9
    _set(d, "simple_control", False)
    d._simple_cache = None
    assert d._simple() is False
