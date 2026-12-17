"""A closed loop on the MEASURED bed surface, in SHADOW mode: computed every tick, logged beside
the real command, never actuated (``surface_loop_live`` defaults False). docs/THERMAL_STRATEGY.md.

Why a shadow first. The bed's command is a WATER temperature; what the sleeper feels is the cover
surface, which integrates the water, the body on it, the duvet and the room. The planner's own
composite loop (``ThermalController.resolve``) is off for a reason: it compared a ~84 °F
surface-with-a-body against ~70 °F water targets and walked the water to the floor. This loop
avoids that by working in SURFACE degrees with an occupancy-aware calibration:

* ``offset = surface - commanded water`` is learned separately with a body on the bed
  (``occupied``) and without (``empty``); the occupied offset from previous nights (median,
  ``CAL_NIGHTS``) turns tonight's water command into the surface it usually produces;
* the error ``(water + occupied offset) - measured surface`` is what tonight's disturbances (a
  cold room, a thin duvet, a sleeper heating up under it) add on top of the command;
* a bounded PI correction on that error (``KP``, ``KI``, at most ``MAX_CORR_F``) is what the loop
  WOULD add to the open-loop command, then bounded to the comfort band (never below the cool
  edge or the session floor; never above the warm edge) -- and never further out than the
  open-loop command itself already is.

The Pod's surface reading (trends ``tempBedC``) arrives 35-70 min late, so each sample is
paired with the water command AT ITS OWN TIME (a short history), the integrator only moves on a
NEW sample, and a reading older than ``STALE_MIN`` holds no correction at all.

"Surface rising without a command" (a sleeper heating up under the duvet): occupied samples
rising ``RISE_F`` or more within ``RISE_WINDOW_MIN`` while the water command did not rise. The
loop would ease toward the cool edge (within the band, never below the floor); that is logged as
an episode, shadow only.

Per-night summaries (mean/max divergence, how often it would have been warmer/cooler, rise
episodes, calibration) are kept in ``settings_kv`` (``surface_loop_shadow``, private); the
health snapshot gets ``aggregate`` (no temperatures, only control differences and counts).
"""

from __future__ import annotations

import json
import math
import statistics
from collections import deque
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple

KV_SHADOW = "surface_loop_shadow"
KV_CAL = "surface_loop_calibration"
KP = 0.5                    # °F of command per °F of surface error
KI = 0.5                    # °F of command per °F·hour of accumulated error
MAX_CORR_F = 2.0
MAX_ERR_F = 4.0
STALE_MIN = 120.0
CAL_NIGHTS = 14
CAL_MIN_SAMPLES = 6         # occupied samples tonight before tonight's own offset may stand in
RISE_F = 1.0
RISE_WINDOW_MIN = 45.0
RISE_EASE_MAX_F = 1.0
RISE_EPISODE_GAP_MIN = 30.0
DIV_EPS_F = 0.25
KEEP_NIGHTS = 120
SURFACE_RANGE_F = (50.0, 115.0)


def _f(v) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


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


# --------------------------------------------------------------------------- calibration
def load_calibration(conn) -> dict:
    """{"occupied": {"offset_f", "nights", "mad_f"}, "empty": {...}} from previous nights."""
    raw = _kv_get(conn, KV_CAL, {}) or {}
    out = {}
    for kind in ("occupied", "empty"):
        per = (raw.get(kind) or {}) if isinstance(raw, dict) else {}
        vals = [float(v) for _, v in sorted(per.items())[-CAL_NIGHTS:] if _f(v) is not None]
        if vals:
            med = statistics.median(vals)
            mad = statistics.median([abs(v - med) for v in vals])
            out[kind] = {"offset_f": round(med, 2), "nights": len(vals), "mad_f": round(mad, 2)}
        else:
            out[kind] = {"offset_f": None, "nights": 0, "mad_f": None}
    return out


def _save_calibration(conn, night: str, occ: Optional[float], empty: Optional[float]) -> None:
    raw = _kv_get(conn, KV_CAL, {}) or {}
    for kind, v in (("occupied", occ), ("empty", empty)):
        if v is None:
            continue
        per = dict(raw.get(kind) or {})
        per[night] = round(float(v), 2)
        raw[kind] = dict(sorted(per.items())[-KEEP_NIGHTS:])
    _kv_set(conn, KV_CAL, raw)


# --------------------------------------------------------------------------- the loop
class SurfaceLoop:
    """One night's shadow loop. Pure apart from ``save``; the daemon feeds it every tick."""

    def __init__(self, calibration: Optional[dict] = None) -> None:
        self.cal = calibration or {}
        self.night: Optional[str] = None
        self._reset_night(None)

    # -- state --------------------------------------------------------------------------
    def _reset_night(self, night: Optional[str]) -> None:
        self.night = night
        self._hist: deque = deque(maxlen=600)          # (t, water_f, occupied)
        self._samples: deque = deque(maxlen=120)       # (t, surface_f, occupied, water_at_t)
        self._last_sample_at: Optional[datetime] = None
        self._integ = 0.0
        self._err: Optional[float] = None
        self._corr = 0.0
        self._applied_corr = 0.0
        self._off_occ: list = []
        self._off_empty: list = []
        self._rise_at: Optional[datetime] = None
        self._rising = False
        self.stats = {"ticks": 0, "active_ticks": 0, "sum_abs_div": 0.0, "max_abs_div": 0.0,
                      "warmer": 0, "cooler": 0, "at_bound": 0, "rise_episodes": 0,
                      "samples_occupied": 0, "samples_empty": 0, "surface_sum_occ": 0.0}

    def _water_at(self, t: datetime) -> Tuple[Optional[float], Optional[bool]]:
        best, gap = (None, None), None
        for ht, w, occ in self._hist:
            try:
                g = abs((ht - t).total_seconds())
            except TypeError:
                continue
            if gap is None or g < gap:
                best, gap = (w, occ), g
        if gap is None or gap > 15 * 60:
            return None, None
        return best

    def _setpoint_offset(self) -> Tuple[Optional[float], str]:
        occ = (self.cal.get("occupied") or {})
        if _f(occ.get("offset_f")) is not None and int(occ.get("nights") or 0) >= 1:
            return float(occ["offset_f"]), "previous nights"
        if len(self._off_occ) >= CAL_MIN_SAMPLES:
            return statistics.median(self._off_occ), "tonight so far"
        return None, "calibrating"

    # -- the tick -----------------------------------------------------------------------
    def tick(self, now: datetime, night: Optional[str], actual_f: Optional[float],
             occupied: Optional[bool], surface: Optional[Tuple[float, datetime, str]] = None,
             cool_edge_f: Optional[float] = None, warm_edge_f: Optional[float] = None,
             floor_f: Optional[float] = None, open_loop_f: Optional[float] = None) -> dict:
        """What the surface loop would command this tick. ``actual_f`` is the command the bed is
        actually getting; ``open_loop_f`` the command before any live correction (defaults to
        ``actual_f``: in shadow mode they are the same). ``surface`` is ``(°F, sample time,
        source)`` with the sample time in the same clock as ``now``."""
        if night != self.night:
            self._reset_night(night)
        ol = _f(open_loop_f if open_loop_f is not None else actual_f)
        act = _f(actual_f)
        if ol is None or act is None:
            return {"status": "no command"}
        self._hist.append((now, ol, occupied))
        while self._hist and (now - self._hist[0][0]) > timedelta(hours=4):
            self._hist.popleft()
        new_sample = False
        src = None
        if surface is not None:
            sf, sat, src = _f(surface[0]), surface[1], surface[2] if len(surface) > 2 else None
            if (sf is not None and SURFACE_RANGE_F[0] <= sf <= SURFACE_RANGE_F[1]
                    and sat is not None
                    and (self._last_sample_at is None or sat > self._last_sample_at)):
                w_at, occ_at = self._water_at(sat)
                if occ_at is None:
                    occ_at = occupied
                self._samples.append((sat, sf, occ_at, w_at))
                new_sample = True
                if w_at is not None and occ_at is True:
                    self._off_occ.append(sf - w_at)
                    self.stats["samples_occupied"] += 1
                    self.stats["surface_sum_occ"] += sf
                elif w_at is not None and occ_at is False:
                    self._off_empty.append(sf - w_at)
                    self.stats["samples_empty"] += 1
                prev = self._last_sample_at
                self._last_sample_at = sat
                off, _ = self._setpoint_offset()
                if off is not None and w_at is not None and occ_at is True:
                    err = _clip((w_at + off) - sf, -MAX_ERR_F, MAX_ERR_F)
                    dt_h = 0.0
                    if prev is not None:
                        dt_h = _clip((sat - prev).total_seconds() / 3600.0, 0.0, 0.5)
                    self._integ += err * dt_h
                    lim = MAX_CORR_F / KI if KI > 0 else 0.0
                    self._integ = _clip(self._integ, -lim, lim)
                    self._err = err
                    self._corr = _clip(KP * err + KI * self._integ, -MAX_CORR_F, MAX_CORR_F)
        age_min = None
        if self._last_sample_at is not None:
            try:
                age_min = (now - self._last_sample_at).total_seconds() / 60.0
            except TypeError:
                age_min = None
        off, cal_src = self._setpoint_offset()
        fresh = age_min is not None and age_min <= STALE_MIN
        status = ("no surface reading" if self._last_sample_at is None
                  else "stale" if not fresh else cal_src if off is None
                  else "unoccupied" if occupied is False else "active")
        corr = self._corr if (status == "active") else 0.0
        self._applied_corr = corr

        # comfort-band bounds: never beyond the band, never further out than the bed already is
        lo = _f(cool_edge_f)
        lo = (ol - MAX_CORR_F) if lo is None else lo
        fl = _f(floor_f)
        if fl is not None:
            lo = max(lo, fl)
        lo = min(lo, ol)
        hi = _f(warm_edge_f)
        hi = (ol + MAX_CORR_F) if hi is None else hi
        hi = max(hi, ol)
        shadow = _clip(ol + corr, lo, hi)

        # surface rising without a command (a sleeper heating up under the duvet)
        rise = self._rise(now)
        if rise is not None and status != "no surface reading":
            ease = _clip(ol - min(RISE_EASE_MAX_F, rise * 0.5), lo, hi)
            shadow = min(shadow, ease)
            if not self._rising and (self._rise_at is None or (now - self._rise_at)
                                     > timedelta(minutes=RISE_EPISODE_GAP_MIN)):
                self.stats["rise_episodes"] += 1
                self._rise_at = now
            self._rising = True
        else:
            self._rising = False

        div = shadow - act
        st = self.stats
        st["ticks"] += 1
        if status == "active" or self._rising:
            st["active_ticks"] += 1
            st["sum_abs_div"] += abs(div)
            st["max_abs_div"] = max(st["max_abs_div"], abs(div))
            if div > DIV_EPS_F:
                st["warmer"] += 1
            elif div < -DIV_EPS_F:
                st["cooler"] += 1
            if abs(self._corr) >= MAX_CORR_F - 1e-9:
                st["at_bound"] += 1
        return {"status": status, "shadow_f": round(shadow, 2), "actual_f": round(act, 2),
                "divergence_f": round(div, 2), "correction_f": round(corr, 2),
                "error_f": None if self._err is None else round(self._err, 2),
                "offset_f": None if off is None else round(off, 2), "calibration": cal_src,
                "surface_age_min": None if age_min is None else round(age_min, 0),
                "surface_source": src, "new_sample": new_sample,
                "uncommanded_rise_f": None if rise is None else round(rise, 2),
                "bounds_f": [round(lo, 2), round(hi, 2)], "actuates": False}

    def _rise(self, now: datetime) -> Optional[float]:
        """Rise (°F) of the occupied surface over the recent window while the water command did
        not rise, else None."""
        pts = [(t, f, w) for t, f, occ, w in self._samples
               if occ is True and w is not None
               and timedelta(0) <= (now - t) <= timedelta(minutes=RISE_WINDOW_MIN + STALE_MIN)]
        if len(pts) < 3:
            return None
        last_t = pts[-1][0]
        win = [p for p in pts if (last_t - p[0]) <= timedelta(minutes=RISE_WINDOW_MIN)]
        if len(win) < 3:
            return None
        rise = win[-1][1] - min(p[1] for p in win[:-1])
        cmd_rise = win[-1][2] - min(p[2] for p in win[:-1])
        if rise >= RISE_F and cmd_rise <= 0.25:
            return rise
        return None

    # -- live use (only when surface_loop_live is on) --------------------------------------
    def live_correction(self) -> float:
        """The last tick's correction (0 unless the loop was active: calibrated, occupied and on a
        fresh reading). Read only when ``surface_loop_live`` is on."""
        return round(_clip(getattr(self, "_applied_corr", 0.0), -MAX_CORR_F, MAX_CORR_F), 2)

    # -- per-night summary --------------------------------------------------------------
    def summary(self) -> dict:
        st = self.stats
        n = st["active_ticks"]
        occ_n = st["samples_occupied"]
        return {"ticks": st["ticks"], "active_ticks": n,
                "mean_abs_div_f": round(st["sum_abs_div"] / n, 2) if n else None,
                "max_abs_div_f": round(st["max_abs_div"], 2) if n else None,
                "pct_warmer": round(100.0 * st["warmer"] / n, 1) if n else None,
                "pct_cooler": round(100.0 * st["cooler"] / n, 1) if n else None,
                "pct_at_bound": round(100.0 * st["at_bound"] / n, 1) if n else None,
                "rise_episodes": st["rise_episodes"],
                "samples_occupied": occ_n, "samples_empty": st["samples_empty"],
                "surface_mean_occupied_f": (round(st["surface_sum_occ"] / occ_n, 2)
                                            if occ_n else None),
                "offset_occupied_f": (round(statistics.median(self._off_occ), 2)
                                      if self._off_occ else None),
                "offset_empty_f": (round(statistics.median(self._off_empty), 2)
                                   if self._off_empty else None)}

    def save(self, conn) -> None:
        """Store tonight's summary (and its calibration offsets). Never raises."""
        if not self.night:
            return
        try:
            s = self.summary()
            rec = _kv_get(conn, KV_SHADOW, {}) or {}
            rec[self.night] = s
            _kv_set(conn, KV_SHADOW, dict(sorted(rec.items())[-KEEP_NIGHTS:]))
            if len(self._off_occ) >= CAL_MIN_SAMPLES or len(self._off_empty) >= CAL_MIN_SAMPLES:
                _save_calibration(conn, self.night,
                                  s["offset_occupied_f"] if len(self._off_occ) >= CAL_MIN_SAMPLES
                                  else None,
                                  s["offset_empty_f"] if len(self._off_empty) >= CAL_MIN_SAMPLES
                                  else None)
        except Exception:
            pass


# --------------------------------------------------------------------------- reports
def nights(conn) -> Dict[str, dict]:
    return {str(k): v for k, v in (_kv_get(conn, KV_SHADOW, {}) or {}).items()
            if isinstance(v, dict)}


def aggregate(conn) -> dict:
    """Across nights, for the public snapshot: counts and control differences only."""
    ns = nights(conn)
    active = [v for v in ns.values() if int(v.get("active_ticks") or 0) > 0]
    tot = sum(int(v["active_ticks"]) for v in active)
    cal = load_calibration(conn)

    def wmean(key):
        pairs = [(float(v[key]), int(v["active_ticks"])) for v in active
                 if _f(v.get(key)) is not None]
        w = sum(p[1] for p in pairs)
        return round(sum(a * b for a, b in pairs) / w, 2) if w else None
    return {"nights": len(ns), "nights_active": len(active),
            "nights_60_ticks": sum(1 for v in active if int(v["active_ticks"]) >= 60),
            "active_ticks": tot, "mean_abs_div_f": wmean("mean_abs_div_f"),
            "max_abs_div_f": (round(max(float(v["max_abs_div_f"]) for v in active), 2)
                              if active else None),
            "pct_warmer": wmean("pct_warmer"), "pct_cooler": wmean("pct_cooler"),
            "rise_episodes": sum(int(v.get("rise_episodes") or 0) for v in ns.values()),
            "calibration_nights_occupied": (cal.get("occupied") or {}).get("nights", 0),
            "calibration_mad_f": (cal.get("occupied") or {}).get("mad_f"),
            "actuates": False}


__all__ = ["SurfaceLoop", "aggregate", "load_calibration", "nights", "KV_CAL", "KV_SHADOW"]
