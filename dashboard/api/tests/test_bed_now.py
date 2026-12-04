"""The temperature controls show the bed's current temperature and where it is heading."""

import math

from app import services


def test_now_and_heading_come_from_the_pods_levels():
    b = services.bed_now({"extra": {"device_level": -57, "device_target_level": -44}})
    assert b["now_level"] == -57 and b["heading_level"] == -44
    assert b["now_f"] < b["heading_f"]
    assert b["trend"] == "warming" and b["now_measured"] is False


def test_a_measured_bed_temperature_wins_for_now():
    b = services.bed_now({"bed_temp_f": 72.34,
                          "extra": {"device_level": -57, "device_target_level": -60}})
    assert b["now_f"] == 72.3 and b["now_measured"] is True
    assert b["trend"] == "cooling"


def test_falls_back_to_the_commanded_level_and_never_leaks_bad_numbers():
    b = services.bed_now({"target_level": -44, "extra": {"device_level": float("nan"),
                                                         "device_target_level": None}})
    assert b["heading_level"] == -44 and b["heading_f"] is not None
    assert b["now_level"] is None and b["now_f"] is None and b["trend"] is None
    assert services.bed_now({}) == {"now_f": None, "now_level": None, "now_measured": False,
                                    "heading_f": None, "heading_level": None, "trend": None}
    for v in services.bed_now({"bed_temp_f": float("inf"),
                               "extra": {"device_level": "x", "device_target_level": 500}}).values():
        assert not (isinstance(v, float) and not math.isfinite(v))


def test_status_and_tonight_carry_it(auth_client):
    for path in ("/status", "/tonight"):
        r = auth_client.get(path)
        assert r.status_code == 200
        assert "bed_now" in r.json()
