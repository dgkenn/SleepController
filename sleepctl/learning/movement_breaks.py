"""When NOT to tell you to move, and whether you walked after a meal.

The phone decides when a movement break is due (it sees the steps first, ios/App/MovementCoach.swift);
the box tells it when not to bother you:

* **busy** -- today's calendar meetings (the configured ICS feed), merged into blocks;
* **quiet hours** -- ``QUIET_START`` .. ``QUIET_END`` local (the evening wind-down and the night);
* **sleeping / away** -- a night or nap session is running, or the box knows you are away.

``meal_walks``: each meal logged today (POST /meal) and whether ``WALK_STEPS``+ steps followed
in the ``WALK_FROM_MIN``..``WALK_TO_MIN`` minutes after it (a short walk after eating blunts the
glucose rise: Buffey 2022, Sports Med; Reynolds 2016, Diabetologia).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional, Sequence, Tuple

QUIET_START = "21:30"
QUIET_END = "08:00"
SIT_MIN = 50                 # minutes still before a break prompt (45-60 is the usual advice)
BREAK_MIN = 2                # the prompt's ask: a 2-minute walk
WALK_AFTER_MEAL_MIN = 12     # the meal-walk prompt, minutes after logging
WALK_FROM_MIN, WALK_TO_MIN = 5, 60
WALK_STEPS = 800.0

Block = Tuple[datetime, datetime]


def _hm(s: str) -> int:
    hh, mm = (int(x) for x in s.split(":"))
    return hh * 60 + mm


def in_quiet(t: datetime, start: str = QUIET_START, end: str = QUIET_END) -> bool:
    m = t.hour * 60 + t.minute
    a, b = _hm(start), _hm(end)
    return (a <= m or m < b) if a > b else (a <= m < b)


def merge_blocks(blocks: Iterable[Block], gap_min: float = 5.0) -> List[Block]:
    """Overlapping (or nearly touching) meetings as one block, sorted."""
    out: List[Block] = []
    for s, e in sorted((s, e) for s, e in blocks if e > s):
        if out and s <= out[-1][1] + timedelta(minutes=gap_min):
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _naive_local(d: datetime) -> datetime:
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def busy_today(events, now: datetime) -> List[Block]:
    """Timed calendar events overlapping today (local), merged. ``events``: objects with
    ``start``, ``end`` (or None: 30 min) and ``all_day`` (all-day events are not meetings)."""
    day0 = datetime.combine(now.date(), datetime.min.time())
    day1 = day0 + timedelta(days=1)
    blocks = []
    for e in events or []:
        if getattr(e, "all_day", False) or getattr(e, "start", None) is None:
            continue
        s = _naive_local(e.start)
        end = getattr(e, "end", None)
        en = _naive_local(end) if end is not None else s + timedelta(minutes=30)
        if en > day0 and s < day1:
            blocks.append((max(s, day0), min(en, day1)))
    return merge_blocks(blocks)


def in_busy(t: datetime, blocks: Sequence[Block]) -> Optional[Block]:
    for s, e in blocks:
        if s <= t < e:
            return (s, e)
    return None


def meal_walks(meals: Sequence[Tuple[datetime, str]], steps: Sequence[Tuple[datetime, float]],
               now: datetime) -> List[dict]:
    """Each meal (local time, kind) with the steps that followed and "walked" / "pending" /
    "missed". ``steps``: (local time, count) samples."""
    out = []
    for t, kind in meals:
        lo, hi = t + timedelta(minutes=WALK_FROM_MIN), t + timedelta(minutes=WALK_TO_MIN)
        n = sum(v for s, v in steps if lo <= s < hi)
        if n >= WALK_STEPS:
            state = "walked"
        elif now < hi:
            state = "pending"
        else:
            state = "missed"
        out.append({"at": t.strftime("%H:%M"), "kind": kind, "steps_after": int(n),
                    "status": state})
    return out


def todays_meals(conn, now: datetime) -> List[Tuple[datetime, str]]:
    day0 = datetime.combine(now.date(), datetime.min.time())
    try:
        rows = conn.execute("SELECT ts, data FROM events WHERE code = 'meal' AND ts >= ? "
                            "ORDER BY ts", (day0.isoformat(),)).fetchall()
    except Exception:
        return []
    out = []
    for ts, data in rows:
        try:
            t = _naive_local(datetime.fromisoformat(str(ts)))
        except Exception:
            continue
        try:
            kind = str((json.loads(data) if data else {}).get("kind") or "meal")
        except Exception:
            kind = "meal"
        if t.date() == now.date():
            out.append((t, kind))
    return out


def recent_steps(conn, lo: datetime, hi: datetime) -> List[Tuple[datetime, float]]:
    """Raw step samples between two local times, the highest-counting source only (the phone and
    the Watch both record a walk; their sum would count it twice)."""
    def u(d: datetime) -> str:
        return d.astimezone().astimezone(timezone.utc).isoformat(timespec="seconds")
    try:
        rows = conn.execute("SELECT ts, value, extra FROM apple_health WHERE metric = 'step_count' "
                            "AND ts >= ? AND ts < ?", (u(lo), u(hi))).fetchall()
    except Exception:
        return []
    by_src: dict = {}
    for ts, v, extra in rows:
        try:
            t = _naive_local(datetime.fromisoformat(str(ts).replace("Z", "+00:00")))
            src = str((json.loads(extra) if extra else {}).get("source") or "?")
        except Exception:
            continue
        by_src.setdefault(src, []).append((t, float(v or 0)))
    if not by_src:
        return []
    return max(by_src.values(), key=lambda xs: sum(v for _, v in xs))


def day_busy(events, now: datetime, sleeping: bool = False, away: bool = False,
             calendar_ok: bool = True) -> dict:
    """``GET /day/busy``: the blocks, the quiet hours and whether to stay quiet altogether."""
    blocks = busy_today(events, now)
    current = in_busy(now, blocks)
    return {
        "date": now.date().isoformat(),
        "now": now.replace(microsecond=0).isoformat(),
        "busy": [{"start": s.isoformat(timespec="minutes"), "end": e.isoformat(timespec="minutes")}
                 for s, e in blocks],
        "in_meeting": current is not None,
        "quiet": {"start": QUIET_START, "end": QUIET_END},
        "in_quiet_hours": in_quiet(now),
        "sleeping": bool(sleeping), "away": bool(away),
        "calendar": calendar_ok,
        "prompts_ok": not (sleeping or away or current is not None or in_quiet(now)),
        "sit_min": SIT_MIN, "break_min": BREAK_MIN,
        "walk_after_meal_min": WALK_AFTER_MEAL_MIN,
    }


__all__ = ["day_busy", "busy_today", "merge_blocks", "in_quiet", "meal_walks", "todays_meals",
           "recent_steps"]
