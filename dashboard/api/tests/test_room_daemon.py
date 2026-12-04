"""The daemon follows the bedroom: the Pod's room reading sets the feed-forward bias."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sleepctl.learning import room_comfort as rc
from test_live_daemon import _daemon


def _clear(repo):
    repo.conn.execute("DELETE FROM settings_kv WHERE key IN (?, ?)", (rc.KV_ROOMS, rc.KV_LAST))
    repo.conn.commit()


def _frame(room=None, est=None):
    return SimpleNamespace(room_temp_f=room, room_temp_est_f=est)


def test_a_cold_bedroom_warms_the_bed_even_on_a_mild_forecast():
    d, client, repo = _daemon()
    _clear(repo)
    d.precomp = {"bias_f": 0.0, "reason": "Mild night"}
    at = datetime.now(timezone.utc) - timedelta(minutes=50)        # Eight Sleep's usual lag
    client.room_reading = lambda: (63.0, at)
    d._refresh_room(_frame(), datetime.now())
    assert d.room["source"] == "pod" and d.room["f"] == 63.0
    bias = d.cycle.controller.thermal.ambient_bias_f
    model = d._room_model
    cap = d.cfg.tunables.precomp_max_bias_f
    assert bias == rc.bias_for(63.0, model, cap)[0]
    assert model["usual_room_f"] > 63.5 and bias > 0               # colder than usual: warmer
    assert d.precomp["room"]["bias_f"] == bias and "colder" in d.precomp["room"]["reason"]
    _clear(repo)


def test_a_hot_bedroom_cools_it_and_the_cap_holds():
    d, client, repo = _daemon()
    _clear(repo)
    client.room_reading = lambda: (85.0, datetime.now(timezone.utc))
    d._refresh_room(_frame(), datetime.now())
    # usual room not learned yet: a hot room does not cool the bed on the 70 F default
    if d._room_model["nights_with_room"] < rc.MIN_NIGHTS_FOR_USUAL:
        assert d.cycle.controller.thermal.ambient_bias_f == 0.0
    d._room_model = {**d._room_model, "nights_with_room": rc.MIN_NIGHTS_FOR_USUAL,
                     "usual_room_f": 70.0}
    d._room_model_at = datetime.now(timezone.utc)
    d._refresh_room(_frame(), datetime.now())
    cap = d.cfg.tunables.precomp_max_bias_f
    assert d.cycle.controller.thermal.ambient_bias_f == -cap
    _clear(repo)


def test_a_reading_too_old_falls_back_to_the_forecast():
    d, client, repo = _daemon()
    _clear(repo)
    d.precomp = {"bias_f": 0.8, "reason": "Cold night"}
    d.cycle.controller.thermal.set_ambient_bias(0.8)
    client.room_reading = lambda: (60.0, datetime.now(timezone.utc) - timedelta(hours=5))
    d._refresh_room(_frame(), datetime.now())
    assert d.room["f"] is None
    assert d.cycle.controller.thermal.ambient_bias_f == 0.8        # the forecast stands
    _clear(repo)


def test_a_measured_room_wins_and_each_new_pod_sample_is_recorded_once():
    d, client, repo = _daemon()
    _clear(repo)
    d._refresh_room(_frame(room=66.0), datetime.now())
    assert d.room["source"] == "sensor"
    d._session_running = lambda: True
    at = datetime.now(timezone.utc) - timedelta(minutes=40)
    client.room_reading = lambda: (64.0, at)
    for _ in range(3):
        d._refresh_room(_frame(), datetime.now())                  # same sample, 3 ticks
    rooms = rc._kv_get(repo.conn, rc.KV_ROOMS, {})
    assert sum(r["n"] for r in rooms.values()) == 1
    assert rc.last_reading(repo.conn)[0] == 64.0
    # after a restart, the saved reading carries the room until the next Pod sample
    d2, client2, _ = _daemon()
    client2.room_reading = lambda: None
    d2._refresh_room(_frame(), datetime.now())
    assert d2.room["source"] == "saved" and d2.room["f"] == 64.0
    _clear(repo)


def test_switched_off_it_leaves_the_forecast_alone():
    d, client, repo = _daemon()
    _clear(repo)
    d.cfg.tunables.room_comfort_enabled = False
    d.cycle.controller.thermal.set_ambient_bias(0.5)
    client.room_reading = lambda: (60.0, datetime.now(timezone.utc))
    d._refresh_room(_frame(), datetime.now())
    assert d.cycle.controller.thermal.ambient_bias_f == 0.5
    d.cfg.tunables.room_comfort_enabled = True
    _clear(repo)


def test_the_thermometer_check_corrects_the_reading_the_bed_uses():
    d, client, repo = _daemon()
    _clear(repo)
    repo.conn.execute("DELETE FROM settings_kv WHERE key = ?", (rc.KV_CAL,))
    repo.conn.commit()
    client.room_reading = lambda: (74.0, datetime.now(timezone.utc) - timedelta(minutes=30))
    cal = d._room_calibrate(69.0)
    assert cal and cal["offset_f"] == -5.0
    d._refresh_room(_frame(), datetime.now())
    assert d.room["f"] == 69.0 and d.room["raw_f"] == 74.0 and d.room["source"] == "pod"
    # a Pod that does not follow the room: no room reading, the forecast stands
    for therm in (66.0, 72.0):
        d._room_calibrate(therm)
    d.cycle.controller.thermal.set_ambient_bias(0.4)
    d.precomp = {"bias_f": 0.4}
    d._refresh_room(_frame(), datetime.now())
    assert d.room["f"] is None and d.room["source"] == "pod_unreliable"
    assert d.cycle.controller.thermal.ambient_bias_f == 0.4
    repo.conn.execute("DELETE FROM settings_kv WHERE key = ?", (rc.KV_CAL,))
    repo.conn.commit()
    _clear(repo)


def test_the_room_check_endpoint_validates(auth_client):
    assert auth_client.post("/room/calibrate", json={"thermometer_f": 69}).status_code == 200
    assert auth_client.post("/room/calibrate", json={"thermometer_f": 300}).status_code == 422


def test_a_hue_motion_sensor_is_the_room_when_there_is_one():
    import time as _t
    d, client, repo = _daemon()
    _clear(repo)
    client.room_reading = lambda: (74.0, datetime.now(timezone.utc))
    d._hue_room_polled = _t.monotonic()                          # no bridge call in the test
    d._hue_room = {"f": 68.5, "name": "Bedroom", "updated": datetime.now(timezone.utc)}
    d._refresh_room(_frame(), datetime.now())
    assert d.room["source"] == "hue" and d.room["f"] == 68.5
    d._hue_room = {"f": 68.5, "name": "Bedroom",
                   "updated": datetime.now(timezone.utc) - timedelta(hours=5)}
    d._refresh_room(_frame(), datetime.now())
    assert d.room["source"] == "pod"                             # stale Hue: the Pod again
    _clear(repo)
