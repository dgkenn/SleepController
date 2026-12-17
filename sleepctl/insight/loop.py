"""The closed loop: confirmed driver -> a 2-week experiment -> its result back into the gate.

1. **Propose** (``proposal``): the strongest confirmed driver (``learning.drivers`` finding:
   largest standardised effect) that can be tested and has not been tested yet, while no
   experiment is running. The feed offers it as a one-tap experiment: a curated template when
   one fits (``TEMPLATE_FOR``), else the generic ``change_<factor>`` template
   (``experiment_templates.generic_template``), judged on the night-outcome score. Temperature
   factors are never proposed: the bed's own learners own those, and nothing here may ask for a
   cooler bed.
2. **Bind** (``tick``): an experiment started from that proposal is tied to its factor
   (the generic template says so itself in ``variable = "factor:<f>"``; a curated one is
   matched by name against the open proposal).
3. **Conclude** (``tick``): a bound experiment that has run its two cycles is completed; any
   finished experiment not yet published is scored with the night-outcome score (its
   ``night_score`` contrast; the experiment's own metric when that is what it was judged on)
   and published to the feed. For a bound one the verdict goes back into
   ``insight.evidence``: an interval clear of zero is a CONFIRMED effect, two full cycles with
   an interval spanning zero is a REFUTED one ("no difference for you") -- which then silences
   that factor's nudges.

State lives in ``settings_kv`` (``insight_loop``). Read by ``insight.feed``. Advisory: an
experiment's habit arms are followed by the person; nothing here changes the bed.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.insight import evidence, tunables

KV = "insight_loop"
FACTOR_PREFIX = "factor:"
#: driver factor -> the curated template that already tests it
TEMPLATE_FOR = {"caffeine": "caffeine_cutoff", "caffeine_mg": "caffeine_cutoff",
                "caffeine_last_h": "caffeine_cutoff", "irregular_bedtime": "anchor_bedtime",
                "short_before": "earlier_bedtime"}
#: Never proposed (see the module docstring), and mood is an outcome more than a lever.
NOT_TESTABLE = {"room_temp_f", "bed_temp_f", "mood"}
RESULT_DAYS = 30                  # how long a result stays in the feed
RETEST_DAYS = 120                 # a tested factor is not proposed again for this long
MIN_CYCLES = 2
#: A night-score difference smaller than this (points of 100) is "no difference for you",
#: however tight its interval (two near-identical cycles make a very tight one).
MIN_EFFECT_POINTS = 2.0


def _state(conn) -> dict:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV,)).fetchone()
        d = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        d = {}
    d = d if isinstance(d, dict) else {}
    d.setdefault("bound", {})          # {exp_id: factor}
    d.setdefault("published", [])      # [exp_id]
    d.setdefault("results", [])        # [{exp_id, name, factor, verdict, sentence, when, ...}]
    return d


def _save(conn, st: dict) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                 "SET value = excluded.value", (KV, json.dumps(st)))
    conn.commit()


def template_for(factor: str) -> Optional[str]:
    from sleepctl import experiment_templates as et
    if factor in NOT_TESTABLE:
        return None
    if factor in TEMPLATE_FOR:
        return TEMPLATE_FOR[factor]
    return et.generic_key(factor) if factor in et.FACTOR_CHANGES else None


def _active(repo) -> List[dict]:
    from sleepctl.experiments import list_experiments
    try:
        return list_experiments(repo, status="active")
    except Exception:
        return []


# ------------------------------------------------------------------ 1. propose
def candidate(conn, today: Optional[date] = None, use_cache: bool = True,
              analysis: Optional[dict] = None) -> Optional[dict]:
    """The strongest confirmed, testable, not-yet-tested driver:
    ``{factor, label, template, finding}``."""
    today = today or datetime.now().date()
    if analysis is None:
        from sleepctl.learning import drivers
        analysis = drivers.analyse(conn, today=today, use_cache=use_cache)
    tested = evidence.overrides(conn)
    best: Dict[str, dict] = {}
    for f in analysis.get("findings") or []:
        fac = f.get("factor")
        if template_for(fac) is None:
            continue
        ov = tested.get(fac)
        if ov:
            try:
                if (today - date.fromisoformat(str(ov.get("when"))[:10])).days < RETEST_DAYS:
                    continue
            except ValueError:
                continue
        if fac not in best or abs(f.get("d") or 0) > abs(best[fac].get("d") or 0):
            best[fac] = f
    if not best:
        return None
    fac, f = max(best.items(), key=lambda kv: abs(kv[1].get("d") or 0))
    return {"factor": fac, "label": f.get("factor_label") or fac, "template": template_for(fac),
            "finding": f}


def proposal(repo, now: Optional[datetime] = None, use_cache: bool = True,
             analysis: Optional[dict] = None) -> Optional[dict]:
    """The experiment the feed should offer now, or None (a running experiment, the switch
    off, or nothing confirmed). Remembers the open proposal so a start can be bound to it."""
    now = now or datetime.now()
    conn = repo.conn
    if not tunables.get(conn, "loop_propose") or _active(repo):
        return None
    c = candidate(conn, now.date(), use_cache, analysis)
    if c is None:
        return None
    from sleepctl import experiment_templates as et
    spec = et.template(c["template"])
    days = int(tunables.get(conn, "loop_experiment_days"))
    out = {"factor": c["factor"], "label": c["label"], "template": c["template"],
           "name": spec["name"], "change": (spec.get("arm_b") or {}).get("label"),
           "days": days, "sentence": c["finding"].get("sentence"),
           "n": int((c["finding"].get("n_with") or 0) + (c["finding"].get("n_without") or 0))}
    st = _state(conn)
    if (st.get("open") or {}).get("factor") != c["factor"] \
            or (st.get("open") or {}).get("template") != c["template"]:
        st["open"] = {"factor": c["factor"], "template": c["template"], "name": spec["name"],
                      "proposed": now.date().isoformat()}
        _save(conn, st)
    return out


# ------------------------------------------------------------------ 2 + 3. bind, conclude
def _factor_of(exp: dict, st: dict) -> Optional[str]:
    var = str(exp.get("variable") or "")
    if var.startswith(FACTOR_PREFIX):
        return var[len(FACTOR_PREFIX):]
    return st["bound"].get(str(exp.get("id")))


def _needed_nights(exp: dict) -> int:
    period = int(exp.get("min_nights_per_arm") or 3)
    washout = int(exp.get("washout_nights") or 0)
    return MIN_CYCLES * (2 * period + 2 * washout)


def _verdict(exp: dict, res: dict) -> dict:
    """An experiment's result on the night-outcome score, in plain words."""
    a_label = (exp.get("arm_a") or {}).get("label") or "control"
    b_label = (exp.get("arm_b") or {}).get("label") or "treatment"
    if res.get("metric") == "night_score":
        block = {"diff": res.get("diff"), "ci": res.get("ci"), "n_cycles": res.get("n_cycles") or 0,
                 "n": (res.get("control") or {}).get("n", 0) + (res.get("treatment") or {}).get("n", 0)}
        scored_by = "night_score"
    elif res.get("night_score"):
        ns = res["night_score"]
        block = {"diff": ns.get("diff"), "ci": ns.get("ci"), "n_cycles": ns.get("n_cycles") or 0,
                 "n": (ns.get("control") or {}).get("n", 0) + (ns.get("treatment") or {}).get("n", 0)}
        scored_by = "night_score"
    else:
        block, scored_by = None, res.get("metric")
    name = exp.get("name") or "your experiment"
    if block is None or block["diff"] is None:
        # no usable night score: fall back to the experiment's own metric and verdict
        ci, n_cycles = res.get("ci"), int(res.get("n_cycles") or 0)
        decided = bool(ci and (ci[0] > 0 or ci[1] < 0))
        status = None
        if n_cycles >= MIN_CYCLES:
            status = evidence.CONFIRMED if decided else evidence.REFUTED
        sent = (f"{name}: " + (res.get("recommendation") or "it ended without enough nights."))
        return {"status": status, "effect": res.get("diff"), "ci": ci,
                "n": (res.get("control") or {}).get("n", 0) + (res.get("treatment") or {}).get("n", 0),
                "n_cycles": n_cycles, "scored_by": scored_by, "sentence": sent,
                "outcome": res.get("metric")}
    diff, ci, n_cycles = block["diff"], block["ci"], int(block["n_cycles"])
    decided = bool(ci and (ci[0] > 0 or ci[1] < 0)) and abs(diff) >= MIN_EFFECT_POINTS
    if n_cycles < MIN_CYCLES:
        status = None
        sent = (f"{name} ended early ({n_cycles} of {MIN_CYCLES} cycles): not enough nights to "
                "say either way.")
    elif decided:
        status = evidence.CONFIRMED
        better, worse = (b_label, a_label) if diff > 0 else (a_label, b_label)
        sent = (f"{name}: nights with \"{better}\" scored {abs(diff):.0f} points higher than "
                f"\"{worse}\" (95% CI {ci[0]:+.0f} to {ci[1]:+.0f}; {n_cycles} cycles, "
                f"n={block['n']} nights).")
    else:
        status = evidence.REFUTED
        sent = (f"{name}: no difference for you. \"{b_label}\" vs \"{a_label}\" moved your "
                f"night score by {diff:+.0f} points (95% CI {ci[0]:+.0f} to {ci[1]:+.0f}; "
                f"{n_cycles} cycles, n={block['n']} nights).")
    return {"status": status, "effect": diff, "ci": ci, "n": int(block["n"]),
            "n_cycles": n_cycles, "scored_by": scored_by, "sentence": sent,
            "outcome": "night_score"}


def tick(repo, now: Optional[datetime] = None) -> List[dict]:
    """Bind, conclude and publish. Returns what happened (``[{"event", ...}]``). Cheap when
    nothing changed; safe to call from the API's background loop and from a feed build."""
    from sleepctl import experiments as ex
    now = now or datetime.now()
    conn = repo.conn
    st = _state(conn)
    events: List[dict] = []
    dirty = False
    try:
        exps = ex.list_experiments(repo)
    except Exception:
        return events
    # 2. bind a newly started experiment to the open proposal
    op = st.get("open")
    for exp in exps:
        if exp.get("status") != "active":
            continue
        key = str(exp["id"])
        fac = _factor_of(exp, st)
        if fac is None and op and exp.get("name") == op.get("name") \
                and str(exp.get("created") or "")[:10] >= str(op.get("proposed") or ""):
            st["bound"][key] = fac = op["factor"]
            events.append({"event": "bound", "exp_id": exp["id"], "factor": fac})
            dirty = True
        if fac is not None and op and op.get("factor") == fac:
            st.pop("open", None)
            dirty = True
        # 3a. a bound experiment that has run its cycles and whose last night is in: complete
        if fac is not None:
            nights = sorted((exp.get("assignments") or {}).keys())
            if len(nights) >= _needed_nights(exp) and nights[-1] < \
                    (now - timedelta(hours=36)).date().isoformat():
                ex.stop_experiment(repo, exp["id"], complete=True)
                events.append({"event": "completed", "exp_id": exp["id"], "factor": fac})
    if events:
        exps = ex.list_experiments(repo)
    # 3b. publish every finished experiment once
    for exp in exps:
        if exp.get("status") not in ("complete", "stopped") or exp["id"] in st["published"]:
            continue
        res = exp.get("result")
        if not isinstance(res, dict):
            continue
        st["published"].append(exp["id"])
        dirty = True
        if exp.get("status") == "stopped" and not int(res.get("n_cycles") or 0):
            continue                      # stopped before any cycle finished: nothing to say
        v = _verdict(exp, res)
        fac = _factor_of(exp, st)
        rec = {"exp_id": exp["id"], "name": exp.get("name"), "factor": fac,
               "verdict": v["status"], "sentence": v["sentence"], "effect": v["effect"],
               "ci": v["ci"], "n": v["n"], "n_cycles": v["n_cycles"],
               "scored_by": v["scored_by"], "when": now.date().isoformat()}
        st["results"].append(rec)
        events.append({"event": "published", **rec})
        if fac is not None and v["status"] in (evidence.CONFIRMED, evidence.REFUTED):
            evidence.record_experiment(conn, fac, status=v["status"], effect=v["effect"],
                                       ci=v["ci"], n=v["n"], sentence=v["sentence"],
                                       exp_id=exp["id"], outcome=v["outcome"],
                                       when=now.date().isoformat())
            events.append({"event": "evidence", "factor": fac, "status": v["status"]})
    st["published"] = st["published"][-200:]
    st["results"] = st["results"][-50:]
    if dirty:
        _save(conn, st)
    return events


def results(conn, today: Optional[date] = None, days: int = RESULT_DAYS) -> List[dict]:
    """Published experiment results still worth showing (newest first)."""
    today = today or datetime.now().date()
    lo = (today - timedelta(days=days)).isoformat()
    return [r for r in reversed(_state(conn)["results"]) if str(r.get("when") or "") >= lo]


def running(repo) -> Optional[dict]:
    """The active experiment, briefly: ``{exp_id, name, nights, needed, factor}``."""
    act = _active(repo)
    if not act:
        return None
    exp = act[0]
    return {"exp_id": exp["id"], "name": exp.get("name"),
            "nights": len(exp.get("assignments") or {}), "needed": _needed_nights(exp),
            "factor": _factor_of(exp, _state(repo.conn))}


def snapshot(conn) -> dict:
    """PUBLIC: counts only."""
    st = _state(conn)
    by: Dict[str, int] = {}
    for r in st["results"]:
        k = str(r.get("verdict") or "inconclusive")
        by[k] = by.get(k, 0) + 1
    return {"results": len(st["results"]), "by_verdict": by, "bound": len(st["bound"]),
            "proposal_open": bool(st.get("open"))}


__all__ = ["proposal", "candidate", "tick", "results", "running", "snapshot", "template_for",
           "TEMPLATE_FOR", "NOT_TESTABLE"]
