from datetime import date, datetime

from sleepctl.learning import shift_plan as sp


def test_eastward_advance_plan():
    p = sp.plan(6, date(2026, 12, 20), "07:00", cbtmin_clock="04:30")
    assert p["direction"] == "advance" and p["days_needed"] == 6 and p["pre_days"] == 3
    first, travel = p["days"][0], next(d for d in p["days"] if d["phase"] == "travel")
    assert first["date"] == "2026-12-17" and first["home"]["wake"] == "07:00"
    assert travel["home"]["wake"] == "04:00" and travel["shifted_h"] == 3.0
    # advancing: seek light in the 3 h after CBTmin, avoid the 3 h before
    assert first["home"]["seek_light"] == ["04:30", "07:30"]
    assert first["home"]["avoid_light"] == ["01:30", "04:30"]
    last = p["days"][-1]
    assert last["shifted_h"] == 6.0 and last["destination"]["wake"] == "07:00"


def test_westward_delay_and_big_advance_goes_the_other_way():
    p = sp.plan(-6, date(2026, 12, 20), "07:00")
    assert p["direction"] == "delay" and p["days_needed"] == 4
    assert p["days"][0]["home"]["seek_light"] == ["01:30", "04:30"]     # 3 h before CBTmin
    far = sp.plan(10, date(2026, 12, 20), "07:00")
    assert far["direction"] == "delay" and far["shift_h"] == -14.0


def test_tiny_shift_is_nothing():
    assert sp.plan(0.25, date(2026, 12, 20), "07:00")["days"] == []


def test_active_plan_moves_tonights_wake():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    sp.save(conn, sp.plan(6, date(2026, 12, 20), "07:00"))
    # evening of the 17th -> the morning of the 18th: one hour shifted
    assert sp.tonight_wake_min(conn, datetime(2026, 12, 17, 22, 0)) == 6 * 60
    assert sp.tonight_wake_min(conn, datetime(2026, 12, 10, 22, 0)) is None
    sp.clear(conn)
    assert sp.active(conn) is None
