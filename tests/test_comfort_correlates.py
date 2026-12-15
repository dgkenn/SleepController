"""Which thermal measurement explains comfort (sleepctl.learning.comfort_correlates).

Synthetic nights only (public repo)."""
from __future__ import annotations

import json
import random
import sqlite3
from datetime import date, datetime, timedelta

from sleepctl.learning import comfort_correlates as cc
from sleepctl.storage.schema import init_db

NOW = datetime(2026, 12, 15, 11, 0)


def _db():
    c = sqlite3.connect(":memory:")
    init_db(c)
    c.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    return c


def _nights(n):
    return [(date(2026, 11, 1) + timedelta(days=i)).isoformat() for i in range(n)]


def _put(c, key, value):
    c.execute("INSERT OR REPLACE INTO settings_kv (key, value) VALUES (?, ?)",
              (key, json.dumps(value)))
    c.commit()


def _seed(c, nights, chosen=None, room=None, outside=None, skin_c=None, bed_level=None):
    if chosen is not None:
        _put(c, "comfort_revealed", {n: {"all": f, "early": f, "middle": f, "late": f + 1.0,
                                         "minutes": 400.0} for n, f in zip(nights, chosen)})
    if room is not None:     # a true room sensor (pod_n 0): no thermometer correction
        _put(c, "room_by_night", {n: {"n": 1, "pod_n": 0, "sum": f, "min": f, "max": f}
                                  for n, f in zip(nights, room)})
    for i, n in enumerate(nights):
        if outside is not None:
            c.execute("INSERT OR REPLACE INTO context (date, outdoor_temp_f) VALUES (?, ?)",
                      (n, outside[i]))
        if bed_level is not None:
            c.execute("INSERT INTO raw_samples (ts, night_date, commanded_level, controller_state)"
                      " VALUES (?, ?, ?, 'maintenance')", (n + "T23:00:00", n, bed_level[i]))
    if skin_c is not None:
        c.execute("CREATE TABLE IF NOT EXISTS night_reference (date TEXT PRIMARY KEY, "
                  "wrist_temp REAL)")
        for n, t in zip(nights, skin_c):
            c.execute("INSERT INTO night_reference (date, wrist_temp) VALUES (?, ?)", (n, t))
    c.commit()


def test_room_explains_the_chosen_temperature_and_ranks_first():
    rng = random.Random(1)
    nights = _nights(16)
    room = [62.0 + (i * 7) % 13 for i in range(16)]                      # 62-74 F
    chosen = [82.0 + 0.6 * (70.0 - r) + rng.gauss(0, 0.3) for r in room]  # colder room: warmer
    outside = [rng.uniform(25, 55) for _ in nights]
    skin = [rng.uniform(34.0, 35.5) for _ in nights]
    c = _db()
    _seed(c, nights, chosen=chosen, room=room, outside=outside, skin_c=skin)
    res = cc.analyse(c, NOW)
    ct = res["chosen_temperature"]
    top = ct["ranking"][0]
    assert top["metric"] == "room"
    assert top["verdict"] == "explains your choices"
    assert top["loo_gain"] >= 0.5 and top["rho"] < -0.8 and top["rho_ci"][1] < 0
    assert top["slope"] < 0 and "warmer" in top["sentence"]
    assert ct["best"] == "room"
    # outside is noise here: it must not be called an explanation
    out = next(r for r in ct["ranking"] if r["metric"] == "outside")
    assert out["verdict"] != "explains your choices"
    # n >= 12: the two-feature models are reported, room + outside helps over a constant
    pair = next(p for p in ct["pairs"] if p["metrics"] == ["room", "outside"])
    assert pair["n"] == 16 and pair["verdict"] == "explains your choices"
    # the bed's own temperatures are never offered as explanations of the choice
    assert {e["metric"] for e in ct["excluded"]} >= {"bed_set", "skin_minus_bed"}
    assert res["status"] == "ready"


def test_pure_noise_nothing_beats_the_constant():
    rng = random.Random(7)
    nights = _nights(20)
    c = _db()
    _seed(c, nights, chosen=[rng.gauss(82, 1.5) for _ in nights],
          room=[rng.uniform(62, 74) for _ in nights],
          outside=[rng.uniform(20, 60) for _ in nights],
          skin_c=[rng.uniform(34.0, 35.5) for _ in nights])
    res = cc.analyse(c, NOW)
    ct = res["chosen_temperature"]
    assert all(r["verdict"] != "explains your choices" for r in ct["ranking"])
    assert ct["best"] is None and "Nothing measured" in ct["sentence"]
    assert all(p["verdict"] != "explains your choices" for p in ct["pairs"])


def test_missing_wrist_is_reported_not_a_crash():
    nights = _nights(10)
    room = [62.0 + i for i in range(10)]
    c = _db()
    _seed(c, nights, chosen=[85.0 - 0.5 * i for i in range(10)], room=room)
    res = cc.analyse(c, NOW)
    skin = next(r for r in res["chosen_temperature"]["ranking"] if r["metric"] == "skin")
    assert skin["n"] == 0 and skin["verdict"] == "too few nights"
    miss = {m["metric"]: m for m in res["missing"]}
    assert miss["skin"]["nights_missing"] == 10
    assert miss["skin"]["sentence"] == "No wrist temperature on 10 of 10 nights."
    # n < 12: two-feature models are withheld, not fitted
    assert all("too few" in p["verdict"] for p in res["chosen_temperature"]["pairs"])


def test_empty_database_fails_soft():
    c = sqlite3.connect(":memory:")
    res = cc.analyse(c, NOW)
    assert res["status"] == "collecting"
    assert res["chosen_temperature"]["best"] is None
    assert cc.snapshot(c) == {"status": "not run yet"}


def test_bed_plus_room_separates_cold_nights_better_than_bed_alone(monkeypatch):
    from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit
    rng = random.Random(3)
    nights = _nights(18)
    room = [rng.uniform(60, 75) for _ in nights]
    levels = [fahrenheit_to_level(rng.uniform(78, 86)) for _ in nights]
    bed = [level_to_fahrenheit(lv) for lv in levels]
    # felt = bed - 0.6 (70 - room); comfortable at 82 F felt; error + = wanted warmer
    err = [round(0.4 * (82.0 - (b - 0.6 * (70.0 - r))), 2) for b, r in zip(bed, room)]
    c = _db()
    c.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts TEXT, code TEXT, "
              "data TEXT)")
    _seed(c, nights, room=room, bed_level=levels)
    # each night's comfort error as the morning answer's scale would not reach these values;
    # feed them straight to the learner the analysis reuses
    import sleepctl.learning.room_comfort as rc
    monkeypatch.setattr(rc, "comfort_errors",
                        lambda conn, now=None: {n: (e, 1.0) for n, e in zip(nights, err)})
    res = cc.analyse(c, NOW)
    ce = res["comfort_error"]
    assert ce["baseline"] == "bed setting alone"
    pair = next(p for p in ce["pairs"] if p["metrics"] == ["bed_set", "room"])
    assert pair["verdict"] == "better than bed temp alone" and pair["loo_gain"] > 0.3
    adj = next(r for r in ce["ranking"] if r["metric"] == "bed_room_adjusted")
    assert adj["verdict"] == "better than bed temp alone" and adj["rho"] < 0


def test_refresh_caches_and_snapshot_is_aggregate_only():
    rng = random.Random(5)
    nights = _nights(14)
    room = [62.0 + (i * 5) % 12 for i in range(14)]
    c = _db()
    _seed(c, nights, chosen=[82.0 + 0.5 * (70 - r) + rng.gauss(0, 0.2) for r in room], room=room)
    cc.refresh(c, NOW)
    snap = cc.snapshot(c)
    blob = json.dumps(snap)
    assert snap["chosen_temperature"]["best"] == "room"
    # no nights, no temperatures: only names, counts, correlations and verdicts
    assert "2026-11" not in blob and "chosen_f" not in blob and "per_night" not in blob
    for row in snap["chosen_temperature"]["ranking"]:
        assert set(row) == {"metric", "n", "r", "rho", "verdict"}
