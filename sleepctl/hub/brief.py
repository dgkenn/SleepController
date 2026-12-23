"""The daily brief (docs/HUB.md part 2): ONE read that says how last night went, why, what to
do about it, and how fresh the data is. ``GET /brief`` returns ``build()`` as is.

Nothing is re-derived here: the night comes from ``insight.outcomes`` (score, vector) and
``insight.baselines`` (usual), the causes from ``learning.drivers`` findings matched against the
night's factor values, their status from the evidence gate (``insight.evidence``), the one
action and the verdicts from ``hub.actions``. Never raises: a part that fails becomes null /
empty and the rest still comes back. Private; advisory; nothing here changes the bed.
"""

from __future__ import annotations

import json
import re
import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.hub import actions

MORNING = (4, 11)
DAY = (11, 18)
GOOD_GAP = 8.0                # score points above / below usual that make a night good / rough
MAX_TODAY = 3
STALE_HOURS = 6.0
HEALTH_ROWS = 500             # newest apple_health rows looked at for "last synced"
STATUSES = ("confirmed", "likely", "unknown")

#: apple_health metric -> (kind, default label) for the rows a routine writes
ROUTINE_METRICS = {"dietary_caffeine": ("caffeine", "Caffeine"),
                   "number_of_alcoholic_beverages": ("alcohol", "Alcohol")}


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def phase_of(now: datetime) -> str:
    h = now.hour
    if MORNING[0] <= h < MORNING[1]:
        return "morning"
    if DAY[0] <= h < DAY[1]:
        return "day"
    return "evening"


def short_label(label: str) -> str:
    return re.sub(r"\s*\(.*?\)", "", str(label)).strip()


# ------------------------------------------------------------------ the night
def _night(conn, day: date) -> Optional[dict]:
    """``{"date", "score", "usual", "sleep_min", "coverage", "_vector"}`` for the night before
    ``day``, or None when the box knows nothing about it."""
    from sleepctl.insight import outcomes
    last = (day - timedelta(days=1)).isoformat()
    tab = outcomes.table(conn, days=35, today=day)
    o = tab.get(last)
    if not o:
        return None
    vec = o.get("vector") or {}
    sleep = vec.get("sleep_min")
    score = o.get("score") if o.get("usable") else None
    if score is None and sleep is None:
        return None
    prev = [x["score"] for d, x in tab.items() if d < last and x.get("usable")
            and x.get("score") is not None]
    usual = round(statistics.median(prev)) if len(prev) >= 5 else None
    cov = (o.get("coverage") or {}).get("score")
    return {"date": last, "score": None if score is None else int(round(score)),
            "usual": usual, "sleep_min": None if sleep is None else int(round(sleep)),
            "coverage": None if cov is None else round(float(cov), 2), "_vector": vec}


def _duration(minutes: Optional[int]) -> Optional[str]:
    if minutes is None:
        return None
    return f"{minutes // 60} h {minutes % 60} m"


def _headline(night: Optional[dict], conn, today_causes: List[dict], phase: str) -> str:
    if phase == "evening" and today_causes:
        c = today_causes[0]
        from sleepctl.learning import drivers
        name = short_label(drivers.FACTORS.get(c.get("factor"), (c.get("factor") or "",))[0])
        if name:
            return f"{name} today may cost you some sleep tonight."
    if not night:
        return "No sleep data for last night yet."
    dur = _duration(night.get("sleep_min"))
    score, usual = night.get("score"), night.get("usual")
    if score is not None and usual is not None:
        gap = score - usual
        lead = ("A good night" if gap >= GOOD_GAP else "A rough night" if gap <= -GOOD_GAP
                else "An ordinary night")
    elif score is not None:
        lead = "Last night"
    else:
        lead = "Last night"
    clause = ""
    deep = (night.get("_vector") or {}).get("deep_min")
    if deep is not None:
        j = _safe(lambda: __import__("sleepctl.insight.baselines", fromlist=["judge"]).judge(
            conn, "deep_min", value=deep, on=night["date"]))
        if j and j.get("status") == "high":
            clause = "more deep sleep than usual"
        elif j and j.get("status") == "low":
            clause = "less deep sleep than usual"
    parts = [p for p in (dur, clause) if p]
    return f"{lead}: {', '.join(parts)}" if parts else lead


# ------------------------------------------------------------------ causes
def status_of(verdict: Optional[dict], has_finding: bool) -> Optional[str]:
    """The brief's status for one factor from the evidence gate: ``confirmed`` when the gate
    confirmed it; ``likely`` when a drivers finding exists but the gate has no confirmation
    yet; ``unknown`` for a pattern with no significance. None when the gate REFUTED it (no
    effect for you: it is not a cause)."""
    st = (verdict or {}).get("status")
    if st == "refuted":
        return None
    if st == "confirmed":
        return "confirmed"
    return "likely" if has_finding else "unknown"


def _status_text(status: str, n: int) -> str:
    return {"confirmed": f"Confirmed in {n} nights." if n else "Confirmed.",
            "likely": "Likely.", "unknown": "Too early to tell."}[status]


def _plain(sentence: str) -> str:
    s = re.sub(r"\s*\(95% CI[^)]*\)", "", str(sentence or "")).strip()
    return s if s.endswith(".") else s + "."


def _active_in(finding: dict, night_date: str) -> bool:
    return any(x.get("date") == night_date and x.get("with") is True
               for x in finding.get("nights") or [])


def _gate(conn, factor: str, day: date, analysis: dict) -> Optional[dict]:
    from sleepctl.insight import evidence
    return _safe(lambda: evidence.confirmed(conn, factor, today=day, analysis=analysis))


def _cause(conn, f: dict, when_text: str, day: date, analysis: dict) -> Optional[dict]:
    fac = f["factor"]
    gate = _gate(conn, fac, day, analysis)
    status = status_of(gate, True)
    if status is None:
        return None
    n = int((gate or {}).get("n") or (f.get("n_with") or 0) + (f.get("n_without") or 0))
    text = f"{_plain(f.get('sentence'))} {when_text} {_status_text(status, n)}"
    return {"text": text, "factor": fac, "status": status, "n": n,
            "_outcome": f.get("outcome"), "_detail": _plain(f.get("sentence")),
            "_rank": (f.get("q") if f.get("q") is not None else 1.0, -abs(f.get("d") or 0.0))}


def _last_night_cause(conn, analysis: dict, night: Optional[dict], day: date) -> Optional[dict]:
    if not night:
        return None
    nd = night["date"]
    live = [f for f in analysis.get("findings") or [] if _active_in(f, nd)]
    score, usual = night.get("score"), night.get("usual")
    good = score is not None and usual is not None and score - usual >= GOOD_GAP
    pref = [f for f in live if bool(f.get("worse")) != good]
    cands = []
    for f in pref or live:
        c = _cause(conn, f, "Last night was one of those.", day, analysis)
        if c:
            cands.append(c)
    if cands:
        return min(cands, key=lambda c: c["_rank"])
    # a clear departure from usual with no significant pattern behind it: say so, honestly
    if score is not None and usual is not None and abs(score - usual) >= GOOD_GAP:
        word = "better" if score > usual else "worse"
        return {"text": f"Last night was {word} than usual and nothing in your logs explains "
                        f"it yet. {_status_text('unknown', 0)}",
                "factor": None, "status": "unknown", "n": 0, "_outcome": None, "_detail": "",
                "_rank": (1.0, 0.0)}
    return None


def _local_rows(conn, day: date):
    """apple_health rows (metric, value, extra, local datetime) on ``day``."""
    from sleepctl.learning import night_metrics as nm
    lo = (day - timedelta(days=1)).isoformat()
    out = []
    for ts, metric, value, extra in conn.execute(
            "SELECT ts, metric, value, extra FROM apple_health WHERE ts >= ? AND metric IN "
            "('dietary_caffeine', 'number_of_alcoholic_beverages')", (lo,)).fetchall():
        d = nm.parse_local(ts)
        if d is not None and d.date() == day:
            out.append((metric, nm.finite(value), extra, d))
    return out


def _today_active(conn, day: date, analysis: dict) -> Dict[str, str]:
    """``{factor: why}`` for the factors today already has: late caffeine, alcohol."""
    active: Dict[str, str] = {}
    rows = _safe(lambda: _local_rows(conn, day), []) or []
    caf = [(v, d) for m, v, _, d in rows if m == "dietary_caffeine" and v is not None and v >= 10]
    late = sum(v for v, d in caf if d.hour >= 14)
    if late >= 40:
        active["caffeine"] = "late caffeine today"
    if caf:
        total, last_h = sum(v for v, _ in caf), max(d.hour + d.minute / 60.0 for _, d in caf)
        for e in analysis.get("matrix") or []:
            thr = e.get("threshold")
            if e.get("factor") == "caffeine_mg" and thr is not None and total > thr:
                active["caffeine_mg"] = "a lot of caffeine today"
            if e.get("factor") == "caffeine_last_h" and thr is not None and last_h > thr:
                active["caffeine_last_h"] = "caffeine late today"
    if any(m == "number_of_alcoholic_beverages" and (v or 0) > 0 for m, v, _, _ in rows):
        active["alcohol"] = "alcohol today"
    chips = _safe(lambda: __import__("sleepctl.learning.disruptors",
                                     fromlist=["context_chips"]).context_chips(conn), {}) or {}
    if (chips.get(day.isoformat()) or {}).get("alcohol") in (1, True):
        active.setdefault("alcohol", "alcohol today")
    return active


def _today_causes(conn, analysis: dict, day: date) -> List[dict]:
    active = _today_active(conn, day, analysis)
    out = []
    for fac in active:
        fs = [f for f in analysis.get("findings") or [] if f.get("factor") == fac and f.get("worse")]
        if not fs:
            continue
        f = min(fs, key=lambda x: (x.get("q") if x.get("q") is not None else 1.0,
                                   -abs(x.get("d") or 0.0)))
        c = _cause(conn, f, "You had it today.", day, analysis)
        if c:
            out.append(c)
    out.sort(key=lambda c: c["_rank"])
    return out[:MAX_TODAY]


# ------------------------------------------------------------------ tonight, counted, freshness
def _tonight(conn, day: date) -> Optional[str]:
    """Autopilot's plan for tonight, when it already made one (cheap: a settings read)."""
    row = conn.execute("SELECT value FROM settings_kv WHERE key = 'autopilot_plan'").fetchone()
    plan = json.loads(row[0]) if row and row[0] else None
    if not isinstance(plan, dict) or plan.get("night_date") != day.isoformat():
        return None
    why = str(plan.get("why") or "").strip()
    if not why:
        return None
    return f"Tonight the bed's Autopilot plan: {why[:1].lower() + why[1:]}."


def _counted(conn, day: date) -> List[dict]:
    out = []
    for metric, value, extra, d in sorted(_local_rows(conn, day), key=lambda r: r[3]):
        try:
            ex = json.loads(extra) if extra else {}
        except Exception:
            ex = {}
        if not isinstance(ex, dict) or ex.get("source") != "routine":
            continue
        kind, default = ROUTINE_METRICS.get(metric, (metric, metric))
        label = str(ex.get("label") or default)[:40]
        out.append({"kind": kind, "text": f"{label} at {d:%H:%M} (your routine)",
                    "source": "routine"})
    return out


def _parse(ts) -> Optional[datetime]:
    from sleepctl.learning import night_metrics as nm
    return nm.parse_local(ts) if ts else None


def _iso_local(d: Optional[datetime]) -> Optional[str]:
    """With the box's UTC offset: the phone may be in another time zone (travelling), and a
    bare local time read in the phone's zone was hours off (2026-12-18)."""
    if d is None:
        return None
    try:
        return d.astimezone().isoformat(timespec="seconds")
    except Exception:
        return d.isoformat(timespec="seconds")


def _freshness(conn, now: datetime) -> dict:
    data = None
    # the night's own data; the bed's last reading when the summaries carry no time (an empty
    # data_as_of made the app say "Updated just now" about old data, 2026-12-18)
    for sql in ("SELECT MAX(updated) FROM night_reference WHERE updated <> ''",
                "SELECT MAX(wake_time) FROM nightly_summaries",
                "SELECT ts FROM raw_samples ORDER BY rowid DESC LIMIT 1"):
        r = _safe(lambda: conn.execute(sql).fetchone())
        data = data or _safe(lambda: _parse(r[0]))
    # a routine row is written by the box itself: it says nothing about the phone syncing
    rows = _safe(lambda: conn.execute(
        "SELECT received FROM apple_health WHERE extra IS NULL "
        "OR extra NOT LIKE '%\"source\": \"routine\"%' ORDER BY rowid DESC "
        f"LIMIT {HEALTH_ROWS}").fetchall(), []) or []
    seen = [d for d in (_safe(lambda r=r: _parse(r[0])) for r in rows) if d is not None]
    health = max(seen) if seen else None
    stale, note = False, None
    if health is None:
        stale, note = True, "No Apple Health data has arrived yet."
    elif (now - health) > timedelta(hours=STALE_HOURS):
        stale = True
        when = f"{health:%H:%M}" if health.date() == now.date() else f"{health:%a %H:%M}"
        note = f"Apple Health hasn't synced since {when}."
    iso = _iso_local
    return {"data_as_of": iso(data), "health_as_of": iso(health), "stale": stale, "note": note}


# ------------------------------------------------------------------ the brief
def _public(c: Optional[dict]) -> Optional[dict]:
    if c is None:
        return None
    return {"text": c["text"], "factor": c.get("factor"), "status": c["status"],
            "n": int(c.get("n") or 0)}


def build(conn_or_repo, now: Optional[datetime] = None) -> dict:
    """The ``GET /brief`` body (see docs/HUB.md). Never raises."""
    from sleepctl.learning import night_metrics
    with night_metrics.shared():           # the night table is read once, not once per part
        return _build(conn_or_repo, now)


def _build(conn_or_repo, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now()
    repo = conn_or_repo if hasattr(conn_or_repo, "conn") else None
    conn = getattr(conn_or_repo, "conn", conn_or_repo)
    phase = phase_of(now)
    # between midnight and 04:00 the evening that matters is still yesterday's
    day = now.date() if now.hour >= MORNING[0] else now.date() - timedelta(days=1)

    night = _safe(lambda: _night(conn, day))
    from sleepctl.learning import drivers
    analysis = _safe(lambda: drivers.analyse(conn, today=day)) or {}
    cause = _safe(lambda: _last_night_cause(conn, analysis, night, day))
    today = (_safe(lambda: _today_causes(conn, analysis, day), []) or []) \
        if phase == "evening" else []

    candidates = _safe(lambda: actions.catalog(
        conn, [c for c in [cause] + list(today) if c and c.get("factor")], day,
        experiment_running=actions._experiment_running(conn)), []) or []
    action = _safe(lambda: actions.choose(conn, candidates, day))
    verdicts = _safe(lambda: actions.verdicts(repo or conn, now), []) or []

    out = {
        "generated": _iso_local(now),
        "phase": phase,
        "headline": _safe(lambda: _headline(night, conn, today, phase),
                          "No sleep data for last night yet.") or "No sleep data for last night yet.",
        "night": None if night is None else {k: v for k, v in night.items()
                                             if not k.startswith("_")},
        "cause": _public(cause),
        "today": [_public(c) for c in today],
        "tonight": _safe(lambda: _tonight(conn, day)),
        "action": action,
        "counted": _safe(lambda: _counted(conn, day), []) or [],
        "verdicts": verdicts,
        "freshness": _safe(lambda: _freshness(conn, now),
                           {"data_as_of": None, "health_as_of": None, "stale": True,
                            "note": None}),
    }
    return out


__all__ = ["build", "phase_of", "status_of"]
