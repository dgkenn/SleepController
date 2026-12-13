import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from sleepctl.learning import room_climate as rc


def test_record_latest_and_bounds():
    c = sqlite3.connect(":memory:")
    now = datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)
    rc.record(c, 66.5, 45, now=now - timedelta(minutes=10))
    got = rc.latest(c, now=now)
    assert got["temp_f"] == 66.5 and got["humidity"] == 45 and got["source"] == "homekit"
    assert rc.latest(c, now=now + timedelta(hours=1)) is None          # stale
    with pytest.raises(ValueError):
        rc.record(c, 130, None)
    with pytest.raises(ValueError):
        rc.record(c, None, None)


def test_night_means_and_disruptor_factors():
    from sleepctl.learning import disruptors
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")
    for h in range(6):
        t = (datetime.now().replace(hour=23, minute=0, second=0, microsecond=0)
             - timedelta(days=2) + timedelta(hours=h)).astimezone()
        rc.record(c, 68.0, 65.0, now=t)
    night = (datetime.now() - timedelta(days=2)).date().isoformat()
    assert rc.night_means(c)[night]["humidity"] == 65.0
    rows = [{"date": night}]
    disruptors._sensed(c, rows)
    assert rows[0]["humid_room"] == 1 and rows[0]["dry_room"] == 0


def test_sleep_feel_with_a_fake_sidecar():
    class SC:
        @staticmethod
        def call(cmd, payload, timeout=None):
            assert cmd == "sleep_comfort" and abs(payload["temp_c"] - 18.33) < 0.01
            return {"ok": True, "sensation": -0.9, "skin_c": 29.8}
    f = rc.sleep_feel(65.0, 50.0, sidecar=SC)
    assert f["feel"] == "cool" and f["sensation"] == -0.9


@pytest.mark.skipif(not os.environ.get("SLEEPCTL_OSS_PYTHON"), reason="no sidecar environment")
def test_real_sleep_comfort_model():
    cold = rc.sleep_feel(60.0, 40.0)
    warm = rc.sleep_feel(80.0, 60.0)
    assert cold and warm and cold["sensation"] < warm["sensation"]
