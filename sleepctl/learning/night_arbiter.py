"""One experiment at a time.

Several things used to randomise on the same night (bedtime warmth, the overnight curve, sham
control, pre-empt withholding and dose, deepening, the wake ramp), so no night's outcome could be
pinned on any of them. One is now chosen per night; the rest run at their default, are not
randomised, and are recorded as held. Priority (docs/SELF_LEARNING.md):

1. an experiment you started yourself;
2. your temperature: bedtime, then overnight (taking turns when both can vary);
3. everything else, taking turns. Every third night is theirs even while your temperature can
   still vary (it always can): otherwise none of them would ever be proven or dropped.

The choice is made once per night and kept in ``settings_kv`` (``night_experiment``), so a
restart keeps it. Data already collected is untouched.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Callable, Iterable

KV_KEY = "night_experiment"
USER = "user_experiment"
#: which of every three nights goes to OTHERS (the day number modulo 3)
RESERVED = 2
TEMPERATURE = ("bedtime", "overnight")
OTHERS = ("efficacy", "controller_trial", "efficacy_standing", "auto_program",
          "preempt_withhold", "preempt_dose", "deepening", "look_ahead", "wake_ramp")
ALL = TEMPERATURE + OTHERS


def choose(night: str, eligible: Iterable[str]):
    eligible = set(eligible)
    if USER in eligible:
        return USER
    n = date.fromisoformat(night).toordinal()
    warm, rest = ([x for x in tier if x in eligible] for tier in (TEMPERATURE, OTHERS))
    if warm and rest:
        return rest[n // 3 % len(rest)] if n % 3 == RESERVED else warm[n % len(warm)]
    ready = warm or rest
    return ready[n % len(ready)] if ready else None


def decide(conn, night: str, user_active: bool, eligible: Callable[[], Iterable[str]]) -> dict:
    """``{"night", "owner", "held", "new"}`` for ``night``; ``new`` when just chosen. An
    experiment you start during the day takes the night over."""
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        cur = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        cur = {}
    if cur.get("night") == night and not (user_active and cur.get("owner") != USER):
        return dict(cur, new=False)
    owner = USER if user_active else choose(night, eligible())
    rec = {"night": night, "owner": owner, "held": [x for x in ALL if x != owner]}
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                 "DO UPDATE SET value = excluded.value", (KV_KEY, json.dumps(rec)))
    conn.commit()
    return dict(rec, new=True)
