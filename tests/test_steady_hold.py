"""Steady hold (sleepctl.controller.steady_hold): your chosen level, held steady on the measured
bed surface. Synthetic values only."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from sleepctl.controller import steady_hold as sh_mod
from sleepctl.controller.steady_hold import (AUTH_COOL, AUTH_WARM, BAND_F, STEP_EVERY_MIN,
                                             SteadyHold, aggregate)

T0 = datetime(2026, 12, 16, 23, 0, tzinfo=timezone.utc)
KEY = ("manual", 0)


def _sim(surface_fn, minutes=360, lag_min=50, every=5, occupied=True, key_fn=None,
         owner=0, gain_f_per_level=0.25):
    """A bed whose surface follows the level we hold (``gain`` F per level, after ``lag``) plus
    whatever ``surface_fn(m)`` does on its own; the Pod reports a sample every ``every`` min,
    ``lag_min`` late."""
    h = SteadyHold()
    levels = {}
    outs = []
    s = None                          # the newest reading the Pod has delivered so far
    for m in range(minutes):
        now = T0 + timedelta(minutes=m)
        k = m - lag_min
        if k >= 0 and k % every == 0:
            held = levels.get(k, owner)
            s = (surface_fn(k) + gain_f_per_level * (held - owner),
                 now - timedelta(minutes=lag_min), "test")
        key = key_fn(m) if key_fn else KEY
        own = key[1] if key else None
        occ = occupied(m) if callable(occupied) else occupied
        o = h.tick(now, key, own, occ, s, night="2026-12-16")
        levels[m] = o["level"] if o["level"] is not None else owner
        o["_m"] = m
        outs.append(o)
    return h, outs


def _steps_spaced(outs):
    at = [o["_m"] for o in outs if o.get("step")]
    return all(b - a >= STEP_EVERY_MIN for a, b in zip(at, at[1:]))


def test_a_surface_drifting_down_at_a_fixed_level_is_warmed_back_into_the_band():
    # 86 F settled, then the night cools the surface 2.5 F over two hours
    def surf(m):
        return 86.0 - min(2.5, max(0.0, (m - 60) / 120.0 * 2.5))
    h, outs = _sim(surf, minutes=600)
    holding = [o for o in outs if o["status"] == "holding"]
    assert holding and abs(holding[0]["reference_f"] - 86.0) < 0.05
    assert max(o["correction_levels"] for o in outs) > 0               # it warmed
    assert max(o["level"] for o in outs) <= AUTH_WARM
    assert _steps_spaced(outs)                                          # rate limited
    tail = [o for o in holding if o["_m"] >= 540 and o.get("error_f") is not None]
    assert tail and all(abs(o["error_f"]) <= BAND_F + 0.3 for o in tail)
    s = h.summary()
    assert s["corrections"] > 0 and s["warmer_steps"] > 0 and s["held_min"] > 0


def test_a_surface_drifting_up_is_cooled_with_half_authority_never_aimed_below_the_band():
    def surf(m):
        return 86.0 + min(3.0, max(0.0, (m - 60) / 120.0 * 3.0))
    h, outs = _sim(surf, minutes=600)
    assert min(o["correction_levels"] for o in outs) < 0
    assert min(o["level"] for o in outs) >= -AUTH_COOL
    assert _steps_spaced(outs)
    # cooling never drives the surface under reference - band
    assert all(o["error_f"] <= BAND_F + 1e-9 for o in outs if o.get("error_f") is not None
               and o["_m"] > 200)


def test_authority_is_bounded_when_the_drift_cannot_be_matched():
    h, outs = _sim(lambda m: 86.0 if m < 60 else 80.0, minutes=900, gain_f_per_level=0.0)
    assert max(o["level"] for o in outs) == AUTH_WARM                   # anti-windup at the bound
    assert max(o.get("target_correction", 0) for o in outs) == AUTH_WARM
    h2, outs2 = _sim(lambda m: 86.0 if m < 60 else 92.0, minutes=900, gain_f_per_level=0.0)
    assert min(o["level"] for o in outs2) == -AUTH_COOL


def test_nothing_happens_before_the_bed_has_settled_at_your_level():
    h, outs = _sim(lambda m: 80.0 + min(6.0, m / 3.0), minutes=90, lag_min=0)
    early = [o for o in outs if o["_m"] < 10]
    assert all(o["level"] == 0 and o["status"] == "settling" for o in early)
    # once the climb stops the reference is what it settled at, not the number on the dial
    ref = next(o["reference_f"] for o in outs if o["status"] == "holding")
    assert abs(ref - 86.0) < 0.3


def test_a_new_tap_resets_and_wins_at_once():
    def key(m):
        return KEY if m < 400 else ("manual", 20)
    h, outs = _sim(lambda m: 86.0 if m < 60 else 84.0, minutes=420, key_fn=key)
    before = next(o for o in outs if o["_m"] == 399)
    after = next(o for o in outs if o["_m"] == 400)
    assert before["correction_levels"] > 0
    assert after["level"] == 20 and after["correction_levels"] == 0
    assert after["status"] == "settling"


def test_empty_bed_unknown_presence_and_stale_or_odd_readings_hold_your_level_exactly():
    for occ in (False, None):
        _, outs = _sim(lambda m: 80.0, minutes=300, occupied=occ)
        assert all(o["level"] == 0 and o["correction_levels"] == 0 for o in outs)
    h = SteadyHold()
    old = (80.0, T0 - timedelta(hours=3), "test")
    assert h.tick(T0, KEY, 0, True, old)["level"] == 0
    assert h.tick(T0, KEY, 0, True, (140.0, T0, "test"))["level"] == 0
    assert h.tick(T0, KEY, 0, True, None)["status"].startswith("no fresh surface")
    # no owner setting: nothing to hold
    assert h.tick(T0, None, None, True, (85.0, T0, "x"))["level"] is None


def test_getting_back_into_bed_re_captures_the_reference():
    def occ(m):
        return not (300 <= m < 330)
    def surf(m):
        return 86.0 if m < 300 else 88.0             # reads differently with the body back
    h, outs = _sim(surf, minutes=480, occupied=occ, lag_min=0)
    gone = [o for o in outs if 300 <= o["_m"] < 330]
    assert all(o["level"] == 0 for o in gone)
    back = [o for o in outs if o["_m"] > 400 and o["status"] == "holding"]
    assert back and abs(back[-1]["reference_f"] - 88.0) < 0.05
    assert all(o["correction_levels"] == 0 for o in back)            # 88 is the new normal


def test_the_night_summary_is_saved_and_the_aggregate_has_no_temperatures():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    h, _ = _sim(lambda m: 86.0 - (1.5 if m > 100 else 0.0), minutes=400)
    h.save(c)
    n = sh_mod.nights(c)
    assert "2026-12-16" in n and n["2026-12-16"]["corrections"] > 0
    agg = aggregate(c)
    assert agg["nights"] == 1 and agg["pct_within_1"] is not None
    assert "2026" not in json.dumps(agg)
