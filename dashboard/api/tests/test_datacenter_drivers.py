"""learning.drivers (GET /datacenter/drivers): honest small-n gating. Pure noise finds nothing,
a planted effect is found with its CI and n, and a handful of nights says "not enough data".
Synthetic nights in a throwaway database."""
from __future__ import annotations

import random
import time
from datetime import date, datetime, timedelta, timezone

import pytest

TODAY = date(2026, 6, 1)


@pytest.fixture()
def conn(tmp_path):
    from app.night_export import _build_repo
    from sleepctl.learning import recovery
    repo = _build_repo(str(tmp_path / "drivers.db"))
    recovery.ensure_schema(repo.conn)
    yield repo.conn
    repo.close()


def _fill(conn, n: int, seed: int, alcohol_deep: float = 0.0):
    """``n`` nights of random outcomes and factors; alcohol nights lose ``alcohol_deep`` min
    of deep sleep (0 = no effect anywhere)."""
    rnd = random.Random(seed)
    for k in range(n):
        d = TODAY - timedelta(days=n - k)
        nd = d.isoformat()
        drank = rnd.random() < 0.35
        deep = rnd.gauss(95, 12) - (alcohol_deep if drank else 0.0)
        conn.execute(
            "INSERT INTO night_reference (date, deep_min, rem_min, light_min, total_sleep_min, "
            "sleep_efficiency, waso_min, wake_events, hr_min, hrv_mean, resp_mean, "
            "recovery_score, source, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (nd, deep, rnd.gauss(100, 15), 230, rnd.gauss(450, 25), rnd.uniform(0.85, 0.95),
             rnd.uniform(5, 40), rnd.randint(0, 4), rnd.gauss(52, 3), rnd.gauss(55, 8),
             rnd.gauss(14, 0.5), rnd.gauss(60, 10), "apple", ""))
        conn.execute("INSERT INTO nightly_summaries (date, bedtime, sleep_onset_latency_min) "
                     "VALUES (?,?,?)", (nd, f"{nd}T23:{rnd.randint(0, 59):02d}:00",
                                        rnd.uniform(5, 30)))
        conn.execute("INSERT INTO context (date, alcohol, caffeine, stress, subjective_quality, "
                     "screen_time_min) VALUES (?,?,?,?,?,?)",
                     (nd, int(drank), int(rnd.random() < 0.4), rnd.randint(1, 9),
                      rnd.randint(3, 9), rnd.uniform(30, 240)))
        noon = datetime(d.year, d.month, d.day, 9).astimezone(timezone.utc)
        for metric, v, h in (("dietary_caffeine", rnd.choice([0, 80, 160, 240]), rnd.randint(0, 8)),
                             ("time_in_daylight", rnd.uniform(5, 120), 3),
                             ("workout_minutes", rnd.choice([0, 0, 30, 60]), rnd.randint(0, 10)),
                             ("state_of_mind", rnd.uniform(-0.8, 0.8), 6)):
            conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
                         "VALUES (?,?,?,?,?)",
                         ((noon + timedelta(hours=h)).isoformat(), metric, v, "t", ""))
    conn.commit()


def test_noise_finds_nothing(conn):
    from sleepctl.learning import drivers
    _fill(conn, 70, seed=11)
    t = time.monotonic()
    out = drivers.analyse(conn, today=TODAY, use_cache=False)
    assert time.monotonic() - t < 30
    assert out["nights"] == 70 and out["comparisons"] >= 60
    assert out["findings"] == [], [f["sentence"] for f in out["findings"]]
    assert "No clear personal effect yet" in out["summary"]
    cells = [c for e in out["matrix"] for c in e["cells"] if c.get("p") is not None]
    assert all(c["ci"] and c["q"] is not None and c["n_with"] >= 5 for c in cells)


@pytest.mark.parametrize("seed", [3, 4])
def test_planted_alcohol_effect_is_found(conn, seed):
    from sleepctl.learning import drivers
    _fill(conn, 70, seed=seed, alcohol_deep=35.0)
    out = drivers.analyse(conn, today=TODAY, use_cache=False)
    hit = [f for f in out["findings"] if f["factor"] == "alcohol" and f["outcome"] == "deep_min"]
    assert hit, out["summary"]
    f = hit[0]
    assert f["worse"] and f["ci"][1] < 0 and -50 < f["effect"] < -20
    assert f["n_with"] >= 5 and f["n_without"] >= 5
    assert "deep sleep" in f["sentence"] and "lower" in f["sentence"] and "n=" in f["sentence"]
    # nothing else is "found" on the noise around it
    assert all(x["factor"] == "alcohol" for x in out["findings"]), \
        [x["sentence"] for x in out["findings"]]


def test_small_n_is_not_judged(conn):
    from sleepctl.learning import drivers
    _fill(conn, 6, seed=5, alcohol_deep=60.0)
    out = drivers.analyse(conn, today=TODAY, use_cache=False)
    assert out["findings"] == []
    alc = next(e for e in out["matrix"] if e["factor"] == "alcohol")
    assert alc["status"] == "not_enough" and "not enough data yet (n=" in alc["sentence"].lower()


def test_empty_database(conn):
    from sleepctl.learning import drivers
    out = drivers.analyse(conn, today=TODAY, use_cache=False)
    assert out["nights"] == 0 and out["findings"] == [] and "Not enough data" in out["summary"]


def test_bh_and_mann_whitney():
    from sleepctl.learning.drivers import bh_qvalues, mann_whitney_p
    assert mann_whitney_p([1, 2, 3, 4, 5], [1, 2, 3, 4, 5]) > 0.9
    assert mann_whitney_p([10, 11, 12, 13, 14, 15], [1, 2, 3, 4, 5, 6]) < 0.01
    q = bh_qvalues([0.01, 0.04, 0.03, 0.5])
    assert q[0] == pytest.approx(0.04) and q[3] == pytest.approx(0.5)
    assert all(a >= b for a, b in zip(q, [0.01, 0.04, 0.03, 0.5]))
