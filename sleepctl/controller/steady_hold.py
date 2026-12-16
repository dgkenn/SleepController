"""Steady hold: when YOU set the bed to a level, keep the bed SURFACE where that level put it.

The owner (2026-12-16): "when a bed is set to a certain temperature level it doesn't sense
deviations from that temperature and correct them. It should hold a steady temperature when set
to one level." On 12-14 the level sat at 0-2 for hours while the measured surface wandered
between about 84.5 and 87.7 F: the water was steady, the surface (body, duvet, room) was not.

This is the one place the measured bed surface closes a loop LIVE (``surface_hold_live``,
default True), and only around a level the owner chose -- Manual mode, or a change of theirs
being held in Auto (``_user_override``). Auto's own steering keeps the surface loop in shadow
(``controller.surface_loop``, ``surface_loop_live`` False).

* **Reference = what you felt and accepted**, not a re-reading of your number: after each owner
  change the loop waits for the surface to settle AT that level (samples dated at least
  ``SETTLE_AFTER_MIN`` after the change whose last ``SETTLE_SAMPLES`` agree within
  ``SETTLE_SPAN_F`` over ``SETTLE_SPAN_MIN``; or, as a timeout, the newest sample once one is
  dated ``SETTLE_TIMEOUT_MIN`` after it) and takes that surface as the reference. No correction
  before.
* **Correct the drift**, slowly: outside ``BAND_F`` of the reference, a new correction target of
  ``KP_WARM`` (warmer) / ``KP_COOL`` (cooler: half) levels per F of error, walked one level per
  ``STEP_EVERY_MIN``; total authority ``+AUTH_WARM`` / ``-AUTH_COOL`` levels around your level
  (anti-windup: the target is clamped to it). The Pod's surface reading arrives 35-70 min late,
  so only samples dated ``DEAD_MIN`` after the last step decide a new target (a correction is
  never stacked on a measurement that cannot yet show the last one).
* **Cold-sensitive**: warming uses the full authority; cooling half of it, and only when the
  surface is above reference + ``BAND_F`` -- it never aims below reference - ``BAND_F``.
* **Occupancy**: an empty bed or unknown presence holds your level exactly (no correction). When
  a body gets in again the reference is re-captured after ``PRESENCE_SETTLE_MIN``.
* **Sensor sanity**: an implausible or stale (``STALE_MIN``) reading holds your level exactly.
* **Your tap always wins**: a new owner setting resets everything at once.

Pure: the daemon feeds it every tick and writes ``level`` when it differs from what is on the bed.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

BAND_F = 0.5
SETTLE_AFTER_MIN = 10.0
SETTLE_TIMEOUT_MIN = 20.0
SETTLE_SAMPLES = 3
SETTLE_SPAN_F = 0.4
SETTLE_SPAN_MIN = 5.0
PRESENCE_SETTLE_MIN = 15.0
STALE_MIN = 100.0              # the Pod's surface reading is normally 35-70 min old
KP_WARM = 4.0                  # levels per F of surface below the reference
KP_COOL = 2.0                  # half, for a cold-sensitive sleeper
AUTH_WARM = 15                 # levels (about 4 F of water near the middle of the dial)
AUTH_COOL = 7
STEP_EVERY_MIN = 3.0
DEAD_MIN = 10.0
SURFACE_RANGE_F = (50.0, 115.0)
KV_NIGHTS = "steady_hold_nights"
KEEP_NIGHTS = 120


def _f(v) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


class SteadyHold:
    def __init__(self) -> None:
        self.key = None
        self.night: Optional[str] = None
        self.stats = self._new_stats()
        self._reset(None, None, None)

    @staticmethod
    def _new_stats() -> dict:
        return {"held_min": 0.0, "within_05_min": 0.0, "within_1_min": 0.0, "max_dev_f": 0.0,
                "corrections": 0, "warmer_steps": 0, "cooler_steps": 0, "references": 0}

    def _reset(self, key, owner_level, at) -> None:
        self.key = key
        self.owner_level = owner_level
        self.change_at: Optional[datetime] = at
        self.reference_f: Optional[float] = None
        self.correction = 0
        self.pending = 0
        self.last_step_at: Optional[datetime] = None
        self.last_seen: Optional[datetime] = None
        self._settle: List[Tuple[datetime, float]] = []
        self._anchor: Optional[datetime] = at
        self._settle_min = SETTLE_AFTER_MIN
        self._occupied: Optional[bool] = None
        self._last_tick: Optional[datetime] = None

    def _level(self) -> Optional[int]:
        if self.owner_level is None:
            return None
        return max(-100, min(100, int(self.owner_level) + int(self.correction)))

    def _zero(self) -> None:
        self.correction = 0
        self.pending = 0

    def tick(self, now: datetime, key, owner_level: Optional[int], occupied: Optional[bool],
             surface: Optional[Tuple[float, datetime, str]] = None,
             night: Optional[str] = None) -> dict:
        """One tick. ``now`` and the surface sample time in one (UTC) clock. Returns the level
        to hold (``level``: your level + the correction), what it is doing and why, and the
        step taken this tick (``step``: -1, 0, +1)."""
        events: List[str] = []
        if night != self.night:
            self.night = night
            self.stats = self._new_stats()
        if owner_level is None:
            if self.key is not None:
                self._reset(None, None, None)
            return {"status": "no owner setting", "level": None, "correcting": False, "step": 0}
        if key != self.key:
            self._reset(key, int(owner_level), now)
            events.append("new owner setting: reference re-captured once the bed settles")
        dt_min = 0.0
        if self._last_tick is not None:
            dt_min = max(0.0, min(5.0, (now - self._last_tick).total_seconds() / 60.0))
        self._last_tick = now
        base = {"owner_level": self.owner_level, "reference_f": self.reference_f,
                "correction_levels": self.correction, "events": events}

        # occupancy: an empty bed or unknown presence holds your level exactly
        if occupied is not True:
            self._zero()
            self._occupied = occupied
            return {**base, "status": "bed empty" if occupied is False else "presence unknown",
                    "level": self._level(), "correction_levels": 0, "correcting": False,
                    "step": 0}
        if self._occupied is not True:
            if self._occupied is not None or self.reference_f is not None:
                # a body got (back) in: the sensor reads differently with one -- re-capture
                self.reference_f = None
                self._settle = []
                self._anchor = now
                self._settle_min = PRESENCE_SETTLE_MIN
                events.append("presence changed: reference re-captured after a settle period")
            self._occupied = True

        # sensor sanity
        sf = sat = None
        if surface is not None:
            sf, sat = _f(surface[0]), surface[1]
        age = None
        if sf is not None and sat is not None:
            try:
                age = (now - sat).total_seconds() / 60.0
            except TypeError:
                age = None
        if (sf is None or age is None or age > STALE_MIN or age < -5.0
                or not (SURFACE_RANGE_F[0] <= sf <= SURFACE_RANGE_F[1])):
            self._zero()
            return {**base, "status": "no fresh surface reading: holding your level",
                    "level": self._level(), "correction_levels": 0, "correcting": False,
                    "step": 0, "measured_f": sf, "surface_age_min": age}
        new = self.last_seen is None or sat > self.last_seen
        if new:
            self.last_seen = sat

        # settling: no correction until the surface has settled at your level
        if self.reference_f is None:
            self._zero()
            anchor = self._anchor or self.change_at or now
            if new and sat >= anchor + timedelta(minutes=self._settle_min):
                self._settle.append((sat, sf))
            last = self._settle[-SETTLE_SAMPLES:]
            settled = (len(last) >= SETTLE_SAMPLES
                       and (last[-1][0] - last[0][0]) >= timedelta(minutes=SETTLE_SPAN_MIN)
                       and max(v for _, v in last) - min(v for _, v in last) <= SETTLE_SPAN_F)
            timed_out = bool(self._settle) and self._settle[-1][0] >= anchor + timedelta(
                minutes=max(SETTLE_TIMEOUT_MIN, self._settle_min))
            if settled or timed_out:
                # settled: the mean of the agreeing samples; timed out: the newest (the bed may
                # still have been moving through the older ones)
                self.reference_f = round(sum(v for _, v in last) / len(last) if settled
                                         else last[-1][1], 2)
                self.stats["references"] += 1
                events.append(f"reference {self.reference_f:.1f}F captured "
                              f"({'settled' if settled else 'settle timeout'})")
            return {**base, "status": "settling" if self.reference_f is None else "holding",
                    "reference_f": self.reference_f, "level": self._level(),
                    "correction_levels": 0, "correcting": False, "step": 0, "measured_f": sf,
                    "surface_age_min": round(age, 0)}

        # holding: the error against what you accepted
        err = self.reference_f - sf
        st = self.stats
        st["held_min"] += dt_min
        if abs(err) <= BAND_F:
            st["within_05_min"] += dt_min
        if abs(err) <= 1.0:
            st["within_1_min"] += dt_min
        st["max_dev_f"] = round(max(st["max_dev_f"], abs(err)), 2)
        if new and (self.last_step_at is None
                    or sat >= self.last_step_at + timedelta(minutes=DEAD_MIN)):
            if abs(err) <= BAND_F:
                self.pending = self.correction                   # in band: stop where we are
            elif err > 0:
                delta = max(1, int(round(KP_WARM * err)))
                self.pending = min(AUTH_WARM, self.correction + delta)
            else:
                # cooler: half gain, half authority, never aiming below reference - band
                room = (sf - (self.reference_f - BAND_F)) * KP_COOL
                delta = max(1, min(int(round(KP_COOL * -err)), int(math.floor(room))))
                self.pending = max(-AUTH_COOL, self.correction - delta)
        step = 0
        if self.pending != self.correction and (
                self.last_step_at is None
                or now - self.last_step_at >= timedelta(minutes=STEP_EVERY_MIN)):
            step = 1 if self.pending > self.correction else -1
            self.correction += step
            self.last_step_at = now
            st["corrections"] += 1
            st["warmer_steps" if step > 0 else "cooler_steps"] += 1
        return {**base, "status": "holding", "reference_f": self.reference_f,
                "measured_f": round(sf, 2), "error_f": round(err, 2),
                "surface_age_min": round(age, 0), "level": self._level(),
                "correction_levels": self.correction, "target_correction": self.pending,
                "correcting": self.pending != self.correction or self.correction != 0,
                "step": step}

    # -- per-night summary ----------------------------------------------------------------
    def summary(self) -> dict:
        st = self.stats
        held = st["held_min"]
        return {"held_min": round(held, 1),
                "pct_within_05": round(100.0 * st["within_05_min"] / held, 1) if held else None,
                "pct_within_1": round(100.0 * st["within_1_min"] / held, 1) if held else None,
                "within_05_min": round(st["within_05_min"], 1),
                "within_1_min": round(st["within_1_min"], 1),
                "max_dev_f": st["max_dev_f"] if held else None,
                "corrections": st["corrections"], "warmer_steps": st["warmer_steps"],
                "cooler_steps": st["cooler_steps"], "references": st["references"]}

    def save(self, conn) -> None:
        if not self.night:
            return
        try:
            row = conn.execute("SELECT value FROM settings_kv WHERE key = ?",
                               (KV_NIGHTS,)).fetchone()
            rec = json.loads(row[0]) if row and row[0] else {}
            rec[self.night] = self.summary()
            conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                         "DO UPDATE SET value = excluded.value",
                         (KV_NIGHTS, json.dumps(dict(sorted(rec.items())[-KEEP_NIGHTS:]))))
            conn.commit()
        except Exception:
            pass


def nights(conn) -> Dict[str, dict]:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_NIGHTS,)).fetchone()
        rec = json.loads(row[0]) if row and row[0] else {}
        return {str(k): v for k, v in rec.items() if isinstance(v, dict)}
    except Exception:
        return {}


def aggregate(conn) -> dict:
    """Across nights, for the public snapshot: time held and how steady, no temperatures."""
    ns = [v for v in nights(conn).values() if float(v.get("held_min") or 0) > 0]
    held = sum(float(v["held_min"]) for v in ns)
    w05 = sum(float(v.get("within_05_min") or 0) for v in ns)
    w1 = sum(float(v.get("within_1_min") or 0) for v in ns)
    return {"nights": len(ns), "held_min": round(held, 1),
            "pct_within_05": round(100.0 * w05 / held, 1) if held else None,
            "pct_within_1": round(100.0 * w1 / held, 1) if held else None,
            "max_dev_f": max((float(v.get("max_dev_f") or 0) for v in ns), default=None),
            "corrections": sum(int(v.get("corrections") or 0) for v in ns)}


__all__ = ["SteadyHold", "aggregate", "nights", "KV_NIGHTS"]
