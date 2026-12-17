"""The morning, in two plain answers: why the night went the way it did, and how ready you are.

**Why** (``why``): what woke you (each awakening the controller saw, with its cause: a sound the
nightstand phone heard, picking up the phone, or nothing explaining it, together with the bed's
temperature at that moment), what the bed did about it (warmed after a cold wake, refused a Pod
cold change, eased a cold setting back, an alarm snoozed or switched off), and what changes
tonight (the autopilot's plan for tonight, the comfort neutral if it moved). One sentence, plus
the pieces for the app.

**Readiness** (``readiness``): last night's heart-rate variability and resting heart rate
against YOUR baseline (median and spread of the previous 28 days), with sleep debt and last
night's sleep, as one call: "Ready", "Normal day" or "Easy day, bed earlier tonight". And an
early **illness watch** in the spirit of Apple's Vitals app: two or more of wrist temperature,
breathing rate, resting heart rate and HRV off your own baseline at once (any one alone is
common noise). Advisory: wellness information, not a diagnosis.
"""

from __future__ import annotations

import json
import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

BASELINE_DAYS = 28
MIN_BASELINE = 7
CAUSE_WORDS = {"noise": "a noise", "phone": "picking up the phone",
               "breathing": "a pause in your breathing", "unexplained": "nothing obvious",
               "too_cold": "feeling cold (you turned the bed up)",
               "too_warm": "feeling warm (you turned the bed down)",
               "bathroom": "a bathroom trip", "mind": "a racing mind"}


# ------------------------------------------------------------------ helpers
def night_window(night_date: str) -> Tuple[datetime, datetime]:
    d = date.fromisoformat(str(night_date)[:10])
    lo = datetime(d.year, d.month, d.day, 18, 0)
    return lo, lo + timedelta(hours=18)


def _events(conn, lo: datetime, hi: datetime, codes) -> List[dict]:
    codes = tuple(codes)
    try:
        rows = conn.execute(
            "SELECT ts, code, data FROM events WHERE ts >= ? AND ts <= ? AND code IN (%s) "
            "ORDER BY ts" % ",".join("?" * len(codes)),
            (lo.isoformat(), hi.isoformat(), *codes)).fetchall()
    except Exception:
        return []
    out = []
    for ts, code, data in rows:
        try:
            d = json.loads(data) if data else {}
        except Exception:
            d = {}
        out.append({"ts": ts, "code": code, "data": d if isinstance(d, dict) else {}})
    return out


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# ------------------------------------------------------------------ why
def why(conn, night_date: str, tonight_plan: Optional[dict] = None,
        comfort_note: Optional[str] = None, cool_edge_f: Optional[float] = None) -> dict:
    """``{"sentence", "woke", "causes", "did", "tonight"}`` for the night of ``night_date``."""
    lo, hi = night_window(night_date)
    wakes = _events(conn, lo, hi, ("awakening",))
    causes: Dict[str, int] = {}
    cold = 0
    for w in wakes:
        c = str(w["data"].get("cause") or "unexplained")
        causes[c] = causes.get(c, 0) + 1
        bed = w["data"].get("bed_f")
        if (c == "unexplained" and isinstance(bed, (int, float)) and cool_edge_f is not None
                and bed < cool_edge_f):
            cold += 1
    acts = _events(conn, lo, hi, ("external_cold_refused", "night_cold_limit",
                                  "night_cold_limit_waived", "snoozed", "alarm_off",
                                  "pod_ring", "wake_recovery_warmed"))
    count = lambda code: sum(1 for a in acts if a["code"] == code)  # noqa: E731
    did: List[str] = []
    if wakes and causes.get("unexplained"):
        did.append("eased warmer after each unexplained wake")
    if count("external_cold_refused"):
        did.append(f"blocked {_plural(count('external_cold_refused'), 'outside cold change')}")
    if count("night_cold_limit"):
        did.append("eased a very cold setting back after 45 min")
    if count("night_cold_limit_waived"):
        did.append("kept your second cold choice")
    if count("pod_ring"):
        did.append("woke you in light sleep")
    if count("snoozed"):
        did.append(f"snoozed {_plural(count('snoozed'), 'time')}")
    if count("alarm_off"):
        did.append("turned the alarm off when you asked")

    n = len(wakes)
    if n == 0:
        first = "No awakenings the bed noticed"
    else:
        parts = []
        for c in ("too_cold", "too_warm", "noise", "bathroom", "mind", "breathing", "phone", "unexplained"):
            k = causes.get(c, 0)
            if k:
                parts.append(f"{k} by {CAUSE_WORDS[c]}" if c != "unexplained"
                             else f"{k} with {CAUSE_WORDS[c]}"
                             + (f" ({cold} while the bed was below your range)" if cold else ""))
        first = f"You woke {_plural(n, 'time')}" + (": " + ", ".join(parts) if parts else "")
    second = ("The bed " + ", ".join(did)) if did else None
    tonight = None
    plan = tonight_plan or {}
    why_txt = plan.get("why")
    offs = plan.get("tonight") or plan.get("offsets")
    if cold:
        tonight = "the middle of the night runs warmer"
    if isinstance(offs, dict) and offs:
        bits = [f"{k} {float(v):+.1f}°F" for k, v in offs.items() if isinstance(v, (int, float))]
        if bits:
            tonight = (tonight + "; " if tonight else "") + "curve " + ", ".join(bits)
    if comfort_note:
        tonight = (tonight + "; " if tonight else "") + comfort_note
    if why_txt and not tonight:
        tonight = str(why_txt)
    sentence = first + "."
    if second:
        sentence += f" {second}."
    if tonight:
        sentence += f" Tonight: {tonight}."
    return {"night": night_date, "sentence": sentence, "woke": n, "causes": causes,
            "cold_wakes": cold, "did": did, "tonight": tonight}


# ------------------------------------------------------------------ readiness
def _health_rows(conn, metric: str, lo: datetime, hi: datetime) -> List[Tuple[datetime, float]]:
    # Only the rows near the window. This used to read every row of the metric ever stored and
    # parse each timestamp, on every call (twice per heart-rate dip): with months of Health
    # data that is most of the time the Data tab's reads took. Two days either side covers any
    # offset the phone stamped and this computer's own; the exact test is below, as before.
    try:
        a = (lo - timedelta(days=2)).strftime("%Y-%m-%d")
        b = (hi + timedelta(days=3)).strftime("%Y-%m-%d")
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? "
                            "AND ts >= ? AND ts < ?", (metric, a, b)).fetchall()
    except Exception:
        return []
    out = []
    for ts, v in rows:
        try:
            d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            d = d.astimezone().replace(tzinfo=None) if d.tzinfo else d
        except Exception:
            continue
        if lo <= d < hi and v is not None:
            out.append((d, float(v)))
    return out


def _nightly(conn, metric: str, today: date, days: int, agg=statistics.median
             ) -> Dict[date, float]:
    """One value per night (night = evening date; samples 20:00 -> 11:00)."""
    lo = datetime.combine(today - timedelta(days=days + 1), datetime.min.time())
    hi = datetime.combine(today, datetime.min.time()) + timedelta(hours=12)
    per: Dict[date, List[float]] = {}
    for d, v in _health_rows(conn, metric, lo, hi):
        if d.hour >= 20 or d.hour < 11:
            per.setdefault((d - timedelta(hours=12)).date(), []).append(v)
    return {k: agg(v) for k, v in per.items() if v}


def _z(value: Optional[float], base: List[float]) -> Optional[float]:
    """Robust z against a list of history values, through the ONE baseline service
    (``sleepctl.insight.baselines``: median, 1.4826 x MAD with the plain SD when the MAD is
    zero, ``MIN_BASELINE`` values needed)."""
    from sleepctl.insight import baselines
    return baselines.of_values(base, min_n=MIN_BASELINE).z_of(value)


def _delta(value: Optional[float], base: List[float]) -> Optional[float]:
    from sleepctl.insight import baselines
    return baselines.of_values(base, min_n=MIN_BASELINE).delta_of(value)


def hr_dip_pct(conn, today: date) -> Optional[float]:
    """How far heart rate fell overnight: (yesterday 10-20 h mean - last night 00-06 h mean) /
    daytime mean, %. Under 10% ("non-dipping") is a recovery flag."""
    d0 = datetime.combine(today - timedelta(days=1), datetime.min.time())
    day = [v for t, v in _health_rows(conn, "heart_rate", d0 + timedelta(hours=10),
                                      d0 + timedelta(hours=20))]
    night = [v for t, v in _health_rows(conn, "heart_rate", d0 + timedelta(hours=24),
                                        d0 + timedelta(hours=30))]
    if len(day) < 10 or len(night) < 10:
        return None
    dm, nm = statistics.fmean(day), statistics.fmean(night)
    return round((dm - nm) / dm * 100.0, 1) if dm > 0 else None


def training_load(conn, today: date) -> Optional[float]:
    """Acute:chronic workout minutes (last 7 days vs the 28-day weekly average)."""
    end = datetime.combine(today, datetime.min.time())
    rows = _health_rows(conn, "workout_minutes", end - timedelta(days=28), end)
    if not rows:
        return None
    acute = sum(v for t, v in rows if t >= end - timedelta(days=7))
    chronic = sum(v for _, v in rows) / 4.0
    return round(acute / chronic, 2) if chronic >= 30 else None


def readiness(conn, today: Optional[date] = None, debt_h: Optional[float] = None,
              sleep_h: Optional[float] = None, need_h: float = 8.0,
              check: Optional[dict] = None) -> dict:
    today = today or datetime.now().date()
    last = today - timedelta(days=1)                       # last night's evening date
    metrics = {
        "hrv": _nightly(conn, "heart_rate_variability", today, BASELINE_DAYS),
        "rhr": _nightly(conn, "resting_heart_rate", today, BASELINE_DAYS),
        "resp": _nightly(conn, "respiratory_rate", today, BASELINE_DAYS),
        "temp": _nightly(conn, "apple_sleeping_wrist_temperature", today, BASELINE_DAYS),
    }
    # resting heart rate is a daily value stamped in the morning: take today's too
    for d, v in _health_rows(conn, "resting_heart_rate",
                             datetime.combine(today, datetime.min.time()),
                             datetime.combine(today, datetime.min.time()) + timedelta(hours=14)):
        metrics["rhr"][last] = v
    vals = {k: m.get(last) for k, m in metrics.items()}
    bases = {k: [v for d, v in m.items() if d < last - timedelta(days=1)] for k, m in metrics.items()}
    z = {k: _z(vals[k], bases[k]) for k in metrics}
    delta = {k: _delta(vals[k], bases[k]) for k in metrics}

    # The biomarkers behind the call, each judged by the one baseline service
    # (insight.wiring.readiness_drivers): HRV, resting heart rate, HRV stability, nadir timing,
    # breathing rate, wrist temperature. Without biomarker values (or their baselines) they are
    # all "insufficient" and the call is exactly the Apple Health path below.
    drivers: List[dict] = []
    support: List[dict] = []
    try:
        from sleepctl.insight import baselines as _bl, wiring as _wiring
        _ctx = _bl.Context(conn, today)
        drivers = _wiring.readiness_drivers(conn, today, _ctx)
        support = _wiring.illness_support(conn, today, _ctx)
    except Exception:
        drivers, support = [], []
    by_key = {d["key"]: d for d in drivers}
    # HRV / resting HR: the Apple Health 28-day z when it exists (the path this score has
    # always used); the biomarker's z fills in only when that baseline is missing.
    zs = dict(z)
    for zk, mk in (("hrv", "hrv_night_rmssd"), ("rhr", "resting_hr")):
        d = by_key.get(mk)
        if zs[zk] is None and d and d.get("z") is not None:
            zs[zk] = d["z"]
            d["filled"] = True

    score = 70.0
    reasons: List[str] = []

    def _note(mk: str, zk: str, pts: float, text: Optional[str]) -> None:
        # the driver entry says what fed the score: the Apple Health z or the biomarker's
        d = by_key.get(mk)
        if d is None:
            return
        d.update(points=round(pts, 1), moved=abs(zs[zk]) >= 1.0, text=text,
                 via="biomarker" if d.get("filled") else "apple_health")
        if not d.get("filled"):
            d.update(z=round(zs[zk], 2),
                     value=None if vals[zk] is None else round(vals[zk], 2),
                     status="high" if zs[zk] > 2.0 else "low" if zs[zk] < -2.0 else "normal")

    if zs["hrv"] is not None:
        pts = 8.0 * max(-2.0, min(2.0, zs["hrv"]))
        score += pts
        if zs["hrv"] <= -1.0:
            reasons.append("HRV below your usual")
        elif zs["hrv"] >= 1.0:
            reasons.append("HRV above your usual")
        _note("hrv_night_rmssd", "hrv", pts, reasons[-1] if abs(zs["hrv"]) >= 1.0 else None)
    if zs["rhr"] is not None:
        pts = -8.0 * max(-2.0, min(2.0, zs["rhr"]))
        score += pts
        if zs["rhr"] >= 1.0:
            reasons.append("resting heart rate up")
        _note("resting_hr", "rhr", pts, "resting heart rate up" if zs["rhr"] >= 1.0
              else "resting heart rate low" if zs["rhr"] <= -1.0 else None)
    for d in drivers:
        if d["key"] in ("hrv_night_rmssd", "resting_hr") or not d.get("moved"):
            continue
        score += float(d.get("points") or 0.0)
        if d.get("text"):
            reasons.append(d["text"])
    if debt_h is not None and debt_h > 0:
        score -= min(20.0, 4.0 * debt_h)
        if debt_h >= 2.0:
            reasons.append(f"{debt_h:.1f} h sleep debt")
    if sleep_h is not None:
        short = need_h - sleep_h
        if short > 0:
            score -= min(15.0, 6.0 * short)
            if short >= 1.0:
                reasons.append(f"{sleep_h:.1f} h asleep last night")
    # The morning check (camera pulse / ECG HRV, the stand test: learning.biosignals)
    if check:
        rv = check.get("rmssd_vs_usual")
        if isinstance(rv, (int, float)):
            if rv <= 0.8:
                score -= 8.0
                reasons.append("morning HRV check below your usual")
            elif rv >= 1.15:
                score += 4.0
        sr = check.get("stand_rise_vs_usual")
        if isinstance(sr, (int, float)) and sr >= 8.0:
            score -= 6.0
            reasons.append("stand test: heart rate rose more than usual")
    dip = hr_dip_pct(conn, today)
    if dip is not None and dip < 10.0:
        score -= 4.0
        reasons.append("heart rate barely dipped overnight")
    load = training_load(conn, today)
    extra_sleep = 0
    if load is not None and load >= 1.3:
        reasons.append(f"training load up ({load:.1f}x your usual)")
        extra_sleep = 30
    score = max(0.0, min(100.0, score))
    known = sum(1 for k in ("hrv", "rhr") if zs[k] is not None) + (1 if check else 0)

    # illness watch: two or more signals off baseline together
    flags = []
    if delta["temp"] is not None and delta["temp"] >= 0.5:
        flags.append(f"wrist temperature +{delta['temp']:.1f}°C")
    if (delta["resp"] is not None and delta["resp"] >= 1.5) or (z["resp"] is not None and z["resp"] >= 2.5):
        flags.append(f"breathing {vals['resp']:.1f}/min (usual {statistics.median(bases['resp']):.1f})"
                     if vals["resp"] is not None and bases["resp"] else "breathing rate up")
    if (delta["rhr"] is not None and delta["rhr"] >= 5.0) or (z["rhr"] is not None and z["rhr"] >= 2.0):
        flags.append("resting heart rate up")
    if z["hrv"] is not None and z["hrv"] <= -1.5:
        flags.append("HRV down")
    # Supporting signals (breathing disturbances, deceleration capacity, HRV stability off
    # your baseline): two of them beside ONE primary signal count as the second signal; alone
    # they never trigger anything.
    supporting = [x["text"] for x in support]
    illness = len(flags) >= 2 or (len(flags) == 1 and len(supporting) >= 2)

    if illness or score < 55:
        call, advice = "Easy day", "keep training light and go to bed 30-45 min earlier tonight"
    elif score >= 78 and known:
        call, advice = "Ready", "a good day for a hard session"
    else:
        call, advice = "Normal day", "train as planned; keep tonight's bedtime"
    if extra_sleep and call != "Easy day":
        advice += f"; your training load is up, so aim for {extra_sleep} min more sleep"
    out = {"score": round(score) if known or debt_h is not None or sleep_h is not None else None,
           "hr_dip_pct": dip, "training_load": load, "check": check,
           "call": call, "advice": advice, "reasons": reasons,
           "values": {k: (round(v, 2) if v is not None else None) for k, v in vals.items()},
           "z": {k: (round(v, 2) if v is not None else None) for k, v in z.items()},
           "baseline_nights": {k: len(v) for k, v in bases.items()},
           "illness_watch": illness, "illness_signals": flags,
           "illness_supporting": supporting, "drivers": drivers,
           "note": "Wellness information from your own baselines, not a diagnosis."}
    if illness:
        out["illness_text"] = ("Your body may be fighting something: "
                               + ", ".join(flags + (supporting if len(flags) < 2 else []))
                               + ". Rest, fluids, and an early night; see a clinician if you feel unwell.")
    return out


__all__ = ["why", "readiness", "night_window"]
