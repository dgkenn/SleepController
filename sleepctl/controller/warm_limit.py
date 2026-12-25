"""The "never warmer than" limit for Auto (docs/BED_CONTROL.md).

One setting, ``auto_max_f`` (water °F, PUT /settings; default 78, 0 = off). In Auto nothing is
sent to the bed above it. What you set by hand is never limited.
"""
from __future__ import annotations

import json
import math

from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit

KEY = "auto_max_f"
DEFAULT_F = 78.0
MIN_F, MAX_F = 65.0, 95.0


def valid(value) -> bool:
    """0 (off) or 65-95 °F."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return False
    return value == 0 or MIN_F <= value <= MAX_F


def read(conn) -> float:
    """The stored limit in °F, 0 when switched off. Missing or unreadable means the default:
    a bad row must never switch the limit off."""
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (KEY,)).fetchone()
        if row and row[0] not in (None, ""):
            value = json.loads(row[0])
            if valid(value):
                return float(value)
    except Exception:
        pass
    return DEFAULT_F


def cap_level(max_f: float) -> int:
    """The warmest device level that is not above ``max_f`` (levels are whole numbers, so the
    nearest one can be a shade warmer)."""
    level = fahrenheit_to_level(max_f)
    while level > -100 and level_to_fahrenheit(level) > max_f + 1e-9:
        level -= 1
    return level
