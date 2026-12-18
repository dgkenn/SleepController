"""The week in sleep, and the one change most likely to help next week.

Sunday evening the box compares the last 7 nights with the 4 weeks before (time asleep, time
awake, awakenings, how rested you felt), says which of your known disruptors showed up this
week (learning.disruptors: only factors the analysis links to worse nights), and suggests ONE
thing to change -- as a ready-made two-week experiment (sleepctl.experiment_templates) when one
fits, so a tap in the app tests it properly instead of guessing.

Advice is ordered by how strong the evidence is for YOU: a disruptor that both happened this
week and is linked to worse nights in your own data comes first; then a plain change in the
week (less sleep -> an earlier bedtime; more time awake -> a cooler middle of the night).
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

#: disruptor factor -> (what to do, experiment template or None)
ADVICE: Dict[str, tuple] = {
    "caffeine": ("Stop caffeine by 1 pm for two weeks and see what it does to your nights.",
                 "caffeine_cutoff"),
    "late_onset": ("Keep the same bedtime every night, weekends included.", "anchor_bedtime"),
    "short_before": ("Protect a full night after a short one: in bed 30 minutes earlier.",
                     "earlier_bedtime"),
    "warm_room": ("Try a cooler middle of the night.", "cooler_middle"),
    "low_daylight": ("Get 15 minutes outside before noon; the app nudges you on days you haven't.",
                     None),
    "stuffy_room": ("Open a window a crack or run a fan at night: your bedroom air gets stale.",
                    None),
    "alcohol": ("Skip alcohol within 3 hours of bed this week.", None),
    "late_meal": ("Finish dinner by 8 pm.", None),
    "late_workout": ("Move hard workouts before 7 pm when you can.", None),
    "noisy": ("Try earplugs or white noise; sudden sounds are waking you.", None),
    "humid_room": ("Run a dehumidifier or AC: the bedroom is humid.", None),
    "dry_room": ("Run a humidifier: the bedroom is dry.", None),
    "late_night_work": ("Stop work an hour before bed.", "earlier_winddown"),
    "snoring": ("Your snoring is linked to worse nights; see the airway report.", None),
}

METRICS = {          # row key -> (label, unit, +1 if higher is better, rounding)
    "tst": ("asleep", "h", +1, 1),
    "waso_min": ("awake in the night", "min", -1, 0),
    "wake_events": ("awakenings", "", -1, 1),
    "rested": ("rested", "/10", +1, 1),
}


def _mean(rows: List[dict], key: str) -> Optional[float]:
    v = [float(r[key]) for r in rows if r.get(key) is not None]
    return statistics.fmean(v) if v else None


def _short(label: str) -> str:
    import re
    return re.sub(r"\s*\(.*?\)", "", str(label)).strip()


def _learned(conn, today: date) -> List[dict]:
    """What the evidence gate holds as confirmed or refuted. The gate keeps no history of when
    a verdict changed, except for experiment results (dated): those within the last 7 days
    come first; the rest are the current verdicts."""
    try:
        from sleepctl.insight import evidence
        ov = evidence.overrides(conn)
        cut = (today - timedelta(days=7)).isoformat()
        out = []
        for v in evidence.all_factors(conn, today=today):
            if v.get("status") not in (evidence.CONFIRMED, evidence.REFUTED):
                continue
            n = int(v.get("n") or 0)
            label = _short(v.get("label") or v["factor"])
            word = ("confirmed" if v["status"] == evidence.CONFIRMED else "no effect for you")
            text = f"{label}: {word}" + (f" ({n} nights)" if n else "")
            fresh = str((ov.get(v["factor"]) or {}).get("when") or "") >= cut
            out.append((not fresh, n * -1, {"text": text, "factor": v["factor"],
                                            "status": v["status"]}))
        out.sort(key=lambda t: t[:2])
        return [t[2] for t in out][:5]
    except Exception:
        return []


_PHASE_WORDS = {"early": "the first part of the night", "middle": "the middle of the night",
                "late": "the last part of the night"}


def _bed_changed(conn, today: date) -> List[str]:
    """Autopilot's changes: each phase's mean offset over the last 7 nights against the 7
    before (its own log, ``autopilot_nights``), 0.25°F or more."""
    try:
        lo = (today - timedelta(days=14)).isoformat()
        mid = (today - timedelta(days=7)).isoformat()
        rows = conn.execute("SELECT night_date, phase, offset_f FROM autopilot_nights "
                            "WHERE night_date >= ? AND night_date < ?",
                            (lo, today.isoformat())).fetchall()
    except Exception:
        return []
    out = []
    for ph, words in _PHASE_WORDS.items():
        new = [float(r[2]) for r in rows if r[1] == ph and str(r[0]) >= mid]
        old = [float(r[2]) for r in rows if r[1] == ph and str(r[0]) < mid]
        if not new or not old:
            continue
        diff = statistics.fmean(new) - statistics.fmean(old)
        if abs(diff) >= 0.25:
            out.append(f"Autopilot moved {words} {abs(diff):.1f}°F "
                       f"{'warmer' if diff > 0 else 'cooler'}")
    return out


def _unknowns(conn, today: date, limit: int = 3) -> List[dict]:
    """The factors the box cannot judge yet, closest to ``smalln.MIN_N`` first."""
    try:
        from sleepctl.learning import drivers, smalln
        res = drivers.analyse(conn, today=today)
        out = []
        for e in res.get("not_enough") or []:
            a, b = int(e.get("n_with") or 0), int(e.get("n_without") or 0)
            if a + b == 0:
                continue                      # nothing recorded at all: not "close"
            dose = (drivers.FACTORS.get(e["factor"]) or ("", "binary"))[1] == "dose"
            if a <= b:
                need, side = smalln.MIN_N - a, ("above your usual" if dose else "with one")
            else:
                need, side = smalln.MIN_N - b, ("at or below your usual" if dose
                                                else "without one")
            out.append((need, {"factor": e["factor"], "label": _short(e.get("label") or ""),
                               "needs": f"{need} more night{'s' if need != 1 else ''} {side}"}))
        out.sort(key=lambda t: t[0])
        return [t[1] for t in out][:limit]
    except Exception:
        return []


def _proposal(conn, today: date, sug: Optional[dict], disruptors_: List[dict],
              active_experiment: Optional[str]) -> Optional[dict]:
    """The suggestion as an Action (``sleepctl.hub.actions``), unless declined or running."""
    try:
        from sleepctl.hub import actions
        if not sug or (active_experiment and not sug.get("template")):
            return None
        cands: List[dict] = []
        fac = sug.get("factor")
        if fac:
            cands += actions.for_factor(conn, fac, today, detail=sug.get("text") or "",
                                        experiment_running=bool(active_experiment))
        if sug.get("template"):
            a = actions.for_template(sug["template"], sug.get("text") or "", fac)
            if a:
                cands.append(a)
        return actions.choose(conn, cands, today)
    except Exception:
        return None


def build(conn, today: Optional[date] = None, active_experiment: Optional[str] = None) -> dict:
    """``{"week": {...}, "before": {...}, "changes": [str], "disruptors": [...],
    "suggestion": {"text", "template"}, "headline": str, "nights": int}``."""
    from sleepctl.learning import disruptors
    today = today or datetime.now().date()
    rows = disruptors._rows(conn)
    wk_lo = (today - timedelta(days=7)).isoformat()
    base_lo = (today - timedelta(days=35)).isoformat()
    week = [r for r in rows if wk_lo <= r["date"] < today.isoformat()]
    base = [r for r in rows if base_lo <= r["date"] < wk_lo]
    out: dict = {"nights": len(week), "week": {}, "before": {}, "changes": [],
                 "disruptors": [], "suggestion": None,
                 # the hub's additions (docs/HUB.md part 7)
                 "learned": [], "bed_changed": [], "unknowns": [], "proposal": None}
    if not week:
        out["headline"] = "No nights recorded this week."
        return out
    changes = []
    for key, (label, unit, good, nd) in METRICS.items():
        a, b = _mean(week, key), _mean(base, key)
        if key == "tst":
            a = None if a is None else a / 60.0
            b = None if b is None else b / 60.0
        out["week"][key] = None if a is None else round(a, nd)
        out["before"][key] = None if b is None else round(b, nd)
        if a is None or b is None:
            continue
        diff = a - b
        # a change worth saying: 20 min asleep, 10 min awake, 1 awakening, 1 point rested
        big = {"tst": 1 / 3, "waso_min": 10, "wake_events": 1, "rested": 1}[key]
        if abs(diff) >= big:
            better = diff * good > 0
            amount = (f"{abs(diff) * 60:.0f} min" if key == "tst"
                      else f"{abs(diff):.{nd}f}{unit}".replace(".0/", "/"))
            changes.append({"key": key, "better": better,
                            "text": f"{'more' if diff > 0 else 'less'} {label} ({amount})"
                            if key != "rested" else
                            f"{'more' if diff > 0 else 'less'} rested ({amount})"})
    out["changes"] = [c["text"] for c in changes]

    # known disruptors that showed up this week
    try:
        found = {f["factor"]: f for f in disruptors.analyse(conn).get("factors", [])}
    except Exception:
        found = {}
    for fac, f in found.items():
        worse = [e for e in f.get("effects", []) if e.get("worse") and e.get("verdict") != "no clear link"]
        if not worse:
            continue
        n = sum(1 for r in week if r.get(fac) in (1, True))
        if n:
            best = min(worse, key=lambda e: e["p"])
            out["disruptors"].append({"factor": fac, "label": f["label"], "nights": n,
                                      "p": best["p"], "effect": f.get("headline")})
    out["disruptors"].sort(key=lambda d: (d["p"], -d["nights"]))

    # one suggestion
    sug = None
    if active_experiment:
        sug = {"text": f"Keep going with your experiment ({active_experiment}); the answer "
                       f"comes when both arms have enough nights.", "template": None}
    for d in out["disruptors"]:
        if sug:
            break
        if d["factor"] in ADVICE:
            text, tpl = ADVICE[d["factor"]]
            sug = {"text": f"{d['label']} on {d['nights']} night{'s' if d['nights'] > 1 else ''} "
                           f"this week, and it goes with worse nights for you. {text}",
                   "template": tpl, "factor": d["factor"]}
    if not sug:
        worse = {c["key"] for c in changes if not c["better"]}
        if "tst" in worse:
            sug = {"text": "You slept less than usual this week. Try going to bed 30 minutes "
                           "earlier.", "template": "earlier_bedtime"}
        elif "waso_min" in worse or "wake_events" in worse:
            sug = {"text": "You were awake more in the night than usual. Try a cooler middle "
                           "of the night.", "template": "cooler_middle"}
    if not sug:
        sug = {"text": "A steady week. Keep your bedtime the same, weekends included.",
               "template": None}
    out["suggestion"] = sug

    # The same week through the data center's ONE definition of a good night
    # (sleepctl.insight.outcomes): the night score this week vs the 4 weeks before, the best
    # and the worst night. Additive; the figures above are unchanged.
    out["night_score"] = None
    try:
        from sleepctl.insight import outcomes, tunables
        if tunables.get(conn, "outcomes_for_reports"):
            out["night_score"] = outcomes.period_compare(conn, today, 7, 28)
    except Exception:
        out["night_score"] = None
    if sug.get("factor"):
        d0 = next((d for d in out["disruptors"] if d["factor"] == sug["factor"]), None)
        if d0:
            sug["why"] = d0.get("effect") or (f"{d0['label']} goes with worse nights in your "
                                              f"own data (p={d0['p']}).")
    sug.setdefault("why", "The last 7 nights against the 4 weeks before.")

    # The hub's part 7: what the box learned, what Autopilot changed, what it still cannot tell,
    # and ONE proposed change (an Action the app accepts or declines). Each part fails alone.
    out["learned"] = _learned(conn, today)
    out["bed_changed"] = _bed_changed(conn, today)
    out["unknowns"] = _unknowns(conn, today)
    out["proposal"] = _proposal(conn, today, sug, out["disruptors"], active_experiment)

    tst = out["week"].get("tst")
    parts = []
    if tst is not None:
        parts.append(f"{tst:.1f} h asleep on average over {len(week)} nights")
    if out["changes"]:
        parts.append("vs the month before: " + ", ".join(out["changes"]))
    out["headline"] = ("; ".join(parts) + ".") if parts else f"{len(week)} nights this week."
    return out


__all__ = ["build", "ADVICE"]
