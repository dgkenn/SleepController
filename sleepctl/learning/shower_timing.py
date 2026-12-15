"""Evening shower timing: a warm shower or bath 1-2 hours before bed.

Haghayegh et al. 2019 (Sleep Med Rev 46:124, systematic review + meta-analysis of 17 studies):
water-based passive body heating at 40-42.5 °C (104-108.5 °F), taken 1-2 h before bedtime for
as little as ~10 minutes, shortened sleep-onset latency (by ~10 min on average) and improved
self-rated sleep quality. The mechanism is the same one the bed's warm opener uses: warming the
skin dilates the hands' and feet's vessels, and the core cools faster afterwards.

This module only times the nudge from tonight's planned bedtime (the ``in_bed_by`` of
``GET /sleep/audit``). It does NOT start the bed: the bedtime routine has no evening pre-warm
(the bed's warm opener starts when you go to bed), so there is nothing to reuse and no new
steering is invented here. ``bed_warmup`` in the plan says so.

Pure: tested without a box.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

WINDOW_EARLY_MIN = 120    # earliest: 2 h before bed
WINDOW_LATE_MIN = 60      # latest: 1 h before bed
BEST_MIN = 90             # the middle of the window
NUDGE_LEAD_MIN = 10       # the push goes this long before the best time
WATER_C = (40.0, 42.5)
WATER_F = (104.0, 108.5)
MIN_MINUTES = 10

EVIDENCE = ("Haghayegh 2019 meta-analysis: a 40-42.5 °C shower or bath 1-2 h before bed helps "
            "you fall asleep faster.")


def _parse_hhmm(s: Optional[str]) -> Optional[tuple]:
    try:
        hh, mm = str(s)[:5].split(":")
        h, m = int(hh), int(mm)
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except (TypeError, ValueError):
        pass
    return None


def bedtime_at(in_bed_by: Optional[str], now: datetime) -> Optional[datetime]:
    """The occurrence of ``HH:MM`` nearest to ``now`` (within 12 h either side), so a bedtime
    after midnight belongs to tonight and a bedtime that just passed is reported as passed."""
    hm = _parse_hhmm(in_bed_by)
    if hm is None:
        return None
    base = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    cands = [base + timedelta(days=d) for d in (-1, 0, 1)]
    return min(cands, key=lambda c: abs((c - now).total_seconds()))


def _fmt(d: datetime) -> str:
    return d.strftime("%H:%M")


def plan(in_bed_by: Optional[str], now: datetime) -> dict:
    """``{"available", "in_bed_by", "window": {"start", "end"}, "best", "status", "text", ...}``.
    status: "upcoming" | "now" | "passed" (or "no_bedtime")."""
    bed = bedtime_at(in_bed_by, now)
    base = {"evidence": EVIDENCE, "water_c": list(WATER_C), "water_f": list(WATER_F),
            "minutes": MIN_MINUTES,
            "bed_warmup": {"supported": False,
                           "note": "The bed's warm opener starts when you go to bed; there is "
                                   "no evening pre-warm to start with the shower."}}
    if bed is None:
        return {**base, "available": False, "status": "no_bedtime",
                "text": "No bedtime planned yet: set an alarm or let a week of nights come in."}
    start = bed - timedelta(minutes=WINDOW_EARLY_MIN)
    end = bed - timedelta(minutes=WINDOW_LATE_MIN)
    best = bed - timedelta(minutes=BEST_MIN)
    if now < start:
        status = "upcoming"
        text = (f"Warm shower or bath between {_fmt(start)} and {_fmt(end)} "
                f"(best around {_fmt(best)}), 104-108 °F for 10+ minutes.")
    elif now < end:
        status = "now"
        text = (f"Now's the time for a warm shower or bath (104-108 °F, 10+ min): "
                f"you're in bed by {_fmt(bed)}.")
    else:
        status = "passed"
        text = ("Too close to bed for the full effect; a short warm shower still beats none, "
                "but keep it brief and not hot.") if now < bed else "Tonight's window has passed."
    return {**base, "available": True, "status": status, "in_bed_by": _fmt(bed),
            "window": {"start": _fmt(start), "end": _fmt(end)}, "best": _fmt(best),
            "bedtime_iso": bed.isoformat(timespec="minutes"), "text": text}


def nudge_due(p: dict, now: datetime) -> bool:
    """The push goes once, from ``NUDGE_LEAD_MIN`` before the best time until the window ends."""
    if not p.get("available") or not p.get("bedtime_iso"):
        return False
    bed = datetime.fromisoformat(p["bedtime_iso"])
    open_at = bed - timedelta(minutes=BEST_MIN + NUDGE_LEAD_MIN)
    close_at = bed - timedelta(minutes=WINDOW_LATE_MIN)
    return open_at <= now < close_at


__all__ = ["plan", "nudge_due", "bedtime_at", "WATER_C", "WATER_F", "EVIDENCE"]
