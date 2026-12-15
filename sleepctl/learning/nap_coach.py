"""Nap coach: when sleep debt is high and it is early enough in the day, suggest a 20-minute nap
on the bed, armed in one tap.

It decides only WHETHER and WHEN to suggest; the nap itself is the existing nap session
(``POST /tonight/nap`` -> the daemon's ``_start_nap`` -> ``controller.nap``), unchanged: the
bed's nap program (warm opener, kept light so slow-wave sleep does not set in), the wake by the
Pod's vibration at the deadline (plus the phone alarm when one is set up), and the daemon's
"protect" while the nap is armed. No new steering and no new temperatures.

Why 20 minutes, and why before 15:00:

* A ~10-20 min nap restores alertness with little sleep inertia; ~30 min reaches slow-wave sleep
  and wakes you groggy (Brooks & Lack 2006, Sleep 29:831; Lovato & Lack 2010, Prog Brain Res
  185:155). ``nap.py`` already runs a 20-min request as a POWER nap (20 min of SLEEP after
  onset, capped if onset never comes).
* Naps late in the afternoon eat into the night's sleep pressure and delay sleep onset
  (Dhand & Sohal 2006; the post-lunch dip is ~13:00-15:00). The coach stops suggesting at
  ``CUTOFF_HOUR`` and refuses to arm after it unless the user overrides.

Pure: every input is passed in, so it is tested without a box.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

#: Debt (hours, the same 14-night weighted debt the plan uses) at which a nap is worth suggesting.
DEBT_HIGH_H = 3.0
#: ...or a short last night alone (hours asleep).
SHORT_NIGHT_H = 6.0
#: Suggest from late morning (the post-lunch dip comes after) ...
EARLIEST_HOUR = 11
#: ... and not from this hour on (later naps hurt the night). Arming after it needs an override.
CUTOFF_HOUR = 15
#: The nap length the coach arms: a power nap, woken before deep sleep.
NAP_MIN = 20
#: Allowed lengths for a coach-armed nap (20-25 min: light sleep only).
NAP_RANGE = (15, 25)


def _hhmm(h: int) -> str:
    return f"{h:02d}:00"


def suggest(debt_h: Optional[float], now: datetime, *, last_sleep_h: Optional[float] = None,
            session_running: bool = False, napped_today: bool = False,
            vibration_ok: bool = True) -> dict:
    """Should the app offer a nap now? Always returns the whole picture, so the card can say why
    not. ``now`` is local wall-clock time."""
    debt = None if debt_h is None else float(debt_h)
    short = last_sleep_h is not None and float(last_sleep_h) < SHORT_NIGHT_H
    tired = (debt is not None and debt >= DEBT_HIGH_H) or short
    late = now.hour >= CUTOFF_HOUR
    early = now.hour < EARLIEST_HOUR
    why_not = None
    if session_running:
        why_not = "A sleep session is already running."
    elif napped_today:
        why_not = "You already napped today."
    elif not tired:
        why_not = ("No sleep debt to speak of." if debt is not None or last_sleep_h is not None
                   else "No measured nights yet to judge your sleep debt.")
    elif late:
        why_not = (f"It's after {_hhmm(CUTOFF_HOUR)}: a nap now would make tonight's sleep come "
                   f"later. Go to bed a little earlier instead.")
    elif early:
        why_not = (f"Too early: the afternoon dip ({_hhmm(13)}-{_hhmm(CUTOFF_HOUR)}) is the best "
                   f"time for a nap.")
    reasons = []
    if debt is not None and debt >= DEBT_HIGH_H:
        reasons.append(f"{debt:.1f} h of sleep debt over the last two weeks")
    if short:
        reasons.append(f"only {float(last_sleep_h):.1f} h asleep last night")
    wake = ({"method": "pod_vibration",
             "text": "The bed vibrates to wake you (and your phone alarm, if set up)."}
            if vibration_ok else
            {"method": "phone_alarm",
             "text": "The Pod is not taking alarm writes right now: your phone and Watch alarm "
                     "wake you instead."})
    return {
        "suggest": why_not is None,
        "why_not": why_not,
        "reason": ("; ".join(reasons).capitalize() + ".") if reasons else None,
        "debt_h": None if debt is None else round(debt, 1),
        "duration_min": NAP_MIN,
        "cutoff": _hhmm(CUTOFF_HOUR),
        "late": late,
        "can_arm": not session_running and not late,
        "override_needed": late,
        "wake": wake,
        "bed": ("The bed runs its usual nap program: a warm start, then held in light sleep, "
                "never colder than your nap button gives you."),
        "text": (f"A {NAP_MIN}-minute nap on the bed now: you wake before deep sleep, so "
                 f"without the grogginess." if why_not is None else why_not),
    }


def check_arm(now: datetime, duration_min: int, *, override: bool = False,
              session_running: bool = False) -> Optional[str]:
    """Why a coach nap cannot be armed now, or None when it can."""
    if session_running:
        return "A sleep session is already running."
    lo, hi = NAP_RANGE
    if not (lo <= int(duration_min) <= hi):
        return f"A coach nap is {lo}-{hi} minutes (longer naps reach deep sleep)."
    if now.hour >= CUTOFF_HOUR and not override:
        return (f"It's after {_hhmm(CUTOFF_HOUR)}: a nap now would cost you tonight's sleep. "
                f"Send override to nap anyway.")
    return None


__all__ = ["suggest", "check_arm", "DEBT_HIGH_H", "CUTOFF_HOUR", "NAP_MIN", "NAP_RANGE"]
