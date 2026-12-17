"""Alcohol impact: your own dose-response from logged drinks to that night's sleep and recovery.

Alcohol is sedating but fragments the second half of the night and blunts HRV; the size of that
cost is personal. This buckets nights by drinks logged that evening -- none / one / two-or-more --
and, against the no-drink nights, estimates the effect on overnight HRV, resting heart rate, deep
and REM minutes, awakenings, and next-morning readiness (the recovery score), each with a
bootstrap confidence interval, a standardized effect size and the sample size. Nothing is claimed
below ``smalln.MIN_N`` nights in a bucket.

:func:`drink_estimate` gives the evening pre-commitment line ("2 drinks usually costs you ~X min
deep") from the fitted effects, for the app to show when a drink is logged.
:func:`evening_nudge` is that line as ONE push on the evening a drink is logged (sent by
``dashboard/api/app/day_coach.py``), and nothing at all while the estimate has too few nights.

Drinks logged after midnight count toward the evening before. Private; nothing published.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import Dict, List, Optional

#: outcome column in night_reference -> (label, unit, +1 if higher is better)
OUTCOMES = (
    ("hrv_mean", "HRV", "ms", +1),
    ("resting_hr", "resting heart rate", "bpm", -1),
    ("deep_min", "deep sleep", "min", +1),
    ("rem_min", "REM sleep", "min", +1),
    ("wake_events", "awakenings", "", -1),
    ("recovery_score", "next-morning readiness", "", +1),
)
BUCKETS = (("one", 1.0, 1.0), ("two_plus", 2.0, 1e9))
#: The evening nudge is sent between these local hours, for a drink stamped from the first on.
EVENING_NUDGE_HOURS = (17, 23)


def _parse(ts: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
    except Exception:
        return None


def drinks_by_night(conn) -> Dict[str, float]:
    """Standard drinks logged per night (``alcoholic_beverages``), keyed by the evening date."""
    out: Dict[str, float] = {}
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric='alcoholic_beverages'"
                            ).fetchall()
    except Exception:
        return out
    for ts, v in rows:
        d = _parse(ts)
        if d is None or v is None:
            continue
        night = (d - timedelta(hours=12)).date().isoformat()
        out[night] = out.get(night, 0.0) + float(v)
    return out


def _nights(conn) -> Dict[str, dict]:
    from sleepctl.learning import recovery
    recovery.ensure_schema(conn)
    cols = ", ".join(c for c, _, _, _ in OUTCOMES)
    try:
        rows = conn.execute(f"SELECT date, {cols} FROM night_reference").fetchall()
    except Exception:
        return {}
    keys = [c for c, _, _, _ in OUTCOMES]
    return {str(r[0]): dict(zip(keys, r[1:])) for r in rows}


def analyse(conn) -> dict:
    """Dose-response effects of alcohol on the night, each bucket vs the no-drink nights."""
    from sleepctl.learning import smalln
    drinks = drinks_by_night(conn)
    nights = _nights(conn)
    zero = [d for d in nights if drinks.get(d, 0.0) < 0.5]
    out: dict = {"min_n": smalln.MIN_N, "n_no_drink": len(zero), "buckets": []}
    for name, lo, hi in BUCKETS:
        days = [d for d in nights if lo <= drinks.get(d, 0.0) <= hi]
        bucket: dict = {"bucket": name, "n": len(days), "effects": []}
        for col, label, unit, good in OUTCOMES:
            a = [float(nights[d][col]) for d in days if nights[d].get(col) is not None]
            b = [float(nights[d][col]) for d in zero if nights[d].get(col) is not None]
            if len(a) < smalln.MIN_N or len(b) < smalln.MIN_N:
                continue
            ci = smalln.bootstrap_diff_ci(a, b)
            dd = smalln.cohens_d(a, b)
            clear = smalln.ci_excludes_zero(ci)
            diff = ci[0]
            bucket["effects"].append({
                "outcome": col, "label": label, "unit": unit,
                "with_alcohol": round(statistics.fmean(a), 1),
                "sober": round(statistics.fmean(b), 1), "diff": round(diff, 1),
                "ci": [round(ci[1], 1), round(ci[2], 1)], "n": len(a), "n_sober": len(b),
                "cohens_d": None if dd is None else round(dd, 2), "size": smalln.d_word(dd),
                "clear": clear, "worse": clear and ((diff * good) < 0)})
        out["buckets"].append(bucket)
    out["headline"] = _headline(out)
    return out


def _headline(out: dict) -> Optional[str]:
    best = None
    for b in out["buckets"]:
        for e in b["effects"]:
            if e["worse"] and (best is None or abs(e["cohens_d"] or 0) > abs(best[1]["cohens_d"] or 0)):
                best = (b["bucket"], e)
    if not best:
        any_bucket = any(b["effects"] for b in out["buckets"])
        return ("No clear alcohol effect on your nights yet." if any_bucket
                else None)
    bucket, e = best
    word = "2+" if bucket == "two_plus" else "1"
    direction = "fewer" if e["diff"] < 0 else "more"
    return (f"{word} drink{'s' if word != '1' else ''} goes with {abs(e['diff']):.0f} "
            f"{e['unit']} {direction} {e['label']} ({e['size']} effect, n={e['n']}).")


def drink_estimate(conn, drinks: float = 1.0) -> Optional[dict]:
    """The evening pre-commitment line for ``drinks`` drinks, from the fitted deep-sleep (and
    readiness) effect. None when there is not enough data to say anything honest."""
    a = analyse(conn)
    name = "two_plus" if drinks >= 2 else "one"
    bucket = next((b for b in a["buckets"] if b["bucket"] == name), None)
    if not bucket:
        return None
    deep = next((e for e in bucket["effects"] if e["outcome"] == "deep_min" and e["worse"]), None)
    ready = next((e for e in bucket["effects"] if e["outcome"] == "recovery_score" and e["worse"]),
                 None)
    e = deep or ready
    if not e:
        return None
    label = "min of deep sleep" if e["outcome"] == "deep_min" else "readiness points"
    word = "2 drinks" if drinks >= 2 else "a drink"
    return {"drinks": drinks, "outcome": e["outcome"], "cost": abs(e["diff"]), "unit": e["unit"],
            "n": e["n"],
            "text": f"Heads up: {word} usually costs you about {abs(e['diff']):.0f} {label} "
                    f"(from {e['n']} of your nights)."}


def drinks_tonight(conn, now: datetime) -> dict:
    """Drinks logged for tonight as of local naive ``now``: ``{"drinks": standard drinks since
    noon (the evening :func:`drinks_by_night` files them under), "evening": those stamped from
    17:00 on, "last": the newest one's local time or None}``. Never raises."""
    out = {"drinks": 0.0, "evening": 0.0, "last": None}
    try:
        noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
        evening = now.replace(hour=EVENING_NUDGE_HOURS[0], minute=0, second=0, microsecond=0)
        rows = conn.execute(
            "SELECT ts, value FROM apple_health WHERE metric='alcoholic_beverages' AND ts >= ?",
            ((noon - timedelta(days=1)).date().isoformat(),)).fetchall()
    except Exception:
        return out
    for ts, v in rows:
        d = _parse(ts)
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if d is None or not (v > 0) or d < noon or d > now + timedelta(minutes=10):
            continue
        out["drinks"] += v
        if d >= evening:
            out["evening"] += v
        if out["last"] is None or d > out["last"]:
            out["last"] = d
    return out


def evening_nudge(conn, now: datetime, asked: Optional[str] = None) -> Optional[dict]:
    """The push for a drink logged this evening, or None: outside 17:00-23:00 local, or with no
    drink stamped this evening. Otherwise ``{"bucket": "one"|"two_plus", "drinks", "title",
    "body"}`` -- with ``body`` None when :func:`drink_estimate` has nothing honest to say for
    that many drinks (fewer than ``smalln.MIN_N`` nights in the bucket or among the sober
    nights, or no clear cost): then nothing is sent. ``asked`` = the bucket already looked up
    tonight with no answer, so the fit is not repeated every minute (a second drink moves to
    the next bucket and is looked up once more)."""
    if not (EVENING_NUDGE_HOURS[0] <= now.hour < EVENING_NUDGE_HOURS[1]):
        return None
    d = drinks_tonight(conn, now)
    if d["evening"] <= 0:
        return None
    dose = 2.0 if d["drinks"] >= 2 else 1.0
    bucket = "two_plus" if dose >= 2 else "one"
    if asked == bucket:
        return None
    try:
        est = drink_estimate(conn, dose)
    except Exception:
        est = None
    return {"bucket": bucket, "drinks": round(d["drinks"], 2),
            "title": "Tonight's drinks and your sleep" if dose >= 2
            else "Tonight's drink and your sleep",
            "body": (est or {}).get("text") or None}


__all__ = ["analyse", "drink_estimate", "drinks_by_night", "drinks_tonight", "evening_nudge"]
