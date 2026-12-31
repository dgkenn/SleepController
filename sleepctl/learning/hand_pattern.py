"""When you usually change the bed by hand, and what you ask for.

``hand_change_log`` keeps every change made while asleep-ish (the events behind it are pruned
after 14 days). A window is a stretch of the night in which you turned the bed the SAME way on
enough of the recent nights; ``controller.look_ahead`` then starts that change early enough to be
felt before you reach for the phone.

``hindcast`` is its exam: for every past night, the windows are learned from the nights before it
only, and asked whether the change came. Nights on which the bed already acted are left out (a
change that was prevented is not a miss).
"""

from __future__ import annotations

import json
import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from sleepctl.controller.look_ahead import ANTICIPATE_MAX_F, noon_min

DAYS = 28
WINDOW_MIN = 75.0
STEP_MIN = 15.0
MIN_NIGHTS = 4          # nights the change came in the window
MIN_SHARE = 0.35        # ...of the nights on record
MAX_OPPOSITE = 1.0 / 3  # nights it went the other way, against those
MAX_WINDOWS = 2
MIN_HISTORY = 5
#: the first hour in bed belongs to the bedtime curve
AFTER_BED_MIN = 60.0
HIT_SLACK_MIN = 30.0

DDL = """CREATE TABLE IF NOT EXISTS hand_change_log (
    ts TEXT PRIMARY KEY, night TEXT, noon_min REAL, delta_f REAL)"""


def record(conn, now: Optional[datetime] = None) -> int:
    """Copy tonight's and recent changes into the kept log. Bursts become one change (from the
    first temperature to the last)."""
    from sleepctl.controller.calibration import level_to_fahrenheit
    from sleepctl.learning.comfort_revealed import _in_night, _night_of, _parse
    now = now or datetime.now()
    conn.execute(DDL)
    rows = conn.execute("SELECT ts, data FROM events WHERE code = 'user_override_adopted' AND "
                        "ts >= ? ORDER BY ts", ((now - timedelta(days=14)).isoformat(),)).fetchall()
    bursts: List[list] = []                     # [first time, last time, from, to]
    for ts, data in rows:
        t = _parse(ts)
        try:
            d = json.loads(data or "{}")
            lo, hi = d["commanded_level"], d["observed_level"]
            f0, f1 = float(level_to_fahrenheit(int(lo))), float(level_to_fahrenheit(int(hi)))
        except Exception:
            continue
        if t is None or d.get("side_off") or not _in_night(t):
            continue
        if bursts and (t - bursts[-1][1]).total_seconds() <= 600:
            bursts[-1][1], bursts[-1][3] = t, f1
        else:
            bursts.append([t, t, f0, f1])
    for t, _, f0, f1 in bursts:
        if abs(f1 - f0) >= 0.5:
            conn.execute("INSERT OR REPLACE INTO hand_change_log VALUES (?,?,?,?)",
                         (t.isoformat(timespec="seconds"), _night_of(t), round(noon_min(t), 1),
                          round(f1 - f0, 2)))
    conn.commit()
    return len(bursts)


def load(conn, now: Optional[datetime] = None) -> Tuple[List[str], Dict[str, list]]:
    """(nights a session ran, ``{night: [(minutes since noon, delta °F)]}``), oldest first."""
    from sleepctl.insight import night_facts
    now = now or datetime.now()
    lo = (now.date() - timedelta(days=DAYS + 1)).isoformat()
    tonight = (now - timedelta(hours=12)).date().isoformat()
    nights = [n for n in night_facts.load(conn, lo) if n < tonight]
    out: Dict[str, list] = {n: [] for n in nights}
    try:
        rows = conn.execute("SELECT night, noon_min, delta_f FROM hand_change_log WHERE night >= ? "
                            "ORDER BY ts", (lo,)).fetchall()
    except Exception:
        rows = []
    try:
        beds = {r[0]: noon_min(datetime.fromisoformat(r[1])) for r in conn.execute(
            "SELECT night_date, MIN(ts) FROM decisions WHERE night_date >= ? AND state NOT IN "
            "('idle', 'calibration') GROUP BY night_date", (lo,))}
    except Exception:
        beds = {}
    for n, m, d in rows:
        if n in out and (n not in beds or m >= beds[n] + AFTER_BED_MIN):
            out[n].append((float(m), float(d)))
    return nights, out


def windows(nights: List[str], changes: Dict[str, list]) -> List[dict]:
    """The stretches in which the same change keeps coming, best first, never overlapping."""
    if len(nights) < MIN_HISTORY:
        return []
    found = []
    t = 420.0                                   # 19:00
    while t <= 1320.0 - WINDOW_MIN:             # to 10:00
        for sign in (-1.0, 1.0):
            mine, other = {}, set()
            for n in nights:
                for m, d in changes.get(n) or []:
                    if t <= m < t + WINDOW_MIN:
                        if d * sign > 0:
                            mine.setdefault(n, (m, d))
                        else:
                            other.add(n)
            k = len(mine)
            if (k >= MIN_NIGHTS and k >= MIN_SHARE * len(nights)
                    and len(other) <= MAX_OPPOSITE * k):
                ms = sorted(m for m, _ in mine.values())
                size = statistics.median(abs(d) for _, d in mine.values()) * k / len(nights)
                found.append({"start_min": round(ms[len(ms) // 4], 1), "end_min": round(ms[-1], 1),
                              "f": round(sign * min(ANTICIPATE_MAX_F, size), 2), "nights": k,
                              "of": len(nights), "_spread": ms[-1] - ms[0]})
        t += STEP_MIN
    found.sort(key=lambda w: (-w["nights"], w["_spread"]))
    out: List[dict] = []
    for w in found:
        w.pop("_spread")
        if len(out) < MAX_WINDOWS and all(
                w["end_min"] + 30 < o["start_min"] or w["start_min"] > o["end_min"] + 30 for o in out):
            out.append(w)
    return out


def hindcast(nights: List[str], changes: Dict[str, list], acted=()) -> dict:
    """``{"asked", "came"}``: windows predicted from earlier nights only, and how many of them
    the change then came in."""
    asked = came = 0
    for i in range(MIN_HISTORY, len(nights)):
        n = nights[i]
        if n in acted:
            continue
        for w in windows(nights[:i], changes):
            asked += 1
            came += any(w["start_min"] - HIT_SLACK_MIN <= m <= w["end_min"] + HIT_SLACK_MIN
                        and d * w["f"] > 0 for m, d in changes.get(n) or [])
    return {"asked": asked, "came": came}


__all__ = ["hindcast", "load", "record", "windows"]
