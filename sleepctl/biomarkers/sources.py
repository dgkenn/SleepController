"""Reading the box's stored data for the biomarkers. Every reader fails soft (empty result).

Clocks (sleepctl/storage/schema.py): ``apple_health``, ``health_sleep``, ``rr_intervals``,
``sensor_samples``, ``night_events`` and ``pod_sleep`` are AWARE UTC; ``raw_samples`` is NAIVE
LOCAL. Everything here works in unix seconds; local dates/hours come from the box's own timezone
(the timezone the nights were recorded in), exactly as the rest of the engine does.

Sources, in the order each marker prefers them:

* beat intervals -- ``rr_intervals`` (Polar band PPI/RR, the Watch's ballistocardiographic beats
  ``watch_bcg``, Apple's beat-to-beat series ``apple_hrv``, ECG/camera checks): one source per
  night, the one with the most beats (two receivers of the same band would double-count). A row
  is stamped when its LAST beat ended; earlier beats are walked back by their own lengths.
  Store-agnostic on purpose: any new capture path that files beats in ``rr_intervals`` (e.g.
  continuous overnight Watch captures) is picked up without a change here.
* sleep episode and stages -- Apple's stages (``health_sleep``, main episode), else the morning
  consensus hypnogram, else the Pod's own hypnogram (``pod_sleep``), else the live stager
  (``raw_samples.stage``).
* heart rate -- the dense live feed (``sensor_samples``) when it covers the night, else Apple
  Health's readings, else the controller's per-tick ``raw_samples.heart_rate``.
* breathing waveform -- Watch wrist motion (``signal_chunks`` ``wrist_acc_lf``) else phone sonar.
* Apple Health quantities by metric name, with every known alias (other agents may add kinds;
  a missing metric is simply no data).
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

#: Apple Health metric names per marker input, newest spellings included. Read with IN (...).
APPLE = {
    "heart_rate": ("heart_rate",),
    "resting_heart_rate": ("resting_heart_rate",),
    "hrv_sdnn": ("heart_rate_variability",),
    "respiratory_rate": ("respiratory_rate",),
    "spo2": ("blood_oxygen_saturation", "oxygen_saturation"),
    "wrist_temp": ("apple_sleeping_wrist_temperature", "sleeping_wrist_temperature"),
    "breathing_disturbances": ("breathing_disturbances", "sleeping_breathing_disturbances",
                               "apple_sleeping_breathing_disturbances"),
    "vo2_max": ("vo2_max",),
    "hr_recovery": ("heart_rate_recovery", "heart_rate_recovery_one_minute"),
    "walking_speed": ("walking_speed",),
    "walking_step_length": ("walking_step_length",),
    "walking_steadiness": ("walking_steadiness", "apple_walking_steadiness"),
    "walking_asymmetry": ("walking_asymmetry", "walking_asymmetry_percentage"),
    "walking_double_support": ("walking_double_support", "walking_double_support_percentage",
                               "double_support_time"),
    "walking_hr": ("walking_heart_rate_average",),
    "six_minute_walk": ("six_minute_walk_distance", "six_minute_walking_test_distance"),
    "daylight": ("time_in_daylight",),
    "env_audio": ("environmental_audio_exposure",),
    "steps_hourly": ("steps_hourly",),
    "step_count": ("step_count",),
}

Seg = Tuple[float, float, str]


def table_exists(conn, name: str) -> bool:
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (name,)).fetchone() is not None
    except Exception:
        return False


def iso_unix(s) -> Optional[float]:
    """Unix seconds from an ISO string; a NAIVE string is local time."""
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None
    return d.timestamp()          # naive -> local (the box's clock), aware -> exact


def utc_iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def local_naive_iso(t: float) -> str:
    return datetime.fromtimestamp(t).isoformat()


def local_dt(t: float) -> datetime:
    return datetime.fromtimestamp(t)


def night_window(night_date: str) -> Tuple[float, float]:
    """Local noon of the night's date to local noon the next day (the noon rule)."""
    d = date.fromisoformat(night_date)
    lo = datetime.combine(d, dtime(12, 0)).timestamp()
    hi = datetime.combine(d + timedelta(days=1), dtime(12, 0)).timestamp()
    return lo, hi


def day_window(day: str) -> Tuple[float, float]:
    d = date.fromisoformat(day)
    return (datetime.combine(d, dtime(0, 0)).timestamp(),
            datetime.combine(d + timedelta(days=1), dtime(0, 0)).timestamp())


def night_date_of(t: float) -> str:
    return (datetime.fromtimestamp(t) - timedelta(hours=12)).date().isoformat()


# ----------------------------------------------------------------------------- Apple Health
def apple(conn, kind: str, lo: float, hi: float) -> List[Tuple[float, float, dict]]:
    """``(unix, value, extra)`` for an Apple Health kind in [lo, hi), ascending."""
    names = APPLE.get(kind, (kind,))
    try:
        rows = conn.execute(
            f"SELECT ts, value, extra FROM apple_health WHERE metric IN "
            f"({','.join('?' * len(names))}) AND ts >= ? AND ts < ? ORDER BY ts",
            (*names, utc_iso(lo), utc_iso(hi))).fetchall()
    except Exception:
        return []
    out = []
    for ts, v, extra in rows:
        t = iso_unix(ts)
        if t is None or v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(fv):
            continue
        try:
            ex = json.loads(extra) if extra else {}
        except Exception:
            ex = {}
        out.append((t, fv, ex if isinstance(ex, dict) else {}))
    return out


def earliest_data_date(conn) -> Optional[str]:
    """The earliest local date any biomarker input exists for."""
    cands: List[float] = []
    for sql in ("SELECT MIN(ts) FROM apple_health", "SELECT MIN(start) FROM health_sleep",
                "SELECT MIN(ts) FROM rr_intervals", "SELECT MIN(ts) FROM sensor_samples",
                "SELECT MIN(ts) FROM raw_samples"):
        try:
            r = conn.execute(sql).fetchone()
        except Exception:
            continue
        if r and r[0]:
            t = iso_unix(r[0])
            if t is not None:
                cands.append(t)
    if not cands:
        return None
    return local_dt(min(cands)).date().isoformat()


# ------------------------------------------------------------------------- sleep and stages
_NORM = {"core": "core", "light": "core", "deep": "deep", "rem": "rem", "awake": "awake",
         "wake": "awake", "asleep": "asleep", "in_bed": "in_bed", "inbed": "in_bed"}
SLEEP_STAGES = ("core", "deep", "rem", "asleep")


def _episode(segs: Sequence[Seg]) -> Optional[Tuple[float, float]]:
    from sleepctl.learning.recovery import main_episode
    return main_episode(segs)


def _flat(segs: Sequence[Seg]) -> List[Seg]:
    from sleepctl.learning.recovery import flatten_segments
    return flatten_segments(segs)


def _consensus_segs(conn, night_date: str) -> List[Seg]:
    if not table_exists(conn, "consensus_hypnogram"):
        return []
    try:
        rows = conn.execute("SELECT epoch_unix, epoch_s, stage FROM consensus_hypnogram "
                            "WHERE night_date = ? ORDER BY epoch_unix", (night_date,)).fetchall()
    except Exception:
        return []
    out = []
    for t, s, st in rows:
        n = _NORM.get(str(st).lower())
        if n and t is not None:
            out.append((float(t), float(t) + float(s or 30.0), n))
    return out


def _pod_segs(conn, lo: float, hi: float) -> List[Seg]:
    if not table_exists(conn, "pod_sleep"):
        return []
    try:
        rows = conn.execute("SELECT start, end, stage FROM pod_sleep WHERE end > ? AND start < ?",
                            (utc_iso(lo), utc_iso(hi))).fetchall()
    except Exception:
        return []
    out = []
    for a, b, st in rows:
        x, y, n = iso_unix(a), iso_unix(b), _NORM.get(str(st).lower())
        if x is not None and y is not None and n and y > x:
            out.append((max(x, lo), min(y, hi), n))
    return out


def _live_segs(conn, night_date: str) -> List[Seg]:
    try:
        rows = conn.execute("SELECT COALESCE(sample_ts, ts), stage FROM raw_samples "
                            "WHERE night_date = ? ORDER BY id", (night_date,)).fetchall()
    except Exception:
        return []
    pts = [(iso_unix(t), _NORM.get(str(st or "").lower())) for t, st in rows]
    pts = sorted((t, s) for t, s in pts if t is not None)
    out = []
    for (t, s), nxt in zip(pts, pts[1:] + [(None, None)]):
        if not s:
            continue
        end = t + 60.0 if nxt[0] is None else min(nxt[0], t + 120.0)
        if end > t:
            out.append((t, end, s))
    return out


def sleep_night(conn, night_date: str) -> Optional[dict]:
    """The night's main sleep episode: ``{"onset", "offset", "segs", "src"}`` (segs restricted
    to the episode, stages core/deep/rem/asleep/awake), or None."""
    lo, hi = night_window(night_date)
    cands: List[Tuple[str, List[Seg]]] = []
    try:
        from sleepctl.learning.recovery import _apple_segments
        cands.append(("apple", _apple_segments(conn, lo, hi)))
    except Exception:
        pass
    cands.append(("consensus", _consensus_segs(conn, night_date)))
    cands.append(("pod", _pod_segs(conn, lo, hi)))
    cands.append(("live", _live_segs(conn, night_date)))
    for src, segs in cands:
        if not segs:
            continue
        flat = _flat(segs)
        ep = _episode(flat)
        if ep is None:
            continue
        on, off = ep
        asleep = sum(min(b, off) - max(a, on) for a, b, s in flat
                     if s in SLEEP_STAGES and b > on and a < off)
        if asleep < 120 * 60:            # under 2 h asleep is not a night
            continue
        inside = [(max(a, on), min(b, off), s) for a, b, s in flat
                  if s != "in_bed" and b > on and a < off]
        return {"onset": on, "offset": off, "segs": inside, "src": src,
                "asleep_s": asleep}
    return None


def stage_segments(conn, night_date: str, sleep: dict) -> Tuple[List[Seg], str]:
    """The best stage labels for the episode: consensus, else the episode's own."""
    cons = _consensus_segs(conn, night_date)
    if cons:
        on, off = sleep["onset"], sleep["offset"]
        cons = [(a, b, s) for a, b, s in _flat(cons) if b > on and a < off]
        if cons:
            return cons, "consensus"
    return list(sleep["segs"]), sleep["src"]


def stage_at(segs: Sequence[Seg], lo: float, hi: float, need: float = 0.7) -> Optional[str]:
    """The stage covering at least ``need`` of [lo, hi), or None."""
    cover: Dict[str, float] = {}
    for a, b, s in segs:
        ov = min(b, hi) - max(a, lo)
        if ov > 0:
            cover[s] = cover.get(s, 0.0) + ov
    if not cover:
        return None
    s, v = max(cover.items(), key=lambda kv: kv[1])
    return s if v >= need * (hi - lo) else None


# ----------------------------------------------------------------------------- beat intervals
def beats(conn, lo: float, hi: float) -> Tuple[List[Tuple[float, float]], Optional[str]]:
    """Beat intervals ``[(t_beat_end, rr_ms)]`` in [lo, hi] from the source with the most beats."""
    try:
        rows = conn.execute(
            "SELECT ts, rr_ms, source FROM rr_intervals WHERE ts >= ? AND ts <= ? ORDER BY ts",
            (utc_iso(lo), utc_iso(hi + 300.0))).fetchall()
    except Exception:
        return [], None
    by_src: Dict[str, List[Tuple[float, float]]] = {}
    for ts, rr, src in rows:
        t = iso_unix(ts)
        try:
            vals = [float(v) for v in json.loads(rr)]
        except Exception:
            continue
        if t is None or not vals:
            continue
        back = sum(vals)
        lst = by_src.setdefault(str(src or ""), [])
        for v in vals:
            back -= v
            bt = t - back / 1000.0
            if lo <= bt <= hi:
                lst.append((bt, v))
    if not by_src:
        return [], None
    src = max(by_src, key=lambda k: len(by_src[k]))
    out = sorted(by_src[src])
    # the same row stored twice (re-sent batch) -> drop exact duplicate beats
    ded: List[Tuple[float, float]] = []
    for b in out:
        if ded and abs(b[0] - ded[-1][0]) < 0.05 and b[1] == ded[-1][1]:
            continue
        ded.append(b)
    return ded, src


# ----------------------------------------------------------------------------- heart rate
def night_hr(conn, lo: float, hi: float) -> Tuple[List[Tuple[float, float]], str]:
    """Sleeping heart rate ``[(unix, bpm)]``: live feed when dense, else Apple, else per-tick."""
    try:
        from sleepctl.learning.wearable_consensus import night_hr as _nh, health_hr
        live = _nh(conn, lo, hi)
        if live:
            apple_hr = health_hr(conn, lo, hi)
            src = "apple" if apple_hr and live == apple_hr else "live"
            return live, src
    except Exception:
        pass
    try:
        rows = conn.execute(
            "SELECT COALESCE(sample_ts, ts), heart_rate FROM raw_samples WHERE ts >= ? AND ts <= ? "
            "AND heart_rate IS NOT NULL ORDER BY id",
            (local_naive_iso(lo), local_naive_iso(hi))).fetchall()
    except Exception:
        return [], ""
    out = [(t, float(v)) for ts, v in rows if (t := iso_unix(ts)) is not None]
    return out, "pod_tick"


def hourly_hr(conn, lo: float, hi: float) -> Dict[int, List[float]]:
    """Heart rate per local clock hour (0-23) in [lo, hi): Apple Health + the live feed."""
    out: Dict[int, List[float]] = {}
    for t, v, _ in apple(conn, "heart_rate", lo, hi):
        out.setdefault(local_dt(t).hour, []).append(v)
    try:
        rows = conn.execute("SELECT ts, hr, hr_frozen, not_worn FROM sensor_samples WHERE ts >= ? "
                            "AND ts < ? AND hr IS NOT NULL", (utc_iso(lo), utc_iso(hi))).fetchall()
    except Exception:
        rows = []
    for ts, v, frozen, off in rows:
        t = iso_unix(ts)
        if t is not None and not frozen and not off and 25.0 <= float(v) <= 230.0:
            out.setdefault(local_dt(t).hour, []).append(float(v))
    return out


# ------------------------------------------------------------------------- live per-tick rows
def live_rows(conn, lo: float, hi: float, col: str) -> List[Tuple[float, float, str]]:
    """``(unix, value, stage)`` of a ``raw_samples`` column (hrv / respiratory_rate)."""
    if col not in ("hrv", "respiratory_rate", "heart_rate"):
        return []
    try:
        rows = conn.execute(
            f"SELECT COALESCE(sample_ts, ts), {col}, stage FROM raw_samples WHERE ts >= ? AND "
            f"ts <= ? AND {col} IS NOT NULL ORDER BY id",
            (local_naive_iso(lo), local_naive_iso(hi))).fetchall()
    except Exception:
        return []
    out = []
    for ts, v, st in rows:
        t = iso_unix(ts)
        if t is not None and v is not None and math.isfinite(float(v)):
            out.append((t, float(v), _NORM.get(str(st or "").lower(), "")))
    return out


# --------------------------------------------------------------------------- breathing wave
def breathing_wave(conn, lo: float, hi: float) -> Tuple[List[Tuple[float, float]], Optional[str]]:
    """A breathing waveform ``[(unix, value)]`` over [lo, hi]: wrist motion (first principal
    component of the three axes) or phone sonar, from ``signal_chunks``."""
    if not table_exists(conn, "signal_chunks"):
        return [], None
    try:
        from sleepctl.learning import biosignals
        bi = biosignals._breath_input(conn, lo, hi)
    except Exception:
        return [], None
    if not bi:
        return [], None
    import numpy as np
    t0, rate, ch, kind = bi
    try:
        arr = np.column_stack([np.asarray(c, float) for c in ch])
    except Exception:
        return [], None
    if arr.shape[0] < 10 or not rate:
        return [], None
    if arr.shape[1] > 1:
        a = arr - arr.mean(axis=0)
        _, _, vt = np.linalg.svd(a, full_matrices=False)
        sig = a @ vt[0]
    else:
        sig = arr[:, 0]
    ts = float(t0) + np.arange(sig.size) / float(rate)
    keep = (ts >= lo) & (ts <= hi)
    return list(zip(ts[keep].tolist(), sig[keep].tolist())), kind


def breathing_rate(conn, lo: float, hi: float) -> Tuple[List[float], Optional[str]]:
    """Per-minute breathing rates from the wrist/sonar waveform (quality-gated)."""
    if not table_exists(conn, "signal_chunks"):
        return [], None
    try:
        from sleepctl.learning import biosignals
        from sleepctl.signals import respiration
        bi = biosignals._breath_input(conn, lo, hi)
        if not bi:
            return [], None
        t0, rate, ch, kind = bi
        wins = respiration.breathing_windows(t0, rate, *ch)
        return [w["rate_bpm"] for w in wins if w.get("rate_bpm")
                and (w.get("quality") or 0) >= biosignals.MIN_QUALITY], kind
    except Exception:
        return [], None


# ----------------------------------------------------------------------------- phone noise
def phone_noise(conn, lo: float, hi: float) -> Tuple[List[float], int]:
    """(noise_level dBFS values, noise_spike count) from the nightstand phone."""
    if not table_exists(conn, "night_events"):
        return [], 0
    try:
        rows = conn.execute("SELECT kind, value FROM night_events WHERE ts >= ? AND ts < ? AND "
                            "kind IN ('noise_level', 'noise_spike')",
                            (utc_iso(lo), utc_iso(hi))).fetchall()
    except Exception:
        return [], 0
    levels = [float(v) for k, v in rows if k == "noise_level" and v is not None]
    spikes = sum(1 for k, _ in rows if k == "noise_spike")
    return levels, spikes


# ------------------------------------------------------------------------------ hourly steps
def hourly_steps(conn, day: str) -> Optional[List[float]]:
    """24 hourly step counts for a local day, or None when the day has no step data.
    Prefers the phone's deduplicated hourly totals (``steps_hourly``); falls back to summing
    ``step_count`` samples (which may count iPhone and Watch twice -- flagged by the caller)."""
    lo, hi = day_window(day)
    rows = apple(conn, "steps_hourly", lo, hi)
    src = "steps_hourly"
    if not rows:
        rows = apple(conn, "step_count", lo, hi)
        src = "step_count"
    if not rows:
        return None
    hrs = [0.0] * 24
    seen = set()
    for t, v, _ in rows:
        h = local_dt(t).hour
        hrs[h] += v
        seen.add(h)
    if src == "steps_hourly" and len(seen) < 12 and sum(hrs) <= 0:
        return None
    return hrs


__all__ = ["APPLE", "apple", "sleep_night", "stage_segments", "stage_at", "beats", "night_hr",
           "hourly_hr", "live_rows", "breathing_wave", "breathing_rate", "phone_noise",
           "hourly_steps", "night_window", "day_window", "night_date_of", "earliest_data_date"]
