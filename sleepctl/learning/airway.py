"""Airway screen and the report for a sleep doctor.

Unrefreshing sleep with no obvious cause is a reason to look at breathing in sleep. The consumer
devices here cannot diagnose sleep apnea (that is a home sleep test or a lab study), but they
measure several things a sleep physician asks about, and a few weeks of them is useful context:

* blood oxygen (Apple Watch background readings while asleep): the lowest, how many below 90 %
  and the share below 92 %. Sparse (a reading every hour or so) and wrist oximetry under-reads
  with poor fit, so ONE low reading means little; low readings on several nights mean more;
* breathing rate while asleep (Watch), and Apple's own "breathing disturbances" per hour when
  the phone sends it (watchOS 11+, ``breathing_disturbances``);
* snoring minutes from Eight Sleep's nightly record (the Pod 3 may report 0 because it does not
  measure it: shown as "not measured" when every night reads exactly 0);
* heart-rate jumps: a rise of >= ``JUMP_BPM`` over the preceding ``BASE_MIN`` minutes' median,
  per hour of sleep; one surge counts once (the rate must settle back before the next counts,
  and at least ``REFRACTORY_MIN`` apart). Breathing events end in a brief arousal
  with a heart-rate surge, so a high, regular count is a fragmentation sign (also caused by
  noise, pain, reflux, movement: it is not specific);
* awakenings and wake time after sleep onset (Apple's stages), Eight Sleep's short awakes and
  toss-and-turns.

Nothing here is published: the health snapshot never carries it. The report is for the owner to
print or show, and says plainly what these devices can and cannot tell.
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Sequence, Tuple

from sleepctl.learning import recovery
from sleepctl.learning.wearable_consensus import _iso_unix, recent_nights

JUMP_BPM = 10.0
BASE_MIN = 10.0
REFRACTORY_MIN = 2.0
SPO2_LOW = 90.0
SPO2_WATCH = 92.0
#: Heart-rate jumps per hour of sleep worth mentioning (a PSG arousal index is usually under
#: ~15/h in healthy adults; a heart-rate jump is a rougher, partial proxy).
JUMPS_PER_H_NOTE = 15.0
SNORE_NOTE_MIN = 30.0


def _sleep_windows(conn, lo: float, hi: float) -> Tuple[List[Tuple[float, float]], str]:
    """Asleep spans: Apple's stages when present, else the controller's own stages."""
    segs = recovery._apple_segments(conn, lo, hi)
    sleep = [(a, b) for a, b, s in segs if s in ("core", "deep", "rem", "asleep")]
    if sleep:
        return sleep, "apple"
    return [], "none"


def _in(t: float, wins: Sequence[Tuple[float, float]]) -> bool:
    return any(a <= t < b for a, b in wins)


def _hr_series(conn, lo: float, hi: float) -> List[Tuple[float, float]]:
    a = datetime.fromtimestamp(lo).isoformat()
    b = datetime.fromtimestamp(hi).isoformat()
    try:
        rows = conn.execute(
            "SELECT COALESCE(sample_ts, ts), heart_rate FROM raw_samples WHERE heart_rate IS NOT "
            "NULL AND COALESCE(sample_ts, ts) >= ? AND COALESCE(sample_ts, ts) <= ? ORDER BY id",
            (a, b)).fetchall()
    except Exception:
        rows = []
    out, last = [], None
    for ts, v in rows:
        try:
            t, x = datetime.fromisoformat(str(ts)).timestamp(), float(v)
        except Exception:
            continue
        if not 30.0 <= x <= 200.0 or (last is not None and t - last < 20.0):
            continue
        out.append((t, x))
        last = t
    if len(out) < 30:                       # the controller missed the night: Apple's readings
        out = [(t, v) for t, v in recovery._health_values(conn, "heart_rate", lo, hi)
               if 30.0 <= v <= 200.0]
    return out


def heart_rate_jumps(series: Sequence[Tuple[float, float]],
                     wins: Sequence[Tuple[float, float]]) -> Tuple[Optional[int], float]:
    """(jumps while asleep, hours of asleep time with heart-rate coverage)."""
    pts = sorted(series)
    if len(pts) < 30:
        return None, 0.0
    jumps, covered, last_jump, armed, judged = 0, 0.0, None, True, 0
    j = 0
    for i, (t, v) in enumerate(pts):
        while pts[j][0] < t - BASE_MIN * 60:
            j += 1
        base = [x for _, x in pts[j:i]]
        if i and wins and _in(t, wins) and pts[i][0] - pts[i - 1][0] <= 180:
            covered += pts[i][0] - pts[i - 1][0]
        if len(base) < 5:
            continue
        judged += 1
        rise = v - statistics.median(base)
        if rise < JUMP_BPM / 2:
            armed = True                    # back near baseline: the next rise is a new jump
        if wins and not _in(t, wins):
            continue
        if rise >= JUMP_BPM and armed and (
                last_jump is None or t - last_jump >= REFRACTORY_MIN * 60):
            jumps += 1
            last_jump, armed = t, False
    if judged == 0:
        return None, covered / 3600.0       # too sparse to judge (e.g. hourly Apple readings)
    return jumps, covered / 3600.0


def _eight_day(conn, onset: float, final: float) -> Optional[dict]:
    """Eight Sleep's day record whose sleep overlaps this night (its ``day`` is the morning)."""
    d0 = datetime.fromtimestamp(final).date()
    days = [(d0 + timedelta(days=k)).isoformat() for k in (-1, 0, 1)]
    try:
        rows = conn.execute(f"SELECT data FROM eight_nights WHERE day IN ({','.join('?' * 3)})",
                            days).fetchall()
    except Exception:
        return None
    best, overlap = None, 0.0
    for (blob,) in rows:
        try:
            d = json.loads(blob)
        except Exception:
            continue
        a, b = _iso_unix(d.get("sleepStart")), _iso_unix(d.get("sleepEnd"))
        if a is None or b is None:
            continue
        ov = min(b, final) - max(a, onset)
        if ov > overlap:
            best, overlap = d, ov
    return best


def night_airway(conn, lo: float, hi: float) -> Optional[dict]:
    """One night's breathing-related indicators, or None when Apple has no sleep for it."""
    ref = recovery.night_outcomes(conn, lo, hi)
    if ref is None:
        return None
    onset, final = ref["onset_unix"], ref["final_unix"]
    wins, _ = _sleep_windows(conn, onset, final)
    asleep_h = ref["total_sleep_min"] / 60.0
    spo2 = [v * 100.0 if v <= 1.0 else v for _, v in
            recovery._health_values(conn, "blood_oxygen_saturation", onset, final)]
    spo2 = [v for v in spo2 if 50.0 <= v <= 100.0]
    resp = [v for t, v in recovery._health_values(conn, "respiratory_rate", onset, final)
            if 4.0 <= v <= 40.0]
    bd = [v for _, v in recovery._health_values(conn, "breathing_disturbances", onset - 3 * 3600,
                                               final + 14 * 3600)]
    jumps, hr_h = heart_rate_jumps(_hr_series(conn, onset, final), wins)
    eight = _eight_day(conn, onset, final) or {}
    snore = eight.get("snoreDuration")
    heavy = eight.get("heavySnoreDuration")
    phone = _phone_sounds(conn, onset, final)
    # The Pod 3 reports no snoring; the nightstand phone's classifier does (one "snore" event
    # per 8 s of snoring, so the count times 8 s is the snoring time it heard).
    if phone["snores"] is not None and not (isinstance(snore, (int, float)) and snore > 0):
        snore = phone["snores"] * PHONE_SNORE_EVENT_S
        heavy = None
    out = {
        "onset": datetime.fromtimestamp(onset).isoformat(timespec="minutes"),
        "final": datetime.fromtimestamp(final).isoformat(timespec="minutes"),
        "total_sleep_min": ref["total_sleep_min"], "sleep_efficiency": ref["sleep_efficiency"],
        "waso_min": ref["waso_min"], "awakenings": ref["wake_events"],
        "awakenings_per_h": round(ref["wake_events"] / asleep_h, 1) if asleep_h else None,
        "deep_min": ref["deep_min"], "rem_min": ref["rem_min"],
        "hr_min": ref["hr_min"], "hrv_mean": ref["hrv_mean"],
        "spo2_n": len(spo2),
        "spo2_min": round(min(spo2), 1) if spo2 else None,
        "spo2_mean": round(statistics.fmean(spo2), 1) if spo2 else None,
        "spo2_below_90": sum(1 for v in spo2 if v < SPO2_LOW),
        "spo2_pct_below_92": round(100.0 * sum(1 for v in spo2 if v < SPO2_WATCH) / len(spo2))
        if spo2 else None,
        "resp_mean": round(statistics.fmean(resp), 1) if resp else None,
        "resp_max": round(max(resp), 1) if resp else None,
        "breathing_disturbances": round(bd[-1], 1) if bd else None,
        "hr_jumps": jumps,
        "hr_jumps_per_h": round(jumps / hr_h, 1) if jumps is not None and hr_h >= 2.0 else None,
        "snore_min": round(float(snore) / 60.0) if isinstance(snore, (int, float)) else None,
        "heavy_snore_min": round(float(heavy) / 60.0) if isinstance(heavy, (int, float)) else None,
        "snore_source": _snore_source(eight.get("snoreDuration"), phone["snores"]),
        "phone_snores": phone["snores"], "phone_coughs": phone["coughs"],
        "phone_noise_spikes": phone["spikes"],
        **_signal_fields(conn, onset, final),
        "eight_short_awakes": _count_series(eight, "shortAwakes"),
        "eight_toss_turns": eight.get("tnt") if isinstance(eight.get("tnt"), (int, float)) else None,
    }
    return out


#: Seconds of snoring each nightstand "snore" event stands for (its refractory period).
PHONE_SNORE_EVENT_S = 8.0
#: Coughs a night (heard by the phone) worth a line in the report.
COUGH_NOTE_PER_NIGHT = 10


def _signal_fields(conn, onset: float, final: float) -> dict:
    """Breathing pauses (wrist motion / sonar), the phone's snore->silence->gasp pauses, and
    where the snoring was by sleeping position (learning.biosignals)."""
    try:
        from sleepctl.learning import biosignals, night_events
        snores = [t for t, _, _ in night_events.events_between(conn, onset, final,
                                                                 kinds=("snore",))]
        ns = biosignals.night_summary(conn, onset, final, snores)
    except Exception:
        return {}
    pos = ns.get("positions") or []
    total_snores = sum(p["snores"] for p in pos)
    top = max(pos, key=lambda p: p["snores"]) if pos and total_snores else None
    return {"breathing_rate_wrist": ns.get("breathing_rate_bpm"),
            "breathing_pauses_per_h": ns.get("breathing_pauses_per_h"),
            "audio_pauses": ns.get("audio_pauses"), "turns": ns.get("turns"),
            "snore_position_share": (round(top["snores"] / total_snores, 2) if top else None),
            "snore_position_minutes_share": (round(top["minutes"] / max(1, sum(p["minutes"] for p in pos)), 2)
                                             if top else None)}


def _snore_source(pod_s, phone_n) -> Optional[str]:
    if isinstance(pod_s, (int, float)) and pod_s > 0:
        return "pod"
    if phone_n is not None:
        return "phone"
    return "pod" if isinstance(pod_s, (int, float)) else None


def _phone_sounds(conn, onset: float, final: float) -> dict:
    """What the nightstand iPhone heard between sleep onset and final wake (learning.night_events):
    counts of snores, coughs and sudden noises, all None when the phone was not listening."""
    out = {"snores": None, "coughs": None, "spikes": None}
    try:
        from sleepctl.learning import night_events
        # noise_level arrives every minute the phone listens: none at all = not listening
        evs = night_events.events_between(conn, onset, final,
                                          kinds=("snore", "cough", "noise_spike", "noise_level"))
    except Exception:
        return out
    if not evs:
        return out
    kinds = [e[1] for e in evs]
    out["snores"] = sum(1 for k in kinds if k == "snore")
    out["coughs"] = sum(1 for k in kinds if k == "cough")
    out["spikes"] = sum(1 for k in kinds if k == "noise_spike")
    return out


def _count_series(day: dict, key: str) -> Optional[int]:
    n, seen = 0, False
    for s in day.get("sessions") or []:
        ts = ((s or {}).get("timeseries") or {}).get(key)
        if isinstance(ts, list):
            seen = True
            n += sum(1 for p in ts if isinstance(p, list) and len(p) > 1 and p[1])
    return n if seen else None


def _feel(conn, nd: str) -> dict:
    try:
        r = conn.execute("SELECT subjective_quality, grogginess, daytime_performance FROM context "
                         "WHERE date = ?", (nd,)).fetchone()
    except Exception:
        r = None
    if not r:
        return {}
    return {k: v for k, v in zip(("rested", "groggy", "daytime"), r) if v is not None}


def _mean(xs) -> Optional[float]:
    xs = [float(x) for x in xs if x is not None]
    return round(statistics.fmean(xs), 1) if xs else None


def _evening_min(t: str) -> Optional[float]:
    """Minutes past 18:00 (evening-centred: 23:30 and 00:30 are an hour apart, and so are
    11:30 and 12:30)."""
    try:
        d = datetime.fromisoformat(t)
    except Exception:
        return None
    return float(((d.hour * 60 + d.minute) - 18 * 60) % 1440)


def _clock_sd_min(times: Sequence[str]) -> Optional[float]:
    """Spread of a clock time over nights, minutes."""
    mins = [m for m in (_evening_min(t) for t in times) if m is not None]
    return round(statistics.pstdev(mins)) if len(mins) >= 3 else None


def _clock_mean(times: Sequence[str]) -> Optional[str]:
    mins = [m for m in (_evening_min(t) for t in times) if m is not None]
    if not mins:
        return None
    m = int(round(statistics.fmean(mins) + 18 * 60)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def report(conn, nights: int = 14) -> dict:
    """The doctor report: per-night rows (newest first), a summary, what stands out, caveats."""
    rows = []
    for nd, lo, hi in recent_nights(conn, limit=max(nights * 2, 20)):
        r = night_airway(conn, lo, hi)
        if r is None:
            continue
        r["night"] = nd
        r.update(_feel(conn, nd))
        rows.append(r)
        if len(rows) >= nights:
            break
    n = len(rows)
    spo2_nights = [r for r in rows if r["spo2_n"]]
    low_nights = [r["night"] for r in rows if r["spo2_below_90"]]
    snore_known = [r for r in rows if r["snore_min"] is not None]
    snore_measured = any(r["snore_min"] or r["heavy_snore_min"] for r in snore_known)
    summary = {
        "nights": n,
        "total_sleep_h": _mean(r["total_sleep_min"] / 60.0 for r in rows),
        "sleep_efficiency_pct": _mean(100 * r["sleep_efficiency"] for r in rows
                                      if r["sleep_efficiency"] is not None),
        "waso_min": _mean(r["waso_min"] for r in rows),
        "awakenings_per_h": _mean(r["awakenings_per_h"] for r in rows),
        "deep_min": _mean(r["deep_min"] for r in rows),
        "rem_min": _mean(r["rem_min"] for r in rows),
        "spo2_readings": sum(r["spo2_n"] for r in rows),
        "spo2_lowest": min((r["spo2_min"] for r in spo2_nights), default=None),
        "spo2_nights_below_90": len(low_nights),
        "resp_mean": _mean(r["resp_mean"] for r in rows),
        "breathing_disturbances": _mean(r["breathing_disturbances"] for r in rows),
        "hr_jumps_per_h": _mean(r["hr_jumps_per_h"] for r in rows),
        "snore_min": _mean(r["snore_min"] for r in snore_known) if snore_measured else None,
        "snoring_measured": snore_measured,
        "bedtime_mean": _clock_mean([r["onset"] for r in rows]),
        "bedtime_sd_min": _clock_sd_min([r["onset"] for r in rows]),
        "wake_mean": _clock_mean([r["final"] for r in rows]),
        "wake_sd_min": _clock_sd_min([r["final"] for r in rows]),
        "rested": _mean(r.get("rested") for r in rows),
    }
    notes = []
    if len(low_nights) >= 2:
        notes.append(f"Blood oxygen read below {SPO2_LOW:.0f}% on {len(low_nights)} nights.")
    elif low_nights:
        notes.append(f"One night had a blood-oxygen reading below {SPO2_LOW:.0f}% (a single "
                     "wrist reading can be an artefact).")
    if summary["hr_jumps_per_h"] is not None and summary["hr_jumps_per_h"] >= JUMPS_PER_H_NOTE:
        notes.append(f"Heart-rate jumps average {summary['hr_jumps_per_h']}/hour of sleep: "
                     "frequent brief arousals are possible.")
    if summary["snore_min"] is not None and summary["snore_min"] >= SNORE_NOTE_MIN:
        notes.append(f"Snoring averages {summary['snore_min']:.0f} min a night.")
    if summary["total_sleep_h"] is not None and summary["total_sleep_h"] < 7.0:
        notes.append(f"Average sleep is {summary['total_sleep_h']} h, under the 7 h adults need.")
    if summary["bedtime_sd_min"] is not None and summary["bedtime_sd_min"] > 60:
        notes.append(f"Sleep onset varies by about {summary['bedtime_sd_min']} min (SD) night "
                     "to night.")
    missing = []
    if not summary["spo2_readings"]:
        missing.append("blood oxygen (turn on Blood Oxygen background readings on the Watch, "
                       "and send it with the Health export)")
    if summary["breathing_disturbances"] is None:
        missing.append("Apple's breathing disturbances (watchOS 11+: add it to the export)")
    if not snore_measured:
        missing.append("snoring (the Pod 3 reports none: put the iPhone on the nightstand with "
                       "\"Going to sleep\" so its sound classifier can listen)")
    coughs = [r["phone_coughs"] for r in rows if r.get("phone_coughs") is not None]
    if coughs and statistics.fmean(coughs) >= COUGH_NOTE_PER_NIGHT:
        notes.append(f"The nightstand phone heard about {statistics.fmean(coughs):.0f} coughs "
                     "a night.")
    summary["phone_coughs"] = round(statistics.fmean(coughs), 1) if coughs else None
    bp = [r["breathing_pauses_per_h"] for r in rows if r.get("breathing_pauses_per_h") is not None]
    summary["breathing_pauses_per_h"] = round(statistics.fmean(bp), 1) if bp else None
    if bp and statistics.fmean(bp) >= 5:
        notes.append(f"Breathing pauses of 10 s or more: about {statistics.fmean(bp):.0f} an hour "
                     "(from wrist motion / the phone's sonar). Worth raising with a doctor.")
    ap = [r["audio_pauses"] for r in rows if r.get("audio_pauses") is not None]
    if ap and statistics.fmean(ap) >= 3:
        notes.append(f"The phone heard the snore -> silence -> gasp pattern about "
                     f"{statistics.fmean(ap):.0f} times a night.")
    pshare = [(r["snore_position_share"], r["snore_position_minutes_share"]) for r in rows
              if r.get("snore_position_share") is not None]
    if pshare:
        s_share = statistics.fmean(a for a, _ in pshare)
        m_share = statistics.fmean(b for _, b in pshare)
        if s_share >= 0.7 and m_share <= 0.5:
            notes.append(f"Most snoring ({s_share:.0%}) happens in one sleeping position you spend "
                         f"only {m_share:.0%} of the night in: positional snoring, often the back.")
    # The breathing biomarkers against YOUR usual range, with the breathing-rate trend
    # (sleepctl.insight.wiring.airway_markers; additive).
    markers: dict = {"markers": [], "resp_rate_trend": None}
    try:
        from sleepctl.insight import wiring
        markers = wiring.airway_markers(conn)
        for m in markers["markers"]:
            if m.get("status") in ("high", "low") and m["key"] != "spo2_min":
                word = "above" if m["status"] == "high" else "below"
                notes.append(f"{m['name']} is {word} your own usual range.")
        tr = markers.get("resp_rate_trend") or {}
        if tr.get("direction") in ("rising", "falling"):
            notes.append(f"Overnight breathing rate has been {tr['direction']} over the last "
                         f"30 days ({tr['slope_per_week']:+.2f}/min per week).")
    except Exception:
        pass
    summary["snore_min_total"] = (sum(r["snore_min"] for r in snore_known if r["snore_min"])
                                  if snore_measured else None)
    summary["spo2_min_night_mean"] = _mean(r["spo2_min"] for r in spo2_nights)
    return {
        "generated": datetime.now().isoformat(timespec="minutes"),
        "markers": markers["markers"], "resp_rate_trend": markers["resp_rate_trend"],
        "summary": summary, "nights": rows, "stands_out": notes, "not_measured": missing,
        "caveats": [
            "Consumer devices (Apple Watch, Eight Sleep Pod): not a diagnostic sleep study.",
            "Wrist blood oxygen is sampled about hourly in the background and can read low "
            "with a loose fit; it cannot count apneas or give an AHI.",
            "Heart-rate jumps are a rough proxy for arousals; noise, movement, pain and reflux "
            "cause them too.",
            "Apple's sleep stages agree with a lab study moderately (deep and REM less so).",
        ],
    }


__all__ = ["night_airway", "report", "heart_rate_jumps"]
