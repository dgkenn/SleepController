"""Getting-sick early warning, by day: when wrist temperature, resting heart rate, breathing rate
(and HRV) move off your own baseline together, say so once, while there is still a day to act on
it ("ease off today, early night"), and shape tonight's plan.

The signals and their thresholds are the morning readiness' illness watch
(``learning.morning.readiness``: two or more of wrist temperature +0.5 °C, breathing rate
+1.5/min, resting heart rate +5 bpm, HRV down 1.5 spreads, against the previous 28 days); this
module does not re-derive them. It adds what the morning card cannot do:

* **a level**: ``clear``, ``watch`` (one signal off: common noise, shown but never pushed) and
  ``likely`` (two or more together);
* **episodes**: consecutive flagged days (a gap of up to ``EPISODE_GAP_DAYS`` clear days still
  counts as the same episode) are one episode, and an episode gets ONE push;
* **when to push**: by day only (07:00-21:00), never during a night session, and only once the
  day's Health data has landed (the app syncs it during the day; the box re-checks after each
  vitals upload);
* **tonight**: an earlier target bedtime (45 min) and the suggestion to set the bed's comfort a
  step or two warmer (a body fighting an infection raises its temperature set point, so a normal
  bed feels cold). A recommendation only: it never steers the controller.

Wellness information from your own baselines, not a diagnosis. Pure: the caller loads and saves
the episode state (``dashboard/api/app/day_features.py``, settings_kv ``illness_episode``).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

CLEAR, WATCH, LIKELY = "clear", "watch", "likely"
EPISODE_GAP_DAYS = 2
PUSH_HOURS = (7, 21)
EARLIER_BED_MIN = 45
NOTE = "Wellness information from your own baselines, not a diagnosis."


def assess(readiness: Optional[dict]) -> Dict:
    """``{"level", "signals", "count", "z", "values"}`` from ``morning.readiness``'s output."""
    r = readiness or {}
    signals: List[str] = list(r.get("illness_signals") or [])
    n = len(signals)
    level = LIKELY if (r.get("illness_watch") or n >= 2) else WATCH if n == 1 else CLEAR
    return {"level": level, "signals": signals, "count": n,
            # supporting signals (insight.wiring.illness_support): shown, never sole triggers
            "supporting": [{"text": t} for t in r.get("illness_supporting") or []],
            "z": r.get("z") or {}, "values": r.get("values") or {},
            "baseline_nights": r.get("baseline_nights") or {}}


def update_episode(state: Optional[dict], level: str, today: date) -> Tuple[Optional[dict], bool]:
    """(new state, started a new episode). The state is ``{"start", "last", "notified"}``
    (ISO dates / timestamp). Only a ``likely`` day extends or starts an episode."""
    st = dict(state) if state else None
    if level != LIKELY:
        return st, False
    iso = today.isoformat()
    if st and st.get("last"):
        try:
            last = date.fromisoformat(str(st["last"])[:10])
        except ValueError:
            last = None
        if last is not None and today - last <= timedelta(days=EPISODE_GAP_DAYS + 1) and last <= today:
            st["last"] = max(str(st["last"])[:10], iso)
            return st, False
    return {"start": iso, "last": iso, "notified": None}, True


def active(state: Optional[dict], today: date) -> bool:
    """An episode flagged today or yesterday (yesterday's still shapes today's plan)."""
    try:
        last = date.fromisoformat(str((state or {}).get("last"))[:10])
    except (TypeError, ValueError):
        return False
    return timedelta(0) <= today - last <= timedelta(days=1)


def should_push(state: Optional[dict], level: str, now: datetime, in_session: bool) -> bool:
    if level != LIKELY or not state or state.get("notified"):
        return False
    if in_session or not (PUSH_HOURS[0] <= now.hour < PUSH_HOURS[1]):
        return False
    return state.get("last") == now.date().isoformat()


def tonight(level: str, base_bed: Optional[str] = None) -> Optional[Dict]:
    """Tonight's adjustment for a likely episode: earlier bed, warmer comfort. Advisory."""
    if level != LIKELY:
        return None
    target = None
    if base_bed:
        try:
            hh, mm = (int(x) for x in str(base_bed)[:5].split(":"))
            m = (hh * 60 + mm - EARLIER_BED_MIN) % 1440
            target = f"{m // 60:02d}:{m % 60:02d}"
        except ValueError:
            target = None
    return {"earlier_bed_min": EARLIER_BED_MIN, "target_bed": target, "comfort": "warmer",
            "comfort_text": "the bed a step or two warmer than usual",
            "text": ("Tonight: an early night"
                     + (f", in bed by {target}" if target else f", {EARLIER_BED_MIN} min early")
                     + ", with the bed a step or two warmer than usual (a body fighting "
                       "something runs a higher set point, so a normal bed feels cold)."),
            "steers_bed": False}


def message(signals: List[str], target_bed: Optional[str] = None) -> Dict:
    """The push: ``{"title", "body"}``."""
    what = ", ".join(signals[:3]) if signals else "several of your vitals are off"
    body = (f"{what[:1].upper() + what[1:]}: your body may be fighting something. Ease off today "
            "(light training at most, fluids) and plan an early night"
            + (f" (in bed by {target_bed}, bed a step warmer)" if target_bed else "")
            + ". Not a diagnosis; see a clinician if you feel unwell.")
    return {"title": "Ease off today, early night", "body": body[:400]}


def status(readiness: Optional[dict], state: Optional[dict], today: date,
           base_bed: Optional[str] = None) -> Dict:
    """Everything a view needs: level, signals, the episode and tonight's adjustment."""
    a = assess(readiness)
    lvl = a["level"]
    if lvl != LIKELY and active(state, today):
        lvl = LIKELY            # yesterday's episode still shapes today
    out = dict(a, level=lvl, episode=state, tonight=tonight(lvl, base_bed), note=NOTE)
    if lvl == LIKELY:
        out["headline"] = "Your body may be fighting something: ease off, early night."
    elif lvl == WATCH:
        out["headline"] = f"One vital off your usual ({a['signals'][0]}); usually noise, worth a look tomorrow."
    return out


__all__ = ["assess", "update_episode", "active", "should_push", "tonight", "message", "status",
           "CLEAR", "WATCH", "LIKELY"]
