"""This week's effort against your usual, from the workouts and exercise minutes in Apple Health
(cleaned by ``learning.workouts``) and the Watch's heart rate.

Effort is minutes weighted by how hard your heart worked: Banister's training impulse, minutes x
r x 0.64 x e^(1.92 r), with r the share of your heart rate reserve in use. Only the comparison with
your own weeks is shown, so the constants cancel out. A workout without heart rate counts as
moderate; exercise minutes outside a workout count as a brisk walk.

``ratio`` is the last 7 days over the average week of the 28 days before them (kept apart, so a
hard week does not raise its own yardstick). It needs exercise on record from 3 of those 4 weeks.

Research on such ratios and injuries is mixed: this is a plain "more or less than you are used to",
never a warning on its own. Advice changes only together with sleep and recovery.
"""

from __future__ import annotations

import bisect
import math
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.learning import night_metrics as nm, workouts

WEEK_D, BASE_D = 7, 28
MIN_WEEKS = 3
MIN_USUAL = 20.0               # effort points a week: below it a ratio means nothing
R_UNKNOWN, R_WALK = 0.5, 0.3
EASY_BELOW, HARD_FROM = 0.78, 0.87        # of your highest heart rate
MAX_HR_FLOOR, MAX_HR_CEIL = 170.0, 205.0
LEVELS = ((0.6, "easing_off", "Lighter than usual"), (1.3, "steady", "About your usual"),
          (1.5, "building", "More than usual"), (math.inf, "high", "Well above your usual"))


def impulse(minutes: float, r: float) -> float:
    r = max(0.0, min(1.0, r))
    return minutes * r * 0.64 * math.exp(1.92 * r)


def level(ratio: float) -> tuple:
    return next((k, t) for top, k, t in LEVELS if ratio < top)


def _max_hr(peaks: List[float]) -> float:
    """Your highest heart rate: the third-highest daily peak, so one bad reading is not it."""
    top = sorted(peaks, reverse=True)
    got = top[2] if len(top) >= 3 else (top[-1] if top else 0.0)
    return max(MAX_HR_FLOOR, min(MAX_HR_CEIL, got))


def view(conn, today: Optional[date] = None, now: Optional[datetime] = None) -> Optional[dict]:
    """``{"level", "label", "ratio", "text", "week_min", "workouts", "easy_min", "moderate_min",
    "hard_min"}``; None with no exercise on record. ``ratio`` None until there are enough weeks."""
    now = now or (datetime.combine(today, datetime.min.time()) if today else datetime.now())
    return nm.memo(("training_load", id(conn), now), lambda: _view(conn, now))


def _view(conn, now: datetime) -> Optional[dict]:
    lo = now - timedelta(days=WEEK_D + BASE_D)
    done = workouts.sessions(conn, lo, now)
    extra = workouts.minutes(conn, lo, now)
    if not done and not extra:
        return None
    rest = workouts.resting(conn, now)
    hr: Dict[int, tuple] = {}
    for i, s in enumerate(done):
        got = workouts.hr_minutes(conn, s["start"], s["end"])
        hr[i] = [v for _, v in got]
    top = _max_hr([max(v) for v in hr.values() if v])

    weeks = [0.0] * (1 + BASE_D // WEEK_D)             # 0: the last 7 days
    seen = [False] * len(weeks)

    def add(t: datetime, pts: float) -> int:
        w = min(len(weeks) - 1, int((now - t).total_seconds() // (WEEK_D * 86400)))
        weeks[w] += pts
        seen[w] = True
        return w

    zone = {"easy": 0.0, "moderate": 0.0, "hard": 0.0}
    n = 0
    for i, s in enumerate(done):
        vs = hr[i]
        r = [(v - rest) / (top - rest) for v in vs] if vs else [R_UNKNOWN]
        w = add(s["start"], sum(impulse(s["min"] / len(r), x) for x in r))
        if w == 0:
            n += 1
            for v in vs:
                k = "easy" if v < EASY_BELOW * top else "hard" if v >= HARD_FROM * top else "moderate"
                zone[k] += s["min"] / len(vs)
    starts = [s["start"] for s in done]
    week_min = sum(s["min"] for s in done if s["start"] >= now - timedelta(days=WEEK_D))
    for t, v in extra:
        i = bisect.bisect_right(starts, t) - 1
        if i >= 0 and t < done[i]["end"]:
            continue                                    # already counted in its workout
        if add(t, impulse(v, R_WALK)) == 0:
            week_min += v
    out = {"level": None, "label": None, "ratio": None, "week_min": round(week_min),
           "workouts": n, **{k + "_min": round(v) for k, v in zone.items()}}
    usual = sum(weeks[1:]) / (len(weeks) - 1)
    if sum(seen[1:]) >= MIN_WEEKS and usual >= MIN_USUAL:
        out["ratio"] = round(weeks[0] / usual, 2)
        out["level"], out["label"] = level(out["ratio"])
        pct = round((weeks[0] / usual - 1.0) * 100 / 5) * 5
        out["text"] = ("This week's effort is about your usual." if abs(pct) < 10 else
                       f"This week's effort is {abs(pct)}% {'above' if pct > 0 else 'below'} "
                       "your usual.")
    else:
        out["text"] = "Your usual shows here after about four weeks of exercise."
    return out


__all__ = ["view", "impulse", "level"]
