#!/usr/bin/env python3
"""A SYNTHETIC history for a throwaway box database (CI and the API contract check only; never
the real box). No real data: every value comes from the repo's own synthetic generators.

Fills, for the ``nights`` nights before today:
* the controller's nights on a 30-s grid for the last 10 (stages cycling, an awakening the
  controller logged as cold, a warm-up intervention) with Apple's stages for the comparison;
* nightly summaries, Apple reference nights, morning check-ins and some day data
  (``sleepctl.insight.synthetic``);
* Apple Health readings round the clock and a run of beat intervals for the last night
  (``sleepctl.biomarkers.synthetic``);
* a few older nights only Eight Sleep recorded;
then computes the biomarkers once, so the Data tab has something in every section.

Usage:  seed_history.py <box.db> [--nights 60]
"""
import argparse
import json
import os
import random
import sys
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _controller_night(conn, nd: str, seed: int) -> None:
    rnd = random.Random(seed)
    d = date.fromisoformat(nd)
    t0 = datetime(d.year, d.month, d.day, 23, 0)
    rows = []
    for i in range(8 * 120):
        t = t0 + timedelta(seconds=30 * i)
        m = i / 2.0
        if m < 12 or 180 <= m < 183 or 300 <= m < 305:
            st = "awake"
        else:
            cyc = (m - 12) % 90
            st = "light" if cyc < 40 else "deep" if cyc < 65 else "rem"
        presence = 0 if 300 <= m < 305 else 1
        hr = 62 - 8 * min(1.0, m / 200.0) + rnd.uniform(-1, 1) + (6 if st == "awake" else 0)
        hrv = 45 + rnd.uniform(-5, 5) + (8 if st == "deep" else 0)
        rows.append((t.isoformat(), nd, st, 0.8, hr, hrv, 14.0 + rnd.uniform(-0.3, 0.3), 0.1,
                     presence, 80.0 + rnd.uniform(-0.5, 0.5), 68.0, -10, "maintenance",
                     1 if st == "awake" and m >= 12 else 0, t.isoformat()))
    conn.executemany(
        "INSERT INTO raw_samples (ts, night_date, stage, stage_confidence, heart_rate, hrv, "
        "respiratory_rate, movement, presence, bed_temp_f, room_temp_f, commanded_level, "
        "controller_state, wake_event, sample_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    at = (t0 + timedelta(minutes=180)).isoformat()
    conn.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES "
                 "(?,?,?,?,?,?)", (at, "sleep", "info", "awakening", "awakening (too_cold)",
                                   json.dumps({"at": at, "cause": "too_cold", "bed_f": 78.0})))
    conn.execute("INSERT INTO interventions (ts, night_date, controller_state, action, "
                 "magnitude_f, reason, held, reverted) VALUES (?,?,?,?,?,?,?,?)",
                 ((t0 + timedelta(minutes=183)).isoformat(), nd, "wake_recovery", "warmer",
                  1.0, "cold wake", 0, 0))
    segs, cur = [], t0
    for m, st in ((12, "awake"), (168, "core"), (3, "awake"), (117, "deep"), (5, "awake"),
                  (175, "rem")):
        a = cur.astimezone(timezone.utc)
        cur = cur + timedelta(minutes=m)
        segs.append((a.isoformat(), cur.astimezone(timezone.utc).isoformat(), st, "Apple Watch",
                     "synthetic"))
    conn.executemany("INSERT OR IGNORE INTO health_sleep (start, end, stage, source, received) "
                     "VALUES (?,?,?,?,?)", segs)


def _eight_night(conn, nd: str) -> None:
    from sleepctl.learning.wearable_consensus import store_eight_nights
    d = date.fromisoformat(nd)
    start = datetime(d.year, d.month, d.day, 23, 30).astimezone(timezone.utc)

    def series(v):
        return [[(start + timedelta(minutes=5 * k)).isoformat().replace("+00:00", "Z"),
                 v + (k % 3)] for k in range(90)]
    sess = {"ts": start.isoformat().replace("+00:00", "Z"),
            "stages": [{"stage": "awake", "duration": 900}, {"stage": "light", "duration": 7200},
                       {"stage": "deep", "duration": 3600}, {"stage": "awake", "duration": 300},
                       {"stage": "rem", "duration": 5400}, {"stage": "light", "duration": 7200},
                       {"stage": "out", "duration": 600}],
            "timeseries": {"heartRate": series(55), "rmssd": series(48),
                           "respiratoryRate": series(14), "tempBedC": series(27),
                           "tempRoomC": series(20)}}
    store_eight_nights(conn, [{"day": (d + timedelta(days=1)).isoformat(), "sessions": [sess]}])


def seed(db_path: str, nights: int = 60) -> dict:
    from sleepctl.biomarkers import engine as bio_engine
    from sleepctl.biomarkers import synthetic as bio
    from sleepctl.insight import synthetic as insight
    from sleepctl.storage import schema

    conn = schema.connect(db_path)
    try:
        today = date.today()
        insight.fill(conn, today, nights=nights, seed=7)
        # the readings the biomarkers use, for the last 30 nights (INSERT OR REPLACE: no clash)
        bio.populate(conn, today - timedelta(days=1), nights=min(30, nights), seed=7)
        # The fake box seeds its own minute-by-minute night (fake_box._seed_timeline) the evening
        # before and files it under yesterday. Left in, yesterday held two nights: the Data
        # tab's verdict read "15 h 24 min asleep". The nights below replace it.
        y = (today - timedelta(days=1)).isoformat()
        conn.execute("DELETE FROM raw_samples WHERE night_date = ?", (y,))
        conn.execute("DELETE FROM interventions WHERE night_date = ?", (y,))
        conn.execute("DELETE FROM events WHERE code = 'awakening' AND ts < ?", (y + "T12:00:00",))
        for k in range(1, 11):
            _controller_night(conn, (today - timedelta(days=k)).isoformat(), seed=k)
        for k in range(nights + 1, nights + 6):
            _eight_night(conn, (today - timedelta(days=k)).isoformat())
        conn.commit()
        rep = bio_engine.run(conn, budget_s=120)
        return {"nights": nights, "biomarker_values": rep["values_written"]}
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("db")
    ap.add_argument("--nights", type=int, default=60)
    a = ap.parse_args()
    print(json.dumps(seed(a.db, a.nights)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
