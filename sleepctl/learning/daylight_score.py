"""Daylight score: turn Apple's ``time_in_daylight`` into light coaching for the body clock.

Morning outdoor light is the strongest lever on circadian timing (bright light after CBTmin
advances the clock; Khalsa 2003 phase-response curve). This reads the day's daylight minutes and,
when the export carries timestamps, the hourly breakdown, and scores three windows:

* **Morning** -- aim for >= ``MORNING_TARGET_MIN`` outdoors before ``MORNING_BY_H``:00, the biggest
  win for a stable, early clock;
* **Midday top-up** -- any more daylight across the day, for alertness and mood;
* **Evening dimming** -- from roughly two hours before bed, bright/outdoor light should stop; this
  hands the app the ``dim_from`` time to tie into the existing wind-down and room-light prompts.

It also reads the body-clock model (``learning.circadian_model``) and flags drift: the modelled
natural wake pulling away from the user's scheduled wake means the clock is sliding, usually from
too little morning light. Degrades quietly: no daylight data -> ``status: no_data``; no model ->
no drift. Private; nothing published.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

MORNING_TARGET_MIN = 25.0       #: outdoor minutes before MORNING_BY_H that set the clock
MORNING_BY_H = 10               #: "morning light" counts up to this local hour
DAY_GOAL_MIN = 30.0             #: total daylight minutes for the day
EVENING_DIM_BEFORE_BED_H = 2.0  #: stop bright light this many hours before bed
DRIFT_FLAG_MIN = 30.0           #: natural-wake vs scheduled-wake gap that counts as drifting


def _local(ts: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
    except Exception:
        return None


def samples_on(conn, day: str) -> List[Tuple[int, float]]:
    """``[(hour, minutes)]`` of daylight on local date ``day``; one entry per source sample."""
    out: List[Tuple[int, float]] = []
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric='time_in_daylight'"
                            ).fetchall()
    except Exception:
        return out
    for ts, v in rows:
        d = _local(ts)
        if d is None or v is None:
            continue
        if d.date().isoformat() == day:
            out.append((d.hour, float(v)))
    return out


def _parse_clock(hhmm: Optional[str]) -> Optional[float]:
    if not hhmm:
        return None
    try:
        hh, mm = (int(x) for x in str(hhmm).split(":")[:2])
        return hh * 60.0 + mm
    except Exception:
        return None


def drift(conn, now: Optional[datetime] = None, scheduled_wake: Optional[str] = None) -> dict:
    """Body-clock drift from the model's natural wake vs the scheduled/usual wake."""
    out: dict = {"drifting": False, "natural_wake": None, "scheduled_wake": scheduled_wake,
                 "gap_min": None}
    try:
        from sleepctl.learning.circadian_model import latest
        m = latest(conn, now=now, fresh_h=72.0)
    except Exception:
        m = None
    if not m:
        return out
    nat = m.get("natural_wake_clock")
    out["natural_wake"] = nat
    nm, sm = _parse_clock(nat), _parse_clock(scheduled_wake)
    if nm is None or sm is None:
        return out
    gap = (nm - sm + 720) % 1440 - 720      # signed minutes, nearest wrap
    out["gap_min"] = round(gap)
    if abs(gap) >= DRIFT_FLAG_MIN:
        out["drifting"] = True
        out["direction"] = "later" if gap > 0 else "earlier"
        out["note"] = (f"Your body clock's natural wake (~{nat}) is pulling "
                       f"{abs(gap):.0f} min {out['direction']} than your {scheduled_wake} wake; "
                       + ("get bright morning light to pull it back."
                          if gap > 0 else "a little later/less morning light would ease it."))
    return out


def score(conn, now: Optional[datetime] = None, in_bed_by: Optional[str] = None,
          scheduled_wake: Optional[str] = None) -> dict:
    """GET /day/light: today's daylight against the three windows + body-clock drift."""
    now = now or datetime.now()
    day = now.date().isoformat()
    samples = samples_on(conn, day)
    total = round(sum(v for _, v in samples), 1)
    morning = round(sum(v for h, v in samples if h < MORNING_BY_H), 1)
    has_hourly = any(h != 0 for h, _ in samples) or len(samples) > 1
    out: dict = {
        "date": day, "total_min": total, "goal_min": DAY_GOAL_MIN,
        "morning_min": morning, "morning_target_min": MORNING_TARGET_MIN,
        "morning_by": f"{MORNING_BY_H:02d}:00", "has_hourly": has_hourly,
    }
    if not samples:
        out["status"] = "no_data"
        out["headline"] = "No daylight logged today yet."
        out["drift"] = drift(conn, now, scheduled_wake)
        return out
    # morning window
    before_morning_cut = now.hour < MORNING_BY_H
    if morning >= MORNING_TARGET_MIN:
        out["morning_status"] = "done"
    elif before_morning_cut:
        out["morning_status"] = "go"
        out["morning_prompt"] = (f"{MORNING_TARGET_MIN - morning:.0f} more min outside before "
                                 f"{MORNING_BY_H:02d}:00 sets your clock for tonight.")
    else:
        out["morning_status"] = "missed"
        out["morning_prompt"] = ("Little morning light today; a midday walk still helps, and try "
                                 "earlier tomorrow.")
    # day total
    out["day_status"] = "done" if total >= DAY_GOAL_MIN else "short"
    if total < DAY_GOAL_MIN and now.hour < 17:
        out["midday_prompt"] = f"{DAY_GOAL_MIN - total:.0f} min of daylight left to reach today's goal."
    # evening dimming
    bed = _parse_clock(in_bed_by)
    if bed is not None:
        if bed < 12 * 60:     # after midnight
            bed += 1440
        dim_from = bed - EVENING_DIM_BEFORE_BED_H * 60
        out["dim_from"] = f"{int(dim_from // 60) % 24:02d}:{int(dim_from % 60):02d}"
        now_min = now.hour * 60 + now.minute + (1440 if now.hour < 6 else 0)
        out["dim_now"] = now_min >= dim_from
        if out["dim_now"]:
            out["evening_prompt"] = "Dim the lights and ease off screens: your wind-down window is open."
    # overall 0-100: morning weighted highest, then day total
    m_frac = min(1.0, morning / MORNING_TARGET_MIN)
    d_frac = min(1.0, total / DAY_GOAL_MIN)
    out["score"] = round(100 * (0.6 * m_frac + 0.4 * d_frac))
    out["drift"] = drift(conn, now, scheduled_wake)
    bits = []
    if out["morning_status"] == "done":
        bits.append(f"{morning:.0f} min morning light")
    elif out.get("morning_prompt"):
        bits.append(out["morning_prompt"])
    if out["day_status"] == "done":
        bits.append(f"{total:.0f} min total today")
    out["headline"] = " ".join(bits) if bits else f"{total:.0f} min of daylight today."
    return out


__all__ = ["score", "drift", "samples_on", "MORNING_TARGET_MIN", "DAY_GOAL_MIN"]
