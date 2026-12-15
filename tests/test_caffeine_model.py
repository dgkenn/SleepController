"""Caffeine on-board PK model, the bedtime cutoff, and the personal review."""
import math
import sqlite3
from datetime import datetime, timedelta, timezone

from sleepctl.learning import caffeine_model as cm, recovery


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE apple_health (ts TEXT, metric TEXT, value REAL, extra TEXT, "
              "received TEXT, PRIMARY KEY (ts, metric))")
    c.execute("CREATE TABLE nightly_summaries (date TEXT PRIMARY KEY, bedtime TEXT, "
              "sleep_onset_latency_min REAL)")
    recovery.ensure_schema(c)
    return c


def test_on_board_rises_then_falls_and_decays_with_half_life():
    doses = [(8 * 60.0, 100.0)]            # 100 mg at 08:00
    early = cm.on_board(doses, 8 * 60.0 + 10)   # 10 min in: still absorbing
    peak = cm.on_board(doses, 8 * 60.0 + 50)    # ~peak
    later = cm.on_board(doses, 13 * 60.0)       # 5 h later
    assert early < peak                          # absorption hump
    assert later < peak
    # elimination-only remaining halves every ~5 h
    assert abs(cm.remaining(100.0, 5 * 60.0) - 50.0) < 1e-6
    assert abs(cm.remaining(100.0, 10 * 60.0) - 25.0) < 1e-6


def test_projected_bedtime_and_last_coffee_cutoff():
    # one 95 mg coffee at 15:00, bedtime 23:00 (minute 1380)
    doses = [(15 * 60.0, 95.0)]
    proj = cm.projected_at(doses, 23 * 60.0)
    # 8 h later at 5 h half-life: 95 * 2^-1.6 ~ 31 mg
    assert 25 < proj < 36
    # last coffee for a fresh 95 mg dose to stay under 50 mg at bedtime, nothing else on board
    cutoff = cm.last_dose_before(23 * 60.0, dose_mg=95.0, threshold_mg=50.0, already_mg=0.0)
    # need 95*2^-(t/5h) < 50 -> t > 5h*log2(95/50) ~ 4.63 h before bed -> ~18:22
    assert cutoff is not None and 18 * 60 < cutoff < 18 * 60 + 40
    # already over the threshold: no room
    assert cm.last_dose_before(23 * 60.0, already_mg=60.0, threshold_mg=50.0) is None


def test_today_reads_health_and_computes_cutoff():
    c = _conn()
    day = datetime.now().date().isoformat()
    for h, mg in ((8, 95), (14, 63)):
        ts = datetime.now().replace(hour=h, minute=0, second=0, microsecond=0)
        c.execute("INSERT INTO apple_health (ts, metric, value) VALUES (?, 'dietary_caffeine', ?)",
                  (ts.isoformat(), mg))
    out = cm.today(c, now=datetime.now().replace(hour=15), in_bed_by="23:00")
    assert out["total_mg"] == 158
    assert out["projected_bedtime_mg"] > 0
    assert out["curve"] and all("mg" in p for p in out["curve"])
    assert out["bedtime"] == "23:00"


def test_personalise_needs_enough_nights():
    c = _conn()
    out = cm.personalise(c)
    assert out["suggested_half_life_h"] == cm.DEFAULT_HALF_LIFE_H
    assert out["nights_with_caffeine"] == 0


def test_late_caffeine_review_detects_deep_sleep_cost():
    c = _conn()
    base = datetime.now() - timedelta(days=20)
    for i in range(16):
        d = (base + timedelta(days=i)).date().isoformat()
        late = i % 2 == 0
        hour = 16 if late else 8
        ts = datetime.combine(datetime.fromisoformat(d), datetime.min.time()).replace(hour=hour)
        c.execute("INSERT INTO apple_health (ts, metric, value) VALUES (?, 'dietary_caffeine', 90)",
                  (ts.isoformat(),))
        c.execute("INSERT INTO night_reference (date, deep_min) VALUES (?, ?)",
                  (d, 70 if late else 110))
    rev = cm.late_caffeine_review(c)
    deep = next(e for e in rev["effects"] if e["outcome"] == "deep sleep")
    assert deep["with_late"] < deep["without"]
    assert deep["clear"] and deep["worse"]
    assert rev["headline"]
