"""Personal sleep disruptors: what goes with YOUR worse nights.

Population advice (no caffeine after noon, keep the room cool) may or may not apply to one
person. This compares nights with and without each candidate factor, on outcomes measured by the
Watch (time awake after sleep onset, awakenings, lowest heart rate, HRV) and how rested you felt:

* from the morning check-in chips: caffeine late, alcohol, late work, stress, illness, travel;
* measured: a late sleep onset (an hour past your usual), a short night before, a warm room
  (warmer than your median), a weekend night, a work night.

A permutation test (shuffle the labels, how often is the difference as large?) keeps the small
samples honest, and a factor needs ``MIN_EACH`` nights on each side before it is judged. These
are associations: a factor can travel with the real cause (alcohol with late nights). Private.
"""

from __future__ import annotations

import random
import statistics
from datetime import datetime, timedelta
from typing import Dict, List, Optional

MIN_EACH = 3
PERMUTATIONS = 2000
#: outcome column: (label, +1 if higher is better, unit)
OUTCOMES = {
    "waso_min": ("time awake", -1, "min"),
    "wake_events": ("awakenings", -1, ""),
    "hr_min": ("lowest heart rate", -1, "bpm"),
    "hrv_mean": ("HRV", +1, "ms"),
    "rested": ("how rested you felt", +1, "/10"),
}
LABELS = {
    "caffeine": "Caffeine late", "alcohol": "Alcohol", "late_night_work": "Late work",
    "stress": "Stress", "illness": "Illness", "travel": "Travel",
    "late_onset": "Asleep an hour later than usual", "short_before": "Short night before",
    "warm_room": "Warmer room", "weekend": "Weekend night", "work_night": "Work night",
    "snoring": "Snoring (heard by the phone)", "noisy": "Noisy night (sudden sounds)",
    "low_daylight": "Little daylight that day",
    "late_workout": "Workout in the evening", "low_mood": "Low mood that day",
    "humid_room": "Humid bedroom (60%+)", "dry_room": "Dry bedroom (30% or less)",
    "breathing": "Wind-down breathing before bed",
    "late_meal": "Ate after 21:00", "luteal": "Second half of your cycle",
    "stuffy_room": "Stale bedroom air (CO2 1000+ ppm)",
}
#: A night the nightstand phone heard at least this many snores counts as a snoring night.
SNORE_NIGHT_MIN = 20
#: ...and at least this many sudden loud sounds as a noisy one.
NOISY_NIGHT_MIN = 3
#: Caffeine from this local hour on counts as late (Health's logged caffeine, mg).
LATE_CAFFEINE_HOUR = 14
LATE_CAFFEINE_MG = 40.0
#: A workout starting from this local hour on counts as an evening workout.
LATE_WORKOUT_HOUR = 19
#: A day whose logged moods average at or below this valence (-1..1) is a low-mood day.
LOW_MOOD_VALENCE = -0.3


CHIPS = ("caffeine", "alcohol", "late_night_work", "stress", "illness", "travel")


def context_chips(conn) -> Dict[str, dict]:
    """The morning check-in per night: the chips (a blank chip on a checked-in night is "no"),
    how rested you felt, and the night type. Shared with ``learning.drivers``."""
    ctx: Dict[str, dict] = {}
    from sleepctl.learning import felt
    try:
        felt.fix_legacy_review_scale(conn)   # one rested scale (0-10) before reading it
    except Exception:
        pass
    try:
        for r in conn.execute("SELECT date, caffeine, alcohol, late_night_work, stress, illness, "
                              "travel, subjective_quality, night_type FROM context").fetchall():
            c = {"caffeine": r[1], "alcohol": r[2], "late_night_work": r[3],
                 "stress": None if r[4] is None else int(float(r[4]) >= 7),
                 "illness": r[5], "travel": r[6], "rested": r[7], "night_type": r[8]}
            if c.get("rested") is not None:
                for k in CHIPS:
                    if c.get(k) is None:
                        c[k] = 0
            ctx[str(r[0])] = c
    except Exception:
        pass
    return ctx


def _rows(conn) -> List[dict]:
    from sleepctl.learning import recovery
    recovery.ensure_schema(conn)
    try:
        ref = conn.execute("SELECT date, waso_min, wake_events, hr_min, hrv_mean, "
                           "total_sleep_min FROM night_reference ORDER BY date").fetchall()
    except Exception:
        return []
    # A morning check-in was done: a chip left un-ticked means "no", not "unknown" (the card
    # only sends the ones tapped), so these nights are the comparison group (context_chips).
    ctx = context_chips(conn)
    rows = []
    for date, waso, wakes, hr, hrv, tst in ref:
        c = dict(ctx.get(str(date), {}))
        rows.append({"date": str(date), "waso_min": waso, "wake_events": wakes, "hr_min": hr,
                     "hrv_mean": hrv, "tst": tst, "rested": c.get("rested"),
                     **{k: c.get(k) for k in ("caffeine", "alcohol", "late_night_work", "stress",
                                              "illness", "travel")},
                     "work_night": None if c.get("night_type") is None
                     else int(c.get("night_type") in ("work", "constrained", "short")),
                     "weekend": int(datetime.fromisoformat(str(date)).weekday() in (4, 5))})
    _measured(conn, rows)
    return rows


def _measured(conn, rows: List[dict]) -> None:
    """Late onset, short night before, warm room."""
    by = {r["date"]: r for r in rows}
    onsets: Dict[str, float] = {}
    rooms: Dict[str, float] = {}
    try:
        for nd, mn, room in conn.execute(
                "SELECT night_date, MIN(CASE WHEN stage IN ('light','deep','rem','core') "
                "THEN COALESCE(sample_ts, ts) END), AVG(room_temp_f) FROM raw_samples "
                "WHERE night_date IS NOT NULL GROUP BY night_date").fetchall():
            if mn:
                d = datetime.fromisoformat(str(mn))
                onsets[str(nd)] = ((d.hour * 60 + d.minute) - 18 * 60) % 1440
            if room is not None:
                rooms[str(nd)] = float(room)
    except Exception:
        pass
    usual = statistics.median(onsets.values()) if len(onsets) >= 5 else None
    room_mid = statistics.median(rooms.values()) if len(rooms) >= 5 else None
    for r in rows:
        o = onsets.get(r["date"])
        r["late_onset"] = None if usual is None or o is None else int(o >= usual + 60)
        rm = rooms.get(r["date"])
        r["warm_room"] = None if room_mid is None or rm is None else int(rm > room_mid + 0.5)
        prev = by.get((datetime.fromisoformat(r["date"]) - timedelta(days=1)).date().isoformat())
        r["short_before"] = (None if not prev or prev.get("tst") is None
                             else int(prev["tst"] < 390))
    _sensed(conn, rows)


def _health_by_day(conn, metric: str, from_hour: int = 0) -> Dict[str, float]:
    from sleepctl.learning import night_metrics
    return night_metrics.memo(("hbd", id(conn), metric, from_hour),
                              lambda: _health_by_day_raw(conn, metric, from_hour))


def _health_mean_by_day(conn, metric: str) -> Dict[str, float]:
    from sleepctl.learning import night_metrics
    return night_metrics.memo(("hmd", id(conn), metric),
                              lambda: _health_mean_by_day_raw(conn, metric))


def _health_by_day_raw(conn, metric: str, from_hour: int = 0) -> Dict[str, float]:
    """Sum of a Health metric per local day, counting samples from ``from_hour`` on."""
    from sleepctl.learning import workouts
    if metric in workouts.METRICS:             # duplicates and a workout left running: cleaned
        return workouts.by_day(conn, metric, from_hour)
    out: Dict[str, float] = {}
    try:
        for ts, v in conn.execute("SELECT ts, value FROM apple_health WHERE metric = ?",
                                  (metric,)).fetchall():
            try:
                d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                d = d.astimezone() if d.tzinfo is not None else d
            except Exception:
                continue
            if d.hour >= from_hour and v is not None:
                k = d.date().isoformat()
                out[k] = out.get(k, 0.0) + float(v)
    except Exception:
        pass
    return out


def _health_mean_by_day_raw(conn, metric: str) -> Dict[str, float]:
    """Mean of a Health metric per local day."""
    sums: Dict[str, List[float]] = {}
    try:
        for ts, v in conn.execute("SELECT ts, value FROM apple_health WHERE metric = ?",
                                  (metric,)).fetchall():
            try:
                d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                d = d.astimezone() if d.tzinfo is not None else d
            except Exception:
                continue
            if v is not None:
                sums.setdefault(d.date().isoformat(), []).append(float(v))
    except Exception:
        pass
    return {k: statistics.fmean(v) for k, v in sums.items() if v}


def _sensed(conn, rows: List[dict]) -> None:
    """Factors the phone and the Watch measure (docs/NIGHT_SENSORS.md): snoring and noisy nights
    from the nightstand phone; little daylight that day; and, where the morning check-in left the
    chip blank, late caffeine and alcohol logged in Health."""
    try:
        from sleepctl.learning import night_events
        heard = night_events.night_summary(conn)
    except Exception:
        heard = {}
    daylight = _health_by_day(conn, "time_in_daylight")
    caffeine_late = _health_by_day(conn, "dietary_caffeine", from_hour=LATE_CAFFEINE_HOUR)
    alcohol = _health_by_day(conn, "alcoholic_beverages", from_hour=12)
    any_caffeine = _health_by_day(conn, "dietary_caffeine")
    dl_mid = statistics.median(daylight.values()) if len(daylight) >= 5 else None
    workouts = _health_by_day(conn, "workout_minutes")
    late_workouts = _health_by_day(conn, "workout_minutes", from_hour=LATE_WORKOUT_HOUR)
    mood = _health_mean_by_day(conn, "state_of_mind")
    late_meals, meals_any = set(), False
    try:
        for (ts,) in conn.execute("SELECT ts FROM events WHERE code = 'meal'").fetchall():
            d = datetime.fromisoformat(str(ts))
            meals_any = True
            if d.hour >= 21 or d.hour < 3:
                late_meals.add((d - timedelta(hours=12)).date().isoformat())
    except Exception:
        pass
    try:
        from sleepctl.learning.cycle import phases_by_night
        cyc = phases_by_night(conn)
    except Exception:
        cyc = {}
    breathed = set()
    breathed_any = False
    try:
        for (ts,) in conn.execute("SELECT ts FROM events WHERE code = 'breathing_session'").fetchall():
            d = datetime.fromisoformat(str(ts))
            breathed.add((d - timedelta(hours=12)).date().isoformat())
            breathed_any = True
    except Exception:
        pass
    try:
        from sleepctl.learning.room_climate import DRY_RH, HUMID_RH, STUFFY_PPM, night_means
        room = night_means(conn)
    except Exception:
        room, HUMID_RH, DRY_RH, STUFFY_PPM = {}, 60.0, 30.0, 1000.0
    for r in rows:
        h = heard.get(r["date"])
        r["snoring"] = None if h is None else int(h.get("snore", 0) >= SNORE_NIGHT_MIN)
        r["noisy"] = None if h is None else int(h.get("noise_spike", 0) >= NOISY_NIGHT_MIN)
        dl = daylight.get(r["date"])
        r["low_daylight"] = (None if dl_mid is None or dl is None
                             else int(dl < 0.5 * dl_mid))
        # Health logs fill a blank chip; a tapped chip always wins.
        if r.get("caffeine") is None and r["date"] in any_caffeine:
            r["caffeine"] = int(caffeine_late.get(r["date"], 0.0) >= LATE_CAFFEINE_MG)
        if r.get("alcohol") is None and r["date"] in alcohol:
            r["alcohol"] = int(alcohol[r["date"]] > 0)
        # Evening workouts: only judged once workouts are being logged at all.
        r["late_workout"] = (None if not workouts
                             else int(late_workouts.get(r["date"], 0.0) >= 10.0))
        m = mood.get(r["date"])
        r["low_mood"] = None if m is None else int(m <= LOW_MOOD_VALENCE)
        # wind-down breathing: judged once you have done it at least once
        r["breathing"] = (None if not breathed_any
                          else int(r["date"] in breathed))
        r["late_meal"] = None if not meals_any else int(r["date"] in late_meals)
        if cyc:
            r["luteal"] = None if r["date"] not in cyc else int(cyc[r["date"]] == "luteal")
        h = (room.get(r["date"]) or {}).get("humidity")
        r["humid_room"] = None if h is None else int(h >= HUMID_RH)
        r["dry_room"] = None if h is None else int(h <= DRY_RH)
        co2 = (room.get(r["date"]) or {}).get("co2_ppm")
        r["stuffy_room"] = None if co2 is None else int(co2 >= STUFFY_PPM)


def permutation_p(a: List[float], b: List[float], n: int = PERMUTATIONS,
                  seed: int = 7) -> float:
    """Two-sided: how often a random split differs in mean by at least the observed amount."""
    obs = abs(statistics.fmean(a) - statistics.fmean(b))
    pool = list(a) + list(b)
    rng = random.Random(seed)
    k = len(a)
    hits = 0
    for _ in range(n):
        rng.shuffle(pool)
        if abs(statistics.fmean(pool[:k]) - statistics.fmean(pool[k:])) >= obs - 1e-12:
            hits += 1
    return (hits + 1) / (n + 1)


def analyse(conn) -> dict:
    rows = _rows(conn)
    out = {"nights": len(rows), "min_each": MIN_EACH, "factors": [], "not_enough": []}
    for f, label in LABELS.items():
        yes = [r for r in rows if r.get(f) == 1 or r.get(f) is True]
        no = [r for r in rows if r.get(f) in (0, False)]
        if len(yes) < MIN_EACH or len(no) < MIN_EACH:
            out["not_enough"].append({"factor": f, "label": label, "with": len(yes),
                                      "without": len(no)})
            continue
        effects = []
        for col, (olabel, good, unit) in OUTCOMES.items():
            a = [float(r[col]) for r in yes if r.get(col) is not None]
            b = [float(r[col]) for r in no if r.get(col) is not None]
            if len(a) < MIN_EACH or len(b) < MIN_EACH:
                continue
            diff = statistics.fmean(a) - statistics.fmean(b)
            p = permutation_p(a, b)
            effects.append({"outcome": col, "label": olabel, "unit": unit,
                            "with": round(statistics.fmean(a), 1),
                            "without": round(statistics.fmean(b), 1),
                            "diff": round(diff, 1), "p": round(p, 3),
                            "worse": (diff * good) < 0,
                            "verdict": "likely" if p < 0.05 else "possible" if p < 0.2
                            else "no clear link"})
        if not effects:
            continue
        top = min(effects, key=lambda e: e["p"])
        out["factors"].append({"factor": f, "label": label, "with": len(yes),
                               "without": len(no), "effects": effects,
                               "headline": _headline(label, top)})
    out["factors"].sort(key=lambda x: min(e["p"] for e in x["effects"]))
    return out


def _headline(label: str, e: dict) -> Optional[str]:
    if e["verdict"] == "no clear link":
        return None
    word = "worse" if e["worse"] else "better"
    return (f"{label}: {e['label']} {e['with']}{e['unit']} vs {e['without']}{e['unit']} "
            f"({e['verdict']}; {word})")


__all__ = ["analyse", "permutation_p"]
