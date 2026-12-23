"""No-Watch mode: the bed's own live feed (movement, breathing, presence) detects sleep onset and
awakenings on a night with no heart rate from any source (docs/NO_WATCH.md).

Evidence is bounded and conservative: onset never earlier than a few minutes after bed entry and
never later than the assumed time + a margin; an awakening needs a SUSTAINED burst, never one roll;
a quiet or stale feed changes nothing; a shared bed never acts on movement."""
import json
from datetime import datetime, timedelta

import pytest

from sleepctl.adapters.eight_live import LiveState
from sleepctl.controller import no_watch as nw

ENTRY = datetime(2026, 12, 6, 23, 0)


def _ep(i, kind="still", rate=14.0, reg=0.5, present=True):
    """Epoch i minutes after ENTRY (stamped at the END of its minute)."""
    ts = ENTRY + timedelta(minutes=i + 1)
    base = dict(ts=ts, n_s=60, moving_s=0, active_s=60, mean=0.003, present=present,
                breath_rate=rate, breath_reg=reg)
    if kind == "move":
        base.update(moving_s=9, mean=0.3, breath_rate=None, breath_reg=None)
    elif kind == "minor":
        base.update(moving_s=1, mean=0.02, breath_rate=None, breath_reg=None)
    elif kind == "empty":
        base.update(present=False, active_s=0, mean=0.0, breath_rate=None, breath_reg=None)
    elif kind == "nobreath":
        base.update(breath_rate=None, breath_reg=None)
    elif kind == "short":
        base.update(n_s=10)
    return nw.Epoch(**base)


def _feed(det, kinds, start=0):
    for k, kind in enumerate(kinds):
        det.add(_ep(start + k, kind))


# ------------------------------------------------------------------ the live feed's epoch
def _line(vals):
    return json.dumps({"type": "piezo", "timestamp": "2026-11-30T23:52:17Z", "samples": vals})


def test_live_state_epoch_counts_moving_and_active_seconds():
    s = LiveState()
    for t in range(0, 50):                                      # 50 s of a still sleeper
        s.add_line(_line([0.1, 0.2] * 5), now=float(t))
    for t in range(50, 60):                                     # 10 s of rolling over
        s.add_line(_line([40, 60, 80, 100, 50, 40, 60, 80, 100, 50]), now=float(t))
    e = s.epoch(now=59.0, window_s=60.0)
    assert e["n_s"] == 60 and e["moving_s"] == 10 and e["active_s"] == 60
    assert 0.1 < e["mean"] < 0.25


def test_live_state_epoch_is_none_without_a_fresh_stream():
    s = LiveState()
    assert s.epoch(now=1.0) is None
    s.add_line(_line([0.1] * 10), now=1.0)
    assert s.epoch(now=500.0) is None                           # stale
    assert s.epoch(now=2.0, window_s=60.0)["n_s"] == 1


# ------------------------------------------------------------------ onset
def test_still_regular_breathing_after_bed_entry_is_onset_not_before_the_minimum():
    det = nw.NoWatchDetector()
    _feed(det, ["still"] * 40)                    # still from the first minute
    assumed = ENTRY + timedelta(minutes=30)
    call = det.onset_call(ENTRY, assumed, ENTRY + timedelta(minutes=40))
    assert call.status == "asleep"
    assert call.at >= ENTRY + timedelta(minutes=nw.MIN_AFTER_ENTRY_MIN)
    assert call.at <= assumed + timedelta(minutes=nw.LATE_MARGIN_MIN)
    assert call.confirmed_at <= ENTRY + timedelta(minutes=nw.MIN_AFTER_ENTRY_MIN + nw.SUSTAIN_MIN + 2)


def test_it_is_not_confirmed_until_the_stillness_has_lasted():
    det = nw.NoWatchDetector()
    _feed(det, ["move"] * 6 + ["still"] * 6)
    call = det.onset_call(ENTRY, ENTRY + timedelta(minutes=30), ENTRY + timedelta(minutes=12))
    assert call.status != "asleep"


def test_a_roll_inside_the_window_restarts_the_clock():
    det = nw.NoWatchDetector()
    _feed(det, ["still"] * 8 + ["move"] + ["still"] * 8)
    call = det.onset_call(ENTRY, ENTRY + timedelta(minutes=30), ENTRY + timedelta(minutes=17))
    assert call.status != "asleep"                # 8 + 8 still minutes, but not 10 in a row
    _feed(det, ["still"] * 6, start=17)
    call = det.onset_call(ENTRY, ENTRY + timedelta(minutes=30), ENTRY + timedelta(minutes=23))
    assert call.status == "asleep" and call.at >= ENTRY + timedelta(minutes=9)


def test_no_breathing_estimate_is_no_onset():
    det = nw.NoWatchDetector()
    _feed(det, ["nobreath"] * 30)
    assert det.onset_call(ENTRY, ENTRY + timedelta(minutes=30),
                          ENTRY + timedelta(minutes=30)).status != "asleep"


def test_irregular_breathing_is_no_onset():
    det = nw.NoWatchDetector()
    for i in range(30):
        det.add(_ep(i, rate=12.0 + 6.0 * (i % 2), reg=0.5))       # 12 / 18 / 12 ...
    assert det.onset_call(ENTRY, ENTRY + timedelta(minutes=30),
                          ENTRY + timedelta(minutes=30)).status != "asleep"
    det2 = nw.NoWatchDetector()
    for i in range(30):
        det2.add(_ep(i, reg=0.1))                                  # a faint, unsure period
    assert det2.onset_call(ENTRY, ENTRY + timedelta(minutes=30),
                           ENTRY + timedelta(minutes=30)).status != "asleep"


def test_breathing_that_speeds_up_is_not_settling():
    det = nw.NoWatchDetector()
    for i in range(5):
        det.add(_ep(i, rate=13.0))
    for i in range(5, 30):
        det.add(_ep(i, rate=19.0))                                 # well above where it began
    assert det.onset_call(ENTRY, ENTRY + timedelta(minutes=40),
                          ENTRY + timedelta(minutes=30)).status != "asleep"


def test_an_empty_bed_is_never_sleep():
    det = nw.NoWatchDetector()
    _feed(det, ["empty"] * 30)
    assert det.onset_call(ENTRY, ENTRY + timedelta(minutes=20),
                          ENTRY + timedelta(minutes=30)).status == "unknown"


def test_a_quiet_or_stale_feed_says_nothing():
    det = nw.NoWatchDetector()
    assert det.onset_call(ENTRY, ENTRY + timedelta(minutes=20),
                          ENTRY + timedelta(minutes=25)).status == "unknown"
    _feed(det, ["short"] * 20)                                      # epochs with too few seconds
    assert det.onset_call(ENTRY, ENTRY + timedelta(minutes=20),
                          ENTRY + timedelta(minutes=25)).status == "unknown"
    det = nw.NoWatchDetector()
    _feed(det, ["move"] * 5)                                         # then the feed dies
    c = det.onset_call(ENTRY, ENTRY + timedelta(minutes=25), ENTRY + timedelta(minutes=30))
    assert c.status == "unknown" and "stale" in c.reason


def test_clearly_awake_at_the_assumed_time_delays_by_at_most_the_margin():
    det = nw.NoWatchDetector()
    _feed(det, ["move", "still", "move", "move", "still", "move"] * 3)
    assumed = ENTRY + timedelta(minutes=12)
    now = ENTRY + timedelta(minutes=18)
    assert det.onset_call(ENTRY, assumed, now).status == "awake"
    late = assumed + timedelta(minutes=nw.LATE_MARGIN_MIN, seconds=1)
    c = det.onset_call(ENTRY, assumed, late)
    assert c.status == "unknown" and "margin" in c.reason          # past the margin: as today


def test_a_shared_bed_never_delays_onset_but_may_still_find_it():
    det = nw.NoWatchDetector()
    _feed(det, ["move", "still", "move", "move", "still", "move"] * 3)
    assert det.onset_call(ENTRY, ENTRY + timedelta(minutes=12), ENTRY + timedelta(minutes=18),
                          shared=True).status == "unknown"


# ------------------------------------------------------------------ awakenings
ONSET = ENTRY + timedelta(minutes=15)


def _night(kinds):
    det = nw.NoWatchDetector()
    _feed(det, kinds)
    return det


def test_a_single_roll_is_not_an_awakening():
    det = _night(["still"] * 40 + ["move"] + ["still"] * 10)
    assert det.awakenings(ONSET) == []


def test_a_sustained_burst_after_sleep_is_an_awakening():
    det = _night(["still"] * 40 + ["move", "move", "minor", "move", "move"] + ["still"] * 5)
    ev = det.awakenings(ONSET)
    assert len(ev) == 1 and ev[0].kind == "movement"
    assert ev[0].ts == ENTRY + timedelta(minutes=41)               # the first moving minute ends
    assert ev[0].detected_at >= ev[0].ts


def test_restlessness_before_sleep_is_not_an_awakening():
    det = _night(["move", "move", "move", "move", "still", "move", "move"] + ["still"] * 30)
    assert det.awakenings(ENTRY + timedelta(minutes=2)) == []


def test_awakenings_are_not_repeated_inside_the_refractory_time():
    det = _night(["still"] * 30 + ["move"] * 4 + ["still"] * 6 + ["move"] * 4 + ["still"] * 30
                 + ["move"] * 4 + ["still"] * 5)
    ev = det.awakenings(ONSET)
    assert len(ev) == 2
    assert (ev[1].detected_at - ev[0].detected_at) >= timedelta(minutes=nw.REFRACTORY_MIN)


def test_leaving_the_bed_and_coming_back_is_an_awakening_at_the_return():
    det = _night(["still"] * 30 + ["empty"] * 6 + ["still"] * 6)
    ev = det.awakenings(ONSET)
    assert len(ev) == 1 and ev[0].kind == "presence"
    assert ev[0].ts == ENTRY + timedelta(minutes=37)


def test_a_brief_presence_dropout_is_nothing():
    det = _night(["still"] * 30 + ["empty"] * 2 + ["still"] * 10)
    assert det.awakenings(ONSET) == []


def test_a_shared_bed_never_reports_movement_awakenings():
    det = _night(["still"] * 40 + ["move"] * 5 + ["still"] * 5 + ["empty"] * 6 + ["still"] * 4)
    assert det.awakenings(ONSET, shared=True) == []
    assert det.awakenings(ONSET, shared=False) != []


def test_a_gap_in_the_feed_is_not_movement():
    det = nw.NoWatchDetector()
    _feed(det, ["still"] * 30)
    _feed(det, ["short"] * 6, start=30)
    assert det.awakenings(ONSET) == []


# ------------------------------------------------------------------ the gate and the status
def test_acting_follows_the_mode_and_the_replay_gate():
    gate = {"onset": {"passed": True, "why": "replay"}, "awake": {"passed": False, "why": "n"}}
    assert nw.acting("auto", gate) == {"onset": True, "awake": False}
    assert nw.acting("auto", None) == {"onset": False, "awake": False}
    assert nw.acting("auto", {"onset": {"passed": False}}) == {"onset": False, "awake": False}
    assert nw.acting("off", gate) == {"onset": False, "awake": False}
    assert nw.acting("on", None) == {"onset": True, "awake": True}
    assert nw.acting("nonsense", gate) == {"onset": False, "awake": False}
