"""Nights stacked, for the app's Data tab (GET /datacenter/nights-stacked,
docs/DATA_TAB_V2.md D2): each recent night as a bar on one clock from 18:00 to 12:00, with its
stages, its awake runs and the owner's usual bedtime and wake time.

Built from ``night_detail.build`` (so the stages come from the same sources, in the same order,
as the last-night report). Nights with no minute-by-minute record are left out. Read-only, never
raises. Private.
"""

from __future__ import annotations

import statistics
from collections import Counter
from datetime import date, datetime, time as dtime, timedelta
from typing import List, Optional, Tuple

DAYS = (7, 14, 30)
CLOCK_START = "18:00"
CLOCK_END_MIN = 18 * 60            # 18:00 to 12:00 the next day
MAX_SEGMENTS = 150
MIN_AWAKENING_MIN = 3.0
SOURCE_OF = {"nightly_summary": "ours", "controller": "ours", "eightsleep": "eightsleep",
             "apple": "apple"}
SLEEP = ("light", "deep", "rem")


def _origin(night: str) -> float:
    return datetime.combine(date.fromisoformat(night), dtime(18, 0)).timestamp()


def _mins(t: float, origin: float) -> int:
    return int(max(0, min(CLOCK_END_MIN, round((t - origin) / 60.0))))


def _iso_unix(s) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except Exception:
        return None


def _segments(hyp: list, origin: float) -> List[list]:
    """Merged runs ``[from_min, to_min, stage]`` of the hypnogram ([[unix, stage], ...] on a
    regular step), at most ``MAX_SEGMENTS`` (the shortest runs are absorbed by the run before)."""
    if not hyp:
        return []
    step = 60
    if len(hyp) > 1:
        step = max(1, int(hyp[1][0] - hyp[0][0]))
    runs: List[list] = []
    for t, st in hyp:
        a = (t - origin) / 60.0
        b = a + step / 60.0
        if runs and runs[-1][2] == st and abs(runs[-1][1] - a) < 1e-6:
            runs[-1][1] = b
        else:
            runs.append([a, b, st])
    while len(runs) > MAX_SEGMENTS:
        i = min(range(1, len(runs)), key=lambda k: runs[k][1] - runs[k][0])
        runs[i - 1][1] = runs[i][1]
        del runs[i]
        j = i - 1                                   # the absorbing run may now touch its twin
        if j + 1 < len(runs) and runs[j + 1][2] == runs[j][2]:
            runs[j][1] = runs[j + 1][1]
            del runs[j + 1]
    return [[max(0, min(CLOCK_END_MIN, round(a))), max(0, min(CLOCK_END_MIN, round(b))), st]
            for a, b, st in runs]


def _night(conn, nd: str) -> Optional[dict]:
    from sleepctl.learning import night_detail
    rep = night_detail.build(conn, nd, light=True)
    ib = rep.get("in_bed") or {}
    if rep.get("source") != "timeline" or not ib.get("start") or not ib.get("end"):
        return None
    origin = _origin(nd)
    a, b = _iso_unix(ib["start"]), _iso_unix(ib["end"])
    if a is None or b is None:
        return None
    hyp = (rep.get("stages") or {}).get("hypnogram") or []
    sleep_t = [t for t, st in hyp if st in SLEEP]
    asleep = None
    if sleep_t:
        asleep = [_mins(sleep_t[0], origin), _mins(sleep_t[-1] + 60, origin)]
    mix = rep.get("stage_source_mix") or {}
    source = max(mix, key=mix.get) if mix else SOURCE_OF.get(ib.get("source"), "ours")
    wakes = [_mins(w["t_unix"], origin) for w in rep.get("awakenings") or []
             if (w.get("min") or 0) >= MIN_AWAKENING_MIN and w.get("t_unix") is not None]
    return {"date": nd, "source": source, "in_bed": [_mins(a, origin), _mins(b, origin)],
            "asleep": asleep, "segments": _segments(hyp, origin), "awakenings": wakes}


def _spread(vals: List[float]) -> int:
    med = statistics.median(vals)
    return int(round(1.4826 * statistics.median([abs(v - med) for v in vals])))


def _round5(m: int) -> int:
    return max(5, int(5 * round(m / 5.0)))


def _summary(nights: List[dict], usual: dict, clock0: float) -> str:
    if len(nights) < 3:
        return "Not enough nights with a full record yet to compare them."
    parts = [f"Bedtime varied by about {_round5(usual['spread_bed_min'])} min"]
    hours = Counter()
    for n in nights:
        hrs = {int(((clock0 + w) // 60) % 24) for w in n["awakenings"]}
        hours.update(hrs)
    if hours:
        h, k = hours.most_common(1)[0]
        if k >= 2:
            parts.append(f"you woke around {h:02d}:00 on {k} of {len(nights)} nights")
    return "; ".join(parts) + "."


def build(conn, days: int = 14, now: Optional[datetime] = None) -> dict:
    """``{days, clock_start, nights, usual, summary}`` (docs/DATA_TAB_V2.md D2)."""
    from sleepctl.learning.deviations import latest_night
    now = now or datetime.now()
    end = latest_night(conn, now)
    nights: List[dict] = []
    for k in range(days):
        nd = (date.fromisoformat(end) - timedelta(days=k)).isoformat()
        try:
            n = _night(conn, nd)
        except Exception:
            n = None
        if n:
            nights.append(n)
    usual = {"bedtime": None, "wake": None, "spread_bed_min": None, "spread_wake_min": None}
    beds = [n["in_bed"][0] for n in nights]
    wakes = [n["in_bed"][1] for n in nights]
    if len(nights) >= 3:
        usual = {"bedtime": int(statistics.median(beds)), "wake": int(statistics.median(wakes)),
                 "spread_bed_min": _spread(beds), "spread_wake_min": _spread(wakes)}
    return {"days": days, "clock_start": CLOCK_START, "nights": nights, "usual": usual,
            "summary": _summary(nights, usual, 18 * 60)}


__all__ = ["build", "DAYS"]
