"""Autopilot's nightly reward from the night-outcome score (``insight.outcomes``).

Autopilot (``learning.autopilot``) learns each phase's best temperature offset from a cost per
(phase, offset): awakenings per hour, weighted by how long each kept the sleeper up. This turns
the night's outcome score into that same unit, so the learner's model, priors and BOUNDS are
untouched (the ladder, one exploring phase a night, the half-degree colder step, the comfort
clamp and the cool edge all live in ``autopilot.plan`` and the controller, not here).

For a night Autopilot has just scored (``rows`` = its per-phase rows)::

    cost       = (100 - thermal night score) / 100           # insight.outcomes.THERMAL_WEIGHTS
    reference  = the median cost of your earlier usable nights (needs
                 ``autopilot_reference_nights``, default 5)
    ratio      = clamp(cost / reference, 0.5, 2.0)             # one night can at most halve
                                                               # or double its weight
    night's events = ratio x your usual awakening rate x hours
    per phase      = shared out by where the awakenings actually were, with a small
                     hours-proportional floor, so a poor night with no awakenings still counts

"Your usual awakening rate" is pooled from the OLD reward of the logged nights (never from the
rewritten rows), so the scale cannot drift.

Safety rules (the owner's):

1. the old reward is computed and logged beside the new one for every night
   (``insight_autopilot_reward``; ``comparison()`` reports both);
2. a night below the coverage threshold is not learned from: its sleep-outcome rows are removed.
   The one exception is a phase with a hand on the dial: the manual change stays as evidence
   (with a neutral outcome), because "I turned it warmer" does not depend on sensor coverage
   and dropping it would hide a cold complaint from a cold-sensitive sleeper;
3. nothing here widens a bound: only the ``awakenings`` number of existing rows changes;
4. when the score is unavailable (no outcome data, too few reference nights, the switch off)
   the old reward stands for that night;
5. one log line per night says which reward was used (printed once per decision; ``lines`` in
   the result).

``outcomes_for_autopilot`` (tunable, default on) is the off switch.
"""

from __future__ import annotations

import json
import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.insight import outcomes, tunables

RATIO_BOUNDS = (0.5, 2.0)
#: Share of the usual rate spread by hours (the rest follows where the awakenings were).
FLOOR_SHARE = 0.25
DEFAULT_RATE_PER_H = 0.5          # = autopilot.DEFAULT_RATE_PER_H, before 6 logged hours
MIN_RATE_HOURS = 6.0
REPORT_NIGHTS = 14

DDL = """
CREATE TABLE IF NOT EXISTS insight_autopilot_reward (
    night_date TEXT PRIMARY KEY,
    used TEXT NOT NULL,            -- outcome | awakenings | none
    reason TEXT,
    hours REAL,                    -- hours scored (all phases)
    old_events REAL,               -- the old reward: weighted awakenings (all phases)
    new_events REAL,               -- the reward written (NULL when the night is not learned)
    score REAL,                    -- thermal night score, 0-100 (NULL when unavailable)
    coverage REAL,
    detail TEXT,                   -- JSON: per-phase old / new, ratio, reference
    logged_at TEXT
);
"""


def ensure_schema(conn) -> None:
    conn.executescript(DDL)


def _usual_rate(conn, before: str) -> float:
    """Pooled OLD awakenings per hour over the logged nights before ``before``."""
    try:
        ev, hrs = conn.execute("SELECT SUM(old_events), SUM(hours) FROM insight_autopilot_reward "
                               "WHERE night_date < ? AND hours > 0", (before,)).fetchone()
    except Exception:
        return DEFAULT_RATE_PER_H
    if not hrs or hrs < MIN_RATE_HOURS:
        return DEFAULT_RATE_PER_H
    return max(0.1, float(ev or 0.0) / float(hrs))


def _night_and_reference(conn, night_date: str, min_nights: int):
    """(this night's thermal outcome, median thermal cost of the usable nights in the 60
    before it or None): one pass over the stores."""
    d = date.fromisoformat(night_date)
    tab = outcomes.table(conn, days=61, today=d + timedelta(days=1),
                         weights=outcomes.THERMAL_WEIGHTS)
    night = tab.get(night_date) or outcomes.night_outcomes(conn, night_date,
                                                           weights=outcomes.THERMAL_WEIGHTS)
    costs = [(100.0 - o["score"]) / 100.0 for k, o in tab.items()
             if k < night_date and o["usable"]]
    ref = max(0.05, statistics.median(costs)) if len(costs) >= min_nights else None
    return night, ref


def decide(conn, night_date: str, rows: List[tuple]) -> dict:
    """What tonight's rows become. ``rows`` are ``autopilot.score_night``'s tuples
    ``(night_date, phase, offset_f, context, hours, awakenings, manual_warmer, manual_cooler,
    ...)``. Pure with respect to ``autopilot_nights`` (``apply`` writes)."""
    phases = {r[1]: {"hours": float(r[4] or 0.0), "old": float(r[5] or 0.0),
                     "manual": int(r[6] or 0) + int(r[7] or 0)} for r in rows}
    hours = sum(p["hours"] for p in phases.values())
    old_total = sum(p["old"] for p in phases.values())
    out = {"night_date": night_date, "used": "awakenings", "reason": "", "hours": round(hours, 2),
           "old_events": round(old_total, 2), "new_events": round(old_total, 2), "score": None,
           "coverage": None, "phases": {k: {"old": v["old"], "new": v["old"]}
                                        for k, v in phases.items()},
           "drop": [], "ratio": None, "reference": None}
    if not phases or hours <= 0:
        out["reason"] = "nothing scored"
        return out
    if not tunables.get(conn, "outcomes_for_autopilot"):
        out["reason"] = "outcome reward switched off"
        return out
    try:
        o, ref = _night_and_reference(conn, night_date,
                                      int(tunables.get(conn, "autopilot_reference_nights")))
    except Exception as exc:
        out["reason"] = f"outcome score failed ({type(exc).__name__})"
        return out
    out["score"], out["coverage"] = o.get("score"), (o.get("coverage") or {}).get("score")
    if o.get("score") is None:
        out["reason"] = "no outcome score for this night"
        return out
    if not o.get("usable"):
        # not learned from: the sleep-outcome evidence goes; a hand on the dial stays
        rate = _usual_rate(conn, night_date)
        out["used"], out["new_events"] = "none", None
        out["reason"] = (f"coverage {out['coverage']:.2f} below "
                         f"{(o['coverage'] or {}).get('threshold')}: not learned from")
        for k, p in phases.items():
            if p["manual"]:
                out["phases"][k]["new"] = round(rate * p["hours"], 2)
            else:
                out["phases"][k]["new"] = None
                out["drop"].append(k)
        return out
    if ref is None:
        out["reason"] = "too few scored nights for a reference yet"
        return out
    cost = (100.0 - float(o["score"])) / 100.0
    ratio = min(RATIO_BOUNDS[1], max(RATIO_BOUNDS[0], cost / ref))
    rate = _usual_rate(conn, night_date)
    total = ratio * rate * hours
    eps = FLOOR_SHARE * rate
    denom = sum(p["old"] + eps * p["hours"] for p in phases.values())
    for k, p in phases.items():
        out["phases"][k]["new"] = round(total * (p["old"] + eps * p["hours"]) / denom, 2)
    out.update(used="outcome", ratio=round(ratio, 3), reference=round(ref, 3),
               new_events=round(sum(v["new"] for v in out["phases"].values()), 2),
               reason=f"night score {o['score']:.0f} (cost {cost:.2f} vs your usual {ref:.2f})")
    return out


def line(dec: dict) -> str:
    """The one log line for a night."""
    h = dec.get("hours") or 0.0
    old = (dec["old_events"] / h) if h else 0.0
    if dec["used"] == "outcome":
        new = (dec["new_events"] / h) if h else 0.0
        return (f"autopilot reward {dec['night_date']}: night-outcome score used "
                f"({dec['reason']}); {new:.2f}/h written, awakenings alone would be {old:.2f}/h")
    if dec["used"] == "none":
        return (f"autopilot reward {dec['night_date']}: night not learned from "
                f"({dec['reason']}); awakenings alone would be {old:.2f}/h")
    return (f"autopilot reward {dec['night_date']}: awakenings used ({dec['reason']}); "
            f"{old:.2f}/h")


def apply(conn, night_date: str, rows: List[tuple], log=True) -> dict:
    """Decide, write the reward into ``autopilot_nights``, log it beside the old one. Returns
    the decision with ``line`` (None when this exact decision was already logged). ``log``:
    True prints the line (the daemon's and the API's logs), a callable receives it, None /
    False stays silent."""
    ensure_schema(conn)
    dec = decide(conn, night_date, rows)
    for phase, v in dec["phases"].items():
        if phase in dec["drop"]:
            conn.execute("DELETE FROM autopilot_nights WHERE night_date = ? AND phase = ?",
                         (night_date, phase))
        elif v["new"] is not None and v["new"] != v["old"]:
            conn.execute("UPDATE autopilot_nights SET awakenings = ? WHERE night_date = ? AND "
                         "phase = ?", (float(v["new"]), night_date, phase))
    prev = conn.execute("SELECT used, old_events, new_events, score FROM insight_autopilot_reward "
                        "WHERE night_date = ?", (night_date,)).fetchone()
    same = bool(prev) and (prev[0], prev[1], prev[2], prev[3]) == (
        dec["used"], dec["old_events"], dec["new_events"], dec["score"])
    conn.execute(
        "INSERT INTO insight_autopilot_reward (night_date, used, reason, hours, old_events, "
        "new_events, score, coverage, detail, logged_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(night_date) DO UPDATE SET used=excluded.used, reason=excluded.reason, "
        "hours=excluded.hours, old_events=excluded.old_events, new_events=excluded.new_events, "
        "score=excluded.score, coverage=excluded.coverage, detail=excluded.detail, "
        "logged_at=excluded.logged_at",
        (night_date, dec["used"], dec["reason"], dec["hours"], dec["old_events"],
         dec["new_events"], dec["score"], dec["coverage"],
         json.dumps({"phases": dec["phases"], "ratio": dec["ratio"],
                     "reference": dec["reference"], "dropped": dec["drop"]}),
         datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    dec["line"] = None if same else line(dec)
    if dec["line"] and log:
        try:
            (print if log is True else log)(dec["line"])
        except Exception:
            pass
    return dec


def comparison(conn, nights: int = REPORT_NIGHTS) -> dict:
    """Both rewards side by side for the last ``nights`` logged nights (private)."""
    try:
        ensure_schema(conn)
        rows = conn.execute(
            "SELECT night_date, used, reason, hours, old_events, new_events, score, coverage "
            "FROM insight_autopilot_reward ORDER BY night_date DESC LIMIT ?",
            (int(nights),)).fetchall()
    except Exception:
        rows = []
    out = []
    for nd, used, reason, hrs, old, new, score, cov in rows:
        h = float(hrs or 0.0)
        out.append({"night": nd, "used": used, "reason": reason,
                    "old_per_h": round(old / h, 2) if h and old is not None else None,
                    "new_per_h": round(new / h, 2) if h and new is not None else None,
                    "night_score": score, "coverage": cov})
    by: Dict[str, int] = {}
    for r in out:
        by[r["used"]] = by.get(r["used"], 0) + 1
    pairs = [(r["old_per_h"], r["new_per_h"]) for r in out
             if r["used"] == "outcome" and r["old_per_h"] is not None]
    agree = None
    if len(pairs) >= 5:
        try:
            from sleepctl.learning import smalln
            agree = smalln.spearman([a for a, _ in pairs], [b for _, b in pairs])
            agree = None if agree is None else round(agree, 2)
        except Exception:
            agree = None
    return {"enabled": bool(tunables.get(conn, "outcomes_for_autopilot")), "nights": out,
            "by_reward": by, "rank_agreement": agree,
            "note": "old = awakenings weighted by time awake, per hour; new = the reward "
                    "written from the night-outcome score. Bounds are Autopilot's own."}


def snapshot(conn) -> dict:
    """PUBLIC: how many nights used which reward. No rates, scores or dates."""
    try:
        rows = conn.execute("SELECT used, COUNT(*) FROM insight_autopilot_reward GROUP BY used"
                            ).fetchall()
    except Exception:
        rows = []
    return {"nights_logged": sum(int(n) for _, n in rows),
            "by_reward": {str(u): int(n) for u, n in rows}}


__all__ = ["apply", "decide", "comparison", "snapshot", "line", "ensure_schema",
           "RATIO_BOUNDS"]
