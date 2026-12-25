"""What moves your numbers: personal factor x outcome effects (GET /datacenter/drivers).

``learning.disruptors`` asks "what goes with my worse nights" for a fixed set of yes/no factors
on a few Watch outcomes. This generalises it to the whole data center: more factors (yes/no
ones taken straight from ``disruptors`` -- the check-in chips, late meals, evening workouts,
noisy nights -- and DOSE factors split at your own median: caffeine mg, the time of the last
caffeine, workout minutes, daylight, bedtime irregularity, room and bed temperature, mood,
screen time) against more outcomes (deep and REM minutes, awakenings, time awake in the night,
lowest heart rate, HRV,
time to fall asleep, the next day's mood and readiness), over every night the box knows
(``learning.night_metrics``: Apple's, ours and Eight Sleep's whole history).

Honest at small n, because ~15 factors x 8 outcomes is ~120 comparisons on one person's nights,
and at p < 0.05 six of them would "work" on pure noise:

* a cell is judged only with ``smalln.MIN_N`` nights on EACH side; below that it says
  "not enough data yet (n=...)";
* every judged cell gets a rank test (Mann-Whitney U, no normality assumed) and the family of
  them a Benjamini-Hochberg false-discovery control at ``FDR_Q``;
* a FINDING also needs its bootstrap 95% CI (``smalln.bootstrap_diff_ci``) to exclude zero, a
  standardized size of at least ``MIN_D`` and the ``disruptors.permutation_p`` check to agree.

One plain sentence per finding. Associations, not causes (alcohol travels with late nights).
Read-only; private (login-gated; the health snapshot carries counts only).
"""

from __future__ import annotations

import contextvars
import json
import logging
import math
import os
import statistics
import threading
import time
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple

from sleepctl.learning import night_metrics as nm
from sleepctl.learning import smalln

log = logging.getLogger(__name__)

FDR_Q = 0.05
MIN_D = 0.3
MAX_NIGHTS = 120          # per-night values kept on a finding
CI_ITERS = 500            # every judged cell (the matrix)
FINDING_CI_ITERS = 2000   # the reported findings
IRREGULAR_BEDTIME_MIN = 45.0
CACHE_TTL_S = 900.0

#: outcome key -> (label, unit, +1 higher is better / -1 lower is better)
OUTCOMES = {
    "deep_min": ("deep sleep", "min", +1),
    "rem_min": ("REM sleep", "min", +1),
    "awakenings": ("awakenings", "", -1),
    "waso_min": ("time awake in the night", "min", -1),
    "hr_nadir": ("lowest heart rate", "bpm", -1),
    "hrv": ("HRV", "ms", +1),
    "onset_latency_min": ("time to fall asleep", "min", -1),
    "next_mood": ("next-day mood", "", +1),
    "readiness": ("next-morning readiness", "", +1),
    # daytime outcomes (docs/HUB.md part 4): what the day after the night felt and measured like
    "next_rested": ("how rested you felt", "", +1),
    "next_rhr": ("next-day resting heart rate", "bpm", -1),
    "next_active_min": ("next-day exercise", "min", +1),
}

# factor key -> (label, kind, when-phrase). kind "binary": the row holds 0/1 (from disruptors);
# kind "dose": the row holds a number, split at your own median (``when`` gets the threshold).
FACTORS: Dict[str, Tuple[str, str, str]] = {
    "alcohol": ("Alcohol", "binary", "On nights you drank"),
    "late_meal": ("Late meal (after 21:00)", "binary", "After a meal after 21:00"),
    "caffeine": ("Late caffeine (40+ mg from 14:00)", "binary",
                 "On days with caffeine after 14:00"),
    "caffeine_mg": ("Caffeine dose", "dose", "On days with more than {thr:.0f} mg caffeine"),
    "caffeine_last_h": ("Last caffeine time", "dose",
                        "When your last caffeine was after {clock}"),
    "late_workout": ("Evening workout (from 19:00)", "binary", "After an evening workout"),
    "workout_min": ("Exercise amount", "dose", "On days with more than {thr:.0f} min of exercise"),
    "daylight_min": ("Daylight", "dose", "On days with more than {thr:.0f} min of daylight"),
    "irregular_bedtime": ("Bedtime regularity", "binary",
                          "When you fell asleep 45+ min off your usual time"),
    "room_temp_f": ("Room temperature", "dose", "With the room above {thr:.1f}°F"),
    "bed_temp_f": ("Bed temperature", "dose", "With the bed above {thr:.1f}°F"),
    "stress": ("Stress (check-in)", "binary", "On stressful days"),
    "mood": ("Mood that day", "dose", "On days your mood was above {thr:+.2f}"),
    "screen_min": ("Screen time", "dose", "On days with more than {thr:.0f} min of screen time"),
    "noisy": ("Noise", "binary", "On noisy nights"),
    "snoring": ("Snoring", "binary", "On nights the phone heard snoring"),
    "short_before": ("Short night before", "binary", "After a short night before"),
    # passive factors (docs/HUB.md part 1): derived with no logging, learning.passive_factors
    "late_exertion": ("Hard evening effort (from 19:00)", "binary",
                      "After hard effort or exercise in the evening"),
    "steps": ("Steps", "dose", "On days with more than {thr:.0f} steps"),
    "busy_day": ("Busy day (calendar)", "dose",
                 "On days with more than {thr:.0f} min of calendar events"),
    "away": ("Night away from home", "binary", "On nights away from home"),
}

_cache: dict = {}
_cache_lock = threading.Lock()


# ------------------------------------------------------------------ the frame
def _caffeine_last_hour(conn) -> Dict[str, float]:
    """Local hour (decimal) of the day's last logged caffeine (>= 10 mg), per day."""
    out: Dict[str, float] = {}
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = "
                            "'dietary_caffeine'").fetchall()
    except Exception:
        return out
    for ts, v in rows:
        d, f = nm.parse_local(ts), nm.finite(v)
        if d is None or f is None or f < 10:
            continue
        h = d.hour + d.minute / 60.0
        k = d.date().isoformat()
        if h >= 4 and h > out.get(k, -1):
            out[k] = h
    return out


def _screen(conn) -> Dict[str, float]:
    try:
        return {str(d): float(v) for d, v in conn.execute(
            "SELECT date, screen_time_min FROM context WHERE screen_time_min IS NOT NULL")}
    except Exception:
        return {}


def _day_means(conn, metric: str) -> Dict[str, float]:
    from sleepctl.learning import disruptors
    return disruptors._health_mean_by_day(conn, metric)


def _daytime_outcomes(conn, rows: List[dict], today: date) -> None:
    """``next_rested`` / ``next_rhr`` / ``next_active_min``: the morning after the night (and
    the day after its date). Missing data is None, never 0; a day that is not over is None."""
    from sleepctl.learning import disruptors
    rested: Dict[str, float] = {}
    try:
        for d, v in conn.execute("SELECT night_date, rested FROM wake_review "
                                 "WHERE rested BETWEEN 1 AND 5").fetchall():
            rested[str(d)[:10]] = float(v)
    except Exception:
        pass
    rhr = _day_means(conn, "resting_heart_rate")
    active = disruptors._health_by_day(conn, "apple_exercise_time")
    if not active:
        active = disruptors._health_by_day(conn, "workout_minutes")
    for r in rows:
        d = date.fromisoformat(r["date"])
        nxt = (d + timedelta(days=1)).isoformat()
        over = d + timedelta(days=1) < today
        r["next_rested"] = rested.get(r["date"])
        r["next_rhr"] = rhr.get(nxt) if over else None
        r["next_active_min"] = active.get(nxt) if over else None


def frame(conn, today: Optional[date] = None, days: Optional[int] = None) -> List[dict]:
    """One row per night: the outcomes, the dose factors and ``disruptors``' yes/no factors."""
    today = today or datetime.now().date()
    return nm.memo(("frame", id(conn), today, days), lambda: _frame(conn, today, days))


def _frame(conn, today: date, days: Optional[int] = None) -> List[dict]:
    from sleepctl.learning import disruptors
    today = today or datetime.now().date()
    tab = nm.table(conn, days=days, today=today)
    rows = []
    for d, x in tab.items():
        if x.get("sleep_min") is None and x.get("deep_min") is None and x.get("hrv") is None:
            continue
        nxt = tab.get((date.fromisoformat(d) + timedelta(days=1)).isoformat()) or {}
        rows.append({"date": d, "tst": x.get("sleep_min"),
                     **{k: x.get(k) for k in ("deep_min", "rem_min", "awakenings", "waso_min",
                                              "hr_nadir",
                                              "hrv", "onset_latency_min", "readiness",
                                              "caffeine_mg", "workout_min", "daylight_min",
                                              "room_temp_f", "bed_temp_f", "mood",
                                              "bedtime_min")},
                     "next_mood": nxt.get("mood")})
    if not rows:
        return rows
    try:
        _daytime_outcomes(conn, rows, today or datetime.now().date())
    except Exception:
        pass
    # yes/no factors exactly as the disruptor analysis derives them
    chips = disruptors.context_chips(conn)
    for r in rows:
        c = chips.get(r["date"]) or {}
        for k in disruptors.CHIPS:
            r[k] = c.get(k)
    try:
        disruptors._measured(conn, rows)       # late onset, warm room, short before, + _sensed
    except Exception:
        pass
    try:
        from sleepctl.learning import passive_factors
        passive_factors.add_to_rows(conn, rows)
    except Exception:
        for r in rows:
            for k in ("late_exertion", "steps", "busy_day", "away"):
                r.setdefault(k, None)
    last_caf = _caffeine_last_hour(conn)
    screen = _screen(conn)
    beds = [r["bedtime_min"] for r in rows if r.get("bedtime_min") is not None]
    usual = statistics.median(beds) if len(beds) >= 5 else None
    for r in rows:
        r["caffeine_last_h"] = last_caf.get(r["date"])
        r["screen_min"] = screen.get(r["date"])
        b = r.get("bedtime_min")
        r["irregular_bedtime"] = (None if usual is None or b is None
                                  else int(abs(b - usual) >= IRREGULAR_BEDTIME_MIN))
    return rows


# ------------------------------------------------------------------ statistics
def mann_whitney_p(a: List[float], b: List[float]) -> float:
    """Two-sided Mann-Whitney U p-value (normal approximation, tie-corrected, continuity)."""
    n1, n2 = len(a), len(b)
    if not n1 or not n2:
        return 1.0
    ranks = smalln._ranks(list(a) + list(b))
    u1 = sum(ranks[:n1]) - n1 * (n1 + 1) / 2.0
    n = n1 + n2
    counts: Dict[float, int] = {}
    for v in list(a) + list(b):
        counts[v] = counts.get(v, 0) + 1
    ties = sum(t ** 3 - t for t in counts.values())
    var = n1 * n2 / 12.0 * ((n + 1) - ties / (n * (n - 1)))
    if var <= 1e-12:
        return 1.0
    z = max(0.0, abs(u1 - n1 * n2 / 2.0) - 0.5) / math.sqrt(var)
    return math.erfc(z / math.sqrt(2.0))


def bh_qvalues(ps: List[float]) -> List[float]:
    """Benjamini-Hochberg adjusted p-values (same order as given)."""
    m = len(ps)
    if not m:
        return []
    order = sorted(range(m), key=lambda i: ps[i])
    q = [0.0] * m
    prev = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        prev = min(prev, ps[i] * m / rank)
        q[i] = prev
    return q


def _split(rows: List[dict], key: str, kind: str) -> Tuple[Optional[float], Callable]:
    if kind == "binary":
        return None, lambda r: (None if r.get(key) is None
                                else bool(r.get(key) in (1, True)) if r.get(key) in (0, 1, True, False)
                                else None)
    vals = [r[key] for r in rows if r.get(key) is not None]
    if len(vals) < 2 * smalln.MIN_N:
        return None, lambda r: None
    thr = statistics.median(vals)
    return thr, lambda r: None if r.get(key) is None else r[key] > thr


def _when(key: str, thr: Optional[float]) -> str:
    text = FACTORS[key][2]
    if thr is None:
        return text
    if key == "caffeine_last_h":
        return text.format(clock=f"{int(thr):02d}:{int(round((thr % 1) * 60)) % 60:02d}")
    return text.format(thr=thr)


def _fmt(v: float, unit: str) -> str:
    a = abs(v)
    num = f"{a:.2f}" if a < 1 else f"{a:.1f}" if a < 10 else f"{a:.0f}"
    return num + (f" {unit}" if unit else "")


def _sentence(when: str, olabel: str, unit: str, diff: float, lo: float, hi: float,
              n1: int, n0: int) -> str:
    word = "higher" if diff > 0 else "lower"
    if olabel == "awakenings":
        what = f"you woke {_fmt(diff, '')} times {'more' if diff > 0 else 'less'} a night"
        return (f"{when}, {what} (95% CI {lo:+.1f} to {hi:+.1f}; n={n1} vs {n0}).")
    return (f"{when}, your {olabel} was {_fmt(diff, unit)} {word} "
            f"(95% CI {lo:+.1f} to {hi:+.1f}{(' ' + unit) if unit else ''}; n={n1} vs {n0}).")


#: The findings are about FINISHED nights, so the cache follows the finished-night tables (and
#: the day), never the raw samples the bed writes every tick or the Health rows the phone syncs
#: all day (that made the old cache stale on every read: 21 s, 2026-12-22).
_NIGHT_TABLES = ("night_reference", "nightly_summaries", "eight_nights", "wake_review")
#: Late-arriving Health data for past days is picked up by recomputing in the BACKGROUND this
#: often; a reader is never made to wait for it.
REFRESH_S = 2700.0
#: Never start two background refreshes of the same analysis closer than this (a failing one
#: must not spin).
MIN_GAP_S = 60.0
#: A reader that finds nothing stored waits at most this long for a first result, then answers
#: with the "collecting" shape while the computation carries on.
FIRST_WAIT_S = float(os.environ.get("SLEEPCTL_FIRST_WAIT_S", "2.5"))
KV_KEY = "drivers_analysis_v1"

#: True while serving an HTTP read (set by the API's read middleware): ``analyse`` then never
#: computes on the reader's time. Background threads and tests leave it False.
READER: contextvars.ContextVar = contextvars.ContextVar("drivers_reader", default=False)

#: set by the API (app/read_worker.py): run a refresh in another process, so it never holds the
#: API's interpreter lock. ``(path, today, days) -> something to join``, or None: use a thread.
OFFLOAD = None

_flights: dict = {}
_last_kick: dict = {}


class _Flight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Optional[dict] = None
        self.error: Optional[BaseException] = None


# A connection is one thread's in production; a test (or a script) may share one, and two
# threads inside one connection's short queries can make either fail.
_conn_lock = threading.RLock()


def _signature(conn, today: date) -> tuple:
    with _conn_lock:
        return _signature_locked(conn, today)


def _signature_locked(conn, today: date) -> tuple:
    sig = [today.isoformat()]
    for t in _NIGHT_TABLES + ("context",):
        try:
            if t == "context":     # check-ins: one row a day, cheap and O(1)
                r = conn.execute("SELECT MAX(rowid), 0 FROM context").fetchone()
            else:                  # a few hundred rows at most
                r = conn.execute(f"SELECT MAX(rowid), COUNT(*) FROM {t}").fetchone()
            sig.append((t, r[0], r[1]))
        except Exception:
            sig.append((t, None, None))
    return tuple(sig)


def _db_path(conn) -> str:
    try:
        with _conn_lock:
            rows = conn.execute("PRAGMA database_list").fetchall()
        for r in rows:
            if r[1] == "main":
                return r[2] or ""
    except Exception:
        pass
    return ""


def collecting() -> dict:
    """The answer while nothing has ever been computed (the shape of 'not enough data')."""
    return {"nights": 0, "min_n": smalln.MIN_N, "fdr_q": FDR_Q, "min_d": MIN_D,
            "method": "", "outcomes": [{"key": k, "label": v[0], "unit": v[1], "better": v[2]}
                                       for k, v in OUTCOMES.items()],
            "matrix": [], "findings": [], "not_enough": [], "comparisons": 0,
            "summary": "Still working out your patterns (collecting data).",
            "computed": False, "computing": True, "computed_at": None}


def _stamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _kv_load(conn, days) -> Optional[dict]:
    if days is not None:
        return None
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        if not row or not row[0]:
            return None
        got = json.loads(row[0])
        if isinstance(got, dict) and isinstance(got.get("out"), dict) and got.get("sig"):
            return got
    except Exception:
        pass
    return None


def _kv_save(conn, days, sig: tuple, computed_at: str, out: dict) -> None:
    if days is not None:
        return
    try:
        body = json.dumps({"sig": [list(x) if isinstance(x, tuple) else x for x in sig],
                           "computed_at": computed_at, "out": out}, default=str)
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (KV_KEY, body))
        conn.commit()
    except Exception:
        pass


def _sig_list(sig: tuple) -> list:
    return [list(x) if isinstance(x, tuple) else x for x in sig]


def _entry(conn, days) -> Optional[tuple]:
    """The newest stored analysis: ``(monotonic, out, sig_list, computed_at)`` from memory, else
    from settings_kv (a restarted process serves it at once). None when never computed."""
    ck = (_db_path(conn), days)
    with _cache_lock:
        hit = _cache.get(ck)
    if hit:
        return hit
    got = _kv_load(conn, days)
    if not got:
        return None
    out = dict(got["out"])
    out.setdefault("computed_at", got.get("computed_at"))
    # a loaded result is as old as it says it is
    try:
        age = max(0.0, (datetime.now() - datetime.fromisoformat(got["computed_at"])
                        ).total_seconds())
    except Exception:
        age = REFRESH_S
    hit = (time.monotonic() - age, out, got["sig"], got.get("computed_at"))
    with _cache_lock:
        _cache.setdefault(ck, hit)
        return _cache[ck]


def _is_fresh(hit: tuple, sig: tuple) -> bool:
    return hit[2] == _sig_list(sig) and time.monotonic() - hit[0] < REFRESH_S


def _compute_and_store(conn, today: date, days, sig: tuple) -> dict:
    out = _analyse(conn, today, days)
    at = _stamp()
    out["computed_at"] = at
    out.setdefault("computed", True)
    with _cache_lock:
        _cache[(_db_path(conn), days)] = (time.monotonic(), out, _sig_list(sig), at)
    _kv_save(conn, days, sig, at, out)
    return out


def _single_flight(conn, today: date, days, sig: tuple) -> dict:
    """One computation per analysis, however many callers ask at once; the rest share it."""
    key = (_db_path(conn) or id(conn), days)
    with _cache_lock:
        fl = _flights.get(key)
        leader = fl is None
        if leader:
            fl = _flights[key] = _Flight()
    if not leader:
        fl.done.wait()
        if fl.error is not None:
            raise fl.error
        return fl.result
    try:
        hit = _entry(conn, days)          # someone may have finished while we queued
        if hit and _is_fresh(hit, sig):
            fl.result = hit[1]
        else:
            fl.result = _compute_and_store(conn, today, days, sig)
        return fl.result
    except BaseException as exc:
        fl.error = exc
        raise
    finally:
        with _cache_lock:
            _flights.pop(key, None)
        fl.done.set()


def refresh_async(conn, today: Optional[date] = None, days: Optional[int] = None,
                  force: bool = False) -> Optional[threading.Thread]:
    """Recompute in a background thread (its own connection), unless one is already running or
    one started a moment ago. Never blocks. Returns the thread it started, else None."""
    today = today or datetime.now().date()
    path = _db_path(conn)
    if not path:
        return None                        # an in-memory database cannot be shared with a thread
    key = (path, days)
    with _cache_lock:
        if key in _flights:
            return None
        if not force and time.monotonic() - _last_kick.get(key, -1e9) < MIN_GAP_S:
            return None
        _last_kick[key] = time.monotonic()
    if OFFLOAD is not None:
        job = OFFLOAD(path, today, days)
        if job is not None:
            return job

    def run() -> None:
        from sleepctl.learning.heavy import HEAVY
        from sleepctl.storage import schema
        c = None
        try:
            with HEAVY:
                c = schema.connect_light(path, check_same_thread=False)
                analyse(c, today=today, days=days, use_cache=True, block=True)
        except Exception as exc:
            log.warning("drivers refresh failed: %s", type(exc).__name__)
        finally:
            try:
                if c is not None:
                    c.close()
            except Exception:
                pass
    th = threading.Thread(target=run, name="drivers-refresh", daemon=True)
    th.start()
    return th


def stored(conn, today: Optional[date] = None, days: Optional[int] = None) -> Optional[dict]:
    """What is stored, with ``computed_at`` and ``fresh``; None when never computed. Never
    computes."""
    today = today or datetime.now().date()
    hit = _entry(conn, days)
    if not hit:
        return None
    return {"out": hit[1], "computed_at": hit[3], "fresh": _is_fresh(hit, _signature(conn, today))}


# ------------------------------------------------------------------ analysis
def analyse(conn, today: Optional[date] = None, days: Optional[int] = None,
            use_cache: bool = True, block: Optional[bool] = None) -> dict:
    """The analysis.

    ``use_cache=False``: compute now, store nothing (tests, one-off callers).
    ``block=True`` (default outside an HTTP read): the stored result while it is fresh, else compute it here; callers
    that ask at the same time share one computation. For background work.
    ``block=False`` (default inside an HTTP read, see ``READER``): for a request path. Returns what is stored AT ONCE (even if stale; a
    background refresh is started), and only when nothing was ever stored waits up to
    ``FIRST_WAIT_S`` for the first result, then returns :func:`collecting`.
    """
    today = today or datetime.now().date()
    if not use_cache:
        return _analyse(conn, today, days)
    if block is None:
        block = not READER.get()
    sig = _signature(conn, today)
    hit = _entry(conn, days)
    if hit and _is_fresh(hit, sig):
        return hit[1]
    if block:
        return _single_flight(conn, today, days, sig)
    if hit:                                    # stale: serve it, refresh behind it
        refresh_async(conn, today, days)
        return hit[1]
    if not _db_path(conn):
        return _single_flight(conn, today, days, sig)
    th = refresh_async(conn, today, days, force=True)
    if th is None:
        # nothing can run in the background here (in-memory database, or a refresh is already
        # on its way): join the single flight only for a short time
        hit = _entry(conn, days)
        return hit[1] if hit else collecting()
    th.join(FIRST_WAIT_S)
    hit = _entry(conn, days)
    return hit[1] if hit else collecting()


def _analyse(conn, today: date, days: Optional[int]) -> dict:
    from sleepctl.learning.disruptors import permutation_p
    rows = frame(conn, today=today, days=days)
    out = {"nights": len(rows), "min_n": smalln.MIN_N, "fdr_q": FDR_Q, "min_d": MIN_D,
           "method": ("Nights with vs without each factor (dose factors split at your median); "
                      "Mann-Whitney test, Benjamini-Hochberg false-discovery control across "
                      "every comparison, bootstrap 95% CI, permutation check."),
           "outcomes": [{"key": k, "label": v[0], "unit": v[1], "better": v[2]}
                        for k, v in OUTCOMES.items()],
           "matrix": [], "findings": [], "not_enough": []}
    cells: List[dict] = []
    for fkey, (flabel, kind, _) in FACTORS.items():
        thr, side = _split(rows, fkey, kind)
        yes = [r for r in rows if side(r) is True]
        no = [r for r in rows if side(r) is False]
        entry = {"factor": fkey, "label": flabel, "kind": kind,
                 "threshold": None if thr is None else round(thr, 2),
                 "when": _when(fkey, thr), "n_with": len(yes), "n_without": len(no),
                 "cells": []}
        if len(yes) < smalln.MIN_N or len(no) < smalln.MIN_N:
            entry["status"] = "not_enough"
            entry["sentence"] = (f"Not enough data yet (n={len(yes)} vs {len(no)}; needs "
                                 f"{smalln.MIN_N} nights each side).")
            out["not_enough"].append({"factor": fkey, "label": flabel, "n_with": len(yes),
                                      "n_without": len(no)})
            out["matrix"].append(entry)
            continue
        entry["status"] = "ok"
        for okey, (olabel, unit, better) in OUTCOMES.items():
            na = [(r["date"], float(r[okey])) for r in yes if nm.finite(r.get(okey)) is not None]
            nb = [(r["date"], float(r[okey])) for r in no if nm.finite(r.get(okey)) is not None]
            a = [v for _, v in na]
            b = [v for _, v in nb]
            cell = {"outcome": okey, "label": olabel, "unit": unit, "n_with": len(a),
                    "n_without": len(b), "with_mean": None, "without_mean": None,
                    "effect": None, "ci": None, "d": None, "p": None, "q": None,
                    "significant": False}
            if len(a) < smalln.MIN_N or len(b) < smalln.MIN_N:
                cell["sentence"] = f"Not enough data yet (n={len(a)} vs {len(b)})."
            else:
                ci = smalln.bootstrap_diff_ci(a, b, iters=CI_ITERS)
                d = smalln.cohens_d(a, b)
                cell.update({"with_mean": round(statistics.fmean(a), 2),
                             "without_mean": round(statistics.fmean(b), 2),
                             "effect": round(ci[0], 2), "ci": [round(ci[1], 2), round(ci[2], 2)],
                             "d": None if d is None else round(d, 2),
                             "p": mann_whitney_p(a, b), "_a": a, "_b": b,
                             "_nights": ([(d, True, v) for d, v in na]
                                         + [(d, False, v) for d, v in nb]),
                             "_when": entry["when"], "_better": better})
                cells.append(cell)
            entry["cells"].append(cell)
        out["matrix"].append(entry)
    qs = bh_qvalues([c["p"] for c in cells])
    for c, q in zip(cells, qs):
        c["q"] = round(q, 4)
        c["p"] = round(c["p"], 4)
        a, b = c.pop("_a"), c.pop("_b")
        nights = c.pop("_nights", [])
        # the per-night outcome values behind the cell, newest first (at most MAX_NIGHTS)
        nights = sorted(nights, key=lambda t: t[0], reverse=True)[:MAX_NIGHTS]
        c["_nights_out"] = [{"date": d, "with": w, "value": round(v, 2)} for d, w, v in nights]
        when, better = c.pop("_when"), c.pop("_better")
        sig = (q < FDR_Q and c["ci"] is not None and (c["ci"][0] > 0 or c["ci"][1] < 0)
               and c["d"] is not None and abs(c["d"]) >= MIN_D)
        if sig:
            perm = permutation_p(a, b)
            sig = perm < 0.05
            c["perm_p"] = round(perm, 4)
        if sig:
            diff, lo, hi = smalln.bootstrap_diff_ci(a, b, iters=FINDING_CI_ITERS)
            c["ci"] = [round(lo, 2), round(hi, 2)]
            c["significant"] = True
            c["worse"] = (diff * better) < 0
            c["size"] = smalln.d_word(c["d"])
            c["sentence"] = _sentence(when, c["label"], c["unit"], diff, lo, hi,
                                      len(a), len(b))
        else:
            c["sentence"] = f"No clear link yet (n={len(a)} vs {len(b)})."
    for entry in out["matrix"]:
        for c in entry["cells"]:
            nights_out = c.pop("_nights_out", [])
            if c.get("significant"):
                out["findings"].append({"factor": entry["factor"], "factor_label": entry["label"],
                                        **{k: c.get(k) for k in (
                                            "outcome", "label", "unit", "effect", "ci",
                                            "n_with", "n_without", "with_mean", "without_mean",
                                            "d", "size", "p", "q", "worse", "sentence")},
                                        "nights": nights_out})
    out["findings"].sort(key=lambda f: (f["q"], -abs(f["d"] or 0)))
    judged = len(cells)
    out["comparisons"] = judged
    if not rows:
        out["summary"] = "Not enough data yet (n=0 nights)."
    elif not judged:
        out["summary"] = (f"Not enough data yet (n={len(rows)} nights): each factor needs "
                          f"{smalln.MIN_N} nights with and {smalln.MIN_N} without.")
    elif not out["findings"]:
        out["summary"] = (f"No clear personal effect yet across {judged} comparisons on "
                          f"{len(rows)} nights.")
    else:
        out["summary"] = (f"{len(out['findings'])} clear effect"
                          f"{'s' if len(out['findings']) != 1 else ''} across {judged} "
                          f"comparisons on {len(rows)} nights.")
    return out


def snapshot(conn) -> dict:
    """Counts only (for the public health snapshot): never a value or a factor's direction."""
    with _cache_lock:
        hits = list(_cache.values())
    if not hits:
        return {"computed": False}
    res = hits[-1][1]
    return {"computed": True, "nights": res.get("nights"), "comparisons": res.get("comparisons"),
            "findings": len(res.get("findings") or [])}


__all__ = ["analyse", "frame", "mann_whitney_p", "bh_qvalues", "snapshot", "FACTORS",
           "OUTCOMES", "FDR_Q"]
