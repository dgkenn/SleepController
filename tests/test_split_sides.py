"""The other side of the bed: its own temperature, on/off times, and never a fight."""
from datetime import datetime, timedelta

from sleepctl.controller.split_sides import OtherSide, wanted_on

T0 = datetime(2026, 12, 23, 22, 0)


def _cfg(**kw):
    return {"mode": "split", "temp_f": 80, "on": True, "on_at": None, "off_at": None,
            "set_at": T0.isoformat(), **kw}


def test_the_newest_of_the_switch_and_the_clock_decides():
    c = _cfg(off_at="07:30")
    assert wanted_on(c, T0 + timedelta(hours=9))
    assert not wanted_on(c, T0 + timedelta(hours=9, minutes=31))
    assert not wanted_on(c, T0 + timedelta(hours=26))           # stays off without an on time
    c = _cfg(off_at="07:30", on_at="21:30")
    assert wanted_on(c, T0 + timedelta(hours=26))
    # switched on by hand after the off time: on
    c = _cfg(off_at="07:30", set_at=(T0 + timedelta(hours=10)).isoformat())
    assert wanted_on(c, T0 + timedelta(hours=11))
    assert not wanted_on(_cfg(on=False), T0 + timedelta(hours=1))
    assert wanted_on(_cfg(set_at=None), T0)


def _s(sec):
    return T0 + timedelta(seconds=sec)


def test_it_is_sent_once_confirmed_and_renewed():
    o = OtherSide()
    assert o.step("a", -20, 5, False, _s(0)); o.sent(_s(0))
    assert not o.step("a", -20, 5, False, _s(20)) and o.state == "sending"
    assert not o.step("a", -20, -20, False, _s(40)) and o.state == "ok"
    assert o.step("a", -20, -20, False, _s(3700))


def test_a_lost_write_is_repeated_then_reported():
    o = OtherSide()
    n = 0
    for t in range(0, 400, 30):
        if o.step("a", -20, 0, True, _s(t)):
            o.sent(_s(t)); n += 1
    assert n == 4 and o.state == "not_following"


def test_a_change_made_there_by_hand_is_left_alone():
    o = OtherSide()
    assert o.step("a", -20, 5, False, _s(0)); o.sent(_s(0))
    o.step("a", -20, -20, False, _s(30))
    for t in range(60, 600, 30):
        assert not o.step("a", -20, 30, False, _s(t))
    assert o.state == "by_hand"
    assert o.step("b", -10, 30, False, _s(700))                 # the setting changed: ours again


def test_off_is_sent_and_a_hand_turning_it_on_again_wins():
    o = OtherSide()
    assert o.step("a", None, 10, False, _s(0)); o.sent(_s(0))
    assert not o.step("a", None, 0, True, _s(60)) and o.state == "off"
    assert not o.step("a", None, 20, False, _s(9000)) and o.state == "by_hand"


def test_a_refusal_is_said_and_tried_again_later():
    o = OtherSide()
    assert o.step("a", -20, 5, False, _s(0)); o.sent(_s(0))
    o.failed(RuntimeError("PUT ... failed: 403 Forbidden"), _s(0))
    assert o.state == "refused" and "did not allow" in o.detail
    assert not o.step("a", -20, 5, False, _s(60)) and o.state == "refused"
    assert o.step("a", -20, 5, False, _s(601))
