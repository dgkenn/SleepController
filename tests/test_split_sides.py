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
    assert o.step("a", -20, 30, False, _s(60)); o.sent(_s(60))  # set back once
    assert not o.step("a", -20, -20, False, _s(90)) and o.state == "ok"
    for t in range(120, 600, 30):                               # changed again: a person
        assert not o.step("a", -20, 30, False, _s(t))
    assert o.state == "by_hand"
    assert o.step("b", -10, 30, False, _s(700))                 # the setting changed: ours again


def test_off_is_sent_and_a_hand_turning_it_on_again_wins():
    o = OtherSide()
    assert o.step("a", None, 10, False, _s(0)); o.sent(_s(0))
    assert not o.step("a", None, 0, True, _s(60)) and o.state == "off"
    assert o.step("a", None, 20, False, _s(9000)); o.sent(_s(9000))
    assert not o.step("a", None, 0, True, _s(9030)) and o.state == "off"
    assert not o.step("a", None, 20, False, _s(9060)) and o.state == "by_hand"


def test_eight_sleeps_own_schedule_never_takes_the_side_for_the_night():
    o = OtherSide()
    assert o.step("a", -20, 5, False, _s(0)); o.sent(_s(0))
    for hour in (1, 3, 5):                     # its phases, hours apart: set back every time
        t = hour * 3600
        o.step("a", -20, -20, False, _s(t))
        o.sent(_s(t))
        assert o.step("a", -20, 15, False, _s(t + 30)); o.sent(_s(t + 30))
        assert not o.step("a", -20, -20, False, _s(t + 60)) and o.state == "ok"


def _by_hand(sig="a"):
    o = OtherSide()
    o.step(sig, -20, 5, False, _s(0)); o.sent(_s(0))
    o.step(sig, -20, -20, False, _s(30))
    o.step(sig, -20, 30, False, _s(60)); o.sent(_s(60))
    o.step(sig, -20, -20, False, _s(90))
    assert not o.step(sig, -20, 30, False, _s(120)) and o.state == "by_hand"
    return o


def test_a_hand_change_holds_for_the_night_not_for_good():
    o = _by_hand()
    assert not o.step("a", -20, 30, False, _s(9 * 3600)) and o.state == "by_hand"
    assert o.step("a", -20, 30, False, _s(11 * 3600))


def test_a_restart_does_not_write_over_a_hand_change():
    sig = ("split", -20, "2026-12-23T22:00:00")
    rec = _by_hand(sig).by_hand_record()
    o = OtherSide()
    o.restore(sig, rec)
    assert not o.step(sig, -20, 30, False, _s(300)) and o.state == "by_hand"
    o = OtherSide()
    o.restore(("split", -30, "later"), rec)                     # the setting changed meanwhile
    assert o.step(("split", -30, "later"), -30, 30, False, _s(300))


def test_a_timeout_naming_a_user_id_with_403_in_it_is_not_a_refusal():
    o = OtherSide()
    o.step("a", -20, 5, False, _s(0)); o.sent(_s(0))
    o.failed(RuntimeError("PUT https://app/v1/users/9a403be401f/temperature failed: Timeout()"),
             _s(0))
    assert o.state == "sending"
    o.failed(RuntimeError("PUT https://app/v1/users/9a4/temperature -> HTTP 403: {}"), _s(0))
    assert o.state == "refused"


def test_a_refusal_is_said_and_tried_again_later():
    o = OtherSide()
    assert o.step("a", -20, 5, False, _s(0)); o.sent(_s(0))
    o.failed(RuntimeError("PUT ... failed: 403 Forbidden"), _s(0))
    assert o.state == "refused" and "did not allow" in o.detail
    assert not o.step("a", -20, 5, False, _s(60)) and o.state == "refused"
    assert o.step("a", -20, 5, False, _s(601))
