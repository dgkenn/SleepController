"""Computing, storing and summarising the personal biomarkers (docs/BIOMARKERS.md).

``run(conn)`` computes every marker for every date it can, newest first, and stores one row per
(date, marker) in ``biomarkers``. The first run backfills all available history (bounded by
``MAX_DAYS`` and an optional time budget; a run that stops early resumes where it left off);
later runs recompute the last ``RECENT_DAYS`` (late uploads -- Apple's stages and readings
arrive the next morning) and continue any unfinished backfill. A date that no longer has the
data for a marker has its row removed, so the table never keeps a value its inputs disowned.

``summary(conn)`` is the API view: latest value, your 30/90-day baseline, status against it,
30-day trend, evidence. ``snapshot(conn)`` is the PUBLIC view: keys, status counts and
coverage only -- never a value.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from sleepctl.biomarkers import baseline as B
from sleepctl.biomarkers import estimators as E
from sleepctl.biomarkers import sources as S
from sleepctl.biomarkers.catalog import BY_KEY, DAY_KEYS, MARKERS, NIGHT_KEYS

MAX_DAYS = 400
RECENT_DAYS = 10
STALE_H = 26.0
LATEST_MAX_AGE_D = 30
#: Day markers that are a single reading the phone/Watch delivered (fine for today already).
POINT_KEYS = ("resting_hr", "vo2max", "hr_recovery", "walking_speed", "walking_step_length",
              "walking_steadiness", "walking_asymmetry", "walking_double_support", "walking_hr",
              "six_minute_walk")

DDL = """
CREATE TABLE IF NOT EXISTS biomarkers (
    date TEXT NOT NULL,        -- night date (noon rule) for night markers, local date otherwise
    key TEXT NOT NULL,
    value REAL NOT NULL,
    quality TEXT,              -- good | fair | low | approximate
    n INTEGER,                 -- how much data the value rests on (beats, windows, readings...)
    meta TEXT,                 -- JSON: src (input source) and marker-specific details
    computed TEXT,             -- UTC ISO
    PRIMARY KEY (date, key)
);
CREATE INDEX IF NOT EXISTS idx_biomarkers_key_date ON biomarkers(key, date);
CREATE TABLE IF NOT EXISTS biomarker_runs (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    ts TEXT,                   -- UTC ISO of the last run
    state TEXT                 -- JSON: backfill progress + latest insufficiency reasons
);
"""


def ensure_schema(conn) -> None:
    conn.executescript(DDL)


class R:
    """A computed value."""
    __slots__ = ("value", "quality", "n", "meta")

    def __init__(self, value: float, quality: str = "good", n: int = 0, meta: Optional[dict] = None):
        self.value, self.quality, self.n, self.meta = float(value), quality, int(n), meta or {}


class X:
    """Not computable for this date, and why."""
    __slots__ = ("reason",)

    def __init__(self, reason: str):
        self.reason = reason


def _q_by(amount: float, good: float, fair: float) -> str:
    return "good" if amount >= good else ("fair" if amount >= fair else "low")


def _median(xs: Sequence[float]) -> float:
    return float(statistics.median(xs))


# --------------------------------------------------------------------------------- caches
class _Cache:
    def __init__(self, conn):
        self.conn = conn
        self._sleep: Dict[str, Optional[dict]] = {}
        self._steps: Dict[str, Optional[List[float]]] = {}

    def sleep(self, night: str) -> Optional[dict]:
        if night not in self._sleep:
            try:
                self._sleep[night] = S.sleep_night(self.conn, night)
            except Exception:
                self._sleep[night] = None
        return self._sleep[night]

    def steps(self, day: str) -> Optional[List[float]]:
        if day not in self._steps:
            try:
                self._steps[day] = S.hourly_steps(self.conn, day)
            except Exception:
                self._steps[day] = None
        return self._steps[day]


# ------------------------------------------------------------------------------ the night
def _asleep(samples, segs):
    awake = [(a, b) for a, b, s in segs if s == "awake"]
    return [(t, v) for t, v in samples if not any(a <= t < b for a, b in awake)]


def night_markers(conn, night: str, cache: Optional[_Cache] = None) -> Dict[str, object]:
    cache = cache or _Cache(conn)
    res: Dict[str, object] = {}
    sleep = cache.sleep(night)
    if sleep is None:
        for k in NIGHT_KEYS:
            res[k] = X("no main sleep episode (>= 2 h asleep) recorded for this night")
        return res
    on, off = sleep["onset"], sleep["offset"]
    dur = max(1.0, off - on)
    sleep_meta = {"sleep_src": sleep["src"]}

    # ---- beat-pattern markers ----------------------------------------------------------
    bts, bsrc = S.beats(conn, on, off)
    runs, st = E.clean_runs(bts)
    rr_runs = [[r for _, r in run] for run in runs]
    clean_min = st["clean_s"] / 60.0
    if not bts:
        why = "no beat intervals recorded during the sleep episode"
    elif not runs:
        why = (f"beats too sparse: no clean continuous run >= 5 min ({st['n_beats']} beats, "
               f"longest clean run {st['longest_run_s'] / 60.0:.1f} min)")
    else:
        why = ""
    bmeta = {"src": bsrc, "clean_min": round(clean_min, 1), "runs": len(runs),
             "beats_dropped": st["n_dropped"], **sleep_meta}
    qb = _q_by(clean_min, 60.0, 20.0)
    if runs:
        dc, n_anchor = E.deceleration_capacity(rr_runs)
        res["deceleration_capacity"] = (R(dc, qb, n_anchor, dict(bmeta))
                                        if dc is not None and n_anchor >= 50
                                        else X(f"too few deceleration anchors ({n_anchor})"))
        fr = E.fragmentation(rr_runs)
        res["hr_fragmentation"] = (R(fr["pip"], qb, sum(len(r) for r in rr_runs),
                                     {**bmeta, "ials": round(fr["ials"], 4),
                                      "pss": round(fr["pss"], 2), "pas": round(fr["pas"], 2)})
                                   if fr else X("too few clean intervals"))
        alphas = [(a, len(r)) for r in rr_runs if (a := E.dfa_alpha1(r)) is not None]
        if alphas:
            alphas.sort()
            half, acc, med = sum(w for _, w in alphas) / 2.0, 0, alphas[-1][0]
            for a, w in alphas:
                acc += w
                if acc >= half:
                    med = a
                    break
            res["dfa_alpha1"] = R(med, qb, len(alphas), {**bmeta, "runs_used": len(alphas)})
        else:
            res["dfa_alpha1"] = X("no clean run with >= 100 beats")
    else:
        for k in ("deceleration_capacity", "hr_fragmentation", "dfa_alpha1"):
            res[k] = X(why)

    # 5-min RMSSD windows, labelled by stage
    stsegs, stsrc = S.stage_segments(conn, night, sleep)
    wins = []
    for run in runs:
        for seg in E.segments(run):
            r = E.rmssd([v for _, v in seg])
            if r is not None:
                lo_t = seg[0][0] - seg[0][1] / 1000.0
                wins.append((S.stage_at(stsegs, lo_t, seg[-1][0]), r))
    live_hrv = [(t, v, s) for t, v, s in S.live_rows(conn, on, off, "hrv") if 3.0 <= v <= 300.0]
    if wins:
        res["hrv_night_rmssd"] = R(_median([r for _, r in wins]), _q_by(len(wins), 12, 4),
                                   len(wins), {**bmeta, "src": f"beats:{bsrc}"})
    else:
        sl = [v for _, v, s in live_hrv if s in S.SLEEP_STAGES]
        sdnn = [v for _, v, _ in S.apple(conn, "hrv_sdnn", on, off + 1)]
        if len(sl) >= 10:
            res["hrv_night_rmssd"] = R(_median(sl), "approximate", len(sl),
                                       {"src": "live_hrv", **sleep_meta})
        elif sdnn:
            res["hrv_night_rmssd"] = R(statistics.fmean(sdnn), "approximate", len(sdnn),
                                       {"src": "apple_sdnn", "metric": "SDNN", **sleep_meta})
        else:
            res["hrv_night_rmssd"] = X(why or "no 5-min clean beat window")
    deep = [r for s, r in wins if s == "deep"]
    nrem = [r for s, r in wins if s in ("core", "deep")]
    rem = [r for s, r in wins if s == "rem"]
    smeta = {**bmeta, "src": f"beats:{bsrc}", "stages": stsrc}
    lv = {s: [v for _, v, x in live_hrv if x == s] for s in ("core", "deep", "rem")}
    if len(deep) >= 2:
        res["hrv_deep_rmssd"] = R(_median(deep), _q_by(len(deep), 6, 3), len(deep), smeta)
    elif not wins and len(lv["deep"]) >= 10:
        res["hrv_deep_rmssd"] = R(_median(lv["deep"]), "approximate", len(lv["deep"]),
                                  {"src": "live_hrv", "stages": "live", **sleep_meta})
    else:
        res["hrv_deep_rmssd"] = X(why or f"{len(deep)} clean 5-min window(s) in deep sleep "
                                         f"(need 2; stages from {stsrc})")
    if len(nrem) >= 2 and len(rem) >= 2:
        res["hrv_nrem_rem_ratio"] = R(_median(nrem) / _median(rem),
                                      _q_by(min(len(nrem), len(rem)), 6, 3),
                                      len(nrem) + len(rem), smeta)
    elif not wins and len(lv["core"] + lv["deep"]) >= 10 and len(lv["rem"]) >= 10:
        res["hrv_nrem_rem_ratio"] = R(_median(lv["core"] + lv["deep"]) / _median(lv["rem"]),
                                      "approximate", len(lv["core"] + lv["deep"] + lv["rem"]),
                                      {"src": "live_hrv", "stages": "live", **sleep_meta})
    else:
        res["hrv_nrem_rem_ratio"] = X(why or f"{len(nrem)} NREM and {len(rem)} REM clean 5-min "
                                             f"windows (need 2 each; stages from {stsrc})")

    # cardiopulmonary coupling: beat runs x breathing waveform
    if runs:
        cwins, kinds = [], set()
        for run in runs:
            wave, kind = S.breathing_wave(conn, run[0][0] - run[0][1] / 1000.0, run[-1][0])
            if wave:
                kinds.add(kind)
                cwins += E.cpc_windows(run, wave)
        if cwins:
            res["cpc_hfc_fraction"] = R(E.hfc_fraction(cwins), _q_by(len(cwins), 12, 4),
                                        len(cwins), {**bmeta, "resp_src": sorted(kinds),
                                                     "windows": len(cwins)})
        else:
            res["cpc_hfc_fraction"] = X("no breathing waveform (Watch wrist motion or phone "
                                        "sonar) overlapping a >= 256 s clean beat run")
    else:
        res["cpc_hfc_fraction"] = X(why)

    # ---- heart rate across the night ---------------------------------------------------
    hr, hsrc = S.night_hr(conn, on, off)
    hr = [(t, v) for t, v in _asleep(hr, sleep["segs"]) if 25.0 <= v <= 200.0]
    bins = {int((t - on) // 300) for t, _ in hr}
    cover = len(bins) / max(1.0, math.ceil(dur / 300.0))
    cover = min(1.0, cover)
    hmeta = {"src": hsrc, "coverage": round(cover, 2), **sleep_meta}
    if len(hr) >= 30 and cover >= 0.5:
        qh = _q_by(cover, 0.85, 0.65)
        nad = E.rolling_nadir(hr)
        if nad:
            res["nadir_hr"] = R(nad[1], qh, len(hr), dict(hmeta))
            res["nadir_timing"] = R(min(1.0, max(0.0, (nad[0] - on) / dur)), qh, len(hr),
                                    dict(hmeta))
        else:
            res["nadir_hr"] = res["nadir_timing"] = X("no 5-minute stretch with enough readings")
        night_mean = statistics.fmean(v for _, v in hr)
        dlo, _ = S.day_window(night)
        day = S.apple(conn, "heart_rate", dlo + 10 * 3600, dlo + 20 * 3600)
        byh: Dict[int, List[float]] = {}
        for t, v, _ in day:
            if 25.0 <= v <= 220.0:
                byh.setdefault(int((t - dlo) // 3600), []).append(v)
        if len(byh) >= 6:
            day_mean = statistics.fmean(_median(v) for v in byh.values())
            res["nocturnal_hr_dip"] = R(100.0 * (day_mean - night_mean) / day_mean,
                                        "good" if len(byh) >= 9 else "fair", len(hr) + len(day),
                                        {**hmeta, "day_hours": len(byh)})
        else:
            res["nocturnal_hr_dip"] = X(f"daytime heart rate in {len(byh)} of the 10 hours "
                                        f"10:00-20:00 (need 6)")
    else:
        why_hr = (f"heart rate covers {cover:.0%} of the sleep episode (need 50 %)"
                  if hr else "no heart rate during the sleep episode")
        for k in ("nadir_hr", "nadir_timing", "nocturnal_hr_dip"):
            res[k] = X(why_hr)

    # ---- breathing -----------------------------------------------------------------------
    rr_apple = [v for _, v, _ in S.apple(conn, "respiratory_rate", on, off) if 4.0 <= v <= 40.0]
    rr_live = [v for _, v, s in S.live_rows(conn, on, off, "respiratory_rate")
               if 4.0 <= v <= 40.0 and s in S.SLEEP_STAGES]
    if len(rr_apple) >= 3:
        res["resp_rate_night"] = R(_median(rr_apple), _q_by(len(rr_apple), 10, 5),
                                   len(rr_apple), {"src": "apple", **sleep_meta})
    elif len(rr_live) >= 10:
        res["resp_rate_night"] = R(_median(rr_live), _q_by(len(rr_live), 60, 20), len(rr_live),
                                   {"src": "live", **sleep_meta})
    else:
        rates, kind = S.breathing_rate(conn, on, off)
        if len(rates) >= 10:
            res["resp_rate_night"] = R(_median(rates), _q_by(len(rates), 60, 20), len(rates),
                                       {"src": kind, **sleep_meta})
        else:
            res["resp_rate_night"] = X("fewer than 3 Apple / 10 live breathing-rate readings "
                                       "during the sleep episode")
    bd = S.apple(conn, "breathing_disturbances", on - 3 * 3600, off + 14 * 3600)
    res["breathing_disturbances"] = (R(bd[-1][1], "good", len(bd), {"src": "apple"}) if bd
                                     else X("no Apple breathing-disturbance value for this night"))
    spo2 = [v * 100.0 if v <= 1.0 else v for _, v, _ in S.apple(conn, "spo2", on, off)]
    spo2 = [v for v in spo2 if 50.0 <= v <= 100.0]
    if len(spo2) >= 3:
        sm = {"src": "apple", "readings": len(spo2), "note": "sparse spot readings: approximate",
              **sleep_meta}
        res["spo2_min"] = R(min(spo2), "approximate", len(spo2), dict(sm))
        res["spo2_below90"] = R(100.0 * sum(1 for v in spo2 if v < 90.0) / len(spo2),
                                "approximate", len(spo2), dict(sm))
    else:
        res["spo2_min"] = res["spo2_below90"] = X(f"{len(spo2)} SpO2 reading(s) during the "
                                                  f"sleep episode (need 3)")

    # ---- wrist temperature ---------------------------------------------------------------
    wt = S.apple(conn, "wrist_temp", on - 3600, off + 12 * 3600)
    if wt:
        v = wt[-1][1]
        if -5.0 <= v <= 5.0:
            res["wrist_temp_deviation"] = R(v, "good", 1, {"src": "apple_deviation"})
        else:
            prior: Dict[str, float] = {}
            for t, pv, _ in S.apple(conn, "wrist_temp", on - 31 * 86400, on - 6 * 3600):
                if pv > 5.0:
                    prior[S.night_date_of(t)] = pv
            if len(prior) >= 5:
                res["wrist_temp_deviation"] = R(v - _median(list(prior.values())),
                                                _q_by(len(prior), 14, 5), len(prior) + 1,
                                                {"src": "absolute_vs_30n", "nights": len(prior)})
            else:
                res["wrist_temp_deviation"] = X(f"{len(prior)} earlier nights with wrist "
                                                f"temperature in the last 30 (need 5)")
    else:
        res["wrist_temp_deviation"] = X("no sleeping wrist temperature for this night")

    # ---- noise -------------------------------------------------------------------------
    env = [v for _, v, _ in S.apple(conn, "env_audio", on, off) if 0.0 <= v <= 140.0]
    levels, spikes = S.phone_noise(conn, on, off)
    nmeta = {"spikes_per_h": round(spikes / (dur / 3600.0), 2), **sleep_meta}
    if len(env) >= 3:
        res["night_noise"] = R(E.energy_mean_db(env), _q_by(len(env), 12, 4), len(env),
                               {"src": "apple_dba", "unit": "dBA", **nmeta})
    elif len(levels) >= 10:
        res["night_noise"] = R(E.energy_mean_db(levels), "approximate", len(levels),
                               {"src": "phone_dbfs", "unit": "dBFS (uncalibrated)", **nmeta})
    else:
        res["night_noise"] = X("no environmental audio (Watch) or nightstand-phone noise "
                               "levels during the sleep episode")
    res.pop("hrv_stability", None)            # derived later from the stored nights
    return res


def hrv_stability(rows: Sequence[Tuple[str, float, dict]], night: str) -> object:
    """7-night CV (%) of ln night RMSSD, same source as ``night``'s value."""
    have = {d: (v, m) for d, v, m in rows}
    if night not in have:
        return X("no night HRV for this night")
    src = have[night][1].get("src")
    d0 = date.fromisoformat(night)
    vals = []
    for k in range(7):
        d = (d0 - timedelta(days=k)).isoformat()
        if d in have and have[d][1].get("src") == src and have[d][0] > 1.0:
            vals.append(math.log(have[d][0]))
    if len(vals) < 5:
        return X(f"{len(vals)} of the last 7 nights with night HRV from the same source (need 5)")
    m = statistics.fmean(vals)
    return R(100.0 * statistics.stdev(vals) / m, "good" if len(vals) == 7 else "fair",
             len(vals), {"src": src})


# -------------------------------------------------------------------------------- the day
def _unit(kind: str, v: float, units: str) -> Optional[float]:
    u = (units or "").lower().replace(" ", "")
    if kind == "walking_speed":
        if "km" in u:
            return v / 3.6
        if "mi" in u or "mph" in u:
            return v * 0.44704
        return v / 3.6 if (not u and v > 4.0) else v
    if kind == "walking_step_length":
        if u in ("m", "meter", "meters"):
            return v * 100.0
        if u in ("in", "inch", "inches"):
            return v * 2.54
        if u in ("ft", "feet"):
            return v * 30.48
        return v * 100.0 if (not u and v < 3.0) else v
    if kind == "six_minute_walk":
        if u == "km":
            return v * 1000.0
        if u in ("mi", "mile", "miles"):
            return v * 1609.344
        if u in ("ft", "feet"):
            return v * 0.3048
        if u in ("yd", "yard", "yards"):
            return v * 0.9144
        return v
    if kind in ("walking_steadiness", "walking_asymmetry", "walking_double_support"):
        return v * 100.0 if v <= 1.0 else v
    return v


_POINT_KIND = {"resting_hr": "resting_heart_rate", "vo2max": "vo2_max",
               "walking_speed": "walking_speed", "walking_step_length": "walking_step_length",
               "walking_steadiness": "walking_steadiness", "walking_asymmetry": "walking_asymmetry",
               "walking_double_support": "walking_double_support", "walking_hr": "walking_hr",
               "six_minute_walk": "six_minute_walk"}
_POINT_RANGE = {"resting_hr": (25, 150), "vo2max": (10, 90), "walking_speed": (0.1, 3.0),
                "walking_step_length": (20, 150), "walking_steadiness": (0, 100),
                "walking_asymmetry": (0, 100), "walking_double_support": (0, 100),
                "walking_hr": (40, 200), "six_minute_walk": (50, 1200)}


def day_markers(conn, day: str, cache: Optional[_Cache] = None, partial: bool = False
                ) -> Dict[str, object]:
    """Day markers for a local date. ``partial`` (today): only single-reading markers."""
    cache = cache or _Cache(conn)
    res: Dict[str, object] = {}
    lo, hi = S.day_window(day)
    for key, kind in _POINT_KIND.items():
        rows = S.apple(conn, kind, lo, hi)
        vals = [u for _, v, ex in rows
                if (u := _unit(kind, v, str(ex.get("units") or ""))) is not None
                and _POINT_RANGE[key][0] <= u <= _POINT_RANGE[key][1]]
        res[key] = (R(statistics.fmean(vals), "good", len(vals), {"src": "apple"}) if vals
                    else X(f"no Apple {kind.replace('_', ' ')} value that day"))
    hrr = [v for _, v, _ in S.apple(conn, "hr_recovery", lo, hi) if 0.0 < v <= 100.0]
    if hrr:
        res["hr_recovery"] = R(statistics.fmean(hrr), "good", len(hrr), {"src": "apple"})
    else:
        try:
            from sleepctl.learning.fitness_trend import workout_recoveries
            recs = [r.hrr1 for r in workout_recoveries(
                conn, datetime.fromtimestamp(lo, timezone.utc), datetime.fromtimestamp(hi, timezone.utc))
                if r.hrr1 is not None]
        except Exception:
            recs = []
        res["hr_recovery"] = (R(statistics.fmean(recs), "fair", len(recs), {"src": "computed"})
                              if recs else X("no workout with a measurable 1-minute recovery"))
    if partial:
        for k in DAY_KEYS:
            if k not in POINT_KEYS:
                res.pop(k, None)
        return res

    dl = [v for _, v, _ in S.apple(conn, "daylight", lo, hi) if 0.0 <= v <= 1440.0]
    res["daylight_minutes"] = (R(min(1440.0, sum(dl)), "good", len(dl), {"src": "apple"}) if dl
                               else X("no daylight readings that day"))

    hh = S.hourly_hr(conn, lo, hi)
    if len(hh) >= 18:
        c = E.cosinor([h + 0.5 for h in sorted(hh)], [_median(hh[h]) for h in sorted(hh)])
        if c:
            cm = {"src": "apple+live", "mesor": round(c["mesor"], 1), "r2": round(c["r2"], 3),
                  "hours": len(hh)}
            q = "good" if len(hh) >= 22 else "fair"
            res["hr_cosinor_amplitude"] = R(c["amplitude"], q, len(hh), dict(cm))
            res["hr_acrophase"] = R(c["acrophase_h"], q, len(hh), dict(cm))
    if "hr_cosinor_amplitude" not in res:
        res["hr_cosinor_amplitude"] = res["hr_acrophase"] = X(
            f"heart rate in {len(hh)} of the day's 24 hours (need 18)")

    d0 = date.fromisoformat(day)
    week = [cache.steps((d0 - timedelta(days=k)).isoformat()) for k in range(6, -1, -1)]
    nobs = sum(1 for w in week if w is not None)
    ra = E.rest_activity(week) if nobs >= 5 else None
    if ra:
        rm = {"src": "steps", "days": ra["days"], "m10_start_h": ra["m10_start_h"],
              "l5_start_h": ra["l5_start_h"]}
        q = "good" if nobs == 7 else "fair"
        if ra.get("ra") is not None:
            res["rest_activity_ra"] = R(ra["ra"], q, nobs, dict(rm))
        res["rest_activity_is"] = R(ra["is"], q, nobs, dict(rm))
        if ra.get("iv") is not None:
            res["rest_activity_iv"] = R(ra["iv"], q, nobs, dict(rm))
    for k in ("rest_activity_ra", "rest_activity_is", "rest_activity_iv"):
        res.setdefault(k, X(f"{nobs} of the last 7 days with hourly step data (need 5)"))

    days = []
    for k in range(7, 0, -1):
        n = (d0 - timedelta(days=k)).isoformat()
        sl = cache.sleep(n)
        if sl is None:
            days.append(None)
            continue
        wlo, _ = S.night_window(n)
        arr = [0] * 1440
        for a, b, s in sl["segs"]:
            if s not in S.SLEEP_STAGES:
                continue
            for m in range(max(0, int((a - wlo) // 60)), min(1440, int(math.ceil((b - wlo) / 60)))):
                arr[m] = 1
        days.append(arr)
    sri, pairs = E.sleep_regularity_index(days)
    res["sleep_regularity"] = (R(sri, "good" if pairs >= 6 else "fair", pairs,
                                 {"src": "sleep episodes", "pairs": pairs})
                               if sri is not None and pairs >= 4
                               else X(f"{pairs} pairs of consecutive recorded nights in the last "
                                      f"7 (need 4)"))

    free, work = [], []
    for k in range(28, 0, -1):
        nd = d0 - timedelta(days=k)
        sl = cache.sleep(nd.isoformat())
        if sl is None:
            continue
        wlo, _ = S.night_window(nd.isoformat())
        mid = ((sl["onset"] + sl["offset"]) / 2.0 - wlo) / 3600.0     # hours after noon
        (free if nd.weekday() in (4, 5) else work).append(mid)
    if len(free) >= 2 and len(work) >= 4:
        res["social_jet_lag"] = R(abs(_median(free) - _median(work)),
                                  "good" if len(free) >= 4 else "fair", len(free) + len(work),
                                  {"src": "sleep episodes", "free_nights": len(free),
                                   "work_nights": len(work)})
    else:
        res["social_jet_lag"] = X(f"{len(free)} free and {len(work)} work nights in the last 28 "
                                  f"(need 2 and 4)")
    return res


# ------------------------------------------------------------------------------ storage
def _store(conn, day: str, results: Dict[str, object], now_iso: str) -> Tuple[int, Dict[str, str]]:
    wrote, reasons = 0, {}
    for key, r in results.items():
        if isinstance(r, R) and math.isfinite(r.value):
            conn.execute(
                "INSERT INTO biomarkers (date, key, value, quality, n, meta, computed) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(date, key) DO UPDATE SET value=excluded.value, "
                "quality=excluded.quality, n=excluded.n, meta=excluded.meta, "
                "computed=excluded.computed",
                (day, key, r.value, r.quality, r.n, json.dumps(r.meta, default=str), now_iso))
            wrote += 1
        elif isinstance(r, X):
            conn.execute("DELETE FROM biomarkers WHERE date = ? AND key = ?", (day, key))
            reasons[key] = r.reason
    return wrote, reasons


def _load_state(conn) -> Tuple[Optional[str], dict]:
    try:
        row = conn.execute("SELECT ts, state FROM biomarker_runs WHERE id = 1").fetchone()
    except Exception:
        return None, {}
    if not row:
        return None, {}
    try:
        return row[0], json.loads(row[1] or "{}")
    except Exception:
        return row[0], {}


def _save_state(conn, ts: str, state: dict) -> None:
    conn.execute("INSERT INTO biomarker_runs (id, ts, state) VALUES (1, ?, ?) ON CONFLICT(id) DO "
                 "UPDATE SET ts=excluded.ts, state=excluded.state", (ts, json.dumps(state)))


def series(conn, key: str, days: Optional[int] = None, end: Optional[str] = None
           ) -> List[Tuple[str, float, str, int, dict]]:
    """``(date, value, quality, n, meta)`` ascending for one marker."""
    ensure_schema(conn)
    q = "SELECT date, value, quality, n, meta FROM biomarkers WHERE key = ?"
    args: list = [key]
    if days:
        e = date.fromisoformat(end) if end else date.today()
        q += " AND date >= ?"
        args.append((e - timedelta(days=int(days))).isoformat())
    rows = conn.execute(q + " ORDER BY date", args).fetchall()
    out = []
    for d, v, ql, n, m in rows:
        try:
            meta = json.loads(m) if m else {}
        except Exception:
            meta = {}
        out.append((d, float(v), ql, int(n or 0), meta))
    return out


# ---------------------------------------------------------------------------------- run
def run(conn, now: Optional[datetime] = None, full: bool = False,
        budget_s: Optional[float] = None, max_days: int = MAX_DAYS,
        recent_days: int = RECENT_DAYS) -> dict:
    """Compute and store; returns a small report (counts only)."""
    ensure_schema(conn)
    t_start = time.monotonic()
    now = now or datetime.now()
    today = now.date()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    prev_ts, state = _load_state(conn)
    if full:
        state = {}
    state["started"] = now_iso
    earliest = S.earliest_data_date(conn)
    floor = today - timedelta(days=max_days)
    first = max(date.fromisoformat(earliest), floor) if earliest else today
    recent = [today - timedelta(days=k) for k in range(0, recent_days + 1)]
    done_to = state.get("oldest_done")
    back_from = (date.fromisoformat(done_to) - timedelta(days=1) if done_to
                 else today - timedelta(days=recent_days + 1))
    # the recent window always runs (even before any data: its "why insufficient" is useful)
    todo = list(recent)
    d = back_from
    while d >= first:
        if d not in todo:
            todo.append(d)
        d -= timedelta(days=1)
    cache = _Cache(conn)
    reasons: Dict[str, dict] = state.get("reasons") or {}
    wrote = 0
    processed: List[date] = []
    stopped = False
    newest_seen: Dict[str, str] = {}
    failed: Optional[str] = None
    for d in todo:
        if budget_s is not None and time.monotonic() - t_start > budget_s:
            stopped = True
            break
        ds = d.isoformat()
        results: Dict[str, object] = {}
        if d < today:
            sl = cache.sleep(ds)
            if sl is None or (now.timestamp() - sl["offset"]) >= 20 * 60:
                try:
                    results.update(night_markers(conn, ds, cache))
                except Exception as exc:
                    results.update({k: X(f"error: {type(exc).__name__}") for k in NIGHT_KEYS
                                    if k != "hrv_stability"})
        try:
            results.update(day_markers(conn, ds, cache, partial=(d == today)))
        except Exception as exc:
            results.update({k: X(f"error: {type(exc).__name__}") for k in DAY_KEYS})
        try:
            w, why = _store(conn, ds, results, now_iso)
        except sqlite3.Error as exc:
            # e.g. "database is locked" by the daemon mid-night: stop here and keep what is done
            # (the next run carries on from the saved progress) instead of losing the whole run
            failed = f"store: {type(exc).__name__}"
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            stopped = True
            break
        wrote += w
        for k, r in results.items():
            # the newest date attempted for each marker decides its "why insufficient"
            if k in newest_seen:
                continue
            newest_seen[k] = ds
            if isinstance(r, X):
                reasons[k] = {"date": ds, "reason": r.reason}
            else:
                reasons.pop(k, None)
        processed.append(d)
        if d < today - timedelta(days=recent_days):
            state["oldest_done"] = ds      # the backfill walks back a day at a time
        state["reasons"] = reasons
        # progress is saved with every day, so the app shows values as soon as the recent days
        # are done and a run cut short (a restart, a locked database) loses nothing
        _save_state(conn, now_iso, state)
        conn.commit()
    # derived: HRV stability from the stored night HRV
    if processed:
        lo, hi = min(processed), max(processed)
        rows = [(dd, v, m) for dd, v, _, _, m in series(conn, "hrv_night_rmssd")
                if (lo - timedelta(days=7)).isoformat() <= dd <= hi.isoformat()]
        for d in sorted(processed, reverse=True):
            if d >= today:
                continue
            r = hrv_stability(rows, d.isoformat())
            w, _ = _store(conn, d.isoformat(), {"hrv_stability": r}, now_iso)
            wrote += w
            if "hrv_stability" not in newest_seen:
                newest_seen["hrv_stability"] = d.isoformat()
                if isinstance(r, X):
                    reasons["hrv_stability"] = {"date": d.isoformat(), "reason": r.reason}
                else:
                    reasons.pop("hrv_stability", None)
    backfill = [d for d in processed if d < today - timedelta(days=recent_days)]
    if backfill:
        state["oldest_done"] = min(backfill).isoformat()
    elif not stopped and not done_to:
        state["oldest_done"] = (min(processed).isoformat() if processed else today.isoformat())
    state["complete"] = (not stopped) and bool(state.get("oldest_done")) and (
        date.fromisoformat(state["oldest_done"]) <= first)
    state["earliest"] = first.isoformat()
    state["reasons"] = reasons
    if failed:
        state["last_error"] = failed
    else:
        state.pop("last_error", None)
    _save_state(conn, now_iso if processed else prev_ts, state)
    conn.commit()
    return {"dates": len(processed), "values_written": wrote, "stopped_on_budget": stopped,
            "error": failed,
            "backfill_complete": state["complete"],
            "seconds": round(time.monotonic() - t_start, 1)}


# ------------------------------------------------------------------------------ summary
def _fmt(v: Optional[float], dec: int) -> str:
    if v is None:
        return "-"
    return f"{v:.{dec}f}"


def _explain(m, latest, base, st, trend, reason) -> str:
    if latest is None:
        return f"{m.definition} Not available yet: {reason or 'no data'}."
    unit = f" {m.unit}" if m.unit and m.unit not in ("", "x") else (m.unit or "")
    v = _fmt(latest["value"], m.decimals)
    if st == "insufficient":
        return f"Latest {v}{unit} ({latest['date']}); {reason or 'no usual range yet'}."
    word = {"normal": "within", "high": "above", "low": "below"}[st]
    txt = (f"Latest {v}{unit} ({latest['date']}) is {word} your usual "
           f"{_fmt(base['low'], m.decimals)}-{_fmt(base['high'], m.decimals)}{unit} "
           f"(median {_fmt(base['median'], m.decimals)}, {base['n']} values).")
    if m.good_direction in ("higher", "lower") and st != "normal":
        good = (st == "high") == (m.good_direction == "higher")
        txt += " That is the favourable side." if good else " That is the less favourable side."
    if trend and trend.get("p") is not None and trend["p"] < 0.05:
        dirn = "rising" if trend["slope_per_week"] > 0 else "falling"
        txt += (f" 30-day trend: {dirn} {abs(trend['slope_per_week']):.{m.decimals}f}{unit}"
                f"/week (p={trend['p']:.3f}).")
    return txt


def marker_view(conn, key: str, state: Optional[dict] = None, today: Optional[date] = None) -> dict:
    m = BY_KEY[key]
    today = today or date.today()
    rows = series(conn, key, days=130, end=today.isoformat())
    attempt = ((state or {}).get("reasons") or {}).get(key) or {}
    reason = attempt.get("reason")
    latest = None
    if rows:
        d, v, q, n, meta = rows[-1]
        latest = {"date": d, "value": round(v, max(m.decimals, 0) + 2), "quality": q, "n": n,
                  "src": meta.get("src")}
    src = latest["src"] if latest else None
    same = [(d, v) for d, v, _, _, meta in rows if meta.get("src") == src]
    base30 = base90 = {"median": None, "low": None, "high": None, "n": 0}
    st = "insufficient"
    trend = None
    if latest:
        base30 = B.robust_baseline(B.window(same, latest["date"], 30), m.floor)
        base90 = B.robust_baseline(B.window(same, latest["date"], 90), m.floor)
        use = base30 if base30["n"] >= B.MIN_BASELINE_N else base90
        age = (today - date.fromisoformat(latest["date"])).days
        if age > LATEST_MAX_AGE_D:
            reason = f"no value in the last {LATEST_MAX_AGE_D} days" + (
                f" (newest attempt: {reason})" if reason else "")
        else:
            st = B.status(latest["value"], use)
            if st == "insufficient":
                reason = (f"your usual range needs {B.MIN_BASELINE_N} earlier values from the "
                          f"same source (have {use['n']})")
        trend = B.trend_30d(same, latest["date"])
        base_out = use
    else:
        base_out = base30

    def _rb(b):
        return {"median": None if b["median"] is None else round(b["median"], m.decimals + 2),
                "low": None if b["low"] is None else round(b["low"], m.decimals + 2),
                "high": None if b["high"] is None else round(b["high"], m.decimals + 2),
                "n": b["n"]}
    out = {"key": key, "name": m.name, "group": m.group, "unit": m.unit,
           "latest": latest, "baseline": {**_rb(base_out),
                                          "window_days": 30 if base_out is base30 else 90},
           "baseline_90d": _rb(base90), "status": st, "good_direction": m.good_direction,
           "trend_30d": (None if trend is None else
                         {"slope_per_week": round(trend["slope_per_week"], m.decimals + 3),
                          "p": round(trend["p"], 4), "n": trend["n"]}),
           "evidence": m.evidence(), "min_data": m.min_data, "limits": m.limits,
           "explain": _explain(m, latest, base_out, st, trend, reason)}
    if st == "insufficient":
        out["insufficient_reason"] = reason or ("no value yet" if latest is None
                                                else "not enough history for your usual range")
    if attempt and (latest is None or attempt.get("date", "") > latest["date"]):
        # the newest date tried had no value: say why (e.g. last night's beats were too sparse)
        out["latest_attempt"] = {"date": attempt.get("date"), "reason": attempt.get("reason")}
    if key == "resp_rate_night" and latest and base_out.get("median") is not None:
        out["deviation"] = round(latest["value"] - base_out["median"], 2)
    if latest:
        meta = rows[-1][4]
        out["details"] = {k: v for k, v in meta.items() if k not in ("src",)}
    return out


def summary(conn, today: Optional[date] = None) -> dict:
    ensure_schema(conn)
    last_ts, state = _load_state(conn)
    markers = [marker_view(conn, m.key, state, today) for m in MARKERS]
    return {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "last_run": last_ts, "backfill_complete": bool(state.get("complete")),
            "markers": markers}


def detail(conn, key: str, days: int = 90, today: Optional[date] = None) -> dict:
    ensure_schema(conn)
    _, state = _load_state(conn)
    view = marker_view(conn, key, state, today)
    rows = series(conn, key, days=days, end=(today or date.today()).isoformat())
    return {"key": key, "name": view["name"], "unit": view["unit"],
            "series": [{"date": d, "value": round(v, BY_KEY[key].decimals + 2), "quality": q,
                        "src": meta.get("src")} for d, v, q, _, meta in rows],
            "baseline": view["baseline"], "status": view["status"],
            "trend_30d": view["trend_30d"], "evidence": view["evidence"],
            "explain": view["explain"]}


def snapshot(conn, today: Optional[date] = None) -> dict:
    """PUBLIC: marker keys, status counts and coverage. Never a value, date or baseline."""
    try:
        s = summary(conn, today=today)
        _, state = _load_state(conn)
    except Exception as exc:
        return {"error": type(exc).__name__}
    counts: Dict[str, int] = {}
    for m in s["markers"]:
        counts[m["status"]] = counts.get(m["status"], 0) + 1
    try:
        n_rows = conn.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0]
        n_days = conn.execute("SELECT COUNT(DISTINCT date) FROM biomarkers").fetchone()[0]
    except Exception:
        n_rows = n_days = 0
    return {"keys": [m["key"] for m in s["markers"]],
            "status_counts": counts,
            "coverage": {"markers": len(s["markers"]),
                         "with_data": sum(1 for m in s["markers"] if m["latest"]),
                         "rows_stored": int(n_rows), "days_stored": int(n_days),
                         "backfill_complete": s["backfill_complete"]},
            "insufficient": sorted(m["key"] for m in s["markers"] if m["status"] == "insufficient"),
            "last_run_utc": s["last_run"],
            # why the last run stopped early, by error type only (never a value), and when the
            # last run began: a run that began and never saved is visible here
            "last_error": state.get("last_error"),
            "last_started_utc": state.get("started")}


# ----------------------------------------------------------------------------- freshness
_running = threading.Lock()


def is_stale(conn, max_age_h: float = STALE_H) -> bool:
    try:
        ensure_schema(conn)
    except Exception:
        # can't tell: run (the run itself reports what failed) rather than never run
        return True
    ts, _ = _load_state(conn)
    if not ts:
        return True
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(ts)
    except Exception:
        return True
    return age > timedelta(hours=max_age_h)


def _note_error(open_conn: Callable, why: str) -> None:
    """Keep why a background run failed in its state row (an error type, never a value), for
    the snapshot. Best effort."""
    try:
        c = open_conn()
        try:
            ensure_schema(c)
            ts, state = _load_state(c)
            state["last_error"] = why
            _save_state(c, ts, state)
            c.commit()
        finally:
            c.close()
    except Exception:
        pass


def refresh_in_background(open_conn: Callable, log: Optional[Callable[[str], None]] = None,
                          budget_s: float = 900.0, force: bool = False,
                          max_age_h: float = STALE_H) -> bool:
    """Run ``run()`` on its own thread and connection (``open_conn()`` returns a NEW one) when
    the last run is older than ``max_age_h`` (or ``force``). One line to ``log`` when done,
    counts only. Returns True when a run was started."""
    if not _running.acquire(blocking=False):
        return False
    try:
        if not force:
            c = open_conn()
            try:
                if not is_stale(c, max_age_h):
                    _running.release()
                    return False
            finally:
                c.close()
    except Exception:
        _running.release()
        return False

    def _go():
        try:
            c = open_conn()
            try:
                rep = run(c, budget_s=budget_s)
                if log:
                    log(report_line(rep))
            finally:
                c.close()
        except Exception as exc:
            if log:
                log(f"biomarkers skipped: {type(exc).__name__}")
            _note_error(open_conn, f"run: {type(exc).__name__}")
        finally:
            _running.release()

    threading.Thread(target=_go, name="biomarkers", daemon=True).start()
    return True


def report_line(rep: dict) -> str:
    """The one log line a finished run leaves (counts only)."""
    return (f"biomarkers: {rep['dates']} dates, {rep['values_written']} values "
            f"in {rep['seconds']} s"
            + ("" if rep["backfill_complete"] else " (history backfill continues)")
            + (f"; stopped early ({rep['error']})" if rep.get("error") else ""))


_child: Optional[subprocess.Popen] = None
_child_lock = threading.Lock()


def refresh_in_child(db_path: str, budget_s: float = 900.0, max_age_h: float = STALE_H) -> bool:
    """``refresh_in_background`` for the API: the run is a separate, lower-priority Python
    process (``python -m sleepctl.biomarkers``), not a thread. On a thread the first run's
    history backfill shared the API's interpreter lock with every request, and the Data tab's
    reads took 6-11 s each while it ran instead of 2 s (2026-12-17). True when a run started;
    False when one this process started is still going, or the last run is fresh. The child
    prints the same one line when done."""
    global _child
    with _child_lock:
        if _child is not None and _child.poll() is None:
            return False
        if _running.locked():
            return False
        try:
            from sleepctl.storage import schema as _schema
            c = _schema.connect_light(db_path, check_same_thread=False)
            try:
                if not is_stale(c, max_age_h):
                    return False
            finally:
                c.close()
        except Exception:
            return False
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        env = dict(os.environ)
        env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                 | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
        _child = subprocess.Popen(
            [sys.executable, "-m", "sleepctl.biomarkers", "--db", db_path, "--budget", str(budget_s)],
            env=env, cwd=root, stdin=subprocess.DEVNULL, creationflags=flags)
        return True


__all__ = ["run", "summary", "detail", "snapshot", "series", "night_markers", "day_markers",
           "hrv_stability", "refresh_in_background", "refresh_in_child", "report_line",
           "is_stale", "ensure_schema"]


def trend_series(conn, days: int = 90) -> Dict[str, dict]:
    """Every marker's daily values for the data center's Trends
    (``sleepctl.learning.trends.biomarker_series`` looks for this name):
    ``{key: {label, unit, better (+1 higher / -1 lower / 0 in range), series: [{date, value}]}}``.
    Markers with no values in the window are left out."""
    from sleepctl.biomarkers.catalog import MARKERS
    out: Dict[str, dict] = {}
    for m in MARKERS:
        try:
            rows = series(conn, m.key, days=days)
        except Exception:
            continue
        pts = [{"date": r[0], "value": r[1]} for r in rows if r[1] is not None]
        if not pts:
            continue
        better = {"higher": 1, "lower": -1}.get(m.good_direction, 0)
        out[m.key] = {"label": m.name, "unit": m.unit, "better": better, "series": pts}
    return out
