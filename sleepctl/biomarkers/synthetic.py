"""A fully SYNTHETIC set of nights for the biomarker tests (engine and API). No real data.

``populate(conn, last_night, nights)`` writes, for each night: Apple sleep stages 23:00-07:00
local, Apple heart rate every 5 min round the clock (a 24-h rhythm, lower asleep, a nadir at
03:00), breathing rate, SpO2, wrist temperature, resting heart rate, hourly steps, daylight,
night noise and walking speed; and for the LAST night only, a 2-hour run of beat intervals
(01:00-03:00, deep then REM, modulated at the 0.25 Hz breathing frequency) plus a matching wrist
breathing waveform (01:00-01:40). The last night breathes faster and runs warmer, so its status
reads "high" against the earlier nights.
"""

from __future__ import annotations

import json
import math
import random
from datetime import date, datetime, time as dtime, timedelta, timezone

DASHBOARD_TABLES = """
CREATE TABLE IF NOT EXISTS apple_health (ts TEXT NOT NULL, metric TEXT NOT NULL, value REAL,
    extra TEXT, received TEXT NOT NULL, PRIMARY KEY (ts, metric));
CREATE TABLE IF NOT EXISTS health_sleep (start TEXT NOT NULL, end TEXT NOT NULL,
    stage TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', received TEXT NOT NULL,
    PRIMARY KEY (start, end, stage, source));
CREATE TABLE IF NOT EXISTS rr_intervals (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
    rr_ms TEXT NOT NULL, n INTEGER, source TEXT);
CREATE TABLE IF NOT EXISTS sensor_samples (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
    hr REAL, hrv REAL, movement REAL, source TEXT, fs REAL, n_samples INTEGER, hr_frozen INTEGER,
    not_worn INTEGER, quality_reason TEXT, respiratory_rate REAL, breath_regularity REAL);
CREATE TABLE IF NOT EXISTS actigraphy (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
    pim REAL, zcm INTEGER, mad REAL, std REAL, pmax REAL, n INTEGER, fs REAL, source TEXT);
"""


def _u(dt: datetime) -> str:
    return datetime.fromtimestamp(dt.timestamp(), timezone.utc).isoformat(timespec="seconds")


def _ah(conn, dt: datetime, metric: str, value: float, units: str = "") -> None:
    extra = json.dumps({"units": units} if units else {})
    conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
                 "VALUES (?,?,?,?,?)", (_u(dt), metric, float(value), extra, "synthetic"))


def _hr_at(dt: datetime, asleep: bool) -> float:
    h = dt.hour + dt.minute / 60.0
    if asleep:
        return 48.0 if 3.0 <= h < 3.5 else 55.0
    return 70.0 + 8.0 * math.cos(2 * math.pi * (h - 15.0) / 24.0)


def populate(conn, last_night: date, nights: int = 14, beats_last: bool = True,
             seed: int = 0) -> None:
    conn.executescript(DASHBOARD_TABLES)
    rng = random.Random(seed)
    first = last_night - timedelta(days=nights - 1)
    for k in range(nights):
        nd = first + timedelta(days=k)
        last = nd == last_night
        on = datetime.combine(nd, dtime(23, 0))
        stages = [(0, 2, "Core"), (2, 3, "Deep"), (3, 4, "REM"), (4, 6, "Core"), (6, 7, "Deep"),
                  (7, 8, "REM")]
        for a, b, st in stages:
            conn.execute("INSERT OR REPLACE INTO health_sleep (start, end, stage, source, received) "
                         "VALUES (?,?,?,?,?)", (_u(on + timedelta(hours=a)),
                                                _u(on + timedelta(hours=b)), st.lower(),
                                                "Apple Watch", "synthetic"))
        off = on + timedelta(hours=8)
        # heart rate every 5 min from noon on the night's date to noon next day
        t = datetime.combine(nd, dtime(0 if k == 0 else 12, 0))
        end = datetime.combine(nd + timedelta(days=1), dtime(12, 0))
        while t < end:
            _ah(conn, t, "heart_rate", _hr_at(t, on <= t < off) + rng.uniform(-0.5, 0.5))
            t += timedelta(minutes=5)
        for i in range(8):
            ts = on + timedelta(minutes=30 + 55 * i)
            _ah(conn, ts, "respiratory_rate", (17.0 if last else 14.0) + rng.uniform(-0.1, 0.1))
        for i, v in enumerate((96.0, 95.0, 89.0, 97.0, 94.0)):
            _ah(conn, on + timedelta(minutes=45 + 80 * i), "blood_oxygen_saturation", v)
            _ah(conn, on + timedelta(minutes=50 + 80 * i), "environmental_audio_exposure", 35.0)
        _ah(conn, off + timedelta(minutes=5), "apple_sleeping_wrist_temperature",
            35.3 if last else 34.5 + rng.uniform(-0.02, 0.02))
        _ah(conn, off + timedelta(minutes=10), "breathing_disturbances", 3.0)
        day = nd + timedelta(days=1)
        _ah(conn, datetime.combine(day, dtime(9, 0)), "resting_heart_rate",
            55.0 + rng.uniform(-0.5, 0.5))
        _ah(conn, datetime.combine(day, dtime(12, 0)), "walking_speed", 4.68, "km/hr")
        _ah(conn, datetime.combine(day, dtime(13, 0)), "time_in_daylight", 60.0, "min")
        for h in range(24):
            _ah(conn, datetime.combine(day, dtime(h, 0)), "steps_hourly",
                0.0 if (h >= 23 or h < 7) else 500.0)
        if k == 0:     # the evening before the first night has steps too
            for h in range(24):
                _ah(conn, datetime.combine(nd, dtime(h, 0)), "steps_hourly",
                    0.0 if (h >= 23 or h < 7) else 500.0)
        if last and beats_last:
            _beats_and_breath(conn, datetime.combine(day, dtime(1, 0)), rng)
    conn.commit()


def _beats_and_breath(conn, start: datetime, rng: random.Random) -> None:
    t0 = start.timestamp()
    t = t0
    batch = []
    while t < t0 + 7200.0:
        amp = 40.0 if t < t0 + 3600.0 else 15.0          # deep, then REM
        rr = 1000.0 + amp * math.sin(2 * math.pi * 0.25 * (t - t0)) + rng.gauss(0, 3.0)
        t += rr / 1000.0
        batch.append(round(rr, 1))
        if len(batch) == 120:
            conn.execute("INSERT INTO rr_intervals (ts, rr_ms, n, source) VALUES (?,?,?,?)",
                         (datetime.fromtimestamp(t, timezone.utc).isoformat(), json.dumps(batch),
                          len(batch), "watch_bcg"))
            batch = []
    from sleepctl.learning import biosignals
    biosignals.ensure_schema(conn)
    fs = 5.0
    for c in range(4):                                     # 4 x 600 s chunks
        c0 = t0 + 600.0 * c
        vals = []
        for i in range(int(600 * fs)):
            s = c0 + i / fs - t0
            b = 0.004 * math.sin(2 * math.pi * 0.25 * s)
            vals += [round(0.1 + b, 5), round(-0.98 + 0.5 * b, 5),
                     round(0.05 + rng.gauss(0, 0.0003), 5)]
        conn.execute("INSERT OR REPLACE INTO signal_chunks (t0, kind, source, rate_hz, channels, n, "
                     "data, meta, received) VALUES (?,?,?,?,?,?,?,?,?)",
                     (c0, "wrist_acc_lf", "watch", fs, 3, len(vals), json.dumps(vals), "{}",
                      "synthetic"))


__all__ = ["populate", "DASHBOARD_TABLES"]
