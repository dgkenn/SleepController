"""One line in the evening: what today means for tonight, and the bedtime to aim for.

Built on ``insight.wiring.tonight_context`` (what is in play tonight, and what your own nights say
about it). Something your own data has shown makes no difference to you is left out. Pure.

Late caffeine moves the time you aim for by 30 min, never more: lying awake in bed teaches you to.
Not when you are short of sleep or your vitals look off; then the planned time stands.
"""

from __future__ import annotations

from typing import List, Optional

from sleepctl.learning.day_plan import evening_min, fmt

LATER_MIN = 30
#: in order of weight: (factor, what to call it, what helps)
WORDS = (
    ("alcohol", "a drink", "Have some water; sleep may be lighter in the second half."),
    ("late_caffeine", "late caffeine", None),
    ("late_meal", "a late meal", "Leave two hours before you lie down if you can."),
    ("hard_evening_workout", "an evening workout", "Give yourself a longer wind-down."),
)


def _join(names: List[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def build(factors: Optional[List[dict]], bed: Optional[str]) -> dict:
    """``{"text", "bed", "usual_bed", "reasons": [factor], "quiet"}``; ``quiet``: nothing to
    act on, so it is shown but never pushed. ``bed`` is tonight's planned in-bed time."""
    on = {f["factor"] for f in factors or []
          if f.get("active_tonight") and f.get("evidence_status") != "refuted"}
    ill, short = "illness_watch" in on, "short_sleep" in on
    hit = [(k, name, tip) for k, name, tip in WORDS if k in on]
    base = evening_min(bed)
    aim = base
    if base is not None and "late_caffeine" in on and not (ill or short):
        aim = base + LATER_MIN
    at = fmt(aim) if aim is not None else None
    if ill:
        text = "Your body may be fighting something" + (f": be in bed by {at}." if at else
                                                        ": have an early night.")
    elif hit:
        names = _join([name for _, name, _ in hit[:2]])
        text = names[0].upper() + names[1:]
        if at is None:
            text += " today: keep the evening calm."
        elif aim != base:
            text += f" today, so aim for bed at {at}, not {fmt(base)}."
        elif short:
            text += f" today and you're short on sleep: be in bed by {at}."
        else:
            text += f" today: be in bed by {at}."
        tip = next((t for _, _, t in hit if t), None)
        if tip:
            text += " " + tip
    elif short:
        text = "You're short on sleep" + (f": be in bed by {at}." if at else
                                          ": have an early night.")
    else:
        text = "Nothing today gets in the way of tonight." + (f" In bed by {at}." if at else "")
    return {"text": text, "bed": at, "usual_bed": fmt(base) if base is not None else None,
            "reasons": (["illness_watch"] if ill else []) + [k for k, _, _ in hit]
            + (["short_sleep"] if short else []),
            "quiet": not (ill or hit or short)}


__all__ = ["build", "LATER_MIN"]
