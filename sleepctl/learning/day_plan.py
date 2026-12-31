"""The morning's plan for the day: one call, PUSH / MAINTAIN / RECOVER, and what follows from it.

Built on the morning readiness (``learning.morning.readiness``: last night's HRV and resting heart
rate against your own 28-day baseline, the illness watch, sleep debt, last night's sleep) and
tonight's bedtime (``learning.schedule_audit``: wake time minus need, latency and a share of the
debt). Pure: the caller gathers the inputs (``dashboard/api/app/day_features.py``).

What it decides
---------------
* **Call.** RECOVER when the illness watch fires, readiness is low (< 55), HRV is well below or
  resting heart rate well above your usual, the debt is large (>= 5 h), last night was 2 h+
  short, or this week's effort is 1.5x your usual with HRV down. PUSH when readiness is high (>= 78, with HRV or resting heart rate measured), the debt
  small and nothing argues against it. Otherwise MAINTAIN.
* **Training** (the owner logs workouts in another app, Zone): intensity and volume guidance and
  a one-line suggestion, never a programme.
* **Caffeine cutoff**: caffeine's half-life is about 5 h, so a cup 8 h before bed is still about a
  third active at lights out. The cutoff sits 8 h before tonight's target bedtime (9 h when you
  carry debt, 10 h on a RECOVER day), never later than 14:00 (the line the disruptor analysis
  uses). A running experiment's cutoff wins. The caffeine-on-board curve refines this elsewhere.
* **Bedtime**: tonight's in-bed time, 30 min earlier on a RECOVER day (45 min when the illness
  watch fires), and the wind-down an hour before it. Advisory: nothing here moves the bed's
  temperature plan or arms anything.
* **Actions**: the one or two things that matter most today.

Wellness guidance from your own baselines, not medical advice.
"""

from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional

PUSH, MAINTAIN, RECOVER = "PUSH", "MAINTAIN", "RECOVER"
LABELS = {PUSH: "Push", MAINTAIN: "Maintain", RECOVER: "Recover"}

HALF_LIFE_H = 5.0
CUTOFF_H = {PUSH: 8.0, MAINTAIN: 8.0, RECOVER: 10.0}
CUTOFF_DEBT_H = 9.0            # MAINTAIN with 2 h+ of debt
CUTOFF_LATEST_MIN = 14 * 60    # never later than 14:00
WIND_DOWN_MIN = 60
EARLIER_RECOVER_MIN = 30
EARLIER_ILL_MIN = 45
PUSH_SCORE = 78.0
RECOVER_SCORE = 55.0
DEBT_RECOVER_H = 5.0
DEBT_PUSH_MAX_H = 3.0
LOAD_HIGH, LOAD_HRV_Z = 1.5, -0.5   # a hard week only means "recover" when HRV agrees
NOTE = "Wellness guidance from your own baselines, not medical advice."


# ------------------------------------------------------------------ clock helpers
def to_min(hhmm: Optional[str]) -> Optional[int]:
    try:
        hh, mm = str(hhmm)[:5].split(":")
        h, m = int(hh), int(mm)
    except Exception:
        return None
    if not (0 <= h < 24 and 0 <= m < 60):
        return None
    return h * 60 + m


def fmt(m: float) -> str:
    m = int(round(m)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def evening_min(hhmm: Optional[str]) -> Optional[int]:
    """Minutes since midnight with times after midnight (before noon) counted as the next day,
    so a 00:30 bedtime sorts after 23:30."""
    m = to_min(hhmm)
    if m is None:
        return None
    return m + 1440 if m < 12 * 60 else m


# ------------------------------------------------------------------ the call
def decide(readiness: Optional[dict], debt_h: Optional[float] = None,
           sleep_h: Optional[float] = None, need_h: float = 8.0,
           illness: bool = False) -> Dict:
    """``{"call", "why": [...]}`` from the readiness dict and the sleep numbers."""
    r = readiness or {}
    z = r.get("z") or {}
    zh, zr = z.get("hrv"), z.get("rhr")
    score = r.get("score")
    load = r.get("training_load")
    ill = bool(illness or r.get("illness_watch"))
    why: List[str] = []
    rec: List[str] = []
    if ill:
        rec.append("your vitals look like your body is fighting something")
    if isinstance(score, (int, float)) and score < RECOVER_SCORE:
        rec.append(f"readiness {score:.0f}")
    if isinstance(zh, (int, float)) and zh <= -1.5:
        rec.append("HRV well below your usual")
    if isinstance(zr, (int, float)) and zr >= 2.0:
        rec.append("resting heart rate well above your usual")
    if debt_h is not None and debt_h >= DEBT_RECOVER_H:
        rec.append(f"{debt_h:.1f} h of sleep debt")
    if sleep_h is not None and sleep_h < need_h - 2.0:
        rec.append(f"only {sleep_h:.1f} h asleep last night")
    if (isinstance(load, (int, float)) and load >= LOAD_HIGH
            and isinstance(zh, (int, float)) and zh <= LOAD_HRV_Z):
        rec.append(f"this week's effort is {load:.1f}x your usual and your HRV is down")
    if rec:
        return {"call": RECOVER, "why": rec}
    known = isinstance(zh, (int, float)) or isinstance(zr, (int, float))
    blockers = []
    if isinstance(zh, (int, float)) and zh <= -1.0:
        blockers.append("HRV below your usual")
    if isinstance(zr, (int, float)) and zr >= 1.0:
        blockers.append("resting heart rate up")
    if debt_h is not None and debt_h >= DEBT_PUSH_MAX_H:
        blockers.append(f"{debt_h:.1f} h of sleep debt")
    if sleep_h is not None and sleep_h < need_h - 1.0:
        blockers.append(f"{sleep_h:.1f} h asleep last night")
    if isinstance(load, (int, float)) and load >= 1.5:
        blockers.append(f"training load {load:.1f}x your usual")
    if isinstance(score, (int, float)) and score >= PUSH_SCORE and known and not blockers:
        why.append(f"readiness {score:.0f}")
        if isinstance(zh, (int, float)) and zh >= 0.5:
            why.append("HRV above your usual")
        if isinstance(zr, (int, float)) and zr <= -0.5:
            why.append("resting heart rate low")
        return {"call": PUSH, "why": why}
    if not known and score is None:
        why.append("no HRV or resting heart rate baseline yet")
    return {"call": MAINTAIN, "why": blockers or why}


def training(call: str, illness: bool = False, load: Optional[float] = None) -> Dict:
    """Intensity / volume guidance for a day logged in a separate workout app (Zone)."""
    if call == PUSH:
        return {"intensity": "hard", "volume": "full", "zones": "Zone 4-5 work is fine",
                "suggestion": "Your best day for a hard session: intervals or a heavy lift, "
                              "full volume."}
    if call == RECOVER and illness:
        return {"intensity": "rest", "volume": "none", "zones": "Zone 1 at most",
                "suggestion": "Rest day: a gentle walk at most. No hard training while your "
                              "body is fighting something."}
    if call == RECOVER:
        return {"intensity": "easy", "volume": "about half", "zones": "Zone 1-2 only",
                "suggestion": "Easy Zone 1-2 for 20-40 min, or rest; skip intervals and heavy "
                              "lifts."}
    if isinstance(load, (int, float)) and load >= 1.3:
        return {"intensity": "moderate", "volume": "about three quarters", "zones": "mostly Zone 2",
                "suggestion": f"Your training load is up ({load:.1f}x usual): keep it to Zone 2 "
                              "and trim the volume by about a quarter."}
    return {"intensity": "moderate", "volume": "normal", "zones": "mostly Zone 2-3",
            "suggestion": "Train as planned, mostly Zone 2-3; save max efforts for a Push day."}


def caffeine_cutoff(call: str, bed_hhmm: Optional[str], debt_h: Optional[float] = None,
                    experiment_cutoff: Optional[str] = None) -> Dict:
    """``{"cutoff", "hours_before_bed", "at_bed_fraction", "source", "text"}``."""
    hours = CUTOFF_H.get(call, 8.0)
    if call == MAINTAIN and debt_h is not None and debt_h >= 2.0:
        hours = CUTOFF_DEBT_H
    bed = evening_min(bed_hhmm)
    source = "bedtime"
    if experiment_cutoff and to_min(experiment_cutoff) is not None:
        cut = to_min(experiment_cutoff)
        source = "experiment"
    elif bed is not None:
        cut = min(bed - hours * 60.0, CUTOFF_LATEST_MIN)
        if cut == CUTOFF_LATEST_MIN and bed - hours * 60.0 > CUTOFF_LATEST_MIN:
            source = "latest"
    else:
        cut = CUTOFF_LATEST_MIN
        source = "default"
    gap_h = ((bed - cut) / 60.0) if bed is not None else None
    frac = round(0.5 ** (gap_h / HALF_LIFE_H), 2) if gap_h is not None and gap_h > 0 else None
    text = f"Last caffeine by {fmt(cut)}"
    if frac is not None:
        text += f" (about {int(round(frac * 100))}% of it is still active at bedtime)"
    if source == "experiment":
        text += ", your experiment's cutoff"
    return {"cutoff": fmt(cut), "hours_before_bed": round(gap_h, 1) if gap_h is not None else None,
            "half_life_h": HALF_LIFE_H, "at_bed_fraction": frac, "source": source, "text": text}


def bedtime(call: str, tonight: Optional[dict], illness: bool = False,
            natural_wake: Optional[str] = None, need_h: float = 8.0) -> Optional[Dict]:
    """Tonight's target bedtime and wind-down start, earlier on a RECOVER day."""
    t = tonight or {}
    base = to_min(t.get("in_bed_by"))
    asleep = to_min(t.get("asleep_by"))
    wake = t.get("wake")
    source = "plan"
    if base is None and natural_wake and to_min(natural_wake) is not None:
        asleep = (to_min(natural_wake) - int(need_h * 60)) % 1440
        base = (asleep - 15) % 1440
        wake = natural_wake
        source = "body_clock"
    if base is None:
        return None
    earlier = 0
    if call == RECOVER:
        earlier = EARLIER_ILL_MIN if illness else EARLIER_RECOVER_MIN
    target = base - earlier
    return {"target": fmt(target), "wind_down": fmt(target - WIND_DOWN_MIN),
            "asleep_by": fmt(asleep - earlier) if asleep is not None else None,
            "wake": wake, "usual": fmt(base), "earlier_by_min": earlier, "source": source}


def actions(call: str, *, illness: bool, bed: Optional[dict], caf: dict,
            debt_h: Optional[float], sleep_h: Optional[float], need_h: float,
            focus: Optional[str] = None, now: Optional[datetime] = None,
            comfort: Optional[str] = None) -> List[str]:
    """The one or two things that matter most today, most important first."""
    tgt = (bed or {}).get("target")
    early = (bed or {}).get("earlier_by_min") or 0
    out: List[str] = []
    if illness:
        out.append("Ease off today: rest, fluids, no hard training.")
        if tgt:
            out.append(f"Early night: in bed by {tgt}" + (f" ({early} min early)" if early else "")
                       + (f", {comfort}" if comfort else "") + ".")
        return out[:2]
    if call == RECOVER:
        if tgt and debt_h is not None and debt_h >= 2.0:
            out.append(f"In bed by {tgt} ({early} min early) to start paying back "
                       f"{debt_h:.1f} h of sleep debt.")
        elif tgt:
            out.append(f"In bed by {tgt}: tonight's sleep is today's best training.")
        if sleep_h is not None and sleep_h < need_h - 1.5 and (now is None or now.hour < 15):
            out.append("If you can, a 20-min nap before 15:00.")
        else:
            out.append("Keep training to easy Zone 1-2, or rest.")
        return out[:2]
    if call == PUSH:
        out.append("Put your hardest session or deepest work in " +
                   (f"your best window ({focus})." if focus else "the late morning."))
        out.append(f"Caffeine before {caf.get('cutoff')}, then keep the {tgt or 'usual'} bedtime "
                   "to bank today's training.")
        return out[:2]
    # MAINTAIN
    if tgt and debt_h is not None and debt_h >= 1.0:
        out.append(f"In bed by {tgt} so the {debt_h:.1f} h debt stops growing.")
    if focus:
        out.append(f"Your best focus window is {focus}: protect it for the work that matters.")
    if len(out) < 2:
        out.append(f"Last caffeine by {caf.get('cutoff')}.")
    return out[:2]


def build(readiness: Optional[dict], *, tonight: Optional[dict] = None,
          debt_h: Optional[float] = None, sleep_h: Optional[float] = None, need_h: float = 8.0,
          now: Optional[datetime] = None, illness: Optional[dict] = None,
          experiment_cutoff: Optional[str] = None, natural_wake: Optional[str] = None,
          focus_window: Optional[str] = None) -> Dict:
    """The day plan. ``illness`` is ``learning.illness_watch``'s status (``{"level", ...}``):
    a "likely" level counts as the illness watch even if this morning's readiness missed it."""
    r = readiness or {}
    ill = bool(r.get("illness_watch")) or (illness or {}).get("level") == "likely"
    d = decide(r, debt_h, sleep_h, need_h, ill)
    call = d["call"]
    tr = training(call, ill, r.get("training_load"))
    bed = bedtime(call, tonight, ill, natural_wake, need_h)
    caf = caffeine_cutoff(call, (bed or {}).get("target"), debt_h, experiment_cutoff)
    comfort = (((illness or {}).get("tonight") or {}).get("comfort_text")) if ill else None
    if ill and not comfort:
        comfort = "the bed a step or two warmer than usual"
    acts = actions(call, illness=ill, bed=bed, caf=caf, debt_h=debt_h, sleep_h=sleep_h,
                   need_h=need_h, focus=focus_window, now=now, comfort=comfort)
    if call == PUSH:
        headline = "Push: you're recovered. A day for hard training."
    elif call == RECOVER and ill:
        headline = "Recover: your body may be fighting something. Ease off, early night."
    elif call == RECOVER:
        headline = "Recover: go easy today and get to bed early."
    else:
        headline = "Maintain: train as planned and keep tonight's bedtime."
    out = {"call": call, "label": LABELS[call], "headline": headline,
           "score": r.get("score"), "why": d["why"], "training": tr,
           "training_line": f"{tr['intensity'].capitalize()} · {tr['zones']} · volume {tr['volume']}",
           "caffeine": caf, "caffeine_cutoff": caf["cutoff"], "bedtime": bed,
           "actions": acts, "illness": ill, "focus_window": focus_window, "note": NOTE,
           # which biomarkers moved the call (learning.morning.readiness, insight.wiring)
           "drivers": [d for d in r.get("drivers") or [] if d.get("moved")],
           "markers": list(r.get("drivers") or [])}
    if ill:
        out["tonight_comfort"] = comfort
    return out


__all__ = ["build", "decide", "training", "caffeine_cutoff", "bedtime", "actions",
           "PUSH", "MAINTAIN", "RECOVER"]
