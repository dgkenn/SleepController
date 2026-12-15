"""Caffeine on board: a one-compartment pharmacokinetic model of how much caffeine is still in
you, from what you logged, so the app can show a live curve, what you will have left at bedtime,
and a personal "last coffee by" time.

The maths (textbook caffeine PK; e.g. Statland & Demas 1980, half-life ~5 h):

* **On-board curve** -- oral caffeine is absorbed with a lag (~45 min to peak) and eliminated
  first-order. The amount circulating after a dose ``D`` taken ``dt`` minutes ago is the Bateman
  function ``D * ka/(ka-ke) * (exp(-ke*dt) - exp(-ka*dt))``, summed over the day's doses. That
  absorption hump is what the Today chart draws.
* **Bedtime projection / cutoff** -- for "will I be under the threshold tonight" and "last coffee
  by", absorption is assumed complete (the hump is over long before a normal bedtime), so a dose
  decays as ``D * exp(-ke*dt)``. That is the standard half-life cutoff calculation and it is
  monotonic: earlier is always safer, which is the advice people expect.

The half-life is personalisable (:func:`personalise`) from the user's own nights -- if their deep
sleep or onset tracks projected-bedtime caffeine best under a slower clearance than 5 h, that is
reported, but the default is only overridden on clear evidence (report, don't overfit).

Pure functions take doses as ``(minute, mg)`` on a single timeline where bedtimes after midnight
are minute >= 1440. The ``*_today`` / ``*_effect`` helpers read Apple Health (``dietary_caffeine``).
Private; biometric. Nothing here is published.
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

ABSORPTION_PEAK_MIN = 45.0      #: time to peak plasma caffeine (absorption time constant)
DEFAULT_HALF_LIFE_H = 5.0       #: elimination half-life (healthy adult, no interacting drugs)
BEDTIME_THRESHOLD_MG = 50.0     #: aim to be under this on board at lights-out
#: a standard new dose the "last coffee by" is computed for (a mug of coffee)
STANDARD_DOSE_MG = 95.0
#: half-lives scanned when personalising, hours
CANDIDATE_HALF_LIVES_H = (4.0, 4.5, 5.0, 5.5, 6.0, 6.5, 7.0, 8.0)
LATE_CAFFEINE_HOUR = 14         #: caffeine from this local hour on is "late" (matches disruptors)
MIN_NIGHTS_PERSONALISE = 10


def _rates(half_life_h: float, peak_min: float) -> Tuple[float, float]:
    """Absorption ``ka`` and elimination ``ke`` (per minute). ``ka`` is solved so the Bateman
    curve actually peaks at ``peak_min``: at the peak ``ln(ka/ke) = (ka-ke)*t_peak``, which is
    monotonic in ``ka`` above ``ke``, so a bisection pins it down."""
    ke = math.log(2.0) / (max(0.1, half_life_h) * 60.0)
    tp = max(1.0, peak_min)

    def g(ka: float) -> float:
        return math.log(ka / ke) - (ka - ke) * tp

    lo, hi = ke * 1.0001, ke * 2.0
    # g(ke+)= +inf side; g grows negative as ka rises -- expand hi until g(hi) < 0
    for _ in range(100):
        if g(hi) < 0:
            break
        hi *= 2.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if g(mid) > 0:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi), ke


def on_board(doses: Sequence[Tuple[float, float]], t_min: float,
             half_life_h: float = DEFAULT_HALF_LIFE_H,
             peak_min: float = ABSORPTION_PEAK_MIN) -> float:
    """mg of caffeine circulating at ``t_min`` given ``doses`` = ``[(minute, mg), ...]`` (Bateman
    absorption + elimination). Doses in the future are ignored."""
    ka, ke = _rates(half_life_h, peak_min)
    total = 0.0
    for t0, mg in doses:
        dt = t_min - t0
        if dt < 0 or mg <= 0:
            continue
        amt = mg * ka / (ka - ke) * (math.exp(-ke * dt) - math.exp(-ka * dt))
        if amt > 0:
            total += amt
    return total


def remaining(dose_mg: float, dt_min: float, half_life_h: float = DEFAULT_HALF_LIFE_H) -> float:
    """Elimination-only remaining mg (absorption assumed complete): ``dose * 2^(-dt/half_life)``."""
    if dt_min < 0:
        return 0.0
    return dose_mg * math.pow(2.0, -(dt_min / 60.0) / max(0.1, half_life_h))


def projected_at(doses: Sequence[Tuple[float, float]], t_min: float,
                 half_life_h: float = DEFAULT_HALF_LIFE_H) -> float:
    """mg on board at ``t_min`` for the bedtime projection (elimination-only, summed)."""
    return sum(remaining(mg, t_min - t0, half_life_h) for t0, mg in doses if t_min >= t0)


def curve(doses: Sequence[Tuple[float, float]], start_min: float, end_min: float,
          step_min: float = 15.0, half_life_h: float = DEFAULT_HALF_LIFE_H
          ) -> List[Dict[str, float]]:
    """Sampled on-board curve from ``start_min`` to ``end_min`` for the chart."""
    out: List[Dict[str, float]] = []
    t = start_min
    n = 0
    while t <= end_min + 1e-6 and n < 4000:
        out.append({"t": round(t, 1), "mg": round(on_board(doses, t, half_life_h), 1)})
        t += step_min
        n += 1
    return out


def last_dose_before(bed_min: float, dose_mg: float = STANDARD_DOSE_MG,
                     threshold_mg: float = BEDTIME_THRESHOLD_MG, already_mg: float = 0.0,
                     half_life_h: float = DEFAULT_HALF_LIFE_H) -> Optional[float]:
    """The latest minute to take a ``dose_mg`` so projected on-board at ``bed_min`` stays under
    ``threshold_mg`` (on top of ``already_mg`` already logged). None if even now there is no room
    (already at/over threshold); ``bed_min`` if the dose alone never breaches it."""
    room = threshold_mg - already_mg
    if room <= 0:
        return None
    if dose_mg <= room:
        return bed_min
    lead = math.log(dose_mg / room) / (math.log(2.0) / (max(0.1, half_life_h) * 60.0))
    return bed_min - lead


# -------------------------------------------------------------- Apple Health readers (per-day)
def _local(ts: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
    except Exception:
        return None


def doses_on(conn, day: str) -> List[Tuple[float, float]]:
    """``[(minute_of_day, mg)]`` of caffeine logged on local date ``day`` (YYYY-MM-DD)."""
    out: List[Tuple[float, float]] = []
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric='dietary_caffeine'"
                            ).fetchall()
    except Exception:
        return out
    for ts, v in rows:
        d = _local(ts)
        if d is None or v is None:
            continue
        if d.date().isoformat() == day:
            out.append((d.hour * 60.0 + d.minute, float(v)))
    return sorted(out)


def bed_minute(in_bed_by: Optional[str]) -> Optional[float]:
    """"HH:MM" to a minute on the day-of-caffeine timeline (after-midnight bedtimes are +1440)."""
    if not in_bed_by:
        return None
    try:
        hh, mm = (int(x) for x in str(in_bed_by).split(":")[:2])
    except Exception:
        return None
    return hh * 60.0 + mm + (1440.0 if hh < 12 else 0.0)


def fmt_clock(minute: Optional[float]) -> Optional[str]:
    if minute is None:
        return None
    m = int(round(minute)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def today(conn, now: Optional[datetime] = None, in_bed_by: Optional[str] = None,
          half_life_h: float = DEFAULT_HALF_LIFE_H,
          threshold_mg: float = BEDTIME_THRESHOLD_MG) -> dict:
    """Today's caffeine picture for GET /day/caffeine."""
    now = now or datetime.now()
    day = now.date().isoformat()
    doses = doses_on(conn, day)
    now_min = now.hour * 60.0 + now.minute
    bed = bed_minute(in_bed_by)
    total_mg = round(sum(mg for _, mg in doses), 1)
    now_board = round(on_board(doses, now_min, half_life_h), 1)
    out: dict = {
        "date": day, "half_life_h": round(half_life_h, 1), "threshold_mg": threshold_mg,
        "doses": [{"at": fmt_clock(t), "mg": round(mg, 1)} for t, mg in doses],
        "total_mg": total_mg, "now_mg": now_board,
        "bedtime": fmt_clock(bed) if bed else None,
    }
    end = (bed if bed else now_min + 8 * 60.0)
    out["curve"] = curve(doses, 0.0, max(end, now_min) + 1.0, 15.0, half_life_h)
    if bed is not None:
        proj = round(projected_at(doses, bed, half_life_h), 1)
        out["projected_bedtime_mg"] = proj
        out["over_threshold"] = proj >= threshold_mg
        cutoff = last_dose_before(bed, STANDARD_DOSE_MG, threshold_mg,
                                  already_mg=projected_at(doses, bed, half_life_h),
                                  half_life_h=half_life_h)
        # "last coffee by" for the NEXT dose: against what is already projected, so it tightens
        # as the day's caffeine adds up. Clamp to not-before-now.
        if cutoff is None:
            out["last_coffee_by"] = None     # already past the budget for tonight
            out["budget_spent"] = True
        else:
            out["last_coffee_by"] = fmt_clock(max(cutoff, now_min))
            out["budget_spent"] = cutoff < now_min
    return out


# ------------------------------------------------------------------- personalisation + review
def _night_caffeine_and_outcome(conn, half_life_h: float
                                ) -> List[Tuple[float, Optional[float], Optional[float]]]:
    """Per night: (projected bedtime mg, deep_min, onset_latency_min). The night's bedtime is
    taken from nightly_summaries when present, else a default 23:30, on that night's own date."""
    from sleepctl.learning import recovery
    recovery.ensure_schema(conn)
    try:
        ref = {str(r[0]): r[1] for r in
               conn.execute("SELECT date, deep_min FROM night_reference").fetchall()}
    except Exception:
        ref = {}
    beds: Dict[str, str] = {}
    onset: Dict[str, float] = {}
    try:
        for d, bt, ol in conn.execute(
                "SELECT date, bedtime, sleep_onset_latency_min FROM nightly_summaries").fetchall():
            if bt:
                beds[str(d)] = str(bt)
            if ol is not None:
                onset[str(d)] = float(ol)
    except Exception:
        pass
    out = []
    for day, deep in ref.items():
        doses = doses_on(conn, day)
        if not doses:
            continue
        bt = beds.get(day)
        bm = bed_minute(bt[11:16] if bt and "T" in bt else (bt[:5] if bt else None))
        if bm is None:
            bm = 23 * 60.0 + 30.0
        proj = projected_at(doses, bm, half_life_h)
        out.append((proj, deep, onset.get(day)))
    return out


def personalise(conn) -> dict:
    """Does the user's deep sleep / onset track projected-bedtime caffeine, and under which
    half-life best? Reports a suggestion only on clear evidence; default stays 5 h otherwise."""
    from sleepctl.learning import smalln
    base = _night_caffeine_and_outcome(conn, DEFAULT_HALF_LIFE_H)
    n = len(base)
    out: dict = {"default_half_life_h": DEFAULT_HALF_LIFE_H, "nights_with_caffeine": n,
                 "suggested_half_life_h": DEFAULT_HALF_LIFE_H, "evidence": None}
    if n < MIN_NIGHTS_PERSONALISE:
        out["note"] = (f"{n} nights with logged caffeine; needs {MIN_NIGHTS_PERSONALISE} "
                       "before personalising clearance.")
        return out
    best = None
    for hl in CANDIDATE_HALF_LIVES_H:
        rows = _night_caffeine_and_outcome(conn, hl)
        proj = [r[0] for r in rows if r[1] is not None]
        deep = [r[1] for r in rows if r[1] is not None]
        ci = smalln.bootstrap_spearman_ci(proj, deep)
        if not ci:
            continue
        rho, lo, hi, nn = ci
        # we want the half-life under which MORE projected caffeine most clearly goes with LESS
        # deep sleep (rho most negative, CI below 0)
        if best is None or rho < best["rho"]:
            best = {"half_life_h": hl, "rho": round(rho, 3), "ci": [round(lo, 3), round(hi, 3)],
                    "n": nn}
    if best:
        out["deep_vs_bedtime_caffeine"] = best
        clear = best["ci"][1] < 0 and best["rho"] <= -0.3
        if clear and best["half_life_h"] != DEFAULT_HALF_LIFE_H:
            out["suggested_half_life_h"] = best["half_life_h"]
            out["evidence"] = (f"Your deep sleep drops most clearly with projected bedtime "
                               f"caffeine when clearance is modelled at ~{best['half_life_h']:g} h "
                               f"(rho {best['rho']}, 95% CI {best['ci']}, n={best['n']}). "
                               "Using that for your cutoff.")
        elif clear:
            out["evidence"] = (f"Deep sleep tracks bedtime caffeine (rho {best['rho']}, "
                               f"95% CI {best['ci']}, n={best['n']}); the default ~5 h fits.")
        else:
            out["evidence"] = ("No clear link yet between bedtime caffeine and your deep sleep; "
                               "keeping the default half-life.")
    return out


def late_caffeine_review(conn) -> dict:
    """Morning check: what late caffeine (logged from 14:00 on) did to deep sleep and onset,
    nights with late caffeine vs without. Effect sizes with bootstrap CIs and n."""
    from sleepctl.learning import recovery, smalln
    recovery.ensure_schema(conn)
    try:
        ref = {str(r[0]): r[1] for r in
               conn.execute("SELECT date, deep_min FROM night_reference").fetchall()}
    except Exception:
        ref = {}
    onset: Dict[str, float] = {}
    try:
        for d, ol in conn.execute(
                "SELECT date, sleep_onset_latency_min FROM nightly_summaries").fetchall():
            if ol is not None:
                onset[str(d)] = float(ol)
    except Exception:
        pass
    late_deep, no_deep, late_onset, no_onset = [], [], [], []
    late_nights = 0
    for day, deep in ref.items():
        doses = doses_on(conn, day)
        late_mg = sum(mg for t, mg in doses if t >= LATE_CAFFEINE_HOUR * 60)
        is_late = late_mg >= 40.0
        if is_late:
            late_nights += 1
        if deep is not None:
            (late_deep if is_late else no_deep).append(float(deep))
        if day in onset:
            (late_onset if is_late else no_onset).append(onset[day])
    out: dict = {"late_nights": late_nights, "min_n": smalln.MIN_N, "effects": []}

    def _effect(name: str, unit: str, a: List[float], b: List[float], worse_if_up: bool):
        if len(a) < smalln.MIN_N or len(b) < smalln.MIN_N:
            return None
        ci = smalln.bootstrap_diff_ci(a, b)
        d = smalln.cohens_d(a, b)
        diff = ci[0]
        return {"outcome": name, "unit": unit, "with_late": round(statistics.fmean(a), 1),
                "without": round(statistics.fmean(b), 1), "diff": round(diff, 1),
                "ci": [round(ci[1], 1), round(ci[2], 1)], "n_with": len(a), "n_without": len(b),
                "cohens_d": None if d is None else round(d, 2), "size": smalln.d_word(d),
                "worse": (diff > 0) == worse_if_up if smalln.ci_excludes_zero(ci) else False,
                "clear": smalln.ci_excludes_zero(ci)}

    for e in (_effect("deep sleep", "min", late_deep, no_deep, worse_if_up=False),
              _effect("time to fall asleep", "min", late_onset, no_onset, worse_if_up=True)):
        if e:
            out["effects"].append(e)
    clear = [e for e in out["effects"] if e["clear"] and e["worse"]]
    if clear:
        e = clear[0]
        out["headline"] = (f"Late caffeine goes with {abs(e['diff']):.0f} {e['unit']} "
                           f"{'less' if e['outcome'] == 'deep sleep' else 'more'} "
                           f"{e['outcome']} ({e['size']} effect, n={e['n_with']} vs {e['n_without']}).")
    elif out["effects"]:
        out["headline"] = "No clear effect of late caffeine on your deep sleep or onset yet."
    else:
        out["headline"] = None
    return out


def summary(conn, now: Optional[datetime] = None, in_bed_by: Optional[str] = None) -> dict:
    """GET /day/caffeine: today's curve/cutoff at the personalised half-life, plus the morning
    review and the personalisation note."""
    p = personalise(conn)
    hl = p.get("suggested_half_life_h", DEFAULT_HALF_LIFE_H)
    out = today(conn, now=now, in_bed_by=in_bed_by, half_life_h=hl)
    out["personalisation"] = p
    out["review"] = late_caffeine_review(conn)
    return out


__all__ = ["on_board", "remaining", "projected_at", "curve", "last_dose_before", "today",
           "summary", "personalise", "late_caffeine_review", "bed_minute", "fmt_clock",
           "DEFAULT_HALF_LIFE_H", "BEDTIME_THRESHOLD_MG", "STANDARD_DOSE_MG"]
