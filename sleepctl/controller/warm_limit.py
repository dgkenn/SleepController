"""The "never warmer than" limit for Auto (docs/BED_CONTROL.md).

One setting, ``auto_max_f`` (water °F, PUT /settings; default 78, 0 = off). In Auto nothing is
sent to the bed above it. What you set by hand is never limited.

Toward morning a second, higher one applies (``auto_morning_max_f``, default 88; 0 = the same as
the night's): from :data:`MORNING_FROM` to noon, with a night running. The owner warms the bed to
85-94 F between 4 and 8 AM, which the night's 78 made impossible to learn (approved 2026-12-31).
"""
from __future__ import annotations

import json
import math

from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit

KEY = "auto_max_f"
DEFAULT_F = 78.0
MIN_F, MAX_F = 65.0, 95.0
MORNING_KEY = "auto_morning_max_f"
MORNING_DEFAULT_F = 88.0
MORNING_FROM, MORNING_TO = 3.5, 12.0        # clock hours
RISE_MIN_PER_F = 3.0


def valid(value) -> bool:
    """0 (off) or 65-95 °F."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return False
    return value == 0 or MIN_F <= value <= MAX_F


def _stored(conn, key: str, default: float) -> float:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
        if row and row[0] not in (None, ""):
            value = json.loads(row[0])
            if valid(value):
                return float(value)
    except Exception:
        pass
    return default


def read(conn) -> float:
    """The stored limit in °F, 0 when switched off. Missing or unreadable means the default:
    a bad row must never switch the limit off."""
    return _stored(conn, KEY, DEFAULT_F)


def read_morning(conn) -> float:
    """The limit toward morning in °F, never below the night's; 0 when the limit is off."""
    night = read(conn)
    return max(night, _stored(conn, MORNING_KEY, MORNING_DEFAULT_F)) if night else 0.0


def is_morning(now) -> bool:
    return MORNING_FROM <= now.hour + now.minute / 60.0 < MORNING_TO


def rising(night_f: float, morning_f: float, now) -> float:
    """The limit at a moment of the morning. It rises by a degree every
    :data:`RISE_MIN_PER_F` minutes: as one step, a bed held at the night's limit jumped 6 F at
    03:30 under a sleeper."""
    if not night_f or not is_morning(now):
        return night_f
    minutes = (now.hour + now.minute / 60.0 - MORNING_FROM) * 60.0
    return max(night_f, min(morning_f, night_f + minutes / RISE_MIN_PER_F))


def in_force(conn, now, session: bool = True) -> float:
    """The limit that applies at ``now`` (``session``: a night is running)."""
    return rising(read(conn), read_morning(conn), now) if session else read(conn)


def cap_level(max_f: float) -> int:
    """The warmest device level that is not above ``max_f`` (levels are whole numbers, so the
    nearest one can be a shade warmer)."""
    level = fahrenheit_to_level(max_f)
    while level > -100 and level_to_fahrenheit(level) > max_f + 1e-9:
        level -= 1
    return level
