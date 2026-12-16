"""How much warmer (or cooler) the bed should run when the bedroom is colder (or warmer).

A bed set for comfort in a 70 F room is too cold in a 62 F room: the head, shoulders and arms
are out in the room air and lose more heat, and the duvet traps less. The weather forecast
was the only stand-in (``precompensation``), but a house does not track the sky: on 2026-12-03
the outdoor forecast was a mild 44 F (no compensation) while the bedroom was cold enough that
the bed felt "ridiculously cold". The Pod measures the room itself (``tempRoomC``), so the bed
now follows the ROOM:

    bias_f = slope * (usual_room_f - room_f)          bounded by ``precomp_max_bias_f``

* ``usual_room_f`` is the median bedroom temperature over your recorded nights (70 F until
  there are ``MIN_NIGHTS_FOR_USUAL``). Your comfort neutral (``comfort_feedback``) was learned
  in that usual room, so the bias is zero there and the two never pull against each other.
* ``slope`` starts at ``PRIOR_SLOPE`` (0.3 F of water per F of room; a sleeper covered to the
  shoulders, Lan 2014 / Okamoto-Mizuno 2012 put the exposed-skin share around a quarter to a
  third) and is LEARNED from what you do and say: each night's comfort error in F (your hand on
  the dial during the night, and the morning "too cold / just right / too warm" answer or note)
  is regressed on that night's room temperature, with the prior worth ``PRIOR_NIGHTS`` nights.
  Nights you were cold in a cold room steepen it; nights you were cold in a warm room do not
  (that is the neutral's job).

Room readings are kept per night in ``settings_kv`` (``room_by_night``; private: never in the
health snapshot). Every term is reported so the move is inspectable.
"""

from __future__ import annotations

import json
import math
import statistics
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

KV_ROOMS = "room_by_night"
KV_LAST = "room_last_reading"
DEFAULT_USUAL_F = 70.0
MIN_NIGHTS_FOR_USUAL = 5
PRIOR_SLOPE = 0.3          # F of bed water per F of room below your usual
PRIOR_NIGHTS = 5.0         # the prior counts as this many nights...
PRIOR_SPREAD_F = 3.0       # ...each this far from your usual room
SLOPE_MIN, SLOPE_MAX = 0.0, 0.8
OVERRIDE_CLIP_F = 3.0      # one hand on the dial says at most this much
#: A Pod room reading is still the room for this long (Eight Sleep's arrive 35-70 min late).
MAX_AGE_MIN = 180.0
#: The room has to be this far from usual before the bed moves for it (sensor noise).
DEADBAND_F = 0.5
KEEP_NIGHTS = 400


def _kv_get(conn, key, default=None):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else default
    except Exception:
        return default


def _kv_set(conn, key, value) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                 "DO UPDATE SET value = excluded.value", (key, json.dumps(value)))
    conn.commit()


def _finite(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and 40.0 <= f <= 100.0 else None


# --------------------------------------------------------------------------- thermometer check
# The Pod's room sensor is in the bed system, not the room: on 2026-12-03/04 it read a steady
# 73.6-74.3 F all night while the owner's thermometer said 69 F. Readings are stored RAW and
# corrected by the median (thermometer - Pod) of the owner's thermometer checks. With 3+ checks
# that span the room's range, a Pod that barely moves while the thermometer does is declared
# not to track the room, and the room adjustment stands down.
KV_CAL = "room_calibration"
MAX_CAL_POINTS = 30


def add_calibration(conn, thermometer_f: float, pod_f: float,
                    at: Optional[datetime] = None) -> Optional[dict]:
    t, p = _finite(thermometer_f), _finite(pod_f)
    if t is None or p is None:
        return None
    pts = list(_kv_get(conn, KV_CAL, []) or [])
    pts.append({"at": (at or datetime.now()).isoformat(), "thermometer_f": round(t, 1),
                "pod_f": round(p, 1)})
    _kv_set(conn, KV_CAL, pts[-MAX_CAL_POINTS:])
    return calibration(conn)


def calibration(conn) -> dict:
    """{"offset_f": add to a Pod reading, "n": checks, "tracks": True/False/None (unknown)}."""
    pts = [p for p in (_kv_get(conn, KV_CAL, []) or [])
           if _finite(p.get("thermometer_f")) is not None and _finite(p.get("pod_f")) is not None]
    if not pts:
        return {"offset_f": 0.0, "n": 0, "tracks": None}
    diffs = [float(p["thermometer_f"]) - float(p["pod_f"]) for p in pts]
    offset = statistics.median(diffs)
    tracks = None
    if len(pts) >= 3:
        th = [float(p["thermometer_f"]) for p in pts]
        pd = [float(p["pod_f"]) for p in pts]
        if max(th) - min(th) >= 3.0:
            tracks = (max(pd) - min(pd)) >= 1.0
    return {"offset_f": round(offset, 2), "n": len(pts), "tracks": tracks,
            "last": pts[-1]}


# --------------------------------------------------------------------------- the readings
def record(conn, night_date: str, room_f: float, bias_f: Optional[float] = None,
           pod: bool = True) -> None:
    """Add one bedroom reading (and the room bias the bed was running) to tonight's stats.

    ``pod``: a raw Pod room-sensor reading (corrected by the thermometer checks when read
    back); False for a true room sensor (a Hue motion sensor), stored as it is."""
    f = _finite(room_f)
    if f is None or not night_date:
        return
    rooms = _kv_get(conn, KV_ROOMS, {}) or {}
    r = rooms.get(night_date) or {"n": 0, "sum": 0.0, "min": f, "max": f}
    # entries from before this field were all Pod readings
    r["pod_n"] = int(r.get("pod_n", r.get("n", 0))) + (1 if pod else 0)
    r["n"] = int(r.get("n", 0)) + 1
    r["sum"] = round(float(r.get("sum", 0.0)) + f, 2)
    try:
        b = float(bias_f) if bias_f is not None else None
        b = b if b is not None and math.isfinite(b) else None
    except (TypeError, ValueError):
        b = None
    if b is not None:          # the bias the bed ran with this reading (None: it was not running)
        r["bias_sum"] = round(float(r.get("bias_sum", 0.0)) + b, 3)
        r["bias_n"] = int(r.get("bias_n", 0)) + 1
    r["min"] = round(min(float(r.get("min", f)), f), 1)
    r["max"] = round(max(float(r.get("max", f)), f), 1)
    rooms[night_date] = r
    rooms = dict(sorted(rooms.items())[-KEEP_NIGHTS:])
    _kv_set(conn, KV_ROOMS, rooms)


def remember_last(conn, room_f: float, at: datetime) -> None:
    """The newest reading, so a restart does not lose the room until the next Pod sample."""
    f = _finite(room_f)
    if f is not None:
        _kv_set(conn, KV_LAST, {"f": round(f, 1), "at": at.isoformat()})


def last_reading(conn) -> Optional[Tuple[float, datetime]]:
    v = _kv_get(conn, KV_LAST)
    try:
        f = _finite(v.get("f"))
        at = datetime.fromisoformat(str(v.get("at")))
    except Exception:
        return None
    return (f, at) if f is not None else None


def night_biases(conn) -> Dict[str, float]:
    """{night_date: mean room bias the bed ran (°F)} for the nights this was running."""
    out: Dict[str, float] = {}
    for nd, r in (_kv_get(conn, KV_ROOMS, {}) or {}).items():
        try:
            # only a night that ran the room bias for (nearly) all of its readings
            bn = int(r.get("bias_n", 0))
            if bn > 0 and bn >= 0.8 * int(r["n"]):
                out[str(nd)] = float(r["bias_sum"]) / bn
        except Exception:
            continue
    return out


def night_rooms(conn) -> Dict[str, float]:
    """{night_date: mean bedroom °F}: the Pod's readings, else what the night's samples or the
    idle-water estimate recorded. Pod readings are stored raw and corrected here by the
    thermometer checks (``calibration``), so a new check also corrects past nights."""
    out: Dict[str, float] = {}
    off = float(calibration(conn).get("offset_f") or 0.0)
    try:
        for nd, mean in conn.execute(
                "SELECT night_date, AVG(room_temp_f) FROM raw_samples WHERE night_date IS NOT NULL "
                "AND room_temp_f IS NOT NULL GROUP BY night_date").fetchall():
            f = _finite(mean)
            if f is not None:
                out[str(nd)] = round(f + off, 1)
    except Exception:
        pass
    try:
        for d, est in conn.execute("SELECT date, room_temp_est_f FROM context "
                                   "WHERE room_temp_est_f IS NOT NULL").fetchall():
            f = _finite(est)
            if f is not None:
                out.setdefault(str(d), round(f, 1))
    except Exception:
        pass
    for nd, r in (_kv_get(conn, KV_ROOMS, {}) or {}).items():
        try:
            if int(r["n"]) > 0:
                n = int(r["n"])
                pod_n = int(r.get("pod_n", n))          # only Pod readings get the correction
                f = _finite((float(r["sum"]) + pod_n * off) / n)
                if f is not None:
                    out[str(nd)] = round(f, 1)          # the bed's own readings win
        except Exception:
            continue
    return out


# --------------------------------------------------------------------------- comfort errors
def _night_of(t: datetime) -> str:
    return (t.date() if t.hour >= 12 else t.date() - timedelta(days=1)).isoformat()


def _parse(ts) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts))
    except Exception:
        return None
    return d.replace(tzinfo=None) if d.tzinfo is not None else d


def comfort_errors(conn, now: Optional[datetime] = None) -> Dict[str, Tuple[float, float]]:
    """{night_date: (error_f, weight)}: how much warmer (+) or cooler (-) you wanted the bed.

    * the morning answer or note (``comfort_feedback``: too cold +1, a bit cold +0.5, ...);
    * your own hand on the dial during the night (``user_override_adopted``): the change you
      made, as °F of water, clipped to ``OVERRIDE_CLIP_F``. Changes outside 20:00-08:00 are the
      day's business, not a night's comfort.
    """
    from sleepctl.controller.calibration import level_to_fahrenheit
    from sleepctl.learning import comfort_feedback

    class _Repo:
        pass

    shim = _Repo()
    shim.conn = conn
    parts: Dict[str, List[Tuple[float, float]]] = {}
    try:
        for night, _src, step in comfort_feedback._night_votes(shim, now or datetime.now()):
            parts.setdefault(str(night), []).append((float(step), 1.0))
    except Exception:
        pass
    try:
        rows = conn.execute("SELECT ts, data FROM events WHERE code='user_override_adopted'"
                            ).fetchall()
    except Exception:
        rows = []
    changes = []
    for ts, data in rows:
        t = _parse(ts)
        if t is None or 8 <= t.hour < 20:
            continue
        try:
            d = json.loads(data or "{}")
            obs, ours = d.get("observed_level"), d.get("commanded_level")
            if obs is None or ours is None or d.get("side_off"):
                continue
            changes.append((t, int(ours), int(obs)))
        except Exception:
            continue
    # A burst of changes seconds apart is ONE change, from where it started to where it ended
    # (2026-12-05: seven accidental taps in 12 s were seven "wanted warmer" votes).
    changes.sort()
    merged = []
    for t, ours, obs in changes:
        if merged and (t - merged[-1][3]).total_seconds() <= 120.0:
            first_t, first_ours, _, _ = merged[-1]
            merged[-1] = (first_t, first_ours, obs, t)
        else:
            merged.append((t, ours, obs, t))
    for t, ours, obs, _last in merged:
        try:
            delta = level_to_fahrenheit(obs) - level_to_fahrenheit(ours)
        except Exception:
            continue
        if not math.isfinite(delta) or abs(delta) < 0.25:
            continue
        delta = max(-OVERRIDE_CLIP_F, min(OVERRIDE_CLIP_F, delta))
        parts.setdefault(_night_of(t), []).append((delta, 1.0))
    out: Dict[str, Tuple[float, float]] = {}
    for night, ps in parts.items():
        w = sum(p[1] for p in ps)
        out[night] = (sum(p[0] * p[1] for p in ps) / w, min(2.0, w))
    return out


# --------------------------------------------------------------------------- the model
def fit(conn, now: Optional[datetime] = None) -> dict:
    """The usual room and your personal slope, with the evidence behind it."""
    rooms = night_rooms(conn)
    vals = list(rooms.values())
    usual = (round(statistics.median(vals), 1) if len(vals) >= MIN_NIGHTS_FOR_USUAL
             else DEFAULT_USUAL_F)
    errs = comfort_errors(conn, now)
    ran = night_biases(conn)
    # Learn only from nights the room bias was running: a night judged under a different control
    # law (or before this existed) says nothing about the slope. x = how much colder than usual
    # the room was; y = what you still wanted on top of the bed, re-expressed against the PRIOR
    # slope (the bias that ran minus what the prior would have run), so the fit is a correction
    # to the prior and a night that was "just right" under the prior's own bias moves nothing.
    # A fever night (learning.thermal_strategy) wanted warmth for the fever, not for the room:
    # it teaches the slope nothing.
    try:
        from sleepctl.learning.thermal_strategy import excluded_nights
        skip = excluded_nights(conn)
    except Exception:
        skip = set()
    pts = []
    for n, (e, w) in errs.items():
        if n in rooms and n in ran and n not in skip:
            x = usual - rooms[n]
            pts.append((x, e + ran[n] - PRIOR_SLOPE * x, w))
    # Weighted regression, centred so a general "too cold" (the neutral's job) does not tilt
    # the slope, shrunk toward the prior as if it were PRIOR_NIGHTS nights PRIOR_SPREAD_F away.
    lam = PRIOR_NIGHTS * PRIOR_SPREAD_F ** 2
    slope = PRIOR_SLOPE
    if len(pts) >= 2:
        sw = sum(w for _, _, w in pts)
        xm = sum(x * w for x, _, w in pts) / sw
        ym = sum(y * w for _, y, w in pts) / sw
        sxx = sum(w * (x - xm) ** 2 for x, _, w in pts)
        sxy = sum(w * (x - xm) * (y - ym) for x, y, w in pts)
        slope = PRIOR_SLOPE + sxy / (lam + sxx)
    slope = max(SLOPE_MIN, min(SLOPE_MAX, slope))
    return {"usual_room_f": usual, "slope": round(slope, 3), "prior_slope": PRIOR_SLOPE,
            "nights_with_room": len(rooms), "nights_learned_from": len(pts),
            "nights_excluded": len(skip & set(errs))}


def bias_for(room_f: Optional[float], model: dict, cap_f: float) -> Tuple[float, str]:
    """The bed bias for this room (°F, + warmer) and a sentence saying why."""
    f = _finite(room_f)
    if f is None:
        return 0.0, "bedroom temperature unknown"
    usual = float(model.get("usual_room_f", DEFAULT_USUAL_F))
    gap = usual - f
    if abs(gap) < DEADBAND_F:
        return 0.0, f"Bedroom {f:.0f}°F, your usual — no room adjustment."
    bias = max(-cap_f, min(cap_f, float(model.get("slope", PRIOR_SLOPE)) * gap))
    # Until your usual room is LEARNED (MIN_NIGHTS_FOR_USUAL nights), "usual" is the 70 F
    # default: warming for a room colder than that is safe, cooling for a room "warmer than
    # usual" is a guess -- and on 2026-12-04 it cooled a sleeper who was already cold.
    if bias < 0 and int(model.get("nights_with_room", MIN_NIGHTS_FOR_USUAL) or 0) \
            < MIN_NIGHTS_FOR_USUAL:
        return 0.0, (f"Bedroom {f:.0f}°F — not cooling the bed for a warm room until your "
                     f"usual room is learned ({int(model.get('nights_with_room') or 0)} of "
                     f"{MIN_NIGHTS_FOR_USUAL} nights).")
    word = "colder" if gap > 0 else "warmer"
    way = "warmer" if bias > 0 else "cooler"
    return round(bias, 2), (f"Bedroom {f:.0f}°F, {abs(gap):.0f}°F {word} than your usual "
                            f"{usual:.0f}°F — bed {abs(bias):.1f}°F {way} for it.")


__all__ = ["add_calibration", "bias_for", "calibration", "comfort_errors", "fit", "last_reading",
           "night_biases", "night_rooms", "record", "remember_last", "MAX_AGE_MIN"]
