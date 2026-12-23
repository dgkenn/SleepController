"""The controller reads the side the account is on NOW, not the one it was on at start-up.

2026-12-21 the account moved from both sides to "left" at midday. Writes are user-scoped and
went left; reads stayed on "right", which was switched off. The guard read that as the user's
hand and stood down for an hour at a time, for two nights.
"""
import asyncio

import pytest

from sleepctl.adapters.eightsleep_direct import EightSleepDirectClient, SideNotSeparateError


def _client(side="right", **device):
    c = EightSleepDirectClient("a@example.com", "x", side=side)
    c._user_id, c._device_id = "me", "dev"
    c._device = {"leftHeatingLevel": 11, "leftTargetHeatingLevel": 12, "leftNowHeating": True,
                 "rightHeatingLevel": -36, "rightTargetHeatingLevel": 0, "rightNowHeating": False,
                 **device}
    return c


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_reads_follow_the_assignment_when_it_moves():
    c = _client("right", leftUserId="me", rightUserId="me")
    assert c.assigned_side() == "both" and c.read_frame().target_level == 0
    c._device.update(rightUserId=None)
    assert c.assigned_side() == "left"
    assert c.read_frame().target_level == 12
    assert c.device_status()["side_on"] is True
    assert c.device_status()["side"] == "left"
    assert c.get_current_level() == 11


def test_a_partner_on_the_other_side_is_never_read_as_us():
    c = _client("right", leftUserId="me", rightUserId="partner")
    assert c.assigned_side() == "left" and c.read_frame().device_level == 11


def test_on_both_sides_the_side_you_sleep_on_is_read():
    c = _client("right", leftUserId="me", rightUserId="me")
    c.sleep_side = "left"
    assert c.read_frame().device_level == 11
    c.sleep_side = None
    assert c.read_frame().device_level == -36


def test_your_sleep_side_never_overrides_a_single_assignment():
    c = _client("right", leftUserId=None, rightUserId="me")
    c.sleep_side = "left"
    assert c.read_frame().device_level == -36


def test_an_unknown_assignment_keeps_the_configured_side():
    c = _client("right")
    assert c.assigned_side() is None and c.read_frame().device_level == -36


def test_the_inventory_is_current_after_every_device_read():
    c = _client("right", leftUserId="me", rightUserId="me")

    async def _req(method, url, **kw):
        return {"result": {"leftUserId": "me", "rightUserId": "partner", "online": True}}
    c._request = _req
    _run(c.update_device())
    assert c.sensor_inventory["assigned_side"] == "left"
    assert c.sensor_inventory["reading_side"] == "left"


def test_the_room_estimate_starts_over_on_the_other_side():
    c = _client("right", leftUserId="me", rightUserId="me")
    c.read_frame()
    before = c._room_est
    c.read_frame()
    assert c._room_est is before
    c._device.update(rightUserId=None)
    c.read_frame()
    assert c._room_est is not before            # the other side's water says nothing here


# ------------------------------------------------------------------ the other side
def _recorded(c):
    sent = []

    async def _req(method, url, json_body=None, **kw):
        sent.append((method, url, json_body))
        return {}
    c._request = _req
    return sent


def test_the_other_side_is_written_through_its_own_user():
    c = _client("left", leftUserId="me", rightUserId="partner")
    sent = _recorded(c)
    _run(c.set_other_side_level(-20, 7200))
    assert sent and all("/users/partner/temperature" in u for _, u, _ in sent)
    assert {"currentLevel": -20} in [b for _, _, b in sent]
    assert {"timeBased": {"level": -20, "durationSeconds": 7200}} in [b for _, _, b in sent]
    sent.clear()
    _run(c.turn_off_other_side())
    assert [b for _, _, b in sent] == [{"currentState": {"type": "off"}}]


@pytest.mark.parametrize("ids", [{"leftUserId": "me", "rightUserId": "me"},
                                 {"leftUserId": "me", "rightUserId": None}, {}])
def test_without_a_second_person_nothing_is_sent(ids):
    c = _client("left", **ids)
    sent = _recorded(c)
    with pytest.raises(SideNotSeparateError):
        _run(c.set_other_side_level(-20))
    assert sent == []


def test_the_other_sides_status_is_its_own():
    c = _client("left", leftUserId="me", rightUserId="partner")
    st = c.other_side_status()
    assert st == {"side": "right", "separate": True, "level": -36, "target_level": 0, "on": False}
    assert _client("left", leftUserId="me", rightUserId="me").other_side_status()["separate"] is False
