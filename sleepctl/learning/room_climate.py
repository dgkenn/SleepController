"""The bedroom's air from the home's own thermostat / sensors (HomeKit, via the iPhone app):
temperature, humidity and CO2.

* The temperature is a real room sensor: the daemon prefers it to the Pod's (``_room_now``),
  so the room-aware comfort learner (learning.room_comfort) steers on the actual room.
* Humidity is new: it feeds the disruptor analysis (humid and dry nights) and, with the
  temperature, a published model of how a sleeper under a duvet FEELS in that room
  (Yan et al. 2022 two-node sleep model, pythermalcomfort, MIT; run in the sidecar
  environment, ml.oss_sidecar): thermal sensation -3 (cold) .. +3 (hot), and skin temperature.
  The model has no heated/cooled mattress, so it describes the room, not the bed: it is
  reported and learned from, not used to set the water temperature.
* CO2 (a HomeKit air-quality sensor): a closed bedroom with two people passes 1000-1500 ppm by
  morning, and sleep is measurably worse above ~1000 ppm (Strøm-Tejsen 2016; Xiong 2020). It
  feeds the disruptor analysis (stale-air nights), the evening "open a window" nudge
  (app.nudges) and the weekly review.
"""

from __future__ import annotations

import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from typing import Optional

MAX_AGE_MIN = 30.0
HUMID_RH = 60.0
DRY_RH = 30.0
#: Night-average CO2 at or above this is a stale-air night.
STUFFY_PPM = 1000.0
#: The evening nudge fires at or above this.
ALERT_PPM = 1200.0

DDL = """CREATE TABLE IF NOT EXISTS room_climate (
    ts TEXT NOT NULL,            -- UTC ISO
    temp_f REAL, humidity REAL, source TEXT NOT NULL,
    PRIMARY KEY (ts, source))"""


def ensure_schema(conn) -> None:
    conn.execute(DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(room_climate)").fetchall()}
    if "co2_ppm" not in cols:
        conn.execute("ALTER TABLE room_climate ADD COLUMN co2_ppm REAL")


def record(conn, temp_f: Optional[float], humidity: Optional[float], source: str = "homekit",
           now: Optional[datetime] = None, co2_ppm: Optional[float] = None) -> dict:
    if temp_f is not None and not (40.0 <= float(temp_f) <= 100.0):
        raise ValueError("temperature out of range")
    if humidity is not None and not (0.0 <= float(humidity) <= 100.0):
        raise ValueError("humidity out of range")
    if co2_ppm is not None and not (250.0 <= float(co2_ppm) <= 10000.0):
        raise ValueError("CO2 out of range")
    if temp_f is None and humidity is None and co2_ppm is None:
        raise ValueError("nothing to record")
    ensure_schema(conn)
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    conn.execute("INSERT OR REPLACE INTO room_climate (ts, temp_f, humidity, source, co2_ppm) "
                 "VALUES (?,?,?,?,?)", (ts, temp_f, humidity, str(source)[:20], co2_ppm))
    conn.commit()
    return {"ok": True}


def latest(conn, max_age_min: float = MAX_AGE_MIN, now: Optional[datetime] = None) -> Optional[dict]:
    try:
        ensure_schema(conn)
        r = conn.execute("SELECT ts, temp_f, humidity, source, co2_ppm FROM room_climate "
                         "ORDER BY ts DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    if r is None:
        return None
    at = datetime.fromisoformat(r[0])
    age = ((now or datetime.now(timezone.utc)) - at).total_seconds() / 60.0
    if age > max_age_min or age < -5:
        return None
    return {"temp_f": r[1], "humidity": r[2], "source": r[3], "co2_ppm": r[4],
            "age_min": round(max(0.0, age), 1)}


def night_means(conn, days: int = 60) -> dict:
    """{night date: {"temp_f", "humidity", "co2_ppm", "co2_max"}} over 22:00-07:00 local."""
    try:
        ensure_schema(conn)
        since = (datetime.now(timezone.utc) - timedelta(days=days + 1)).isoformat()
        rows = conn.execute("SELECT ts, temp_f, humidity, co2_ppm FROM room_climate "
                            "WHERE ts >= ?", (since,)).fetchall()
    except sqlite3.Error:
        return {}
    per: dict = {}
    for ts, t, h, c in rows:
        d = datetime.fromisoformat(ts).astimezone().replace(tzinfo=None)
        if not (d.hour >= 22 or d.hour < 7):
            continue
        k = (d - timedelta(hours=12)).date().isoformat()
        e = per.setdefault(k, {"t": [], "h": [], "c": []})
        if t is not None:
            e["t"].append(float(t))
        if h is not None:
            e["h"].append(float(h))
        if c is not None:
            e["c"].append(float(c))
    return {k: {"temp_f": round(statistics.fmean(v["t"]), 1) if v["t"] else None,
                "humidity": round(statistics.fmean(v["h"]), 1) if v["h"] else None,
                "co2_ppm": round(statistics.fmean(v["c"])) if v["c"] else None,
                "co2_max": round(max(v["c"])) if v["c"] else None}
            for k, v in per.items()}


def sleep_feel(temp_f: float, humidity: float, clo: float = 0.4, quilt_cm: float = 3.0,
               sidecar=None) -> Optional[dict]:
    """How a sleeper under a duvet feels in this room (Yan 2022 via pythermalcomfort), or None
    without the sidecar. ``sensation`` -3 cold .. +3 hot; ``skin_c`` mean skin temperature."""
    if sidecar is None:
        from sleepctl.ml import oss_sidecar as sidecar
    out = sidecar.call("sleep_comfort", {"temp_c": (float(temp_f) - 32.0) / 1.8,
                                         "rh": float(humidity), "clo": clo, "quilt_cm": quilt_cm},
                       timeout=60.0)
    if not out:
        return None
    s = out.get("sensation")
    word = ("cold" if s <= -1.5 else "cool" if s <= -0.5 else "comfortable" if s < 0.5
            else "warm" if s < 1.5 else "hot") if isinstance(s, (int, float)) else None
    return {"sensation": s, "skin_c": out.get("skin_c"), "feel": word}


__all__ = ["record", "latest", "night_means", "sleep_feel", "HUMID_RH", "DRY_RH",
           "STUFFY_PPM", "ALERT_PPM"]
