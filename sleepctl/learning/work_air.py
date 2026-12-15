"""Air and temperature where you work: HomeKit sensors in rooms other than the bedroom.

The iPhone app sends a chosen work room's readings to the same ``POST /room/climate`` with a
``room`` field (the bedroom keeps the existing path, ``learning.room_climate``, whose
temperature becomes the bed's room reading -- a work room's must never do that, so its readings
live in their own table here).

* CO2: decision-making scores fell measurably at 1000 ppm and more at 2500 ppm (Satish et al.
  2012, Environ Health Perspect 120:1671); cognitive scores were ~15% lower at ~945 ppm than at
  ~550 ppm (Allen et al. 2016, EHP 124:805). Above ``STUFFY_PPM`` the app prompts "open a
  window", rate-limited (``PROMPT_EVERY_MIN`` apart, ``PROMPTS_PER_DAY`` a day, daytime only).
* Temperature: office performance peaks around 21-22 °C / 70-72 °F (Seppänen et al. 2006,
  Indoor Air); ASHRAE 55's comfort band is roughly 68-77 °F with clothing for the season.
* Humidity: 30-60 % RH (below dries eyes and airways, above feels muggy).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

GOOD_PPM = 800.0
STUFFY_PPM = 1000.0
HIGH_PPM = 1400.0
COMFORT_F = (68.0, 77.0)
BEST_F = (70.0, 73.0)
RH = (30.0, 60.0)
PROMPT_EVERY_MIN = 90
PROMPTS_PER_DAY = 4
DAY_HOURS = (8, 20)          # prompts only in the working day, local time
MAX_AGE_MIN = 60.0

DDL = """CREATE TABLE IF NOT EXISTS room_air (
    ts TEXT NOT NULL,            -- UTC ISO
    room TEXT NOT NULL,
    temp_f REAL, humidity REAL, co2_ppm REAL, source TEXT,
    PRIMARY KEY (ts, room));
CREATE TABLE IF NOT EXISTS room_air_prompts (
    ts TEXT NOT NULL,            -- local naive ISO (the user's day)
    room TEXT, kind TEXT, ppm REAL)"""

BEDROOM_NAMES = {"", "bedroom", "bed"}


def is_bedroom(room: Optional[str]) -> bool:
    return room is None or str(room).strip().lower() in BEDROOM_NAMES


def ensure_schema(conn) -> None:
    conn.executescript(DDL)


def record(conn, room: str, temp_f: Optional[float], humidity: Optional[float],
           co2_ppm: Optional[float] = None, source: str = "homekit",
           now: Optional[datetime] = None) -> None:
    if temp_f is None and humidity is None and co2_ppm is None:
        raise ValueError("nothing to record")
    ensure_schema(conn)
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    conn.execute("INSERT OR REPLACE INTO room_air (ts, room, temp_f, humidity, co2_ppm, source) "
                 "VALUES (?,?,?,?,?,?)",
                 (ts, str(room).strip()[:40], temp_f, humidity, co2_ppm, str(source)[:20]))
    conn.commit()


def latest(conn, room: Optional[str] = None, max_age_min: float = MAX_AGE_MIN,
           now: Optional[datetime] = None) -> Optional[dict]:
    """The newest reading (of ``room``, or of any non-bedroom room), or None when stale."""
    try:
        ensure_schema(conn)
        if room:
            r = conn.execute("SELECT ts, room, temp_f, humidity, co2_ppm FROM room_air "
                             "WHERE room=? ORDER BY ts DESC LIMIT 1", (room,)).fetchone()
        else:
            r = conn.execute("SELECT ts, room, temp_f, humidity, co2_ppm FROM room_air "
                             "ORDER BY ts DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    if r is None:
        return None
    age = ((now or datetime.now(timezone.utc)) - datetime.fromisoformat(r[0])).total_seconds() / 60
    if age > max_age_min or age < -5:
        return None
    return {"room": r[1], "temp_f": r[2], "humidity": r[3], "co2_ppm": r[4],
            "age_min": round(max(0.0, age), 1)}


def co2_level(ppm: Optional[float]) -> Optional[str]:
    if ppm is None:
        return None
    return ("good" if ppm < GOOD_PPM else "ok" if ppm < STUFFY_PPM
            else "stuffy" if ppm < HIGH_PPM else "high")


def temp_level(f: Optional[float]) -> Optional[str]:
    if f is None:
        return None
    lo, hi = COMFORT_F
    return ("cold" if f < lo - 3 else "cool" if f < lo else "comfortable" if f <= hi
            else "warm" if f <= hi + 3 else "hot")


def humidity_level(rh: Optional[float]) -> Optional[str]:
    if rh is None:
        return None
    return "dry" if rh < RH[0] else "humid" if rh > RH[1] else "comfortable"


def assess(reading: Optional[dict]) -> dict:
    """Levels and one line of advice per thing that is off."""
    if not reading:
        return {"available": False, "advice": [],
                "text": "No recent reading from your work room. Pick it in Settings."}
    ppm, f, rh = reading.get("co2_ppm"), reading.get("temp_f"), reading.get("humidity")
    c, t, h = co2_level(ppm), temp_level(f), humidity_level(rh)
    advice = []
    if c in ("stuffy", "high"):
        advice.append(f"CO2 is {ppm:.0f} ppm: open a window or step out for 5 minutes; "
                      f"thinking gets slower above ~1000.")
    if t in ("cold", "cool"):
        advice.append(f"It's {f:.0f} °F: warm the room or add a layer; focus is best around "
                      f"70-73 °F.")
    elif t in ("warm", "hot"):
        advice.append(f"It's {f:.0f} °F: a little cooler (70-73 °F) is best for focus.")
    if h == "dry":
        advice.append(f"Humidity is {rh:.0f}%: dry air; a humidifier helps eyes and throat.")
    elif h == "humid":
        advice.append(f"Humidity is {rh:.0f}%: muggy; ventilate or run a dehumidifier.")
    return {"available": True, "co2": c, "temp": t, "humidity": h, "advice": advice,
            "text": advice[0] if advice else "The air where you work is fine."}


def _prompts_since(conn, since: datetime) -> list:
    ensure_schema(conn)
    return [datetime.fromisoformat(r[0]) for r in conn.execute(
        "SELECT ts FROM room_air_prompts WHERE ts >= ? ORDER BY ts",
        (since.isoformat(timespec="seconds"),)).fetchall()]


def prompt_due(conn, reading: Optional[dict], now: datetime, *,
               session_running: bool = False) -> Optional[dict]:
    """The "open a window" prompt, if due now (``now``: local naive). Not recorded: see claim."""
    if not reading or session_running:
        return None
    ppm = reading.get("co2_ppm")
    if ppm is None or ppm < STUFFY_PPM:
        return None
    if not (DAY_HOURS[0] <= now.hour < DAY_HOURS[1]):
        return None
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    sent = _prompts_since(conn, day0)
    if len(sent) >= PROMPTS_PER_DAY:
        return None
    if sent and now - sent[-1] < timedelta(minutes=PROMPT_EVERY_MIN):
        return None
    return {"kind": "co2", "ppm": round(ppm), "title": "Open a window?",
            "body": f"CO2 is {ppm:.0f} ppm where you work. Fresh air for 5 minutes clears your "
                    f"head; focus drops above ~1000 ppm."}


def claim(conn, prompt: dict, now: datetime, room: Optional[str] = None) -> None:
    """Remember that a prompt went out (the rate limit counts it)."""
    ensure_schema(conn)
    conn.execute("INSERT INTO room_air_prompts (ts, room, kind, ppm) VALUES (?,?,?,?)",
                 (now.isoformat(timespec="seconds"), room, prompt.get("kind"), prompt.get("ppm")))
    conn.commit()


__all__ = ["record", "latest", "assess", "prompt_due", "claim", "is_bedroom",
           "STUFFY_PPM", "PROMPTS_PER_DAY", "PROMPT_EVERY_MIN"]
