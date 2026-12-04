"""Inputs that reach the bed or the therapy lamp are bounded at the API (bugs 3, 7, 8, 11).

Each of these used to be accepted and queued/stored as sent: a lamp cap of -5 or 1e9 (never
switched off), a raw /settings write that bypassed that cap, a comfort sweep step of 500F
(the Pod driven to its top level and a 500F comfort band saved), a temperature outside the
Pod's range, a 100000-minute nap and a "99:99" nap deadline."""

from __future__ import annotations

import pytest


def _commands():
    from app.db import get_repo
    repo = get_repo()
    try:
        return repo.conn.execute("SELECT COALESCE(MAX(id), 0) FROM commands").fetchone()[0]
    finally:
        repo.close()


# ------------------------------------------------------------------ therapy-lamp cap (bug 3)
@pytest.mark.parametrize("bad", [-5, 0, 0.5, 46, 1e9])
def test_the_lamp_cap_cannot_be_disabled_or_defeated_through_the_api(auth_client, bad):
    r = auth_client.put("/wake/plug/config", json={"max_on_min": bad})
    assert r.status_code == 422, r.text
    assert auth_client.get("/wake/plug/config").json()["max_on_min"] <= 45


def test_a_lower_lamp_cap_is_kept(auth_client):
    r = auth_client.put("/wake/plug/config", json={"max_on_min": 20})
    assert r.status_code == 200 and r.json()["max_on_min"] == 20
    auth_client.put("/wake/plug/config", json={"max_on_min": 45})


@pytest.mark.parametrize("stored,expected", [(-5, 45.0), (0, 45.0), (1e9, 45.0), (0.2, 1.0),
                                             ("x", 45.0), (30, 30.0)])
def test_the_lamp_cap_is_clamped_on_read(stored, expected):
    from app import services
    assert services._plug_max_on_min(stored) == expected


def test_settings_cannot_write_other_endpoints_keys(auth_client):
    r = auth_client.put("/settings", json={"values": {"wake_plug_config": {
        "enabled": True, "backend": "http", "max_on_min": -1,
        "config": {"on_url": "http://127.0.0.1:1/on"}}}})
    assert r.status_code == 422
    assert auth_client.get("/wake/plug/config").json()["max_on_min"] == 45.0
    assert auth_client.put("/settings", json={"values": {"hue_config": {}}}).status_code == 422


def test_the_settings_page_keys_still_save(auth_client):
    r = auth_client.put("/settings", json={"values": {"pod_guard": True, "thermal_trial": False}})
    assert r.status_code == 200
    stored = auth_client.get("/settings").json()["stored"]
    assert stored["pod_guard"] is True and stored["thermal_trial"] is False
    # an old client's legacy numbers are still accepted (and still applied by nothing)
    assert auth_client.put("/settings", json={"values": {"max_step_f": 1.5}}).status_code == 200
    assert auth_client.put("/settings", json={"values": {"pod_guard": "yes"}}).status_code == 422
    assert auth_client.put("/settings", json={"values": {"max_step_f": "NaN"}}).status_code == 422


# ------------------------------------------------------------------ comfort sweep (bug 7)
@pytest.mark.parametrize("steps", [[500], [500, -100], [60, 500], [54, 60], [60, 111],
                                   [60], list(range(60, 73)), ["60", "62"], [60, None], "60"])
def test_comfort_sweep_steps_are_validated(auth_client, steps):
    before = _commands()
    r = auth_client.post("/control/comfort-cal", json={"steps_f": steps})
    assert r.status_code == 422, r.text
    assert _commands() == before


def test_a_valid_comfort_sweep_is_queued(auth_client):
    r = auth_client.post("/control/comfort-cal", json={"steps_f": [64, 67.5, 70, 73]})
    assert r.status_code == 200 and r.json()["queued"] == "comfort_cal_start"
    assert auth_client.post("/control/comfort-cal", json={}).status_code == 200      # default
    auth_client.post("/control/comfort-cal/cancel")


@pytest.mark.parametrize("rating", ["abc", [1], 99, -3, 1e308, 1.5, True, {"x": 1}])
def test_comfort_rating_is_bounded(auth_client, rating):
    r = auth_client.post("/control/comfort-cal/rate", json={"rating": rating})
    assert r.status_code == 422, r.text


@pytest.mark.parametrize("rating", [-2, 0, 2, 1.0])
def test_comfort_rating_in_range_is_queued(auth_client, rating):
    r = auth_client.post("/control/comfort-cal/rate", json={"rating": rating})
    assert r.status_code == 200, r.text


# ------------------------------------------------------------------ temperature (bug 8)
@pytest.mark.parametrize("t,code", [(54.9, 422), (55, 200), (110, 200), (110.5, 422),
                                    (115, 422), (40, 422)])
def test_set_temp_is_the_pods_range(auth_client, t, code):
    assert auth_client.post("/tonight/temp", json={"target_f": t}).status_code == code


# ------------------------------------------------------------------ nap (bug 11)
@pytest.mark.parametrize("body", [{"duration_min": -30}, {"duration_min": 100000},
                                  {"duration_min": 4}, {"duration_min": 241},
                                  {"wake_time": "99:99"}, {"wake_time": "24:00"},
                                  {"wake_time": "7:5"}, {"wake_time": "noon"}])
def test_nap_inputs_are_bounded(auth_client, body):
    before = _commands()
    assert auth_client.post("/tonight/nap", json=body).status_code == 422
    assert auth_client.post("/tonight/nap/preview", json=body).status_code == 422
    assert _commands() == before


def test_valid_naps_still_work(auth_client):
    p = auth_client.post("/tonight/nap/preview", json={"duration_min": 90})
    assert p.status_code == 200 and p.json()["window_min"] == 90
    assert auth_client.post("/tonight/nap/preview", json={"wake_time": "7:30"}).status_code == 200
    r = auth_client.post("/tonight/nap", json={"duration_min": 20})
    assert r.status_code == 200
    auth_client.post("/tonight/session/end")
