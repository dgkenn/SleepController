"""Comfort from what the sleeper actually chooses (sleepctl.learning.comfort_revealed)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from sleepctl.learning import comfort_revealed as cr


def _db():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("CREATE TABLE state_history (id INTEGER PRIMARY KEY, ts TEXT, state TEXT, "
              "mode TEXT, extra TEXT)")
    c.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, code TEXT, data TEXT)")
    return c


def _manual(c, start: datetime, end: datetime, f: float, state="maintenance"):
    t = start
    while t < end:
        c.execute("INSERT INTO state_history (ts, state, mode, extra) VALUES (?,?,?,?)",
                  (t.isoformat(), state, "manual",
                   json.dumps({"manual_target_f": f, "power_on": True})))
        t += timedelta(minutes=1)
    c.commit()


def _last_night(c, day=datetime(2026, 12, 3)):
    """2026-12-03 as it happened: 76.5 F from 22:35, 89 F at 05:48, 90.5 F at 06:38."""
    nxt = day + timedelta(days=1)
    _manual(c, day.replace(hour=22, minute=35), nxt.replace(hour=5, minute=48), 76.5)
    _manual(c, nxt.replace(hour=5, minute=48), nxt.replace(hour=6, minute=38), 89.0)
    _manual(c, nxt.replace(hour=6, minute=38), nxt.replace(hour=8, minute=0), 90.5,
            state="wake_window")


NOW = datetime(2026, 12, 4, 11, 0)


def test_last_nights_choices_become_the_neutral_and_late_warmth():
    c = _db()
    _last_night(c)
    rev = cr.revealed(c, NOW)
    assert rev["neutral_f"] == 76.5
    assert rev["phase_extra_f"]["late"] == cr.MAX_LATE_EXTRA_F        # 89-90.5 F, capped
    n, why = cr.blend(70.0, rev)
    assert n == 76.5 and "warmer" in why                              # taken at once


def test_cooler_choices_move_only_part_of_the_way():
    c = _db()
    _manual(c, datetime(2026, 12, 3, 23), datetime(2026, 12, 4, 6), 66.0)
    rev = cr.revealed(c, NOW)
    n, _ = cr.blend(70.0, rev)
    assert 66.0 < n < 70.0


def test_daytime_idle_tonight_and_a_side_switched_off_do_not_count():
    c = _db()
    _manual(c, datetime(2026, 12, 3, 13), datetime(2026, 12, 3, 16), 95.0)        # daytime
    _manual(c, datetime(2026, 12, 3, 23), datetime(2026, 12, 4, 2), 80.0, state="idle")
    c.execute("INSERT INTO events (ts, code, data) VALUES (?, 'user_override_adopted', ?)",
              ("2026-12-04T06:37:58", json.dumps({"observed_level": 0, "side_off": True})))
    c.commit()
    assert cr.revealed(c, NOW) is None


def test_the_night_just_slept_counts_even_before_ten_am():
    """2026-12-04: a restart at 09:30 skipped the night that had just ended as "tonight"."""
    c = _db()
    _last_night(c)
    rev = cr.revealed(c, datetime(2026, 12, 4, 9, 30))
    assert rev and rev["latest_night"] == "2026-12-03" and rev["neutral_f"] == 76.5
    # ...and a night still running counts too: tonight's choices are choices
    c2 = _db()
    _manual(c2, datetime(2026, 12, 4, 21), datetime(2026, 12, 4, 23), 77.0)
    assert cr.revealed(c2, datetime(2026, 12, 4, 23, 30))["neutral_f"] == 77.0


def test_a_hand_on_the_pod_counts_and_old_nights_fade():
    c = _db()
    for k in range(5):                                     # a week ago: 70 F nights
        d = datetime(2026, 11, 26) + timedelta(days=k)
        _manual(c, d.replace(hour=23), (d + timedelta(days=1)).replace(hour=6), 70.0)
    cr.update(c, datetime(2026, 12, 1, 11))                # summarised while still in history
    _last_night(c)
    c.execute("INSERT INTO events (ts, code, data) VALUES (?, 'user_override_adopted', ?)",
              ("2026-12-04T00:01:00", json.dumps({"observed_level": 40})))
    c.commit()
    rev = cr.revealed(c, NOW)
    assert rev["nights"] == 6
    assert rev["neutral_f"] == 70.0          # the week's weighted median...
    assert cr.blend(70.0, rev)[0] >= 76.5    # ...but last night's warmer choice wins at once
    # and the night after a COOLER choice, it comes down only part of the way
    c.execute("DELETE FROM state_history")
    _manual(c, datetime(2026, 12, 4, 23), datetime(2026, 12, 5, 6), 72.0)
    rev2 = cr.revealed(c, datetime(2026, 12, 5, 11))
    n2, _ = cr.blend(76.5, rev2)
    assert 72.0 < n2 < 76.5


def test_weighted_median():
    assert cr.weighted_median([(70, 1), (76.5, 5), (90, 1)]) == 76.5
    assert cr.weighted_median([]) is None
