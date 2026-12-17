"""Last night in full, for the app's data center (GET /datacenter/last-night).

One night assembled from every source the box keeps, without re-deriving anything another
module already owns:

* the hypnogram: the morning consensus (``wearable_consensus``) where it voted, else our live
  stager's labels (``raw_samples``), else Apple's, else Eight Sleep's own (``pod_sleep`` /
  ``eight_nights``), on a 30-s grid; ``stage_source_mix`` says how much came from each;
* awakenings: each awake run inside the sleep period, with the cause the controller logged
  (``events`` code ``awakening``), a sound the nightstand phone heard (``night_events``), a bed
  exit / walking (``raw_samples.presence``, ``actigraphy.gait``), or the bed outside your band;
* heart rate (lowest 5-min level, when, how far through the night), HRV (RMSSD, overall and in
  deep sleep), breathing rate vs your usual, blood oxygen, bed / room temperature, what the bed
  did (``interventions``, ``morning.why``), which sensors covered the night, and how our
  staging agreed with Apple's and Eight Sleep's.

Every field is optional: a night with only Eight Sleep's record still fills the stages and the
5-minute physiology. Read-only; never raises (returns what it could build). Private.
"""

from __future__ import annotations

import statistics
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from sleepctl.learning.night_metrics import (eight_by_night, eight_segments, eight_series,
                                             finite, parse_local, to_unix)

EPOCH_S = 30.0
#: The published hypnogram's resolution (the app draws it; 30-s detail is kept internally).
OUT_EPOCH_S = 60
#: An awake run shorter than this inside the sleep period is not counted as an awakening.
MIN_AWAKE_S = 60.0
#: A logged cause / heard sound this close to an awakening explains it.
CAUSE_MATCH_S = 10 * 60
SOUND_BEFORE_S = 120
SLEEP = ("light", "deep", "rem")
SOURCES = ("consensus", "ours", "apple", "eightsleep")
_NORM = {"awake": "awake", "wake": "awake", "light": "light", "core": "light", "n1": "light",
         "n2": "light", "deep": "deep", "n3": "deep", "rem": "rem"}
_CAUSE = {"too_warm": "hot", "too_cold": "cold", "noise": "noise", "bathroom": "bathroom"}


def _norm(s) -> Optional[str]:
    return _NORM.get(str(s or "").lower())


def _clock(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M")


def _local_iso(t: Optional[float]) -> Optional[str]:
    return None if t is None else datetime.fromtimestamp(t).isoformat(timespec="minutes")


def _r(v, nd: int = 1):
    v = finite(v)
    return None if v is None else round(v, nd)


# ------------------------------------------------------------------ the night's span
def _span(conn, night_date: str, eight: List[dict]) -> Optional[Tuple[float, float, str]]:
    try:
        r = conn.execute("SELECT bedtime, wake_time FROM nightly_summaries WHERE date = ?",
                         (night_date,)).fetchone()
        if r and r[0] and r[1]:
            a, b = to_unix(r[0]), to_unix(r[1])
            if a and b and 0 < b - a < 20 * 3600:
                return a, b, "nightly_summary"
    except Exception:
        pass
    for sql in ("SELECT MIN(COALESCE(sample_ts, ts)), MAX(COALESCE(sample_ts, ts)) FROM raw_samples "
                "WHERE night_date = ? AND controller_state IS NOT NULL AND "
                "LOWER(controller_state) NOT IN ('idle', '')",
                "SELECT MIN(COALESCE(sample_ts, ts)), MAX(COALESCE(sample_ts, ts)) FROM raw_samples "
                "WHERE night_date = ?"):
        try:
            r = conn.execute(sql, (night_date,)).fetchone()
        except Exception:
            continue
        if r and r[0] and r[1]:
            a, b = to_unix(r[0]), to_unix(r[1])
            if a and b and b - a >= 30 * 60:
                return a, b, "controller"
    if eight:
        return min(s["start"] for s in eight), max(s["end"] for s in eight), "eightsleep"
    # Apple's staged night alone
    d = date.fromisoformat(night_date)
    lo = datetime(d.year, d.month, d.day, 18).timestamp()
    segs = _health_segments(conn, lo, lo + 18 * 3600).get("apple") or []
    if segs:
        return segs[0][0], max(b for _, b, _ in segs), "apple"
    return None


def _health_segments(conn, lo: float, hi: float) -> Dict[str, list]:
    try:
        from sleepctl.learning.wearable_consensus import _segments
        return _segments(conn, lo, hi)
    except Exception:
        return {}


def _label_at(segs: Sequence[Tuple[float, float, str]], t: float) -> Optional[str]:
    for a, b, c in segs:
        if a <= t < b:
            return c
        if a > t:
            break
    return None


# ------------------------------------------------------------------ the hypnogram
def _labels(conn, night_date: str, times: List[float], lo: float, hi: float,
            eight: List[dict]) -> Dict[str, List[Optional[str]]]:
    out: Dict[str, List[Optional[str]]] = {k: [None] * len(times) for k in SOURCES}
    # the morning consensus, epoch by epoch
    try:
        cons = {}
        for t, st in conn.execute("SELECT epoch_unix, stage FROM consensus_hypnogram WHERE "
                                  "night_date = ? AND stage != 'unknown'", (night_date,)):
            cons[int(float(t) // EPOCH_S)] = _norm(st)
        if cons:
            out["consensus"] = [cons.get(int(t // EPOCH_S)) for t in times]
    except Exception:
        pass
    # our live stager
    try:
        from sleepctl.eval.eeg_agreement import align, recorded_labels
        ours = recorded_labels(conn, night_date)
        if ours:
            out["ours"] = [_norm(x) for x in align([(t, EPOCH_S, "") for t in times], ours)]
    except Exception:
        pass
    segs = _health_segments(conn, lo, hi)
    for kind in ("apple", "eightsleep"):
        s = segs.get(kind) or []
        if kind == "eightsleep" and not s and eight:
            s = sorted(eight_segments(eight))
        if s:
            out[kind] = [_label_at(s, t + EPOCH_S / 2) for t in times]
    return out


def _awake_runs(stages: List[Optional[str]], times: List[float]) -> List[Tuple[int, int]]:
    """(first, last) epoch index of each awake run between the first and last sleep epoch."""
    sl = [i for i, s in enumerate(stages) if s in SLEEP]
    if not sl:
        return []
    first, last = sl[0], sl[-1]
    runs, i = [], first
    while i <= last:
        if stages[i] == "awake":
            j = i
            while j + 1 <= last and stages[j + 1] == "awake":
                j += 1
            if (j - i + 1) * EPOCH_S >= MIN_AWAKE_S:
                runs.append((i, j))
            i = j + 1
        else:
            i += 1
    return runs


def _downsample(times: List[float], stages: List[Optional[str]]) -> List[list]:
    k = max(1, int(OUT_EPOCH_S // EPOCH_S))
    out = []
    for i in range(0, len(times), k):
        chunk = [s for s in stages[i:i + k] if s]
        if not chunk:
            continue
        # an awake epoch inside the minute wins (a short awakening stays visible)
        st = "awake" if "awake" in chunk else Counter(chunk).most_common(1)[0][0]
        out.append([int(times[i]), st])
    return out


# ------------------------------------------------------------------ physiology
def _raw(conn, night_date: str, col: str) -> List[Tuple[float, float]]:
    try:
        rows = conn.execute(f"SELECT COALESCE(sample_ts, ts), {col} FROM raw_samples WHERE "
                            f"night_date = ? AND {col} IS NOT NULL ORDER BY id", (night_date,)
                            ).fetchall()
    except Exception:
        return []
    out = []
    for ts, v in rows:
        t, f = to_unix(ts), finite(v)
        if t is not None and f is not None:
            out.append((t, f))
    return out


def _health(conn, metric: str, lo: float, hi: float) -> List[Tuple[float, float]]:
    # a day either side as a cheap string prefilter (stamps carry the phone's own offset)
    d_lo = (datetime.fromtimestamp(lo) - timedelta(days=1)).date().isoformat()
    d_hi = (datetime.fromtimestamp(hi) + timedelta(days=1)).date().isoformat()
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? AND "
                            "substr(ts, 1, 10) >= ? AND substr(ts, 1, 10) <= ?",
                            (metric, d_lo, d_hi)).fetchall()
    except Exception:
        return []
    out = []
    for ts, v in rows:
        t, f = to_unix(ts), finite(v)
        if t is not None and f is not None and lo <= t <= hi:
            out.append((t, f))
    out.sort()
    return out


def _in_sleep(series, stage_at) -> List[Tuple[float, float]]:
    return [(t, v) for t, v in series if stage_at(t) in SLEEP]


def _nadir(series: List[Tuple[float, float]]) -> Optional[Tuple[float, float]]:
    """Lowest 5-minute median heart rate and its time (one odd beat is not a nadir)."""
    pts = [(t, v) for t, v in series if 30 <= v <= 150]
    if len(pts) < 3:
        return None
    gaps = [b[0] - a[0] for a, b in zip(pts, pts[1:]) if b[0] > a[0]]
    # five minutes, or three readings of a sparser series (Eight Sleep's are 5-min points)
    span = max(300.0, 2.5 * statistics.median(gaps)) if gaps else 300.0
    best = None
    j = 0
    for i, (t, _) in enumerate(pts):
        while pts[j][0] < t - span:
            j += 1
        win = [v for _, v in pts[j:i + 1]]
        if len(win) < (3 if len(pts) > 30 else 1):
            continue
        m = statistics.median(win)
        if best is None or m < best[1]:
            best = (t, m)
    return best


def _band_edges(band: Optional[dict]) -> Tuple[Optional[float], Optional[float]]:
    if not isinstance(band, dict):
        return None, None
    return finite(band.get("cool_edge_f")), finite(band.get("warm_edge_f"))


# ------------------------------------------------------------------ awakenings and causes
def _events(conn, lo: float, hi: float) -> List[Tuple[float, str, dict]]:
    import json
    a = datetime.fromtimestamp(lo - CAUSE_MATCH_S).isoformat()
    b = datetime.fromtimestamp(hi + CAUSE_MATCH_S).isoformat()
    try:
        rows = conn.execute("SELECT ts, data FROM events WHERE code = 'awakening' AND ts >= ? "
                            "AND ts <= ? ORDER BY ts", (a, b)).fetchall()
    except Exception:
        return []
    out = []
    for ts, data in rows:
        try:
            d = json.loads(data) if data else {}
        except Exception:
            d = {}
        d = d if isinstance(d, dict) else {}
        t = to_unix(d.get("at") or ts)
        if t is not None:
            out.append((t, str(d.get("cause") or "unexplained"), d))
    return out


def _causes(conn, night_date: str, wakes: List[dict], bed: List[Tuple[float, float]],
            band: Optional[dict]) -> None:
    if not wakes:
        return
    lo, hi = wakes[0]["t_unix"], wakes[-1]["t_unix"] + wakes[-1]["min"] * 60
    logged = _events(conn, lo, hi)
    try:
        from sleepctl.learning import night_events
        sounds = night_events.events_between(conn, lo - SOUND_BEFORE_S, hi)
    except Exception:
        sounds = []
    presence = _raw(conn, night_date, "presence")
    gait: List[float] = []
    try:
        from sleepctl.learning.night_metrics import utc_iso
        for (ts,) in conn.execute("SELECT ts FROM actigraphy WHERE gait = 1 AND ts >= ? AND ts <= ?",
                                  (utc_iso(lo - 60), utc_iso(hi + 60))).fetchall():
            t = to_unix(ts)
            if t is not None:
                gait.append(t)
    except Exception:
        pass
    cool, warm = _band_edges(band)
    for w in wakes:
        a, b = w["t_unix"], w["t_unix"] + w["min"] * 60
        evidence: List[str] = []
        cause = None
        near = [x for x in logged if abs(x[0] - a) <= CAUSE_MATCH_S]
        if near:
            t, c, d = min(near, key=lambda x: abs(x[0] - a))
            mapped = _CAUSE.get(c)
            evidence.append(f"the controller logged it as {c.replace('_', ' ')}")
            cause = mapped
        heard = [k for t, k, _ in sounds if a - SOUND_BEFORE_S <= t <= a + 60]
        if heard:
            evidence.append("the phone heard " + ", ".join(sorted(set(k.replace("_", " ")
                                                                    for k in heard))))
            cause = cause or "noise"
        out_of_bed = any(v == 0 for t, v in presence if a <= t <= b)
        walked = any(a - 60 <= t <= b + 60 for t in gait)
        if out_of_bed or walked:
            evidence.append("out of bed" + (" and walking" if walked else ""))
            cause = cause or ("bathroom" if w["min"] >= 2 else None)
        bf = [v for t, v in bed if a - 300 <= t <= a + 60]
        if bf:
            b_f = bf[-1]
            if cool is not None and b_f < cool:
                evidence.append(f"bed {b_f:.0f}°F, below your range")
                cause = cause or "cold"
            elif warm is not None and b_f > warm:
                evidence.append(f"bed {b_f:.0f}°F, above your range")
                cause = cause or "hot"
        w["cause"] = cause or "unknown"
        w["evidence"] = evidence


# ------------------------------------------------------------------ comparisons
def _agreement(a: List[Optional[str]], b: List[Optional[str]]) -> Optional[dict]:
    pairs = [(x, y) for x, y in zip(a, b) if x and y]
    if len(pairs) < 20:
        return None
    try:
        from sleepctl.eval.eeg_agreement import cohen_kappa
        kap = cohen_kappa([x for x, _ in pairs], [y for _, y in pairs])
    except Exception:
        kap = None
    return {"pct": round(100.0 * sum(1 for x, y in pairs if x == y) / len(pairs), 1),
            "kappa": None if kap is None else round(kap, 2),
            "minutes": round(len(pairs) * EPOCH_S / 60.0)}


def _source_minutes(lab: List[Optional[str]]) -> Optional[dict]:
    n = Counter(x for x in lab if x)
    if sum(n.values()) < 20:
        return None
    m = lambda k: round(n.get(k, 0) * EPOCH_S / 60.0)  # noqa: E731
    return {"asleep_min": m("light") + m("deep") + m("rem"), "deep_min": m("deep"),
            "rem_min": m("rem"), "light_min": m("light"), "awake_min": m("awake")}


# ------------------------------------------------------------------ build
def empty(night_date: Optional[str]) -> dict:
    return {"date": night_date, "source": None, "in_bed": {"start": None, "end": None},
            "asleep_min": None,
            "in_bed_min": None, "efficiency": None, "onset_latency_min": None,
            "stages": {"awake": None, "light": None, "deep": None, "rem": None,
                       "hypnogram": [], "epoch_s": OUT_EPOCH_S},
            "stage_source_mix": {}, "awakenings": [],
            "hr": {"nadir": None, "nadir_time": None, "nadir_frac": None, "dip_pct": None},
            "hrv": {"rmssd_night": None, "rmssd_deep": None, "source": None},
            "resp": {"rate": None, "vs_baseline": None, "source": None},
            "spo2": {"min": None, "below90_min": None},
            "temps": {"bed_mean_f": None, "room_mean_f": None, "in_band_frac": None,
                      "adjustments": None},
            "bed_actions": [], "coverage": {"watch_min": None, "phone_min": None,
                                            "neither_min": None},
            "comparisons": {"apple": None, "eightsleep": None, "ours": None,
                            "agreement": {}},
            "notes": [], "verdict": None, "unusual": []}


def _from_rollup(conn, night_date: str, out: dict) -> dict:
    """A night with no timeline on the box (no samples, no stages): the per-night numbers the
    stores hold (``night_metrics.table``: Apple's reference, our rollup, Eight Sleep's)."""
    from sleepctl.learning.night_metrics import table
    row = table(conn, days=3, today=date.fromisoformat(night_date) + timedelta(days=1)
                ).get(night_date)
    if not row:
        out["notes"].append("No record of this night on the box yet.")
        return out
    out["asleep_min"] = _r(row.get("sleep_min"), 0)
    out["efficiency"] = _r(row.get("efficiency"))
    out["onset_latency_min"] = _r(row.get("onset_latency_min"), 0)
    out["stages"].update({"light": _r(row.get("light_min"), 0), "deep": _r(row.get("deep_min"), 0),
                          "rem": _r(row.get("rem_min"), 0)})
    if row.get("hr_nadir") is not None:
        out["hr"]["nadir"] = _r(row["hr_nadir"], 0)
    if row.get("hrv") is not None:
        out["hrv"].update({"rmssd_night": _r(row["hrv"]), "source": (row.get("src") or {}).get("hrv")})
    if row.get("resp_rate") is not None:
        out["resp"].update({"rate": _r(row["resp_rate"]),
                            "source": (row.get("src") or {}).get("resp_rate")})
    out["temps"].update({"bed_mean_f": _r(row.get("bed_temp_f")),
                         "room_mean_f": _r(row.get("room_temp_f"))})
    out["source"] = "rollup"
    out["notes"].append("Only this night's summary is on the box (no minute-by-minute record).")
    if out["asleep_min"] is not None:
        h, m = divmod(int(out["asleep_min"]), 60)
        out["notes"].insert(0, f"You slept {h} h {m:02d} min.")
    return out


def build(conn, night_date: str, *, band: Optional[dict] = None,
          coverage: Optional[dict] = None, coverage_sentence: Optional[str] = None,
          light: bool = False) -> dict:
    """``light=True`` skips the parts that cost a scan of Apple heart rate or of earlier nights
    (``hr.dip_pct``, ``verdict``, ``unusual``): for callers that draw many nights at once.

    The night in full, plus ``verdict`` ({text, tone}) and ``unusual`` (the tile keys outside
    the owner's usual range). Those two are best effort: a failure leaves them null / empty."""
    out = _build(conn, night_date, band=band, coverage=coverage,
                 coverage_sentence=coverage_sentence, dip=not light)
    if light:
        return out
    try:
        judged = judge(conn, out, night_date)
        out["unusual"] = [j["tile"] for j in judged if j["side"]]
        out["verdict"] = verdict(out, judged)
    except Exception:
        out["unusual"], out["verdict"] = [], None
    return out


def _build(conn, night_date: str, *, band: Optional[dict] = None,
           coverage: Optional[dict] = None, coverage_sentence: Optional[str] = None,
           dip: bool = True) -> dict:
    out = empty(night_date)
    eight = eight_by_night(conn, (date.fromisoformat(night_date) - timedelta(days=1)).isoformat()
                           ).get(night_date, [])
    span = _span(conn, night_date, eight)
    if span is None:
        return _from_rollup(conn, night_date, out)
    lo, hi, span_src = span
    out["source"] = "timeline"
    out["in_bed"] = {"start": _local_iso(lo), "end": _local_iso(hi), "source": span_src}
    out["in_bed_min"] = round((hi - lo) / 60.0)
    g0 = (lo // EPOCH_S) * EPOCH_S
    times = [g0 + i * EPOCH_S for i in range(int((hi - g0) // EPOCH_S) + 1)]
    labels = _labels(conn, night_date, times, lo, hi, eight)
    chosen: List[Optional[str]] = []
    mix: Counter = Counter()
    for i in range(len(times)):
        st = None
        for src in SOURCES:
            st = labels[src][i]
            if st:
                mix[src] += 1
                break
        chosen.append(st)
    total = sum(mix.values())
    out["stage_source_mix"] = {k: round(v / total, 3) for k, v in mix.items()} if total else {}
    stage_at = (lambda t: chosen[int((t - g0) // EPOCH_S)]
                if 0 <= int((t - g0) // EPOCH_S) < len(chosen) else None)

    notes: List[str] = []
    sleep_idx = [i for i, s in enumerate(chosen) if s in SLEEP]
    if total:
        n = Counter(s for s in chosen if s)
        mins = {k: round(n.get(k, 0) * EPOCH_S / 60.0) for k in ("awake", "light", "deep", "rem")}
        out["stages"].update(mins)
        out["stages"]["hypnogram"] = _downsample(times, chosen)
        out["asleep_min"] = mins["light"] + mins["deep"] + mins["rem"]
        if out["in_bed_min"]:
            out["efficiency"] = round(100.0 * out["asleep_min"] / out["in_bed_min"], 1)
        if sleep_idx:
            out["onset_latency_min"] = round(max(0.0, times[sleep_idx[0]] - lo) / 60.0)
    else:
        try:      # no stages anywhere: the night's rollup, if there is one
            r = conn.execute("SELECT total_sleep_min, sleep_efficiency, sleep_onset_latency_min, "
                             "deep_min, rem_min, light_min FROM nightly_summaries WHERE date = ?",
                             (night_date,)).fetchone()
            if r:
                out["asleep_min"] = _r(r[0], 0)
                eff = finite(r[1])
                out["efficiency"] = _r(eff * 100 if eff is not None and eff <= 1 else eff)
                out["onset_latency_min"] = _r(r[2], 0)
                out["stages"].update({"deep": _r(r[3], 0), "rem": _r(r[4], 0),
                                      "light": _r(r[5], 0)})
        except Exception:
            pass

    # awakenings
    wakes = []
    for i, j in _awake_runs(chosen, times):
        wakes.append({"t": _local_iso(times[i]), "t_unix": int(times[i]),
                      "min": round((j - i + 1) * EPOCH_S / 60.0, 1)})
    bed_series = _raw(conn, night_date, "bed_temp_f")
    if not bed_series and eight:
        bed_series = [(t, v * 9 / 5 + 32) for t, v in eight_series(eight, "tempBedC")]
    _causes(conn, night_date, wakes, bed_series, band)
    out["awakenings"] = wakes

    # heart rate
    sl_lo = times[sleep_idx[0]] if sleep_idx else lo
    sl_hi = times[sleep_idx[-1]] + EPOCH_S if sleep_idx else hi
    hr = _in_sleep(_raw(conn, night_date, "heart_rate"), stage_at) if sleep_idx else \
        _raw(conn, night_date, "heart_rate")
    hr_src = "ours"
    if len(hr) < 10:
        hr, hr_src = _health(conn, "heart_rate", sl_lo, sl_hi), "apple"
    if len(hr) < 3 and eight:
        hr, hr_src = [(t, v) for t, v in eight_series(eight, "heartRate")
                      if sl_lo <= t <= sl_hi], "eightsleep"
    nad = _nadir(hr)
    if nad:
        out["hr"].update({"nadir": round(nad[1]), "nadir_time": _clock(nad[0]),
                          "nadir_frac": round((nad[0] - sl_lo) / (sl_hi - sl_lo), 2)
                          if sl_hi > sl_lo else None, "source": hr_src})
    try:
        if not dip:
            raise LookupError
        from sleepctl.learning.morning import hr_dip_pct
        out["hr"]["dip_pct"] = hr_dip_pct(conn, date.fromisoformat(night_date) + timedelta(days=1))
    except Exception:
        pass

    # HRV (RMSSD): the night's own sensors, else Eight Sleep's 5-min RMSSD
    hrv = [(t, v) for t, v in _raw(conn, night_date, "hrv") if 3 <= v <= 250]
    hrv_src = "ours"
    if len(hrv) < 3 and eight:
        hrv = eight_series(eight, "rmssd") or eight_series(eight, "hrv")
        hrv_src = "eightsleep"
    if hrv:
        asleep = _in_sleep(hrv, stage_at) if sleep_idx else hrv
        deep = [v for t, v in hrv if stage_at(t) == "deep"]
        vals = [v for _, v in asleep] or [v for _, v in hrv]
        out["hrv"] = {"rmssd_night": _r(statistics.median(vals)),
                      "rmssd_deep": _r(statistics.median(deep)) if len(deep) >= 2 else None,
                      "source": hrv_src}
    else:
        sdnn = _health(conn, "heart_rate_variability", sl_lo, sl_hi)
        if sdnn:
            out["hrv"]["sdnn_apple"] = _r(statistics.median(v for _, v in sdnn))
            out["hrv"]["source"] = "apple_sdnn"

    # breathing
    rr = [(t, v) for t, v in _raw(conn, night_date, "respiratory_rate") if 4 <= v <= 40]
    rr_src = "ours"
    if len(rr) < 3 and eight:
        rr, rr_src = eight_series(eight, "respiratoryRate"), "eightsleep"
    if len(rr) < 3:
        rr, rr_src = _health(conn, "respiratory_rate", sl_lo, sl_hi), "apple"
    if rr:
        vals = [v for _, v in (_in_sleep(rr, stage_at) or rr)]
        rate = statistics.median(vals)
        out["resp"] = {"rate": _r(rate), "vs_baseline": None, "source": rr_src}
        try:
            from sleepctl.learning.night_metrics import table
            prev = [x.get("resp_rate") for d, x in
                    table(conn, days=29, today=date.fromisoformat(night_date)).items()
                    if d < night_date and x.get("resp_rate") is not None]
            if len(prev) >= 5:
                out["resp"]["vs_baseline"] = _r(rate - statistics.median(prev))
                out["resp"]["baseline"] = _r(statistics.median(prev))
        except Exception:
            pass

    # blood oxygen (Watch spot readings: the minutes below 90 % are approximate)
    sp = _health(conn, "blood_oxygen_saturation", lo, hi)
    if sp:
        vals = [(t, v * 100.0 if v <= 1.0 else v) for t, v in sp]
        gaps = [b[0] - a[0] for a, b in zip(vals, vals[1:]) if 0 < b[0] - a[0] <= 1800]
        step = statistics.median(gaps) / 60.0 if gaps else 5.0
        out["spo2"] = {"min": _r(min(v for _, v in vals)),
                       "below90_min": round(sum(1 for _, v in vals if v < 90) * step),
                       "readings": len(vals)}

    # temperatures
    cool, warm = _band_edges(band)
    temps = out["temps"]
    if bed_series:
        temps["bed_mean_f"] = _r(statistics.fmean(v for _, v in bed_series))
        if cool is not None and warm is not None:
            temps["in_band_frac"] = round(sum(1 for _, v in bed_series if cool <= v <= warm)
                                          / len(bed_series), 2)
    elif cool is not None and warm is not None:
        try:
            from sleepctl.controller.calibration import level_to_fahrenheit
            lv = [level_to_fahrenheit(int(v)) for _, v in _raw(conn, night_date, "commanded_level")]
            if lv:
                temps["in_band_frac"] = round(sum(1 for v in lv if cool <= v <= warm) / len(lv), 2)
                temps["in_band_basis"] = "commanded"
        except Exception:
            pass
    room = [v for _, v in _raw(conn, night_date, "room_temp_f")]
    if not room and eight:
        room = [v * 9 / 5 + 32 for _, v in eight_series(eight, "tempRoomC")]
    if room:
        temps["room_mean_f"] = _r(statistics.fmean(room))
    if cool is not None and warm is not None:
        temps["band_f"] = [round(cool, 1), round(warm, 1)]

    # what the bed did
    actions: List[dict] = []
    try:
        rows = conn.execute("SELECT action, magnitude_f FROM interventions WHERE night_date = ?",
                            (night_date,)).fetchall()
        by = Counter(str(a or "adjust") for a, _ in rows)
        temps["adjustments"] = len(rows)
        for a, k in by.most_common():
            actions.append({"kind": a, "count": k,
                            "text": f"{a.replace('_', ' ')} x{k}"})
    except Exception:
        pass
    why = None
    try:
        from sleepctl.learning.morning import why as morning_why
        why = morning_why(conn, night_date, cool_edge_f=cool)
        for d in why.get("did") or []:
            actions.append({"kind": "note", "count": None, "text": d})
    except Exception:
        pass
    try:
        wl = conn.execute("SELECT woke_from_stage, minutes_early, forced FROM wake_log "
                          "WHERE date = ?", (night_date,)).fetchone()
        if wl and wl[0]:
            early = finite(wl[1])
            actions.append({"kind": "wake", "count": None,
                            "text": f"woke you from {wl[0]} sleep"
                            + (f", {early:.0f} min before the deadline" if early else "")
                            + (" (at the deadline)" if wl[2] else "")})
    except Exception:
        pass
    out["bed_actions"] = actions

    # sensor coverage
    if coverage:
        out["coverage"] = {k: coverage.get(k) for k in ("watch_min", "phone_min", "neither_min",
                                                        "total_min", "watch_pct",
                                                        "watch_off_wrist_min", "gaps")}

    # staging agreement
    cmp_out = out["comparisons"]
    for k in ("apple", "eightsleep", "ours"):
        cmp_out[k] = _source_minutes(labels[k])
    for a, b in (("ours", "apple"), ("ours", "eightsleep"), ("apple", "eightsleep")):
        ag = _agreement(labels[a], labels[b])
        if ag:
            cmp_out["agreement"][f"{a}_vs_{b}"] = ag

    # plain-language notes
    if out["asleep_min"] is not None:
        h, m = divmod(int(out["asleep_min"]), 60)
        notes.append(f"You slept {h} h {m:02d} min"
                     + (f" ({out['efficiency']:.0f}% of your time in bed)."
                        if out["efficiency"] is not None else "."))
    if wakes:
        named = Counter(w["cause"] for w in wakes if w["cause"] != "unknown")
        txt = f"{len(wakes)} awakening{'s' if len(wakes) != 1 else ''} of a minute or more"
        if named:
            txt += " (" + ", ".join(f"{k} {c}" for c, k in named.most_common()) + ")"
        notes.append(txt + ".")
    nf = out["hr"].get("nadir_frac")
    if nf is not None:
        notes.append("Your heart rate bottomed out " + (
            "early in the night, a sign your body settled quickly." if nf <= 0.5 else
            "late in the night; a late meal, drinks or evening exercise can push it later."))
    vb = out["resp"].get("vs_baseline")
    if vb is not None and abs(vb) >= 1.5:
        notes.append(f"Breathing ran {abs(vb):.1f}/min {'above' if vb > 0 else 'below'} your usual.")
    if out["spo2"].get("min") is not None and out["spo2"]["min"] < 90:
        notes.append("Blood oxygen dipped below 90% at least once (Watch spot readings; "
                     "not a diagnosis).")
    if temps.get("in_band_frac") is not None and temps["in_band_frac"] < 0.6:
        notes.append(f"The bed was inside your comfort range {temps['in_band_frac'] * 100:.0f}% "
                     "of the night.")
    if why and why.get("sentence"):
        notes.append(why["sentence"])
    if coverage_sentence:
        notes.append(coverage_sentence)
    out["notes"] = notes
    return out


def latest_night(conn, today: Optional[date] = None) -> Optional[str]:
    """The most recent night any source recorded (evening date, before today)."""
    today = today or datetime.now().date()
    cands = []
    for sql in ("SELECT MAX(night_date) FROM raw_samples WHERE night_date < ?",
                "SELECT MAX(date) FROM nightly_summaries WHERE date < ?",
                "SELECT MAX(date) FROM night_reference WHERE date < ?"):
        try:
            r = conn.execute(sql, (today.isoformat(),)).fetchone()
            if r and r[0]:
                cands.append(str(r[0])[:10])
        except Exception:
            pass
    try:
        from sleepctl.learning.night_metrics import eight_sessions
        e = [s["night_date"] for s in eight_sessions(
            conn, (today - timedelta(days=3)).isoformat()) if s["night_date"] < today.isoformat()]
        if e:
            cands.append(max(e))
    except Exception:
        pass
    return max(cands) if cands else None


# ------------------------------------------------------------------ verdict and unusual tiles
#: The usual range is the median plus or minus this many robust spreads (like the biomarkers').
RANGE_K = 2.0
#: Fewest earlier nights a usual range needs.
MIN_USUAL_N = 7
#: tile key -> (night_metrics column, label, unit, favourable direction: +1 higher / -1 lower /
#: 0 neither, the smallest spread worth believing). Tiles with no earlier record to compare to
#: (in_bed, hr_dip, spo2_min, in_band) are never called unusual.
TILES = {
    "asleep": ("sleep_min", "Time asleep", "min", +1, 10.0),
    "deep": ("deep_min", "Deep sleep", "min", +1, 8.0),
    "rem": ("rem_min", "REM sleep", "min", +1, 8.0),
    "light": ("light_min", "Light sleep", "min", 0, 10.0),
    "awake": ("waso_min", "Time awake", "min", -1, 5.0),
    "onset": ("onset_latency_min", "Time to fall asleep", "min", -1, 4.0),
    "hr_nadir": ("hr_nadir", "Lowest heart rate", "bpm", -1, 1.0),
    "hrv": ("hrv", "HRV", "ms", +1, 2.0),
    "resp": ("resp_rate", "Breathing rate", "/min", 0, 0.3),
    "bed_temp": ("bed_temp_f", "Bed temperature", "°F", 0, 0.5),
    "room_temp": ("room_temp_f", "Room temperature", "°F", 0, 0.5),
}


def dur(minutes) -> str:
    """"7 h 12 min", "45 min"."""
    m = int(round(float(minutes)))
    h, r = divmod(m, 60)
    return f"{h} h {r:02d} min" if h else f"{r} min"


def tile_text(unit: str, v: float) -> str:
    if unit == "min":
        return dur(v)
    if unit == "bpm":
        return f"{v:.0f} bpm"
    if unit == "ms":
        return f"{v:.0f} ms"
    if unit == "°F":
        return f"{v:.1f} °F"
    return f"{v:.1f} {unit}".strip()


def _tile_values(out: dict) -> Dict[str, Optional[float]]:
    st = out.get("stages") or {}
    awake = [w.get("min") for w in out.get("awakenings") or [] if w.get("min") is not None]
    vals = {"asleep": out.get("asleep_min"), "deep": st.get("deep"), "rem": st.get("rem"),
            "light": st.get("light"), "awake": round(sum(awake)) if out.get("awakenings") else None,
            "onset": out.get("onset_latency_min"),
            "hr_nadir": (out.get("hr") or {}).get("nadir"),
            "hrv": (out.get("hrv") or {}).get("rmssd_night"),
            "resp": (out.get("resp") or {}).get("rate"),
            "bed_temp": (out.get("temps") or {}).get("bed_mean_f"),
            "room_temp": (out.get("temps") or {}).get("room_mean_f")}
    return {k: finite(v) for k, v in vals.items()}


def judge(conn, out: dict, night_date: str) -> List[dict]:
    """Each tile with a value, against the owner's own earlier nights (up to 90, never this
    one, same source where the stores say which): ``{tile, metric, label, unit, better, value,
    median, low, high, n, side ("low"/"high"/None), dev}``. ``dev`` is the distance from the
    median in units of half the usual range, so above 1 is outside it. Tiles with fewer than
    ``MIN_USUAL_N`` earlier values have no range (``median`` None, ``side`` None)."""
    from sleepctl.learning import night_metrics as nm
    vals = _tile_values(out)
    d = date.fromisoformat(night_date)
    try:
        table = nm.table(conn, days=91, today=d + timedelta(days=1))
    except Exception:
        table = {}
    this = table.get(night_date) or {}
    res: List[dict] = []
    for tile, (metric, label, unit, better, floor) in TILES.items():
        v = vals.get(tile)
        if v is None:
            continue
        src = (this.get("src") or {}).get(metric)
        hist = [x[metric] for k, x in table.items()
                if k < night_date and x.get(metric) is not None
                and (src is None or (x.get("src") or {}).get(metric) == src)]
        band = nm.robust_band(hist) if len(hist) >= MIN_USUAL_N else None
        j = {"tile": tile, "metric": metric, "label": label, "unit": unit, "better": better,
             "value": v, "median": None, "low": None, "high": None, "n": len(hist),
             "side": None, "dev": None}
        if band:
            med = band["median"]
            spread = max(band["spread"], 0.03 * abs(med), floor)
            lo, hi = med - RANGE_K * spread, med + RANGE_K * spread
            j.update(median=med, low=lo, high=hi, dev=abs(v - med) / (RANGE_K * spread),
                     side="low" if v < lo else "high" if v > hi else None)
        res.append(j)
    return res


_CAUSE_WORDS = {"cold": "when the bed ran cold", "hot": "when the bed ran hot",
                "noise": "because of a noise", "bathroom": "for the bathroom"}
_TIMES = {1: "once", 2: "twice"}


def _times(n: int) -> str:
    return _TIMES.get(n, f"{n} times")


def verdict(out: dict, judged: List[dict]) -> Optional[dict]:
    """One or two plain sentences about the night against the owner's own usual, and a tone
    ("good" / "usual" / "poor" / "unknown"). No score."""
    if not out.get("date") or (out.get("source") is None and out.get("asleep_min") is None):
        return None
    by = {j["tile"]: j for j in judged}
    asleep = by.get("asleep")
    tone = "unknown"
    if out.get("asleep_min") is None:
        first = "The bed has no sleep time for last night yet."
    else:
        first = f"{dur(out['asleep_min'])} asleep"
        if asleep and asleep["median"] is not None:
            z = (asleep["value"] - asleep["median"]) / ((asleep["high"] - asleep["median"])
                                                       / RANGE_K)
            if abs(z) < 0.5:
                first += ", about your usual"
                tone = "usual"
            else:
                size = "much" if abs(z) >= RANGE_K else "a little"
                first += f", {size} {'more' if z > 0 else 'less'} than your usual"
                tone = "good" if z >= 1 else "poor" if z <= -1 else "usual"
            worse = [j for j in judged if j["side"] and j["tile"] in ("deep", "rem", "awake")
                     and j["better"] * (1 if j["side"] == "high" else -1) < 0]
            if tone == "usual" and len(worse) >= 2:
                tone = "poor"
        first += "."
    sentences = [first]
    wakes = out.get("awakenings")
    if out.get("source") == "timeline" and wakes is not None:
        n = len(wakes)
        if n == 0:
            sentences.append("No waking of a minute or more.")
        else:
            causes: Dict[str, int] = {}
            for w in wakes:
                if w.get("cause") in _CAUSE_WORDS:
                    causes[w["cause"]] = causes.get(w["cause"], 0) + 1
            txt = "Awake once" if n == 1 else f"Awake {_times(n)}"
            if causes:
                c, k = max(causes.items(), key=lambda kv: kv[1])
                if k == n:
                    txt += f", {'both times' if n == 2 else 'every time'} {_CAUSE_WORDS[c]}" \
                        if n > 1 else f", {_CAUSE_WORDS[c]}"
                else:
                    txt += f", {_times(k)} {_CAUSE_WORDS[c]}"
            sentences.append(txt + ".")
    return {"text": " ".join(sentences), "tone": tone}


__all__ = ["build", "empty", "latest_night", "judge", "verdict", "dur", "tile_text", "TILES",
           "OUT_EPOCH_S"]
