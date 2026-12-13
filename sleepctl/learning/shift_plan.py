"""Travel and schedule-shift planning with light timing (jet lag, a new shift pattern).

Built on the published protocol of Eastman & Burgess (Sleep Med Clin 2009, "How to travel the
world without jet lag"; Revell & Eastman 2005): move sleep toward the destination's clock before
leaving, and time bright light to the side of the body-temperature minimum (CBTmin) that pushes
the clock the right way:

* to ADVANCE (eastward / earlier): bright light in the 3 h AFTER CBTmin, avoid light in the 3 h
  before it; sleep 1 h earlier per day (the advancing clock follows ~1 h/day at best).
* to DELAY (westward / later): bright light in the 3 h BEFORE CBTmin, avoid light in the 3 h
  after it; sleep 1.5 h later per day (delays are easier, ~1.5 h/day).

CBTmin comes from the body-clock model (``learning.circadian_model``) when it has run, else from
the usual wake (CBTmin ~ wake - 2.5 h). Shifts over 8 h are planned the other way round when that
is shorter (a 10 h advance is better done as a 14 h delay), as the protocol recommends.

Light and sleep timing only. Melatonin also shifts the clock but is a medication question for a
clinician; it is not planned here.

Pure planning + a stored "active plan" (settings_kv ``shift_plan``) the daemon reads so the bed's
no-alarm wake follows the plan on the shift days at home.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import List, Optional

ADVANCE_PER_DAY_H = 1.0
DELAY_PER_DAY_H = 1.5
LIGHT_WINDOW_H = 3.0
CBTMIN_BEFORE_WAKE_H = 2.5
MAX_PRE_DAYS = 3
KV_KEY = "shift_plan"


def _clk(minutes: float) -> str:
    m = int(round(minutes)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _min(clock: str) -> float:
    hh, mm = (int(x) for x in str(clock)[:5].split(":"))
    return hh * 60.0 + mm


def plan(shift_h: float, depart: date, wake_clock: str, sleep_h: float = 8.0,
         cbtmin_clock: Optional[str] = None, pre_days: int = MAX_PRE_DAYS) -> dict:
    """A day-by-day plan. ``shift_h`` > 0: the destination is ahead (fly east / start earlier);
    < 0: behind (fly west / start later). All times on the HOME clock, plus the destination's."""
    s = float(shift_h)
    if abs(s) < 0.5:
        return {"shift_h": s, "direction": "none", "days": [],
                "summary": "Less than half an hour: nothing to plan."}
    if abs(s) > 12:
        s = s - 24.0 if s > 0 else s + 24.0
    direction = "advance" if s > 0 else "delay"
    # very large advances go the other way round (delay is ~1.5x faster)
    if direction == "advance" and s > 8.0:
        s, direction = s - 24.0, "delay"
    total = abs(s)
    rate = ADVANCE_PER_DAY_H if direction == "advance" else DELAY_PER_DAY_H
    days_needed = int(-(-total // rate))                       # ceil
    pre = max(0, min(int(pre_days), days_needed))
    wake0 = _min(wake_clock)
    cbt0 = _min(cbtmin_clock) if cbtmin_clock else wake0 - CBTMIN_BEFORE_WAKE_H * 60.0
    sign = -1.0 if direction == "advance" else 1.0            # earlier (-) or later (+) on home clock
    out: List[dict] = []
    shifted = 0.0
    for i in range(-pre, days_needed - pre + 1):
        day = depart + timedelta(days=i)
        if i > -pre:
            shifted = min(total, shifted + rate)
        off = sign * shifted * 60.0
        cbt = cbt0 + off
        wake = wake0 + off
        bed = wake - sleep_h * 60.0
        if direction == "advance":
            seek = (cbt, cbt + LIGHT_WINDOW_H * 60.0)
            avoid = (cbt - LIGHT_WINDOW_H * 60.0, cbt)
        else:
            seek = (cbt - LIGHT_WINDOW_H * 60.0, cbt)
            avoid = (cbt, cbt + LIGHT_WINDOW_H * 60.0)
        dest = s * 60.0
        out.append({
            "date": day.isoformat(),
            "phase": "before" if i < 0 else ("travel" if i == 0 else "after"),
            "shifted_h": round(shifted, 1),
            "home": {"bed": _clk(bed), "wake": _clk(wake), "cbtmin": _clk(cbt),
                     "seek_light": [_clk(seek[0]), _clk(seek[1])],
                     "avoid_light": [_clk(avoid[0]), _clk(avoid[1])]},
            "destination": {"bed": _clk(bed + dest), "wake": _clk(wake + dest),
                            "seek_light": [_clk(seek[0] + dest), _clk(seek[1] + dest)],
                            "avoid_light": [_clk(avoid[0] + dest), _clk(avoid[1] + dest)]},
        })
        if shifted >= total:
            break
    verb = "earlier" if direction == "advance" else "later"
    return {
        "shift_h": round(s, 1), "direction": direction, "rate_h_per_day": rate,
        "days_needed": days_needed, "pre_days": pre,
        "cbtmin_source": "body-clock model" if cbtmin_clock else "usual wake - 2.5 h",
        "summary": (f"Your clock needs to move {total:.1f} h {verb}: about {days_needed} day(s) "
                    f"at {rate:g} h a day, {pre} of them before you leave. Bright light in the "
                    f"'seek' window, dim or sunglasses in the 'avoid' window."),
        "days": out,
        "evidence": "Eastman & Burgess 2009 (Sleep Med Clin 4:241); Revell & Eastman 2005.",
        "not_included": "Melatonin timing: ask a clinician.",
    }


def save(conn, p: dict) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (KV_KEY, json.dumps(p)))
    conn.commit()


def clear(conn) -> None:
    conn.execute("DELETE FROM settings_kv WHERE key = ?", (KV_KEY,))
    conn.commit()


def active(conn) -> Optional[dict]:
    try:
        r = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        return json.loads(r[0]) if r else None
    except Exception:
        return None


def tonight_wake_min(conn, now: Optional[datetime] = None) -> Optional[float]:
    """The planned wake (home clock) for the coming morning while a plan's 'before' days run at
    home, else None. Tonight = the evening's date (before noon it is last night's)."""
    p = active(conn)
    if not p:
        return None
    now = now or datetime.now()
    evening = (now - timedelta(hours=12)).date()
    morning = (evening + timedelta(days=1)).isoformat()
    for d in p.get("days") or []:
        if d.get("date") == morning and d.get("phase") in ("before", "travel"):
            try:
                return _min(d["home"]["wake"])
            except Exception:
                return None
    return None


__all__ = ["plan", "save", "clear", "active", "tonight_wake_min"]
