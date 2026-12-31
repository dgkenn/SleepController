"""Is fitness improving, steady or slipping? Heart-rate recovery, resting heart rate, VO2max.

Three slow-moving markers of aerobic fitness, each judged against YOUR own recent past, never a
population norm:

* **Heart-rate recovery (HRR)** -- how far heart rate falls in the first minute (and two) after a
  workout ends. A faster fall means a fitter, better-recovered autonomic system (Cole 1999,
  NEJM; Daanen 2012). Per workout: Apple's own ``heartRateRecoveryOneMinute`` when the Watch
  recorded one near that workout's end, otherwise computed here from the Watch's heart-rate
  samples around the end (``peak`` = highest beat rate in the last minute of the workout,
  ``hrr1``/``hrr2`` = peak minus the rate 1 / 2 min later). Easy workouts (peak under
  ``MIN_PEAK_BPM``) are skipped: there is little to recover from a stroll.
* **Resting heart rate** -- Apple's daily value; lower over weeks = fitter (or less strained).
* **VO2max** -- Apple's "Cardio Fitness" estimate.

Each marker votes when it has enough data in both windows: the last ``RECENT_DAYS`` against the
``PRIOR_DAYS`` before that. HRR up ``HRR_STEP`` bpm, resting HR down ``RHR_STEP`` bpm, VO2max up
``VO2_STEP`` = improving; the reverse = slipping; the net decides. The answer comes with its
evidence (each marker's then-vs-now) and a weekly table for a chart.

Wellness information, not a diagnosis. Workouts themselves are planned elsewhere (the user's
training app); this only reads what they did.
"""

from __future__ import annotations

import statistics
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

RECENT_DAYS = 21
PRIOR_DAYS = 42
WEEKS = 8
MIN_WORKOUT_MIN = 10.0
MIN_PEAK_BPM = 100.0
#: An Apple HRR sample stamped within this of a workout's end belongs to that workout.
APPLE_MATCH_MIN = 20.0
#: Thresholds for a vote (bpm, bpm, ml/kg/min): about the size of a real change, above noise.
HRR_STEP = 2.0
RHR_STEP = 1.5
VO2_STEP = 0.7
MIN_HRR_RECENT, MIN_HRR_PRIOR = 2, 3
MIN_RHR_RECENT, MIN_RHR_PRIOR = 7, 10

Sample = Tuple[float, float]          # (unix seconds, value)


@dataclass
class WorkoutRecovery:
    start: str                         # local ISO minute
    minutes: float
    peak_bpm: Optional[float]
    hrr1: Optional[float]
    hrr2: Optional[float]
    source: str                        # "apple" | "computed"


# ------------------------------------------------------------------ pure pieces
def _median(xs: Sequence[float]) -> Optional[float]:
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _near(samples: Sequence[Sample], t: float, half: float = 15.0, reach: float = 30.0
          ) -> Optional[float]:
    """The rate at time ``t``: median of samples within ``half`` s, else the nearest within
    ``reach`` s, else None."""
    close = [v for s, v in samples if abs(s - t) <= half]
    if close:
        return statistics.median(close)
    best = None
    for s, v in samples:
        d = abs(s - t)
        if d <= reach and (best is None or d < best[0]):
            best = (d, v)
    return best[1] if best else None


def recovery_from_hr(end_t: float, samples: Sequence[Sample]) -> Optional[dict]:
    """``{"peak", "hrr1", "hrr2"}`` from heart-rate samples around a workout's end (unix s), or
    None when the workout was easy or the samples don't cover the first minute after it."""
    last_min = [v for s, v in samples if end_t - 60.0 <= s <= end_t + 10.0]
    if not last_min:
        return None
    peak = max(last_min)
    if peak < MIN_PEAK_BPM:
        return None
    hr1 = _near(samples, end_t + 60.0)
    if hr1 is None:
        return None
    hr2 = _near(samples, end_t + 120.0)
    hrr1 = peak - hr1
    if not (0.0 <= hrr1 <= 100.0):
        return None
    hrr2 = (peak - hr2) if hr2 is not None and 0.0 <= peak - hr2 <= 120.0 else None
    return {"peak": round(peak, 1), "hrr1": round(hrr1, 1),
            "hrr2": round(hrr2, 1) if hrr2 is not None else None}


def _vote(delta: Optional[float], step: float, lower_is_better: bool = False) -> int:
    if delta is None:
        return 0
    d = -delta if lower_is_better else delta
    return 1 if d >= step else (-1 if d <= -step else 0)


def judge(recoveries: Sequence[Tuple[date, float]], rhr: Dict[date, float],
          vo2: Sequence[Tuple[date, float]], today: date) -> dict:
    """The verdict from (day, hrr1) per workout, resting HR per day and (day, VO2max) readings."""
    r_lo = today - timedelta(days=RECENT_DAYS)
    p_lo = r_lo - timedelta(days=PRIOR_DAYS)

    def split(pairs):
        recent = [v for d, v in pairs if r_lo < d <= today]
        prior = [v for d, v in pairs if p_lo < d <= r_lo]
        return recent, prior

    evidence: List[dict] = []
    votes = 0
    # heart-rate recovery
    h_recent, h_prior = split(recoveries)
    if len(h_recent) >= MIN_HRR_RECENT and len(h_prior) >= MIN_HRR_PRIOR:
        a, b = _median(h_recent), _median(h_prior)
        delta = a - b
        v = _vote(delta, HRR_STEP)
        votes += v
        evidence.append({
            "signal": "hr_recovery", "recent": round(a, 1), "prior": round(b, 1),
            "delta": round(delta, 1), "vote": v, "n_recent": len(h_recent), "n_prior": len(h_prior),
            "text": (f"heart-rate recovery {'up' if delta >= 0 else 'down'} {abs(delta):.0f} bpm "
                     f"(1-min drop {a:.0f} vs {b:.0f} bpm, {len(h_recent)} recent workouts)")})
    # resting heart rate
    r_recent, r_prior = split(sorted(rhr.items()))
    if len(r_recent) >= MIN_RHR_RECENT and len(r_prior) >= MIN_RHR_PRIOR:
        a, b = _median(r_recent), _median(r_prior)
        delta = a - b
        v = _vote(delta, RHR_STEP, lower_is_better=True)
        votes += v
        evidence.append({
            "signal": "resting_hr", "recent": round(a, 1), "prior": round(b, 1),
            "delta": round(delta, 1), "vote": v,
            "text": (f"resting heart rate {'down' if delta <= 0 else 'up'} {abs(delta):.1f} bpm "
                     f"({a:.0f} vs {b:.0f})")})
    # VO2max
    v_recent, v_prior = split(vo2)
    if v_recent and v_prior:
        a, b = _median(v_recent), _median(v_prior)
        delta = a - b
        v = _vote(delta, VO2_STEP)
        votes += v
        evidence.append({
            "signal": "vo2max", "recent": round(a, 1), "prior": round(b, 1),
            "delta": round(delta, 1), "vote": v,
            "text": (f"VO2max {'up' if delta >= 0 else 'down'} {abs(delta):.1f} "
                     f"({a:.1f} vs {b:.1f} ml/kg/min)")})

    if not evidence:
        return {"verdict": "unknown", "score": 0, "evidence": [],
                "headline": ("Not enough yet: a few weeks of workouts with the Watch on, and "
                             "resting heart rate in Health, give the first trend.")}
    if votes >= 1:
        verdict = "improving"
    elif votes <= -1:
        verdict = "slipping"
    else:
        verdict = "steady"
    moving = [e["text"] for e in evidence if e["vote"] != 0] or [e["text"] for e in evidence]
    word = {"improving": "Fitness improving", "slipping": "Fitness slipping",
            "steady": "Fitness steady"}[verdict]
    headline = f"{word}: " + "; ".join(moving[:3]) + f" (last {RECENT_DAYS // 7} weeks vs the {PRIOR_DAYS // 7} before)."
    if verdict == "slipping":
        headline += " A run of hard days or short nights does this too; it is not a verdict on you."
    return {"verdict": verdict, "score": votes, "evidence": evidence, "headline": headline}


def weekly(recoveries: Sequence[Tuple[date, float]], rhr: Dict[date, float],
           vo2: Sequence[Tuple[date, float]], today: date, weeks: int = WEEKS) -> List[dict]:
    """One row per week (Monday start), oldest first: median HRR, resting HR, VO2max."""
    monday = today - timedelta(days=today.weekday())
    starts = [monday - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    out = []
    for ws in starts:
        we = ws + timedelta(days=7)
        h = [v for d, v in recoveries if ws <= d < we]
        r = [v for d, v in rhr.items() if ws <= d < we]
        x = [v for d, v in vo2 if ws <= d < we]
        out.append({"week": ws.isoformat(), "workouts": len(h),
                    "hrr1": round(_median(h), 1) if h else None,
                    "resting_hr": round(_median(r), 1) if r else None,
                    "vo2max": round(_median(x), 1) if x else None})
    return out


# ------------------------------------------------------------------ the database
def _utc_iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(ts) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None
    if d.tzinfo is None:
        d = d.astimezone()
    return d


def _rows(conn, metric: str, lo: datetime, hi: datetime) -> List[Tuple[datetime, float]]:
    """(aware datetime, value) for ``metric`` between two aware datetimes."""
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? AND ts >= ? "
                            "AND ts < ? ORDER BY ts", (metric, _utc_iso(lo), _utc_iso(hi))
                            ).fetchall()
    except Exception:
        return []
    out = []
    for ts, v in rows:
        d = _parse(ts)
        if d is not None and v is not None:
            out.append((d, float(v)))
    return out


def workout_recoveries(conn, lo: datetime, hi: datetime) -> List[WorkoutRecovery]:
    """Every workout of ``MIN_WORKOUT_MIN``+ between ``lo`` and ``hi`` with a recovery value."""
    from sleepctl.learning import workouts as wk
    workouts = [(t.astimezone(), v) for t, v in
                wk.rows(conn, "workout_minutes", lo.astimezone().replace(tzinfo=None),
                        hi.astimezone().replace(tzinfo=None))]
    apple = _rows(conn, "heart_rate_recovery", lo, hi + timedelta(hours=1))
    out: List[WorkoutRecovery] = []
    for start, minutes in workouts:
        if minutes < MIN_WORKOUT_MIN:
            continue
        end = start + timedelta(minutes=minutes)
        local = start.astimezone().replace(tzinfo=None).isoformat(timespec="minutes")
        match = [v for t, v in apple
                 if abs((t - end).total_seconds()) <= APPLE_MATCH_MIN * 60
                 or start <= t <= end + timedelta(minutes=APPLE_MATCH_MIN)]
        if match:
            out.append(WorkoutRecovery(local, minutes, None, round(match[0], 1), None, "apple"))
            continue
        hr = _rows(conn, "heart_rate", end - timedelta(minutes=2), end + timedelta(minutes=3))
        rec = recovery_from_hr(end.timestamp(), [(t.timestamp(), v) for t, v in hr])
        if rec:
            out.append(WorkoutRecovery(local, minutes, rec["peak"], rec["hrr1"], rec["hrr2"],
                                       "computed"))
    return out


def trend(conn, today: Optional[date] = None) -> dict:
    """``GET /fitness/trend``: verdict + evidence + weekly table + per-workout recoveries."""
    today = today or datetime.now().date()
    hi = datetime.combine(today + timedelta(days=1), datetime.min.time()).astimezone()
    span = max(RECENT_DAYS + PRIOR_DAYS, WEEKS * 7) + 1
    lo = hi - timedelta(days=span)
    recs = workout_recoveries(conn, lo, hi)
    rec_pairs = [(datetime.fromisoformat(r.start).date(), r.hrr1) for r in recs if r.hrr1 is not None]
    rhr: Dict[date, List[float]] = {}
    for t, v in _rows(conn, "resting_heart_rate", lo, hi):
        rhr.setdefault(t.astimezone().date(), []).append(v)
    rhr_day = {d: statistics.median(v) for d, v in rhr.items() if v}
    vo2 = [(t.astimezone().date(), v) for t, v in _rows(conn, "vo2_max", lo, hi)]
    out = judge(rec_pairs, rhr_day, vo2, today)
    out["weeks"] = weekly(rec_pairs, rhr_day, vo2, today)
    out["workouts"] = [asdict(r) for r in recs[-12:]]
    out["window"] = {"recent_days": RECENT_DAYS, "prior_days": PRIOR_DAYS}
    out["note"] = ("From your own Watch data against your own recent weeks; wellness "
                   "information, not a diagnosis.")
    return out


__all__ = ["trend", "judge", "weekly", "recovery_from_hr", "workout_recoveries"]
