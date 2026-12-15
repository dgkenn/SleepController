"""Today's energy forecast: an alertness curve from waking to bedtime, its peaks and the
post-lunch dip, with the day's calendar events laid over it.

The model is the three-process model of alertness (Akerstedt & Folkard 1997; Akerstedt et al.
2004), the two-process model of sleep regulation (Borbely 1982) plus sleep inertia:

* **S, sleep pressure** (homeostatic). Awake, alertness falls exponentially toward a floor
  (``S = LA + (S0 - LA) e^(-0.0353 t)``, t in hours awake). Asleep it recovers toward a ceiling;
  how far it got back this morning depends on how long you slept last night, and carried sleep
  debt lowers the start a little more (chronic restriction is not in the classic model; the
  penalty is a small heuristic).
* **C, the body clock** (circadian): a 24-h cosine peaking 12 h after the core body
  temperature minimum (CBTmin), from ``learning.circadian_model`` (your light history) when it has run,
  else 2.5 h before your wake time. A 12-h harmonic gives the early-afternoon dip (the
  "post-lunch dip" is circadian: it shows up without lunch, Monk 2005) and the early-evening
  "wake maintenance zone". The amplitudes are set so a 07:00 riser with an 04:30 CBTmin gets the
  textbook shape: a late-morning peak, a dip about 14:00-15:00, a second wind about 18:00-19:00.
* **W, sleep inertia**: ``-5.72 e^(-1.51 t)``, gone within about an hour of waking.

The sum is on Akerstedt's alertness scale (about 7 is "sleepy"); it is mapped to 0-100 here.
Times are local wall-clock minutes. Pure: no database. The caller supplies wake time, last
night's sleep, debt, the CBTmin clock and the day's events (``dashboard/api/app/day_features``).
A forecast, not a measurement.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Sequence

STEP_MIN = 15
LA, HA = 2.4, 14.3             # alertness floor / ceiling (Akerstedt & Folkard)
WAKE_RATE = 0.0353             # per hour awake
SLEEP_RATE = 0.25              # per hour asleep (8 h gets most of the way back)
PRIOR_AWAKE_H = 16.0           # hours awake before last night's sleep
DEBT_PENALTY_PER_H = 0.2       # alertness units per hour of carried debt...
DEBT_PENALTY_MAX = 1.5         # ...at most
C_AMP = 2.0                    # 24-h circadian amplitude
C2_AMP = 1.2                   # 12-h harmonic: the afternoon dip / evening peak...
C2_PHASE_H = 4.0               # ...peaking 4 h after the 24-h peak (dip ~2 h before it)
INERTIA_AMP, INERTIA_RATE = -5.72, 1.51
CBTMIN_BEFORE_WAKE_H = 2.5     # default CBTmin when the body-clock model has not run
SCALE_LO, SCALE_HI = 6.0, 15.0
INERTIA_SKIP_MIN = 60          # no "best window" in the first hour after waking
FOCUS_DROP = 6.0               # points below the peak still counted as the window
FOCUS_MAX_MIN = 180
DIP_RISE = 4.0                 # points above the dip still counted as the trough
LOW_PCT = 35.0                 # below this: a low-energy stretch
SHIFT_MIN = 240                # events this long (a work shift) are shown, never warned about
DEMANDING = re.compile(r"\b(interview|exam|test|present|presentation|pitch|demo|review|defen[cs]e|"
                       r"surgery|case|board|deadline|negotiat\w*|talk|lecture|1:1|one.on.one)\b",
                       re.IGNORECASE)


def _hhmm(m: float) -> str:
    m = int(round(m)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _clock_h(hhmm: Optional[str]) -> Optional[float]:
    try:
        hh, mm = str(hhmm)[:5].split(":")
        return int(hh) + int(mm) / 60.0
    except Exception:
        return None


def wake_alertness(sleep_h: Optional[float], debt_h: Optional[float] = None) -> float:
    """S at this morning's wake."""
    onset = LA + (HA - LA) * math.exp(-WAKE_RATE * PRIOR_AWAKE_H)
    slept = 8.0 if sleep_h is None else max(0.0, min(12.0, float(sleep_h)))
    s = HA - (HA - onset) * math.exp(-SLEEP_RATE * slept)
    if debt_h:
        s -= min(DEBT_PENALTY_MAX, DEBT_PENALTY_PER_H * max(0.0, float(debt_h)))
    return s


def raw_alertness(hours_awake: float, clock_h: float, s_wake: float, cbtmin_h: float) -> float:
    s = LA + (s_wake - LA) * math.exp(-WAKE_RATE * hours_awake)
    acro = cbtmin_h + 12.0
    c = (C_AMP * math.cos(2 * math.pi * (clock_h - acro) / 24.0)
         + C2_AMP * math.cos(4 * math.pi * (clock_h - (acro + C2_PHASE_H)) / 24.0))
    w = INERTIA_AMP * math.exp(-INERTIA_RATE * hours_awake)
    return s + c + w


def to_pct(raw: float) -> float:
    return max(0.0, min(100.0, (raw - SCALE_LO) / (SCALE_HI - SCALE_LO) * 100.0))


def curve(wake: datetime, bed: datetime, *, sleep_h: Optional[float] = None,
          debt_h: Optional[float] = None, cbtmin: Optional[str] = None) -> List[Dict]:
    """``[{"t": datetime, "clock": "HH:MM", "alertness": 0-100}]`` every 15 min, wake -> bed."""
    s_wake = wake_alertness(sleep_h, debt_h)
    cb = _clock_h(cbtmin)
    if cb is None:
        cb = (wake.hour + wake.minute / 60.0 - CBTMIN_BEFORE_WAKE_H) % 24.0
    out = []
    t = wake
    while t <= bed:
        h_awake = (t - wake).total_seconds() / 3600.0
        clock = t.hour + t.minute / 60.0
        out.append({"t": t, "clock": t.strftime("%H:%M"),
                    "alertness": round(to_pct(raw_alertness(h_awake, clock, s_wake, cb)), 1)})
        t += timedelta(minutes=STEP_MIN)
    return out


def _run(points: List[Dict], i: int, keep) -> tuple:
    lo = hi = i
    while lo - 1 >= 0 and keep(points[lo - 1]):
        lo -= 1
    while hi + 1 < len(points) and keep(points[hi + 1]):
        hi += 1
    return lo, hi


def focus_window(points: List[Dict], wake: datetime) -> Optional[Dict]:
    """The stretch around the day's highest point (after the first hour), within
    ``FOCUS_DROP`` of it, at most 3 h."""
    cands = [i for i, p in enumerate(points)
             if (p["t"] - wake).total_seconds() / 60.0 >= INERTIA_SKIP_MIN]
    if not cands:
        return None
    best = max(cands, key=lambda i: points[i]["alertness"])
    peak = points[best]["alertness"]
    lo, hi = _run(points, best, lambda p: p["alertness"] >= peak - FOCUS_DROP
                  and (p["t"] - wake).total_seconds() / 60.0 >= INERTIA_SKIP_MIN)
    max_steps = FOCUS_MAX_MIN // STEP_MIN
    while hi - lo > max_steps:          # trim the lower end first
        if points[lo]["alertness"] <= points[hi]["alertness"]:
            lo += 1
        else:
            hi -= 1
    return {"start": points[lo]["clock"], "end": points[hi]["clock"],
            "peak": points[best]["clock"], "alertness": peak,
            "t0": points[lo]["t"], "t1": points[hi]["t"] + timedelta(minutes=STEP_MIN)}


def peaks(points: List[Dict], wake: datetime) -> List[Dict]:
    out = []
    for i in range(1, len(points) - 1):
        a, b, c = points[i - 1]["alertness"], points[i]["alertness"], points[i + 1]["alertness"]
        if b >= a and b > c and (points[i]["t"] - wake).total_seconds() >= INERTIA_SKIP_MIN * 60:
            out.append({"clock": points[i]["clock"], "alertness": b})
    return out


def dip(points: List[Dict], pk: List[Dict]) -> Optional[Dict]:
    """The trough between the day's first peak and the next one (the post-lunch dip)."""
    if len(pk) < 2:
        return None
    i0 = next(i for i, p in enumerate(points) if p["clock"] == pk[0]["clock"])
    i1 = next(i for i, p in enumerate(points) if i > i0 and p["clock"] == pk[1]["clock"])
    if i1 - i0 < 2:
        return None
    j = min(range(i0 + 1, i1), key=lambda i: points[i]["alertness"])
    low = points[j]["alertness"]
    lo, hi = _run(points, j, lambda p: p["alertness"] <= low + DIP_RISE)
    lo, hi = max(lo, i0 + 1), min(hi, i1 - 1)
    return {"clock": points[j]["clock"], "alertness": low, "start": points[lo]["clock"],
            "end": points[hi]["clock"], "t0": points[lo]["t"],
            "t1": points[hi]["t"] + timedelta(minutes=STEP_MIN)}


def _zone(t: datetime, alert: float, fw: Optional[Dict], dp: Optional[Dict]) -> str:
    if fw and fw["t0"] <= t < fw["t1"]:
        return "peak"
    if dp and dp["t0"] <= t < dp["t1"]:
        return "dip"
    if alert < LOW_PCT:
        return "low"
    return "steady"


def place_events(points: List[Dict], events: Sequence[Dict], fw: Optional[Dict],
                 dp: Optional[Dict], caffeine_cutoff: Optional[str] = None) -> List[Dict]:
    """Each timed event today with its forecast energy, zone and (for a demanding one in a
    trough) a warning. ``events``: ``[{"start": datetime, "end": datetime|None, "title"}]``."""
    out = []
    if not points:
        return out
    day0, day1 = points[0]["t"], points[-1]["t"] + timedelta(minutes=STEP_MIN)
    for ev in events:
        st = ev.get("start")
        if not isinstance(st, datetime):
            continue
        en = ev.get("end") if isinstance(ev.get("end"), datetime) else st + timedelta(minutes=30)
        if en <= day0 or st >= day1:
            continue
        title = str(ev.get("title") or "")[:60]
        dur = (en - st).total_seconds() / 60.0
        inside = [p for p in points if st <= p["t"] < en] or \
            [min(points, key=lambda p: abs((p["t"] - st).total_seconds()))]
        mean = sum(p["alertness"] for p in inside) / len(inside)
        zones = [_zone(p["t"], p["alertness"], fw, dp) for p in inside]
        zone = ("dip" if "dip" in zones else "low" if zones.count("low") * 2 >= len(zones)
                else "peak" if "peak" in zones else "steady")
        demanding = bool(DEMANDING.search(title)) or 60 <= dur < SHIFT_MIN
        item = {"start": st.strftime("%H:%M"), "end": en.strftime("%H:%M"), "title": title,
                "alertness": round(mean, 1), "zone": zone, "demanding": demanding}
        if demanding and dur < SHIFT_MIN and zone in ("dip", "low"):
            where = "your afternoon dip" if zone == "dip" else "a low-energy stretch"
            tip = "move it earlier if you can; if not, 10 minutes of daylight or a brisk walk first"
            cut = _clock_h(caffeine_cutoff)
            if cut is not None and st.hour + st.minute / 60.0 - 0.5 <= cut:
                tip += f", and a coffee 20-30 min before (before your {caffeine_cutoff} cutoff)"
            item["warning"] = f"{title or 'Your event'} at {item['start']} sits in {where}: {tip}."
        out.append(item)
    return out


def forecast(wake: datetime, bed: datetime, *, sleep_h: Optional[float] = None,
             debt_h: Optional[float] = None, cbtmin: Optional[str] = None,
             events: Sequence[Dict] = (), caffeine_cutoff: Optional[str] = None,
             now: Optional[datetime] = None) -> Dict:
    if bed <= wake:
        bed = wake + timedelta(hours=16)
    pts = curve(wake, bed, sleep_h=sleep_h, debt_h=debt_h, cbtmin=cbtmin)
    fw = focus_window(pts, wake)
    pk = peaks(pts, wake)
    dp = dip(pts, pk)
    evs = place_events(pts, events, fw, dp, caffeine_cutoff)
    summary = []
    if fw:
        summary.append(f"Best focus window {fw['start']}–{_hhmm(_clock_h(fw['end']) * 60 + STEP_MIN)}")
    if dp:
        summary.append(f"afternoon dip around {dp['clock']}")
    if len(pk) >= 2:
        summary.append(f"a second wind around {pk[1]['clock']}")
    warnings = [e["warning"] for e in evs if e.get("warning")]
    cur = None
    if now is not None and pts and pts[0]["t"] <= now <= pts[-1]["t"]:
        p = min(pts, key=lambda q: abs((q["t"] - now).total_seconds()))
        cur = {"clock": p["clock"], "alertness": p["alertness"],
               "zone": _zone(p["t"], p["alertness"], fw, dp)}

    def clean(d):
        return {k: v for k, v in (d or {}).items() if k not in ("t0", "t1")} if d else None
    best = clean(fw)
    if best:
        best["end"] = _hhmm(_clock_h(fw["end"]) * 60 + STEP_MIN)
    dd = clean(dp)
    if dd:
        dd["end"] = _hhmm(_clock_h(dp["end"]) * 60 + STEP_MIN)
    return {
        "wake": wake.strftime("%H:%M"), "bed": bed.strftime("%H:%M"), "step_min": STEP_MIN,
        "points": [{"t": p["clock"], "alertness": p["alertness"],
                    "zone": _zone(p["t"], p["alertness"], fw, dp)} for p in pts],
        "best_window": best, "dip": dd, "peaks": pk, "events": evs, "warnings": warnings,
        "now": cur, "summary": (", ".join(summary) + ".") if summary else None,
        "inputs": {"sleep_h": sleep_h, "debt_h": debt_h,
                   "cbtmin": cbtmin or _hhmm((wake.hour + wake.minute / 60.0
                                              - CBTMIN_BEFORE_WAKE_H) * 60),
                   "cbtmin_source": "body_clock" if cbtmin else "wake_time"},
        "model": "three-process alertness (Akerstedt & Folkard) with a 12-h harmonic",
        "note": "A forecast from sleep and your body clock, not a measurement.",
    }


__all__ = ["forecast", "curve", "focus_window", "peaks", "dip", "place_events",
           "wake_alertness"]
