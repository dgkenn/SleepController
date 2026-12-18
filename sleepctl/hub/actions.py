"""Actions and verdicts (docs/HUB.md part 3): every insight ends in one tap and a result.

``catalog`` turns the causes the brief found into candidate Actions; ``choose`` picks ONE (never
a declined one while it is declined, never one already running); ``accept`` / ``decline`` /
``tracked`` keep a small table (``hub_actions``) so the app can show what was started and what
came of it. Verdicts:

* experiment: the experiment's own paired analysis (``sleepctl.experiments``); the closed loop
  (``sleepctl.insight.loop``) completes it and feeds the evidence gate, this module only reads;
* reminder: the linked outcome over the 14 nights before vs after accepting. Needs 7 nights
  after, else ``too_early``. Always worded "(not a controlled test)".

Accepting a reminder merges its key into settings_kv ``hub_reminders``
(``{"caffeine_cutoff": "HH:MM"|null, "wind_down": "HH:MM"|null}``); the box's nudges read it.
Nothing here touches the bed.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

DDL = """
CREATE TABLE IF NOT EXISTS hub_actions (
    id TEXT PRIMARY KEY,
    label TEXT, type TEXT, detail TEXT,
    params TEXT,                 -- JSON
    state TEXT,                  -- offered | accepted | declined
    accepted TEXT,               -- local ISO datetime
    check_on TEXT,               -- local ISO date
    status TEXT,                 -- running | done | stopped
    exp_id INTEGER,
    declined_until TEXT,         -- local ISO date
    verdict TEXT,                -- JSON, once done
    updated TEXT
);
"""

KV_REMINDERS = "hub_reminders"
REMINDER_KEYS = ("caffeine_cutoff", "wind_down")
BEFORE_NIGHTS = 14
AFTER_NIGHTS = 14
MIN_AFTER = 7
MIN_BEFORE = 5
DEFAULT_DECLINE_DAYS = 14
EXPERIMENT_DAYS = 16            # two cycles of 3 nights per arm + 1 washout night each
CAVEAT = "(not a controlled test)"
FEED_DAYS = 14
RESULTS = ("helped", "no_change", "worse", "too_early")
_ID_OK = re.compile(r"[^a-z0-9_.-]+")

CAFFEINE = ("caffeine", "caffeine_mg", "caffeine_last_h")
#: outcomes read per night from learning.night_metrics (the rest fall back to the night score)
TABLE_OUTCOMES = ("deep_min", "rem_min", "awakenings", "waso_min", "hr_nadir", "hrv",
                  "onset_latency_min", "readiness")
SCORE = "night_score"


class ActionError(Exception):
    """Base for what the API turns into 404 / 409."""


class UnknownAction(ActionError):
    pass


class Conflict(ActionError):
    pass


# ------------------------------------------------------------------ plumbing
#: accept / decline are check-then-act (is an experiment running? then start one): one at a
#: time, or a double tap that lands as two requests starts two experiments (2026-12-18).
_ACT_LOCK = threading.Lock()


def _conn(x):
    return getattr(x, "conn", x)


def _repo(x):
    return x if hasattr(x, "conn") else SimpleNamespace(conn=x)


def clean_id(raw: str) -> str:
    return _ID_OK.sub("-", str(raw).lower()).strip("-.")[:120]


def ensure_schema(conn) -> None:
    conn.executescript(DDL)
    conn.commit()


def _now(now: Optional[datetime]) -> datetime:
    return now or datetime.now()


def _kv(conn, key: str, default):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        v = json.loads(row[0]) if row and row[0] else default
        return v if isinstance(v, type(default)) else default
    except Exception:
        return default


def _kv_put(conn, key: str, value) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                 "SET value = excluded.value", (key, json.dumps(value)))
    conn.commit()


def reminders(conn) -> Dict[str, Optional[str]]:
    cur = _kv(conn, KV_REMINDERS, {})
    return {k: (cur.get(k) if isinstance(cur.get(k), str) else None) for k in REMINDER_KEYS}


def set_reminder(conn, key: str, time: Optional[str]) -> Dict[str, Optional[str]]:
    """Merge one reminder into ``hub_reminders`` (the other keys, and any extra ones, stay)."""
    raw = _kv(conn, KV_REMINDERS, {})
    cur = dict(raw)
    for k in REMINDER_KEYS:
        cur.setdefault(k, None)
    cur[key] = time
    _kv_put(conn, KV_REMINDERS, cur)
    return reminders(conn)


def _row(r) -> dict:
    d = dict(r) if hasattr(r, "keys") else dict(zip(
        ("id", "label", "type", "detail", "params", "state", "accepted", "check_on", "status",
         "exp_id", "declined_until", "verdict", "updated"), r))
    for k in ("params", "verdict"):
        try:
            d[k] = json.loads(d[k]) if d.get(k) else None
        except Exception:
            d[k] = None
    if d["params"] is None:
        d["params"] = {}
    return d


def _get(conn, action_id: str) -> Optional[dict]:
    ensure_schema(conn)
    r = conn.execute("SELECT id, label, type, detail, params, state, accepted, check_on, "
                     "status, exp_id, declined_until, verdict, updated FROM hub_actions "
                     "WHERE id = ?", (action_id,)).fetchone()
    return _row(r) if r else None


def _put(conn, d: dict) -> None:
    conn.execute(
        "INSERT INTO hub_actions (id, label, type, detail, params, state, accepted, check_on, "
        "status, exp_id, declined_until, verdict, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET label=excluded.label, type=excluded.type, "
        "detail=excluded.detail, params=excluded.params, state=excluded.state, "
        "accepted=excluded.accepted, check_on=excluded.check_on, status=excluded.status, "
        "exp_id=excluded.exp_id, declined_until=excluded.declined_until, "
        "verdict=excluded.verdict, updated=excluded.updated",
        (d["id"], d.get("label"), d.get("type"), d.get("detail"),
         json.dumps(d.get("params") or {}), d.get("state"), d.get("accepted"), d.get("check_on"),
         d.get("status"), d.get("exp_id"), d.get("declined_until"),
         json.dumps(d["verdict"]) if d.get("verdict") else None, d.get("updated")))
    conn.commit()


def action(id: str, type: str, label: str, detail: str, params: Optional[dict] = None) -> dict:  # noqa: A002
    """One Action, exactly the HUB.md shape."""
    return {"id": clean_id(id), "type": type, "label": label, "detail": detail,
            "params": params or {}}


# ------------------------------------------------------------------ the catalog
def usual_bedtime_clock(conn, today: date) -> Optional[int]:
    """The usual time of falling asleep, minutes after midnight (median of the last 30 nights)."""
    try:
        import statistics
        from sleepctl.learning import night_metrics as nm
        vals = [x["bedtime_min"] for x in nm.table(conn, days=30, today=today).values()
                if x.get("bedtime_min") is not None]
        if len(vals) < 5:
            return None
        return int(statistics.median(vals) + 18 * 60) % (24 * 60)
    except Exception:
        return None


def _clock(minutes: int) -> str:
    minutes %= 24 * 60
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _round5(minutes: int) -> int:
    return int(round(minutes / 5.0)) * 5


def for_template(key: str, detail: str = "", factor: Optional[str] = None,
                 id: Optional[str] = None) -> Optional[dict]:  # noqa: A002
    """An experiment Action for a curated template (``sleepctl.experiment_templates``)."""
    try:
        from sleepctl import experiment_templates as et
        t = et.template(key)
    except Exception:
        return None
    return action(id or f"experiment-{key}", "experiment",
                  f"Try it for 2 weeks: {t['name'].lower()}", detail or t.get("hypothesis", ""),
                  {"template": key, "period": 3, "washout": 1, "factor": factor,
                   "metric": t.get("metric")})


def for_factor(conn, factor: str, today: date, *, detail: str = "", outcome: Optional[str] = None,
               experiment_running: bool = False) -> List[dict]:
    """Candidate Actions for one driver factor, best first."""
    out: List[dict] = []
    link = outcome if outcome in TABLE_OUTCOMES else SCORE
    if factor in CAFFEINE:
        if not experiment_running:
            a = for_template("caffeine_cutoff", detail, factor, id="caffeine-cutoff-14")
            if a:
                a["label"] = "Try a 2 pm caffeine cutoff for 2 weeks"
                out.append(a)
        out.append(action("caffeine-reminder-14", "reminder",
                          "Remind me to stop caffeine by 2 pm", detail,
                          {"reminder": "caffeine_cutoff", "time": "14:00", "factor": factor,
                           "outcome": link}))
    elif factor in ("irregular_bedtime", "late_onset", "onset_latency_min", "short_before"):
        usual = usual_bedtime_clock(conn, today)
        at = _clock(_round5(usual - 60)) if usual is not None else "22:00"
        out.append(action("wind-down-reminder", "reminder", f"Remind me to wind down at {at}",
                          detail, {"reminder": "wind_down", "time": at, "factor": factor,
                                   "outcome": "onset_latency_min"}))
    elif factor:
        out.append(action(f"open-drivers-{factor}", "open", "See what moves your sleep", detail,
                          {"target": "drivers", "factor": factor}))
    return out


def catalog(conn, causes: List[dict], today: date, *, experiment_running: bool = False
            ) -> List[dict]:
    """Candidate Actions for the brief's causes (strongest first), without duplicates.
    A cause may carry ``_outcome`` / ``_detail`` (the outcome it moves, its plain sentence)."""
    out: List[dict] = []
    seen = set()
    for c in causes or []:
        fac = c.get("factor")
        if not fac:
            continue
        for a in for_factor(conn, fac, today,
                            detail=c.get("_detail") or c.get("detail") or c.get("text") or "",
                            outcome=c.get("_outcome") or c.get("outcome"),
                            experiment_running=experiment_running):
            if a["id"] not in seen:
                seen.add(a["id"])
                out.append(a)
    return out


# ------------------------------------------------------------------ choosing one
def _experiment_running(conn) -> bool:
    try:
        from sleepctl import experiments as ex
        return bool(ex.list_experiments(_repo(conn), status="active"))
    except Exception:
        return False


def suppressed(conn, a: dict, today: date, running: Optional[bool] = None) -> bool:
    """Declined within its days, already running, or impossible right now."""
    row = _get(conn, a["id"])
    if row:
        if row.get("state") == "declined" and str(row.get("declined_until") or "") > today.isoformat():
            return True
        if row.get("state") == "accepted" and row.get("status") == "running":
            return True
    if a["type"] == "experiment":
        if (_experiment_running(conn) if running is None else running):
            return True
    if a["type"] == "reminder":
        key = (a.get("params") or {}).get("reminder")
        if key in REMINDER_KEYS and reminders(conn).get(key):
            return True
    return False


def choose(conn, candidates: List[dict], today: date) -> Optional[dict]:
    """The ONE action for the brief: the first candidate not suppressed. It is remembered as
    offered, so ``accept`` can find its full definition later."""
    ensure_schema(conn)
    running = _experiment_running(conn)
    for a in candidates or []:
        if suppressed(conn, a, today, running):
            continue
        row = _get(conn, a["id"]) or {"state": "offered"}
        _put(conn, {**row, **a, "updated": datetime.now().isoformat(timespec="seconds")})
        return a
    return None


# ------------------------------------------------------------------ accept / decline
def _public_tracked(d: dict) -> dict:
    return {"id": d["id"], "label": d.get("label") or "", "type": d.get("type") or "open",
            "accepted": d.get("accepted") or "", "check_on": d.get("check_on") or "",
            "status": d.get("status") or "running", "verdict": d.get("verdict")}


def _definition(conn, action_id: str, now: datetime) -> Optional[dict]:
    row = _get(conn, action_id)
    if row and row.get("type"):
        return row
    return None


def accept(repo_or_conn, action_id: str, now: Optional[datetime] = None) -> dict:
    """Accept an action the box offered. Returns the Tracked dict. Raises ``UnknownAction``
    (never offered) or ``Conflict`` (an experiment is already running)."""
    with _ACT_LOCK:
        return _accept(repo_or_conn, action_id, now)


def _accept(repo_or_conn, action_id: str, now: Optional[datetime] = None) -> dict:
    now = _now(now)
    repo = _repo(repo_or_conn)
    conn = repo.conn
    action_id = clean_id(action_id)
    row = _definition(conn, action_id, now)
    if row is None:
        raise UnknownAction(action_id)
    if row.get("state") == "accepted" and row.get("status") == "running":
        return _public_tracked(row)                     # a double tap is not an error
    params = row.get("params") or {}
    typ = row["type"]
    row = {**row, "state": "accepted", "accepted": now.isoformat(timespec="seconds"),
           "status": "running", "verdict": None, "declined_until": None, "exp_id": None,
           "updated": now.isoformat(timespec="seconds")}
    today = now.date()
    if typ == "experiment":
        from sleepctl import experiment_templates as et
        if _experiment_running(conn):
            raise Conflict("an experiment is already running")
        try:
            exp = et.create_from_template(repo, str(params.get("template")),
                                          period=int(params.get("period") or 3),
                                          washout=int(params.get("washout") or 1))
        except KeyError as exc:
            raise UnknownAction(str(exc))
        row["exp_id"] = int(exp["id"])
        row["check_on"] = (today + timedelta(days=EXPERIMENT_DAYS)).isoformat()
        _bind_loop(conn, row["exp_id"], params.get("factor"))
    elif typ == "reminder":
        key = params.get("reminder")
        if key in REMINDER_KEYS:
            set_reminder(conn, key, str(params.get("time") or "") or None)
        row["check_on"] = (today + timedelta(days=AFTER_NIGHTS)).isoformat()
    else:                                               # log / open: the app does it
        row["check_on"] = today.isoformat()
        row["status"] = "done"
    _put(conn, row)
    return _public_tracked(row)


def _stop_experiment(repo_or_conn, exp_id: int) -> None:
    """Stopping from the brief stops the experiment itself, not just its row here: otherwise the
    bed kept alternating its settings while the app said "stopped" (2026-12-18)."""
    from sleepctl.experiments import stop_experiment
    stop_experiment(_repo(repo_or_conn), exp_id)


def _bind_loop(conn, exp_id: int, factor: Optional[str]) -> None:
    """Tie the experiment to its driver factor so the closed loop completes it and feeds the
    evidence gate (``insight.loop`` binds only the experiments it proposed itself)."""
    if not factor:
        return
    try:
        from sleepctl.insight import loop
        st = loop._state(conn)
        st["bound"][str(exp_id)] = factor
        loop._save(conn, st)
    except Exception:
        pass


def decline(conn_or_repo, action_id: str, days: Optional[int] = None,
            now: Optional[datetime] = None) -> dict:
    """Not now: the action is not offered again for ``days`` (default 14). Declining something
    running stops it (and turns its reminder off)."""
    with _ACT_LOCK:
        return _decline(conn_or_repo, action_id, days, now)


def _decline(conn_or_repo, action_id: str, days: Optional[int], now: Optional[datetime]) -> dict:
    conn = _conn(conn_or_repo)
    now = _now(now)
    action_id = clean_id(action_id)
    days = DEFAULT_DECLINE_DAYS if days is None else max(1, min(365, int(days)))
    row = _get(conn, action_id)
    if row is None:              # never offered: nothing to decline (no row for junk ids)
        raise UnknownAction(action_id)
    if row.get("state") == "accepted" and row.get("status") == "running":
        row["status"] = "stopped"
        if row.get("type") == "reminder":
            key = (row.get("params") or {}).get("reminder")
            if key in REMINDER_KEYS:
                set_reminder(conn, key, None)
        elif row.get("type") == "experiment" and row.get("exp_id"):
            _stop_experiment(conn_or_repo, int(row["exp_id"]))
        row["state"] = "declined"
    elif row.get("state") == "accepted":
        pass                     # done / stopped: keep the record of what you tried
    else:
        row["state"] = "declined"
        row["status"] = None
    row["declined_until"] = (now.date() + timedelta(days=days)).isoformat()
    row["updated"] = now.isoformat(timespec="seconds")
    _put(conn, row)
    return {"ok": True}


# ------------------------------------------------------------------ verdicts
def _label_of(outcome: str):
    if outcome == SCORE:
        return ("night score", "points", +1)
    from sleepctl.learning import drivers
    return drivers.OUTCOMES.get(outcome, (outcome, "", +1))


def _fmt(v: float, unit: str) -> str:
    a = abs(v)
    num = f"{a:.2f}" if a < 1 else f"{a:.1f}" if a < 10 else f"{a:.0f}"
    return num + (f" {unit}" if unit else "")


def _nights_values(conn, outcome: str, lo: date, hi: date) -> Dict[str, float]:
    """``{night_date: value}`` for lo <= night < hi."""
    span = (hi - lo).days
    if span <= 0:
        return {}
    if outcome == SCORE:
        from sleepctl.insight import outcomes
        dates = [(lo + timedelta(days=i)).isoformat() for i in range(span)]
        return outcomes.scores(conn, dates, usable_only=True)
    from sleepctl.learning import night_metrics as nm
    tab = nm.table(conn, days=span, today=hi)
    return {d: float(x[outcome]) for d, x in tab.items()
            if lo.isoformat() <= d < hi.isoformat() and nm.finite(x.get(outcome)) is not None}


def reminder_verdict(conn, row: dict, today: date) -> dict:
    """The linked outcome over the 14 nights before vs after accepting: not a controlled test."""
    p = row.get("params") or {}
    outcome = p.get("outcome") if p.get("outcome") in TABLE_OUTCOMES else SCORE
    label, unit, better = _label_of(outcome)
    acc = date.fromisoformat(str(row["accepted"])[:10])
    after_hi = min(today, acc + timedelta(days=AFTER_NIGHTS))
    try:
        after = _nights_values(conn, outcome, acc, after_hi)
        before = _nights_values(conn, outcome, acc - timedelta(days=BEFORE_NIGHTS), acc)
    except Exception:
        after, before = {}, {}
    name = str(label)[:1].upper() + str(label)[1:]
    a, b = list(after.values()), list(before.values())
    base = {"id": row["id"], "label": row.get("label") or ""}
    if len(a) < MIN_AFTER:
        return {**base, "result": "too_early", "nights": len(a),
                "text": f"Too early to say: {len(a)} night{'s' if len(a) != 1 else ''} since you "
                        f"started, {MIN_AFTER} are needed {CAVEAT}."}
    if len(b) < MIN_BEFORE:
        return {**base, "result": "too_early", "nights": len(a),
                "text": f"Too early to say: only {len(b)} nights from before you started to "
                        f"compare with {CAVEAT}."}
    from sleepctl.learning import smalln
    diff, lo, hi = smalln.bootstrap_diff_ci(a, b, iters=500)
    clear = lo > 0 or hi < 0
    if not clear:
        result = "no_change"
        text = (f"{name} about the same ({'+' if diff >= 0 else '-'}{_fmt(diff, unit)}) on "
                f"average over {len(a)} nights {CAVEAT}.")
    else:
        result = "helped" if diff * better > 0 else "worse"
        text = (f"{name} {'+' if diff >= 0 else '-'}{_fmt(diff, unit)} on average over "
                f"{len(a)} nights {CAVEAT}.")
    return {**base, "result": result, "text": text, "nights": len(a)}


def experiment_verdict(repo, row: dict) -> Optional[dict]:
    """A finished experiment's verdict from its own paired analysis (None while it runs)."""
    from sleepctl import experiments as ex
    exp = ex.get_experiment(repo, int(row["exp_id"])) if row.get("exp_id") else None
    if exp is None:
        return None
    base = {"id": row["id"], "label": row.get("label") or ""}
    if exp.get("status") == "active":
        return None
    res = exp.get("result") if isinstance(exp.get("result"), dict) else ex.analyze_experiment(
        repo, exp["id"]) or {}
    try:
        from sleepctl.insight import loop
        v = loop._verdict(exp, res)
    except Exception:
        v = {"status": None, "effect": res.get("diff"), "ci": res.get("ci"),
             "n": 0, "sentence": res.get("recommendation") or "", "outcome": res.get("metric")}
    n = int(v.get("n") or 0)
    eff = v.get("effect")
    if v.get("status") is None or eff is None:
        return {**base, "result": "too_early", "text": v.get("sentence") or
                "The experiment ended before it could say either way.", "nights": n}
    from sleepctl.insight import evidence
    if v["status"] == evidence.REFUTED:
        result = "no_change"
    else:
        lower_better = bool(res.get("lower_better")) and v.get("outcome") != SCORE
        result = "helped" if (eff < 0 if lower_better else eff > 0) else "worse"
    return {**base, "result": result, "text": v.get("sentence") or "", "nights": n}


def refresh(repo_or_conn, row: dict, now: datetime) -> dict:
    """Bring one accepted row up to date (status, verdict) and persist a finished one."""
    repo = _repo(repo_or_conn)
    conn = repo.conn
    if row.get("state") != "accepted" or row.get("status") != "running":
        return row
    today = now.date()
    verdict = None
    done = False
    try:
        if row["type"] == "experiment":
            verdict = experiment_verdict(repo, row)
            done = verdict is not None
            if done:
                exp_status = None
                try:
                    from sleepctl import experiments as ex
                    exp_status = (ex.get_experiment(repo, int(row["exp_id"])) or {}).get("status")
                except Exception:
                    pass
                if exp_status == "stopped" and verdict["result"] == "too_early":
                    row["status"] = "stopped"
        elif row["type"] == "reminder":
            if str(row.get("check_on") or "") <= today.isoformat():
                verdict = reminder_verdict(conn, row, today)
                done = True
    except Exception:
        verdict, done = None, False
    if done:
        row["status"] = row["status"] if row["status"] == "stopped" else "done"
        row["verdict"] = verdict
        row["updated"] = now.isoformat(timespec="seconds")
        _put(conn, row)
    return row


def tracked(repo_or_conn, now: Optional[datetime] = None) -> List[dict]:
    """Everything the person accepted, newest first, up to date."""
    now = _now(now)
    conn = _conn(repo_or_conn)
    ensure_schema(conn)
    rows = [_row(r) for r in conn.execute(
        "SELECT id, label, type, detail, params, state, accepted, check_on, status, exp_id, "
        "declined_until, verdict, updated FROM hub_actions WHERE state = 'accepted' "
        "ORDER BY accepted DESC").fetchall()]
    return [_public_tracked(refresh(repo_or_conn, r, now)) for r in rows]


def verdicts(repo_or_conn, now: Optional[datetime] = None, limit: int = 2) -> List[dict]:
    """Finished results worth showing (newest first), for the brief."""
    now = _now(now)
    lo = (now.date() - timedelta(days=FEED_DAYS)).isoformat()
    out = []
    for t in tracked(repo_or_conn, now):
        v = t.get("verdict")
        if t["status"] == "done" and v and v.get("result") != "too_early" \
                and str(t.get("check_on") or "") >= lo:
            out.append(v)
    return out[:limit]


# ------------------------------------------------------------------ the feed
def feed_items(conn, today: Optional[date] = None) -> List[dict]:
    """Finished verdicts as feed findings (``sleepctl.insight.feed.item`` dicts). Experiments
    the closed loop already published are left to it."""
    from sleepctl.insight import feed
    today = today or datetime.now().date()
    now = datetime.combine(today, datetime.min.time()).replace(hour=12)
    out = []
    try:
        published = set()
        try:
            from sleepctl.insight import loop
            published = {r.get("exp_id") for r in loop.results(conn, today)}
        except Exception:
            pass
        ensure_schema(conn)
        rows = [_row(r) for r in conn.execute(
            "SELECT id, label, type, detail, params, state, accepted, check_on, status, exp_id, "
            "declined_until, verdict, updated FROM hub_actions WHERE state = 'accepted' "
            "AND status = 'done'").fetchall()]
        lo = (today - timedelta(days=FEED_DAYS)).isoformat()
        for r in rows:
            v = r.get("verdict")
            if not v or v.get("result") == "too_early" or str(r.get("check_on") or "") < lo:
                continue
            if r["type"] == "experiment" and r.get("exp_id") in published:
                continue
            label = str(r.get("label") or "it")
            out.append(feed.item(
                f"hub.verdict.{r['id']}", "finding", f"You tried: {label}", v.get("text") or "",
                "Your own nights before and after." if r["type"] == "reminder"
                else "Your own experiment, nights compared in pairs.",
                "hub", importance=0.65 if v["result"] in ("helped", "worse") else 0.4,
                actionability=0.2, confidence="medium" if r["type"] == "experiment" else "low",
                subject=f"hub.{r['id']}", evidence_={"n": v.get("nights") or 0,
                                                    "sentence": v.get("text") or ""},
                signature=str(v.get("result"))))
    except Exception:
        return []
    return out


__all__ = ["accept", "decline", "tracked", "verdicts", "choose", "catalog", "for_factor",
           "for_template", "feed_items", "reminders", "set_reminder", "reminder_verdict",
           "experiment_verdict", "suppressed", "action", "clean_id", "ensure_schema",
           "ActionError", "UnknownAction", "Conflict", "RESULTS", "CAVEAT"]
