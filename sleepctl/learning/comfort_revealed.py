"""Your comfortable temperature, from what you actually choose in bed.

The comfort band was measured in August (a summer comfort sweep, awake, plus one night's
awakenings at 70-72 F) and has only ever moved on morning check-ins, which stopped. By
December the same person was setting 76.5 F and holding it all night, then 89-90 F towards
morning, while the controller's neutral sat at 70 F and its band capped it near 73 F: the
bed was calibrated to a different season. Preferences drift (season, bedding, room), and the
most reliable signal is the one the user gives without being asked: the temperature they set
and keep.

Per night (noon-to-noon, 19:00-10:00 only), every minute of a **Manual** setting while a
session runs counts as a vote for that temperature, and every adopted **hand on the Pod/app**
(``user_override_adopted``, never a side switched off) counts as 30 minutes at the level they
set. Asleep in Auto on a temperature you left alone counts at :data:`ACCEPTED_WEIGHT`, but only
in the night's final untouched stretch: after the last hand change and the hour it was held
(those minutes are already the choice). Auto's temperature that was later turned down or up is
not a preference, and neither is bedtime (induction) warmth. Each night is summarised by its
time-weighted median overall and per phase (early before 01:00, middle 01:00-04:30, late after
04:30), stored in ``settings_kv`` (``comfort_revealed``, private) so the 7-day
``state_history`` window is not the memory.

**Bedtime and morning are learned apart from the middle of the night** (2026-12-31). The owner
cools the bed to 66-70 F around 22:00 and warms it to 85-94 F by 07:00; one number for the whole
night was wrong at both ends. Each phase follows its own nights by the same rule as the neutral;
the neutral is the middle's when there is one. Time Auto spent held at its own warm limit is not
counted (that is the limit's temperature, not yours), and a morning change no longer voids the
middle of the night you left alone.

The temperature in use follows the nights **in order and symmetrically**: each night moves it
towards that night's choice, warmer or cooler alike, by at most
:data:`MAX_MOVE_PER_NIGHT_F` (one rescue choice is not a preference, in either direction); a
night with only accepted minutes moves it at :data:`ACCEPTED_WEIGHT` of that. It is recomputed
from the stored nights every time, so running it again the same night never compounds.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

KV_KEY = "comfort_revealed"
HALF_LIFE_NIGHTS = 7.0
MIN_NIGHT_MINUTES = 20.0       # a night needs this much chosen time to count
OVERRIDE_MINUTES = 30.0        # weight of one hand on the Pod/app
KEEP_NIGHTS = 90
MAX_LATE_EXTRA_F = 4.0         # late-night warmth above the neutral, at most
MAX_EARLY_MIDDLE_EXTRA_F = 3.0
MIN_F, MAX_F = 60.0, 95.0      # a chosen temperature outside this is not a comfort choice
#: Asleep in Auto on a temperature you left alone: evidence, weaker than a choice (per minute).
ACCEPTED_WEIGHT = 0.3
#: Warming the bed in the morning says nothing against the middle of the night: its untouched
#: minutes still count, up to this long before the change.
BEFORE_CHANGE_MIN = 60.0
#: A phase is learned on its own from this many nights within the last :data:`PHASE_DAYS`.
PHASE_MIN_NIGHTS = 4
PHASE_DAYS = 14
#: How far from the neutral a phase learned on its own may be (cooler, warmer).
PHASE_RANGE_F = {"early": (-8.0, 3.0), "late": (-4.0, 16.0)}
ASLEEP_STATES = ("maintenance", "wake_window", "wake_recovery")
#: Taps this close together are one choice (the last one).
BURST_S = 120.0
#: The learned temperature moves at most this much per night, warmer or cooler.
#: 2026-12-06 the user, frozen by two hours at max cold, set 92 F and kept it: a rescue, which
#: says "that was too cold", not "92 F is right". Learned at once, it moved the neutral from
#: 81 F to 92 F (band 90-95 F) for the next night. The same holds for one rescue towards cold.
MAX_MOVE_PER_NIGHT_F = 4.0
#: A hand change's own hour (config ``user_override_hold_min``): already counted as the choice.
HOLD_MIN = 60.0


def _phase(t: datetime) -> str:
    h = t.hour + t.minute / 60.0
    if 12 <= h or h < 1.0:
        return "early"
    return "middle" if h < 4.5 else "late"


def _night_of(t: datetime) -> str:
    return (t.date() if t.hour >= 12 else t.date() - timedelta(days=1)).isoformat()


def _in_night(t: datetime) -> bool:
    return t.hour >= 19 or t.hour < 10


def _parse(ts) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts))
    except Exception:
        return None
    return d.replace(tzinfo=None) if d.tzinfo is not None else d


def weighted_median(pairs: List[Tuple[float, float]]) -> Optional[float]:
    pts = sorted((v, w) for v, w in pairs if w > 0 and math.isfinite(v))
    total = sum(w for _, w in pts)
    if total <= 0:
        return None
    acc = 0.0
    for v, w in pts:
        acc += w
        if acc >= total / 2.0:
            return v
    return pts[-1][0]


def _kv_get(conn, default):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        return json.loads(row[0]) if row and row[0] else default
    except Exception:
        return default


def _kv_set(conn, value) -> None:
    try:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                     "DO UPDATE SET value = excluded.value", (KV_KEY, json.dumps(value)))
        conn.commit()
    except Exception:
        pass


def _samples(conn, since: datetime, chosen: Optional[set] = None) -> Dict[str, Dict[str, List[Tuple[float, float]]]]:
    """{night: {phase: [(°F, minutes)]}} from state_history + adopted overrides. Nights with a
    Manual setting or a hand change are added to ``chosen``."""
    from sleepctl.controller.calibration import level_to_fahrenheit
    out: Dict[str, Dict[str, List[Tuple[float, float]]]] = {}
    chosen = set() if chosen is None else chosen
    auto: List[Tuple[datetime, float, float]] = []    # accepted minutes, filtered at the end
    touched: Dict[str, List[Tuple[datetime, datetime]]] = {}   # night -> [(change, its end)]

    def hand(t: datetime, hold_min: float) -> None:
        if not _in_night(t):
            return
        night, over = _night_of(t), t + timedelta(minutes=hold_min)
        chosen.add(night)
        chosen.add((night, _phase(t)))
        touched.setdefault(night, []).append((t, over))

    def add(t: datetime, f: float, minutes: float) -> None:
        if not _in_night(t) or not (MIN_F <= f <= MAX_F):
            return
        out.setdefault(_night_of(t), {}).setdefault(_phase(t), []).append((f, minutes))

    try:
        rows = conn.execute("SELECT ts, state, mode, extra FROM state_history WHERE ts >= ? "
                            "ORDER BY ts", (since.isoformat(),)).fetchall()
    except Exception:
        rows = []
    prev_t = None
    for ts, state, mode, extra in rows:
        t = _parse(ts)
        if t is None:
            continue
        gap = 1.0 if prev_t is None else max(0.0, min(5.0, (t - prev_t).total_seconds() / 60.0))
        prev_t = t
        st = str(state or "").lower()
        if st in ("idle", "off", ""):
            continue
        try:
            e = json.loads(extra) if isinstance(extra, str) else (extra or {})
        except Exception:
            continue
        if e.get("power_on") is False:
            continue
        if str(mode or "") == "manual":
            if e.get("manual_by_limit"):
                continue          # the night cold limit's setting, not yours
            try:
                f = float(e.get("manual_target_f"))
            except (TypeError, ValueError):
                continue
            if math.isfinite(f):
                add(t, f, gap)
                hand(t, 0.0)
        elif str(mode or "") == "auto" and st in ASLEEP_STATES:
            # Asleep on a temperature you did not change is evidence too, if weaker than a
            # choice (kept only if no later hand change that night): 2026-12-04 the bed sat at 81 F for 7.5 h after a 99 F bedtime blast and
            # nobody touched it.
            if (e.get("auto_limit") or {}).get("limiting"):
                continue          # Auto held at its own warm limit: not your temperature
            try:
                f = float(target_f_of(e))
            except (TypeError, ValueError):
                continue
            if math.isfinite(f):
                auto.append((t, f, gap * ACCEPTED_WEIGHT))
    try:
        evs = conn.execute("SELECT ts, data FROM events WHERE code = 'user_override_adopted' "
                           "AND ts >= ?", (since.isoformat(),)).fetchall()
    except Exception:
        evs = []
    # A burst of taps is ONE choice: only its last level counts. 2026-12-04 01:25 seven taps in
    # 12 s walked the bed from -9 to +56; counted one by one they were seven 30-min votes at
    # 81-99 F, which would have set the next night at ~89 F.
    taps = []
    for ts, data in evs:
        t = _parse(ts)
        try:
            d = json.loads(data or "{}")
            lvl = d.get("observed_level")
            if t is None or lvl is None or d.get("side_off"):
                continue
            taps.append((t, int(lvl)))
        except Exception:
            continue
    taps.sort()
    for t, _ in taps:
        hand(t, HOLD_MIN)
    for t, f, minutes in auto:
        changes = touched.get(_night_of(t), [])
        since_end = max((over for at, over in changes if at <= t), default=None)
        if since_end is not None and t < since_end:
            continue                                   # the hour a change is held
        nxt = min((at for at, _ in changes if at > t), default=None)
        if nxt is not None and not (
                _phase(t) == "middle" and _phase(nxt) == "late"
                and (nxt - t).total_seconds() >= BEFORE_CHANGE_MIN * 60.0):
            continue          # changed later: not a preference (but see BEFORE_CHANGE_MIN)
        add(t, f, minutes)
    for i, (t, lvl) in enumerate(taps):
        if i + 1 < len(taps) and (taps[i + 1][0] - t).total_seconds() <= BURST_S:
            continue                                   # superseded within the burst
        add(t, float(level_to_fahrenheit(lvl)), OVERRIDE_MINUTES)
    return out


def target_f_of(extra: dict) -> float:
    """The temperature the bed was told to hold, from a state_history row's extra."""
    from sleepctl.controller.calibration import level_to_fahrenheit
    lvl = extra.get("device_target_level")
    if lvl is None:
        raise ValueError("no level")
    return float(level_to_fahrenheit(int(lvl)))


def update(conn, now: Optional[datetime] = None) -> Dict[str, dict]:
    """Summarise every night still in the 7-day history into the stored record."""
    now = now or datetime.now()
    nights = _kv_get(conn, {}) or {}
    # Every night counts, including one still running: what you chose tonight is as much your
    # choice as last night's. (Skipping "tonight" while the clock read 00:00-10:00 threw away the
    # night just slept whenever the box restarted before 10:00 -- 2026-12-04 it learned from
    # 12-01 and missed 12-03's 76.5 F.)
    since = now - timedelta(days=7)
    chosen: set = set()
    for night, phases in _samples(conn, since, chosen).items():
        # A night cut in half by the window keeps the summary made while it was whole.
        if night in nights and datetime.fromisoformat(night).replace(hour=19) < since:
            continue
        all_pairs = [p for ps in phases.values() for p in ps]
        minutes = sum(w for _, w in all_pairs)
        if minutes < MIN_NIGHT_MINUTES:
            continue
        rec = {"all": weighted_median(all_pairs), "minutes": round(minutes, 1),
               "chosen": night in chosen,
               "chosen_in": [ph for ph in ("early", "middle", "late") if (night, ph) in chosen]}
        for ph in ("early", "middle", "late"):
            ps = phases.get(ph) or []
            rec[ph] = weighted_median(ps) if sum(w for _, w in ps) >= MIN_NIGHT_MINUTES else None
        nights[night] = rec
    nights = dict(sorted(nights.items())[-KEEP_NIGHTS:])
    _kv_set(conn, nights)
    return nights


def _weighted(nights: Dict[str, dict], latest: datetime) -> list:
    """``[(record, recency weight)]`` of the nights that have a temperature."""
    out = []
    for night, rec in nights.items():
        age = (latest - datetime.fromisoformat(night)).days
        w = 0.5 ** (age / HALF_LIFE_NIGHTS) * min(1.0, float(rec.get("minutes", 0)) / 120.0)
        if rec.get("all") is not None and w > 0:
            out.append((rec, w))
    return out


def revealed(conn, now: Optional[datetime] = None) -> Optional[dict]:
    """The neutral (and per-phase extra warmth) your recent choices reveal, or None."""
    now = now or datetime.now()
    nights = update(conn, now)
    # A fever night's choices (learning.thermal_strategy) are the fever's, not your comfort:
    # kept on record, left out of what the bed learns.
    try:
        from sleepctl.learning.thermal_strategy import excluded_nights
        skip = excluded_nights(conn)
    except Exception:
        skip = set()
    if skip:
        nights = {n: r for n, r in nights.items() if n not in skip}
    if not nights:
        return None
    latest = max(datetime.fromisoformat(n) for n in nights)
    per = ("early", "middle", "late")
    allp = [(float(r["all"]), w) for r, w in _weighted(nights, latest)]
    n_eff = sum(w for _, w in allp)
    neutral = weighted_median(allp)
    if neutral is None:
        return None
    # What the bed uses, night by night: towards each night's value by at most the cap.
    used, prev = _follow(nights, "all")
    learned = {}
    for ph in per:
        recent = [n for n, r in nights.items() if r.get(ph) is not None
                  and (latest - datetime.fromisoformat(n)).days < PHASE_DAYS]
        if len(recent) >= PHASE_MIN_NIGHTS:
            learned[ph] = round(_follow(nights, ph)[0], 2)
    if learned.get("middle") is not None and ("early" in learned or "late" in learned):
        # bedtime and morning have their own: the neutral is the middle's
        used, prev = _follow(nights, "middle")
    # Phase warmth: how each night's phase differed from that night's own temperature, so an
    # older, warmer season does not come back as "late warmth" on a cooler neutral.
    phase_f = {}
    for ph in per:
        m = weighted_median([(float(r[ph]) - float(r["all"]), w) for r, w in
                             _weighted(nights, latest) if r.get(ph) is not None])
        if m is not None:
            phase_f[ph] = round(used + m, 2)
    phase_f.update(learned)
    latest_rec = nights.get(latest.date().isoformat()) or {}
    return {"neutral_f": round(neutral, 2), "phase_f": phase_f, "used_f": round(used, 2),
            "prev_neutral_f": round(prev, 2) if prev is not None else None,
            "phase_extra_f": phase_extra(phase_f, used), "n_eff": round(n_eff, 2),
            "nights": len(allp), "latest_night": latest.date().isoformat(),
            "latest_f": latest_rec.get("all"), "learned_f": learned}


def _follow(nights: Dict[str, dict], key: str) -> Tuple[Optional[float], Optional[float]]:
    """``(now, before the last night)`` of ``key`` followed night by night (module docstring)."""
    used = prev = None
    for night in sorted(nights):
        rec = nights[night]
        if rec.get(key) is None:
            continue
        prev = used
        x = float(rec[key])
        if used is None:
            used = x
            continue
        step = x - used
        # by phase when it is recorded; nights stored before that have only the whole night's
        hand = (key in rec["chosen_in"] if key != "all" and "chosen_in" in rec
                else rec.get("chosen", True))
        if not hand:
            step *= ACCEPTED_WEIGHT
        used += max(-MAX_MOVE_PER_NIGHT_F, min(MAX_MOVE_PER_NIGHT_F, step))
    return used, prev


def own_phases(rev: Optional[dict], neutral_f: float) -> Dict[str, float]:
    """{"early"/"late": °F from ``neutral_f``} for the phases learned on their own: signed,
    bounded by :data:`PHASE_RANGE_F`."""
    out = {}
    for ph, (lo, hi) in PHASE_RANGE_F.items():
        f = ((rev or {}).get("learned_f") or {}).get(ph)
        if f is not None:
            out[ph] = round(max(lo, min(hi, float(f) - float(neutral_f))), 2)
    return out


def phase_extra(phase_f: dict, neutral_f: float) -> Dict[str, float]:
    """How much warmer than ``neutral_f`` you have chosen each phase, capped. Measured from the
    neutral the bed will USE: from a lower one, +4 F of late warmth stacked on a raised neutral
    would run the bed warmer than anything you slept at."""
    out = {}
    for ph, m in (phase_f or {}).items():
        if m is None:
            continue
        cap = MAX_LATE_EXTRA_F if ph == "late" else MAX_EARLY_MIDDLE_EXTRA_F
        out[ph] = round(max(0.0, min(cap, float(m) - float(neutral_f))), 2)
    return out


def blend(model_neutral_f: float, rev: Optional[dict]) -> Tuple[float, str]:
    """Tonight's neutral from your choices (the same both ways, see module); the model's only
    when there are none."""
    if not rev:
        return model_neutral_f, "no recent choices to learn from"
    r = float(rev.get("used_f", rev["neutral_f"]))
    prev, latest = rev.get("prev_neutral_f"), rev.get("latest_f")
    way = "warmer" if r >= model_neutral_f else "cooler"
    if (prev is not None and latest is not None
            and abs(float(latest) - float(prev)) > MAX_MOVE_PER_NIGHT_F):
        return r, (f"you chose {'warmer' if latest > prev else 'cooler'} last night; moving to "
                   f"{r:.1f} F (at most {MAX_MOVE_PER_NIGHT_F:.0f} F a night from "
                   f"{float(prev):.1f} F)")
    return r, (f"you have been choosing {r:.1f} F, {way} than the {model_neutral_f:.1f} F "
               f"it assumed: using yours")


__all__ = ["blend", "own_phases", "revealed", "update", "weighted_median"]
