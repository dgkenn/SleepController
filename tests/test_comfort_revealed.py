"""Comfort from what the sleeper actually chooses (sleepctl.learning.comfort_revealed)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from sleepctl.controller.calibration import fahrenheit_to_level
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


def test_cooler_choices_are_taken_as_fast_as_warmer_ones():
    c = _db()
    _manual(c, datetime(2026, 12, 3, 23), datetime(2026, 12, 4, 6), 66.0)
    rev = cr.revealed(c, NOW)
    n, _ = cr.blend(70.0, rev)
    # changed 2026-12: cooler used to move only part of the way from the model's neutral
    assert n == 66.0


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
    # ...but last night's warmer choice wins fast: up to MAX_MOVE_PER_NIGHT_F at once
    assert cr.blend(70.0, rev)[0] == 70.0 + cr.MAX_MOVE_PER_NIGHT_F
    # and the night after a COOLER choice, it comes down the same way it went up
    c.execute("DELETE FROM state_history")
    _manual(c, datetime(2026, 12, 4, 23), datetime(2026, 12, 5, 6), 72.0)
    rev2 = cr.revealed(c, datetime(2026, 12, 5, 11))
    n2, _ = cr.blend(76.5, rev2)
    # changed 2026-12: symmetric with the rise (was part of the way from 76.5)
    assert n2 == 72.0


def test_weighted_median():
    assert cr.weighted_median([(70, 1), (76.5, 5), (90, 1)]) == 76.5
    assert cr.weighted_median([]) is None


def test_a_burst_of_taps_is_one_choice_and_a_blast_is_not_a_sleeping_temperature():
    """2026-12-04 01:25: seven taps in 12 s from -9 to +56 (99 F)."""
    c = _db()
    t0 = datetime(2026, 12, 5, 1, 25, 52)
    for i, lvl in enumerate((-1, 6, 16, 26, 37, 47, 56)):
        c.execute("INSERT INTO events (ts, code, data) VALUES (?, 'user_override_adopted', ?)",
                  ((t0 + timedelta(seconds=2 * i)).isoformat(),
                   json.dumps({"observed_level": lvl})))
    c.commit()
    s = cr._samples(c, datetime(2026, 11, 30))
    votes = [v for ph in s.values() for ps in ph.values() for v in ps]
    assert votes == []           # only the last tap (99 F) counts, and 99 F is above MAX_F


def test_asleep_on_an_untouched_temperature_is_weaker_evidence(monkeypatch):
    c = _db()
    t = datetime(2026, 12, 5, 2, 30)
    while t < datetime(2026, 12, 5, 10, 0):           # 7.5 h asleep in Auto at level +1
        c.execute("INSERT INTO state_history (ts, state, mode, extra) VALUES (?,?,?,?)",
                  (t.isoformat(), "maintenance", "auto",
                   json.dumps({"device_target_level": 1, "power_on": True})))
        t += timedelta(minutes=1)
    c.commit()
    rev = cr.revealed(c, datetime(2026, 12, 5, 11))
    assert abs(rev["neutral_f"] - 81.0) < 0.01                          # level +1 = 81 F
    night = cr._kv_get(c, {})["2026-12-04"]
    assert abs(night["minutes"] - 450 * cr.ACCEPTED_WEIGHT) < 1.0     # weighted, not 450


def test_late_warmth_is_measured_from_the_neutral_actually_used():
    assert cr.phase_extra({"late": 80.75, "middle": 76.5}, 81.0) == {"late": 0.0, "middle": 0.0}
    assert cr.phase_extra({"late": 89.0}, 76.5) == {"late": cr.MAX_LATE_EXTRA_F}


def test_a_rescue_after_a_freeze_raises_the_neutral_at_most_4f_a_night():
    """2026-12-06: 81 F the night before; frozen two hours at max cold, the user set 92 F and
    kept it till morning. Taken at once, tonight's neutral was 92 F (band 90-95 F)."""
    c = _db()
    _manual(c, datetime(2026, 12, 3, 22, 35), datetime(2026, 12, 4, 5, 48), 76.5)
    _manual(c, datetime(2026, 12, 4, 23, 0), datetime(2026, 12, 5, 9, 30), 81.0)
    _manual(c, datetime(2026, 12, 6, 5, 47), datetime(2026, 12, 6, 10, 0), 92.0)
    rev = cr.revealed(c, datetime(2026, 12, 6, 21, 0))
    # changed 2026-12: the cap applies to every night's step, so 76.5 -> 81 moved to 80.5
    assert rev["latest_f"] == 92.0 and rev["prev_neutral_f"] == 80.5
    n, why = cr.blend(70.0, rev)
    assert n == 84.5 and "at most 4" in why
    # the next night at 92 F again moves it on, from the (now warmer) earlier nights
    _manual(c, datetime(2026, 12, 7, 1, 0), datetime(2026, 12, 7, 9, 0), 92.0)
    n2, _ = cr.blend(70.0, cr.revealed(c, datetime(2026, 12, 7, 21, 0)))
    assert n2 > n


def test_the_first_night_of_evidence_is_not_capped():
    c = _db()
    _manual(c, datetime(2026, 12, 6, 1, 0), datetime(2026, 12, 6, 9, 0), 86.0)
    n, _ = cr.blend(70.0, cr.revealed(c, datetime(2026, 12, 6, 21, 0)))
    assert n == 86.0


# --- learning both ways, and Auto's own temperature (2026-12-23) --------------------------------


def _auto(c, start, end, f, state="maintenance"):
    lvl = fahrenheit_to_level(f)
    t = start
    while t < end:
        c.execute("INSERT INTO state_history (ts, state, mode, extra) VALUES (?,?,?,?)",
                  (t.isoformat(), state, "auto",
                   json.dumps({"device_target_level": lvl, "power_on": True})))
        t += timedelta(minutes=1)
    c.commit()


def _hand(c, at, f, warmer):
    c.execute("INSERT INTO events (ts, code, data) VALUES (?, 'user_override_adopted', ?)",
              (at.isoformat(), json.dumps({"observed_level": fahrenheit_to_level(f),
                                           "warmer": warmer})))
    c.commit()


def _seed(c, values, last=datetime(2026, 12, 22)):
    """Stored summaries of earlier nights, the newest on ``last - 1``."""
    nights = {(last - timedelta(days=len(values) - i)).date().isoformat():
              {"all": v, "minutes": 150.0, "chosen": True} for i, v in enumerate(values)}
    cr._kv_set(c, nights)


def _night_of_12_23(c):
    """Bed warmed to +30 (90.3 F) at bedtime; 77 F at 21:38, 72.4 F at 22:18, 68 F at 22:31;
    then the night ceiling 76.25 F held, untouched, until 07:09."""
    _auto(c, datetime(2026, 12, 23, 20, 39), datetime(2026, 12, 23, 21, 7), 90.3, "induction")
    _auto(c, datetime(2026, 12, 23, 21, 7), datetime(2026, 12, 23, 21, 38), 84.0)
    _hand(c, datetime(2026, 12, 23, 21, 38), 77.0, False)
    _auto(c, datetime(2026, 12, 23, 21, 38), datetime(2026, 12, 23, 22, 18), 77.0)
    _hand(c, datetime(2026, 12, 23, 22, 18), 72.4, False)
    _hand(c, datetime(2026, 12, 23, 22, 31), 68.0, False)
    _auto(c, datetime(2026, 12, 23, 22, 31), datetime(2026, 12, 23, 23, 31), 68.0)
    _auto(c, datetime(2026, 12, 23, 23, 31), datetime(2026, 12, 24, 7, 9), 76.25)


def test_replay_a_night_turned_down_is_learned_at_once_within_the_cap():
    c = _db()
    _seed(c, [82.0, 82.0, 82.0], last=datetime(2026, 12, 23))
    _night_of_12_23(c)
    now = datetime(2026, 12, 24, 12, 30)
    rev = cr.revealed(c, now)
    night = cr._kv_get(c, {})["2026-12-23"]
    assert abs(night["all"] - 76.25) < 0.3           # not the 84-90 F that was turned down
    n, why = cr.blend(70.0, rev)
    assert n == 82.0 - cr.MAX_MOVE_PER_NIGHT_F == 78.0 and "cooler" in why
    assert rev["phase_extra_f"]["late"] == 0.0       # older warm nights add no late warmth
    # run again: the cap is per night, not per run
    assert cr.blend(70.0, cr.revealed(c, now + timedelta(hours=3)))[0] == 78.0


def test_auto_minutes_before_a_later_change_and_under_the_hold_do_not_count():
    c = _db()
    _auto(c, datetime(2026, 12, 23, 22, 0), datetime(2026, 12, 24, 1, 0), 84.0)
    _hand(c, datetime(2026, 12, 24, 1, 0), 75.0, False)
    _auto(c, datetime(2026, 12, 24, 1, 0), datetime(2026, 12, 24, 2, 0), 75.0)     # the hold
    s = cr._samples(c, datetime(2026, 12, 20))
    votes = [v for ph in s["2026-12-23"].values() for v in ph]
    assert [round(f) for f, _ in votes] == [75] and votes[0][1] == cr.OVERRIDE_MINUTES


def test_a_cold_sleeper_warming_the_bed_moves_as_fast_the_other_way():
    c = _db()
    _seed(c, [70.0, 70.0, 70.0], last=datetime(2026, 12, 23))
    _auto(c, datetime(2026, 12, 23, 21, 7), datetime(2026, 12, 23, 21, 38), 68.0)
    _hand(c, datetime(2026, 12, 23, 21, 38), 75.0, True)
    _hand(c, datetime(2026, 12, 23, 22, 18), 80.0, True)
    _hand(c, datetime(2026, 12, 23, 22, 31), 84.0, True)
    _auto(c, datetime(2026, 12, 23, 23, 31), datetime(2026, 12, 24, 7, 9), 75.75)
    n, why = cr.blend(70.0, cr.revealed(c, datetime(2026, 12, 24, 12, 30)))
    assert n == 74.0 and "warmer" in why


def test_one_rescue_towards_cold_moves_at_most_4f():
    c = _db()
    _seed(c, [81.0, 81.0], last=datetime(2026, 12, 6))
    _manual(c, datetime(2026, 12, 6, 23, 0), datetime(2026, 12, 7, 8, 0), 60.0)
    n, _ = cr.blend(70.0, cr.revealed(c, datetime(2026, 12, 7, 12, 30)))
    assert n == 77.0


# --- bedtime and morning learned apart (2026-12-31) ------------------------------------------

def _owner_night(c, day, early=68.0, middle=75.0, late=88.0, limited=False):
    """Cooler at 22:00, the middle left to Auto, warmer at 05:00: 12-25 to 12-29."""
    nxt = day + timedelta(days=1)
    _hand(c, day.replace(hour=22), early, False)
    _auto(c, day.replace(hour=23, minute=5), nxt.replace(hour=5), middle)
    if limited:
        c.execute("UPDATE state_history SET extra = json_set(extra, '$.auto_limit', "
                  "json('{\"limiting\": true}')) WHERE ts >= ?", (day.isoformat(),))
    _hand(c, nxt.replace(hour=5), late, True)
    c.commit()


def test_bedtime_and_morning_are_learned_apart_and_the_neutral_is_the_middle():
    c = _db()
    for k in range(5):
        _owner_night(c, datetime(2026, 12, 25) + timedelta(days=k))
    rev = cr.revealed(c, datetime(2026, 12, 30, 11))
    got = rev["learned_f"]
    assert abs(got["early"] - 68.0) < 0.6 and abs(got["late"] - 88.0) < 0.6
    n, _ = cr.blend(74.0, rev)
    assert abs(n - 75.0) < 0.6                         # the evening no longer drags it down
    own = cr.own_phases(rev, n)
    assert -8.0 <= own["early"] < -6.0 and 12.0 < own["late"] < 14.0


def test_a_few_nights_are_not_enough_to_split_them():
    c = _db()
    for k in range(3):
        _owner_night(c, datetime(2026, 12, 27) + timedelta(days=k))
    rev = cr.revealed(c, datetime(2026, 12, 30, 11))
    assert rev["learned_f"] == {} and cr.own_phases(rev, 75.0) == {}


def test_a_phase_moves_at_most_4f_a_night_either_way():
    c = _db()
    for k, late in enumerate((78.0, 78.0, 78.0, 94.0)):
        _owner_night(c, datetime(2026, 12, 26) + timedelta(days=k), late=late)
    rev = cr.revealed(c, datetime(2026, 12, 30, 11))
    assert abs(rev["learned_f"]["late"] - 82.0) < 0.6


def test_autos_own_limit_is_not_your_choice():
    c = _db()
    _owner_night(c, datetime(2026, 12, 29), middle=78.0, limited=True)
    s = cr._samples(c, datetime(2026, 12, 20))["2026-12-29"]
    assert "middle" not in s and {"early", "late"} <= set(s)
