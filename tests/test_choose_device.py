"""With an old and a new Pod on one account, drive the one that is actually plugged in."""

from sleepctl.adapters.eightsleep_direct import choose_device

OLD, NEW = "pod2", "pod3"


def test_current_pod_online_is_kept():
    st = {OLD: {"online": True}, NEW: {"online": True, "lastHeard": "2026-12-01T00:00:00Z"}}
    assert choose_device(OLD, [OLD, NEW], st)[0] == OLD


def test_offline_current_pod_gives_way_to_the_online_one():
    st = {OLD: {"online": False}, NEW: {"online": True}}
    dev, why = choose_device(OLD, [OLD, NEW], st)
    assert dev == NEW and "offline" in why


def test_nothing_online_keeps_current():
    assert choose_device(OLD, [OLD, NEW], {OLD: {}, NEW: {}})[0] == OLD


def test_override_wins():
    st = {OLD: {"online": True}, NEW: {"online": False}}
    assert choose_device(OLD, [OLD, NEW], st, " pod3 ")[0] == NEW
