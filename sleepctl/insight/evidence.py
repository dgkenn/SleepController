"""The evidence gate: does this factor have a confirmed personal effect?

``confirmed(conn, factor, outcome=None)`` answers from the drivers analysis
(``learning.drivers.analyse``, cached there for 15 minutes) and from finished closed-loop
experiments (``insight.loop``; an experiment's verdict outranks an association)::

    {"confirmed": bool, "status": "confirmed" | "refuted" | "unknown",
     "effect": float | None, "ci": [lo, hi] | None, "n": int, "reason": str,
     "factor", "outcome", "unit", "worse": bool | None, "source": "drivers" | "experiment"}

* **confirmed** -- a finding of the drivers analysis for this factor (q < 0.05 across every
  comparison, bootstrap CI excluding zero, |d| >= 0.3, permutation test agreeing), or an
  experiment that concluded with an interval clear of zero. ``reason`` is the finding sentence.
* **refuted** ("no effect for you") -- the factor was judged with at least
  ``evidence_min_nights`` nights on each side and every judged outcome came back with an
  interval spanning zero and a standardised size under ``evidence_null_d``; or an experiment
  ran its cycles and found no difference.
* **unknown** ("still learning") -- too few nights on one side, or a possible effect that is
  not yet clear.

``gate(conn, kind, now)`` is what a nudge asks before it is sent: a behavioural nudge about a
factor goes out only when the factor is confirmed, or -- while it is still unknown -- as a
gentle default at most once every ``gentle_default_every_days`` days. Never when the data says
"no effect for you". Safety and logistics nudges (``EXEMPT``) always pass. Every decision
carries ``why`` (the finding sentence or "still learning"), and decisions are counted once per
kind per day for the public snapshot (counts only).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.insight import tunables

CONFIRMED, REFUTED, UNKNOWN = "confirmed", "refuted", "unknown"
KV_OVERRIDES = "insight_evidence_overrides"     # {factor: verdict from an experiment}
KV_GATE = "insight_gate_state"                  # {"gentle": {kind: iso}, "decisions": {...}}
STILL_LEARNING = "Still learning what this does for you."

#: nudge kind -> the drivers factors it is about (any confirmed one lets it through; every
#: one refuted stops it).
NUDGE_FACTORS: Dict[str, tuple] = {
    "daylight": ("daylight_min",),
    "alcohol": ("alcohol",),
    "caffeine": ("caffeine", "caffeine_mg", "caffeine_last_h"),
    "meal": ("late_meal",),
    "movement": ("workout_min",),
    "late_workout": ("late_workout",),
    "bedtime": ("irregular_bedtime",),
    "screen": ("screen_min",),
}
#: Never gated: safety and logistics.
EXEMPT = ("air", "alarm", "illness", "bed", "bed_alert", "nap", "shower", "weekly", "monthly",
          "report", "wake", "window", "co2")
#: weekly-review / disruptor factor names -> the drivers factor that judges them
ALIASES = {"late_onset": "irregular_bedtime", "low_daylight": "daylight_min",
           "warm_room": "room_temp_f"}


def _kv(conn, key: str, default):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        v = json.loads(row[0]) if row and row[0] else default
        return v if isinstance(v, type(default)) else default
    except Exception:
        return default


def _kv_put(conn, key: str, value) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                 "SET value = excluded.value", (key, json.dumps(value)))
    conn.commit()


# ------------------------------------------------------------------ experiment verdicts
def overrides(conn) -> Dict[str, dict]:
    return _kv(conn, KV_OVERRIDES, {})


def record_experiment(conn, factor: str, *, status: str, effect: Optional[float],
                      ci: Optional[list], n: int, sentence: str, exp_id=None,
                      outcome: str = "night_score", when: Optional[str] = None) -> dict:
    """Feed an experiment's result back as a confirmed / refuted effect for ``factor``."""
    if status not in (CONFIRMED, REFUTED):
        raise ValueError("status must be confirmed or refuted")
    cur = overrides(conn)
    cur[str(factor)] = {"status": status, "effect": effect, "ci": ci, "n": int(n or 0),
                        "sentence": sentence, "exp_id": exp_id, "outcome": outcome,
                        "when": when or datetime.now().date().isoformat()}
    _kv_put(conn, KV_OVERRIDES, cur)
    return cur[str(factor)]


# ------------------------------------------------------------------ the verdict
def _analysis(conn, today: Optional[date], use_cache: bool) -> dict:
    from sleepctl.learning import drivers
    return drivers.analyse(conn, today=today, use_cache=use_cache)


def _blank(factor: str, outcome: Optional[str], reason: str, status: str = UNKNOWN, **kw) -> dict:
    return {"confirmed": status == CONFIRMED, "status": status, "effect": None, "ci": None,
            "n": 0, "reason": reason, "factor": factor, "outcome": outcome, "unit": None,
            "worse": None, "source": "drivers", **kw}


def confirmed(conn, factor: str, outcome: Optional[str] = None, *, today: Optional[date] = None,
              use_cache: bool = True, analysis: Optional[dict] = None) -> dict:
    """The verdict for one factor (see the module docstring). Never raises."""
    factor = ALIASES.get(str(factor), str(factor))
    ov = overrides(conn).get(factor)
    if ov and (outcome is None or outcome == ov.get("outcome")):
        return {"confirmed": ov["status"] == CONFIRMED, "status": ov["status"],
                "effect": ov.get("effect"), "ci": ov.get("ci"), "n": int(ov.get("n") or 0),
                "reason": ov.get("sentence") or "", "factor": factor,
                "outcome": ov.get("outcome"), "unit": None, "worse": None,
                "source": "experiment", "exp_id": ov.get("exp_id")}
    try:
        res = analysis if analysis is not None else _analysis(conn, today, use_cache)
    except Exception:
        return _blank(factor, outcome, STILL_LEARNING)
    finds = [f for f in res.get("findings") or [] if f.get("factor") == factor
             and (outcome is None or f.get("outcome") == outcome)]
    if finds:
        f = min(finds, key=lambda x: (x.get("q") if x.get("q") is not None else 1.0,
                                      -abs(x.get("d") or 0.0)))
        return {"confirmed": True, "status": CONFIRMED, "effect": f.get("effect"),
                "ci": f.get("ci"), "n": int((f.get("n_with") or 0) + (f.get("n_without") or 0)),
                "reason": f.get("sentence") or "", "factor": factor,
                "outcome": f.get("outcome"), "unit": f.get("unit"), "worse": f.get("worse"),
                "d": f.get("d"), "source": "drivers"}
    entry = next((e for e in res.get("matrix") or [] if e.get("factor") == factor), None)
    if entry is None:
        return _blank(factor, outcome, STILL_LEARNING)
    n_with, n_without = int(entry.get("n_with") or 0), int(entry.get("n_without") or 0)
    if entry.get("status") != "ok":
        return _blank(factor, outcome, f"Still learning (n={n_with} vs {n_without} nights; "
                                       f"needs {res.get('min_n', 5)} each side).",
                      n=n_with + n_without)
    cells = [c for c in entry.get("cells") or [] if c.get("p") is not None
             and (outcome is None or c.get("outcome") == outcome)]
    min_nights = int(tunables.get(conn, "evidence_min_nights"))
    null_d = float(tunables.get(conn, "evidence_null_d"))
    if not cells:
        return _blank(factor, outcome, f"Still learning (n={n_with} vs {n_without} nights).",
                      n=n_with + n_without)
    powered = [c for c in cells if min(c.get("n_with") or 0, c.get("n_without") or 0) >= min_nights]
    null = [c for c in powered if c.get("ci") and c["ci"][0] <= 0 <= c["ci"][1]
            and abs(c.get("d") or 0.0) < null_d]
    if powered and len(null) == len(cells) and outcome is None:
        # The drivers outcomes leave out time awake, efficiency and how rested you felt; the
        # night-outcome score carries them. "No effect" also needs that score to agree.
        sc = score_contrast(conn, factor, today=today, use_cache=use_cache)
        if sc is not None and not (sc["ci"][0] <= 0 <= sc["ci"][1]
                                   and abs(sc.get("d") or 0.0) < null_d):
            return _blank(factor, outcome,
                          f"Still learning: your night score differs by {sc['diff']:+.0f} "
                          f"points with it (n={sc['n_with']} vs {sc['n_without']}), not yet a "
                          f"confirmed effect.", n=n_with + n_without, night_score=sc)
    if powered and len(null) == len(cells):
        big = max(cells, key=lambda c: abs(c.get("d") or 0.0))
        return _blank(factor, outcome,
                      f"No effect for you so far: nights with and without it look the same "
                      f"(n={n_with} vs {n_without}).", status=REFUTED, n=n_with + n_without,
                      effect=big.get("effect"), ci=big.get("ci"), outcome_checked=len(cells))
    return _blank(factor, outcome, f"Still learning: no clear link yet (n={n_with} vs "
                                   f"{n_without} nights).", n=n_with + n_without)


_contrast_cache: dict = {}


def score_contrast(conn, factor: str, *, today: Optional[date] = None,
                   use_cache: bool = True) -> Optional[dict]:
    """Nights with vs without ``factor`` on the night-outcome score (usable nights only):
    ``{"diff", "ci": [lo, hi], "d", "n_with", "n_without"}``, or None with fewer than
    ``smalln.MIN_N`` scored nights on a side."""
    from sleepctl.insight import outcomes
    from sleepctl.learning import drivers, smalln
    today = today or datetime.now().date()
    if factor not in drivers.FACTORS:
        return None
    key = None
    if use_cache:
        key = (drivers._signature(conn, today), factor)
        if key in _contrast_cache:
            return _contrast_cache[key]
    rows = drivers.frame(conn, today=today)
    if not rows:
        return None
    _, side = drivers._split(rows, factor, drivers.FACTORS[factor][1])
    first = date.fromisoformat(min(r["date"] for r in rows))
    tab = outcomes.table(conn, days=min(400, (today - first).days + 1), today=today)
    a = [tab[r["date"]]["score"] for r in rows if side(r) is True
         and r["date"] in tab and tab[r["date"]]["usable"]]
    b = [tab[r["date"]]["score"] for r in rows if side(r) is False
         and r["date"] in tab and tab[r["date"]]["usable"]]
    out = None
    if len(a) >= smalln.MIN_N and len(b) >= smalln.MIN_N:
        diff, lo, hi = smalln.bootstrap_diff_ci(a, b, iters=500)
        d = smalln.cohens_d(a, b)
        out = {"diff": round(diff, 1), "ci": [round(lo, 1), round(hi, 1)],
               "d": None if d is None else round(d, 2), "n_with": len(a), "n_without": len(b)}
    if key is not None:
        _contrast_cache.clear()
        _contrast_cache[key] = out
    return out


def all_factors(conn, *, today: Optional[date] = None, use_cache: bool = True) -> List[dict]:
    """Every drivers factor's verdict (one analysis)."""
    from sleepctl.learning import drivers
    try:
        res = _analysis(conn, today, use_cache)
    except Exception:
        res = {}
    out = []
    for f, (label, _, _) in drivers.FACTORS.items():
        v = confirmed(conn, f, today=today, analysis=res)
        v["label"] = label
        out.append(v)
    return out


# ------------------------------------------------------------------ the nudge gate
def _note(conn, state: dict, kind: str, decision: str, now: datetime) -> None:
    dec = state.setdefault("decisions", {})
    key = f"{kind}:{now.date().isoformat()}"
    if dec.get(key) == decision:
        return
    dec[key] = decision
    cut = (now.date() - timedelta(days=60)).isoformat()
    for k in [k for k in dec if k.rsplit(":", 1)[-1] < cut]:
        dec.pop(k, None)
    try:
        _kv_put(conn, KV_GATE, state)
    except Exception:
        pass


def gate(conn, kind: str, now: Optional[datetime] = None, *, factors: Optional[tuple] = None,
         record: bool = True, use_cache: bool = True) -> dict:
    """Should the ``kind`` nudge go out now? ``{"allowed", "decision", "status", "why",
    "gentle", "factor", "evidence": {"n", "sentence"} | None, "next_gentle": iso | None}``.

    ``decision``: ``exempt`` | ``confirmed`` | ``gentle`` | ``refuted`` | ``rate_limited`` |
    ``off`` (the gate is switched off: everything passes). A ``gentle`` pass is only recorded as
    sent by ``sent(conn, kind, now)``."""
    now = now or datetime.now()
    kind = str(kind)
    state = _kv(conn, KV_GATE, {})

    def done(allowed, decision, status, why, **kw):
        if record:
            _note(conn, state, kind, decision, now)
        return {"allowed": bool(allowed), "decision": decision, "status": status, "why": why,
                "gentle": decision == "gentle", "kind": kind, "factor": kw.pop("factor", None),
                "evidence": kw.pop("evidence", None), "next_gentle": kw.pop("next_gentle", None)}

    facs = factors if factors is not None else NUDGE_FACTORS.get(kind)
    if kind in EXEMPT or not facs:
        return done(True, "exempt", None, "Safety and logistics reminders are always sent.")
    if not tunables.get(conn, "evidence_gate"):
        return done(True, "off", None, STILL_LEARNING)
    try:
        res = _analysis(conn, now.date(), use_cache)
    except Exception:
        res = None
    verdicts = [confirmed(conn, f, today=now.date(), analysis=res) if res is not None
                else _blank(f, None, STILL_LEARNING) for f in facs]
    hit = next((v for v in verdicts if v["confirmed"]), None)
    if hit:
        return done(True, "confirmed", CONFIRMED, hit["reason"], factor=hit["factor"],
                    evidence={"n": hit["n"], "sentence": hit["reason"]})
    if all(v["status"] == REFUTED for v in verdicts):
        v = verdicts[0]
        return done(False, "refuted", REFUTED, v["reason"], factor=v["factor"],
                    evidence={"n": v["n"], "sentence": v["reason"]})
    unk = next(v for v in verdicts if v["status"] == UNKNOWN)
    every = int(tunables.get(conn, "gentle_default_every_days"))
    last = (state.get("gentle") or {}).get(kind)
    nxt = None
    if last:
        try:
            nxt = datetime.fromisoformat(last) + timedelta(days=every)
        except ValueError:
            nxt = None
    why = "Still learning" + (f" (n={unk['n']} nights)" if unk.get("n") else "") + \
        ": a general tip until your own data can say."
    if nxt is not None and now < nxt and now >= datetime.fromisoformat(last):
        return done(False, "rate_limited", UNKNOWN, why, factor=unk["factor"],
                    next_gentle=nxt.isoformat(timespec="minutes"))
    return done(True, "gentle", UNKNOWN, why, factor=unk["factor"])


def sent(conn, kind: str, now: Optional[datetime] = None) -> None:
    """A gentle-default nudge of ``kind`` went out: start its rate limit."""
    now = now or datetime.now()
    state = _kv(conn, KV_GATE, {})
    state.setdefault("gentle", {})[str(kind)] = now.replace(microsecond=0).isoformat()
    _kv_put(conn, KV_GATE, state)


def gates(conn, now: Optional[datetime] = None, record: bool = False) -> Dict[str, dict]:
    """Every factor-bound nudge kind's decision (for the phone's own local nudges)."""
    return {k: gate(conn, k, now, record=record) for k in NUDGE_FACTORS}


def snapshot(conn) -> dict:
    """PUBLIC: how many gate decisions, by decision. No factor, no direction, no value."""
    state = _kv(conn, KV_GATE, {})
    by: Dict[str, int] = {}
    for v in (state.get("decisions") or {}).values():
        by[str(v)] = by.get(str(v), 0) + 1
    ov = overrides(conn)
    return {"decisions": sum(by.values()), "by_decision": by,
            "experiment_verdicts": len(ov)}


__all__ = ["confirmed", "score_contrast", "all_factors", "gate", "gates", "sent", "record_experiment",
           "overrides", "snapshot", "NUDGE_FACTORS", "EXEMPT", "CONFIRMED", "REFUTED",
           "UNKNOWN", "STILL_LEARNING"]
