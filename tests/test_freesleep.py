"""The free-sleep (local Pod 3) client: reads, exact level writes, the held alarm, taps."""

import asyncio
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sleepctl.adapters.freesleep import FreeSleepClient, fs_f_to_level, fs_level_to_f
from sleepctl.adapters.pod_raw import PodRawProcessor


def _status(level=-30, target_f=74, on=True, taps=None):
    side = {"currentTemperatureLevel": level, "currentTemperatureF": 74,
            "targetTemperatureF": target_f, "secondsRemaining": 3600, "isOn": on,
            "isAlarmVibrating": False}
    if taps is not None:
        side["taps"] = taps
    return {"left": dict(side), "right": dict(side), "waterLevel": "true", "isPriming": False,
            "coverVersion": "Pod 3", "hubVersion": "Pod 3", "freeSleep": {"version": "x"}}


class Fake(FreeSleepClient):
    def __init__(self, **kw):
        super().__init__("http://pod:3000", side="right", **kw)
        self.calls, self.status = [], _status()
        now = datetime.now(timezone.utc)
        self.vitals = [{"side": "right", "timestamp": (now - timedelta(seconds=40)).isoformat(),
                        "heart_rate": 54, "hrv": 61, "breathing_rate": 13}]

    async def _http(self, method, path, body=None, params=None):
        self.calls.append((method, path, body))
        if path == "/api/deviceStatus" and method == "GET":
            return self.status
        if path == "/api/metrics/presence":
            return {"right": {"present": True}, "left": {"present": False}}
        if path == "/api/metrics/vitals":
            return self.vitals
        return {"success": True}


def run(c):
    return asyncio.run(c)


def test_frame_carries_live_vitals_presence_and_levels():
    c = Fake()
    run(c.connect())
    run(c.update())
    f = c.read_frame()
    assert (f.heart_rate, f.hrv, f.respiratory_rate, f.presence) == (54, 61, 13, True)
    assert f.device_level == -30 and f.hr_source == "pod"
    assert c.sensor_inventory["backend"] == "free-sleep"


def test_stale_vitals_are_not_used_live():
    c = Fake()
    c.vitals[0]["timestamp"] = (datetime.now(timezone.utc) - timedelta(minutes=9)).isoformat()
    run(c.update())
    assert c.read_frame().heart_rate is None


def test_exact_level_written_and_echo_not_mistaken_for_a_change():
    c = Fake()
    run(c.set_heating_level(-57, 7200))
    cmds = [b for m, p, b in c.calls if p == "/api/execute"]
    assert {"command": "RIGHT_TEMP_DURATION", "arg": "7200"} in cmds
    assert {"command": "TEMP_LEVEL_RIGHT", "arg": "-57"} in cmds
    c.status = _status(target_f=fs_level_to_f(-57))
    run(c.update_device())
    assert c.read_frame().target_level == -57          # our exact level, not a rounded one
    c.status = _status(target_f=fs_level_to_f(-57) + 2)          # changed on the Pod
    run(c.update_device())
    assert c.read_frame().target_level == fs_f_to_level(fs_level_to_f(-57) + 2)


def test_alarm_is_held_then_fired_once_at_its_time_and_never_at_zero_power():
    c = Fake()
    t = datetime.now() - timedelta(seconds=5)
    run(c.set_wake_alarm(SimpleNamespace(time=t, vibration_power=40, window_min=20)))
    run(c.update())
    run(c.update())
    fired = [b for m, p, b in c.calls if p == "/api/alarm"]
    assert len(fired) == 1 and fired[0]["vibrationIntensity"] == 40 and fired[0]["side"] == "right"
    c2 = Fake()
    run(c2.set_wake_alarm(SimpleNamespace(time=t, vibration_power=0, window_min=20)))
    run(c2.update())
    assert not [p for m, p, b in c2.calls if p == "/api/alarm"]


def test_taps_become_events_only_when_the_counter_moves():
    c = Fake()
    c.status = _status(taps={"doubleTap": 3, "tripleTap": 0, "quadTap": 1})
    run(c.update_device())
    assert c.take_gestures() == []
    c.status = _status(taps={"doubleTap": 3, "tripleTap": 0, "quadTap": 2})
    run(c.update_device())
    assert [g for g, _ in c.take_gestures()] == ["quadTap"]


def test_raw_state_feeds_bed_temperature_and_movement():
    raw = {"age_s": 2.0, "bed_temp_f": 84.2, "ambient_f": 68.5, "movement": 0.4}
    c = Fake(raw_reader=lambda: raw)
    run(c.update())
    f = c.read_frame()
    assert (f.bed_temp_f, f.room_temp_f, f.movement) == (84.2, 68.5, 0.4)
    raw["age_s"] = 120.0
    assert c.read_frame().bed_temp_f is None


def _piezo(sec, fs=500, hr=60.0, amp=1.0, move=0.0):
    out = []
    for i in range(fs):
        t = sec + i / fs
        beat = math.exp(-((t * hr / 60.0) % 1.0 - 0.1) ** 2 / 0.002)
        out.append(100000 + 2000 * amp * beat + move * 5000 * math.sin(40 * t))
    return {"type": "piezo-dual", "freq": fs, "right1": out, "right2": out, "ts": sec}


def test_raw_processor_temperatures_and_movement():
    p = PodRawProcessor("right")
    st = p.ingest([{"type": "bedTemp", "amb": 2168, "right": {"out": 3000, "cen": 3100,
                                                              "in": 3200}},
                   {"type": "frzTemp", "right": 1975, "amb": 2168, "hs": 3168}], now=100.0)
    assert abs(st["bed_temp_f"] - 87.8) < 0.01 and abs(st["water_f"] - 67.55) < 0.01
    assert abs(st["ambient_f"] - 71.02) < 0.01
    for s in range(60):
        st = p.ingest([_piezo(s)], now=100.0 + s)
    still = st.get("movement")
    for s in range(60, 63):
        st = p.ingest([_piezo(s, move=3.0)], now=100.0 + s)
    assert still is not None and still < 0.2 and st["movement"] > still
    assert st["age_s"] == 0.0


def test_implausible_temperatures_are_dropped():
    st = PodRawProcessor("right").ingest([{"type": "frzTemp", "right": 99999, "amb": -9999}])
    assert "water_f" not in st and "ambient_f" not in st


def test_smart_wake_buzzes_now_and_skips_the_deadline_only_when_up():
    c = Fake()
    run = lambda coro: asyncio.new_event_loop().run_until_complete(coro)  # noqa: E731
    deadline = (datetime.now() + timedelta(minutes=20)).strftime("%H:%M")
    run(c.set_wake_alarm(SimpleNamespace(time=deadline, vibration_power=80)))
    res = run(c.ring_now(80))
    m, p, body = c.calls[-1]
    assert (m, p) == ("POST", "/api/alarm") and body["vibrationIntensity"] == 80
    assert res["orig"]["at"] and res["fire_unix"] <= datetime.now().timestamp()
    # still asleep: the deadline stays armed as the backstop
    assert run(c.restore_alarm(skip_today=False))["skip_next"] is False
    assert c._alarm_fired_for is None
    # up: today's deadline ring is skipped
    out = run(c.restore_alarm(skip_today=True))
    assert out["skip_next"] is True and c._alarm_fired_for == c._alarm["at"]
    # after a restart: the held alarm comes back from the persisted copy
    d = Fake()
    assert run(d.restore_alarm(skip_today=True, orig=res["orig"]))["skip_next"] is True


def test_a_cleared_wake_drops_the_held_alarm():
    """Bug 6 (free-sleep): the deadline alarm lives only in this client and fires from update();
    clearing the wake on the dashboard left it here, and the bed still vibrated at 07:00."""
    c = Fake()
    run = lambda coro: asyncio.new_event_loop().run_until_complete(coro)  # noqa: E731
    at = datetime.now() - timedelta(seconds=30)            # due now
    run(c.set_wake_alarm(SimpleNamespace(time=at, vibration_power=60)))
    assert run(c.cancel_wake_alarm(at.timestamp()))["cancelled"] is True
    run(c._maybe_fire_alarm())
    assert not [x for x in c.calls if x[1] == "/api/alarm"]
