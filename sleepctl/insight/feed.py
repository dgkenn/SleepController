"""The insight feed: every module's findings in one ranked, de-duplicated, dismissible list.

Publishers (each fail-soft; a module that breaks publishes nothing):

=========== ==================================================================
source      what it publishes
=========== ==================================================================
readiness   the morning call (``from_readiness``; the API passes the readiness)
day_plan    PUSH / MAINTAIN / RECOVER and its first action (``from_day_plan``)
illness     the illness watch: ``likely`` is an alert, ``watch`` an info
drivers     confirmed personal effects (``learning.drivers`` findings)
biomarkers  markers outside your own range (``biomarkers.engine``)
thermal     last night's time inside your comfort band (read-only)
coverage    a night only partly measured; nights with no record
experiments the running experiment, finished results, the closed loop's proposal
records     a personal-best streak; last night among your best
reports     the monthly report's focus (first week), the weekly review (Sun/Mon)
setup       gaps that keep a module blind ("wear the Watch nightly for wrist temperature")
=========== ==================================================================

Ranking: ``priority = importance x novelty x actionability x confidence`` (each 0-1).
*novelty* is 1 the day an item first appears and fades 0.12 a day to a floor of 0.35 (a changed
finding is new again); *confidence* is high 1.0 / medium 0.75 / low 0.5. Then: one item per
subject (a marker the illness alert already covers is not listed again), at most
``PER_SOURCE`` items per source, the top ``feed_cap`` kept.

Dismissal (``insight_feed_state``): ``dismiss(conn, id)`` hides an item until its content
changes; with ``snooze_days`` it hides it for that long whatever happens.

Item ids use ``[a-z0-9_.-]`` only (safe in a URL path).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.insight import loop, outcomes, tunables, wiring

KINDS = ("action", "finding", "alert", "info")
CONFIDENCE = {"high": 1.0, "medium": 0.75, "low": 0.5}
NOVELTY_FADE_PER_DAY = 0.12
NOVELTY_FLOOR = 0.35
PER_SOURCE = {"biomarkers": 2, "drivers": 2, "setup": 1, "records": 1, "reports": 1,
              "coverage": 1, "experiments": 2, "thermal": 1, "hub": 2}
KV_LAST = "insight_feed_last"
ILLNESS_COVERS = ("resp_rate_night", "wrist_temp_deviation", "resting_hr", "hrv_night_rmssd",
                  "breathing_disturbances", "deceleration_capacity", "hrv_stability")
_ID_OK = re.compile(r"[^a-z0-9_.-]+")

DDL = """
CREATE TABLE IF NOT EXISTS insight_feed_state (
    id TEXT PRIMARY KEY,
    first_seen TEXT,              -- local ISO date the current content first appeared
    signature TEXT,               -- of the content last seen
    dismissed_signature TEXT,     -- content the person dismissed (hidden while unchanged)
    snooze_until TEXT,            -- local ISO datetime; hidden until then
    updated TEXT
);
"""


def ensure_schema(conn) -> None:
    conn.executescript(DDL)


def clean_id(raw: str) -> str:
    return _ID_OK.sub("-", str(raw).lower()).strip("-.")[:120]


def item(id: str, kind: str, title: str, body: str, why: str, source: str, *,  # noqa: A002
         importance: float, actionability: float, confidence: str = "medium",
         metric_key: Optional[str] = None, action: Optional[dict] = None,
         evidence_: Optional[dict] = None, subject: Optional[str] = None,
         covers: tuple = (), signature: Optional[str] = None) -> dict:
    """One raw feed item (the ``_``-prefixed fields are for ranking and never leave the box)."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    if confidence not in CONFIDENCE:
        confidence = "medium"
    out = {"id": clean_id(id), "kind": kind, "title": str(title).strip(),
           "body": str(body or "").strip(), "why": str(why or "").strip(),
           "confidence": confidence, "source": source,
           "_importance": max(0.0, min(1.0, float(importance))),
           "_actionability": max(0.0, min(1.0, float(actionability))),
           "_subject": subject or clean_id(id), "_covers": tuple(covers),
           "_signature": signature if signature is not None else str(title)}
    if metric_key:
        out["metric_key"] = metric_key
    if action:
        out["action"] = {"type": action.get("type", "none"), "label": action.get("label", ""),
                         "target": action.get("target", "")}
    if evidence_:
        out["evidence"] = {"n": int(evidence_.get("n") or 0),
                           "sentence": str(evidence_.get("sentence") or "")}
    return out


def _open(label: str, target: str) -> dict:
    return {"type": "open", "label": label, "target": target}


def _cap(text: Optional[str]) -> str:
    t = str(text or "").strip()
    return t[:1].upper() + t[1:]


# ------------------------------------------------------------------ publishers (API inputs)
def from_readiness(r: Optional[dict], today: date) -> List[dict]:
    if not r or not r.get("call"):
        return []
    call = r["call"]
    easy = call == "Easy day"
    moved = [d["text"] for d in r.get("drivers") or [] if d.get("moved") and d.get("text")]
    why = "; ".join(list(r.get("reasons") or []) + [m for m in moved
                                                    if m not in (r.get("reasons") or [])])
    known = any(v is not None for v in (r.get("z") or {}).values())
    return [item(f"readiness.{today.isoformat()}", "action" if easy else "info",
                 f"{call}" + (f" ({r['score']})" if r.get("score") is not None else ""),
                 _cap(r.get("advice")) + ".",
                 why or "Last night's HRV and resting heart rate against your own baseline.",
                 "readiness", importance=0.9 if easy else 0.65, actionability=0.8,
                 confidence="high" if known else "low", subject="today_call",
                 action=_open("Today", "today"), signature=call)]


def from_day_plan(plan: Optional[dict], today: date) -> List[dict]:
    if not plan or not plan.get("call"):
        return []
    acts = plan.get("actions") or []
    why = "; ".join(plan.get("why") or []) or "From this morning's readiness and your sleep debt."
    imp = {"RECOVER": 0.92, "PUSH": 0.75}.get(plan["call"], 0.7)
    return [item(f"dayplan.{today.isoformat()}", "action", plan.get("headline") or plan["call"],
                 acts[0] if acts else (plan.get("training") or {}).get("suggestion") or "",
                 why[:1].upper() + why[1:], "day_plan", importance=imp, actionability=0.9,
                 confidence="high" if plan.get("score") is not None else "medium",
                 subject="today_call", action=_open("Day plan", "day_plan"),
                 signature=plan["call"])]


def from_illness(status: Optional[dict], today: date) -> List[dict]:
    if not status or status.get("level") not in ("likely", "watch"):
        return []
    signals = list(status.get("signals") or [])
    support = [s.get("text") for s in status.get("supporting") or [] if s.get("text")]
    why = ", ".join(signals + support) or "Your vitals against your own baseline."
    if status["level"] == "likely":
        tn = (status.get("tonight") or {}).get("text") or ""
        return [item(f"illness.{today.isoformat()}", "alert",
                     "Your body may be fighting something",
                     ("Ease off today: rest, fluids, no hard training. " + tn).strip(),
                     why[:1].upper() + why[1:] + ". Not a diagnosis.", "illness",
                     importance=1.0, actionability=0.9, confidence="medium",
                     subject="illness", covers=ILLNESS_COVERS + ("today_call",),
                     action=_open("Illness watch", "illness"), signature="likely")]
    return [item(f"illness.{today.isoformat()}", "info", "One vital off your usual",
                 status.get("headline") or "Usually noise; worth a look tomorrow.",
                 why[:1].upper() + why[1:] + ".", "illness", importance=0.45,
                 actionability=0.3, confidence="low", subject="illness",
                 action=_open("Illness watch", "illness"), signature="watch")]


# ------------------------------------------------------------------ publishers (the box)
def _drivers(conn, today: date, analysis: Optional[dict]) -> List[dict]:
    out = []
    size_w = {"large": 0.2, "medium": 0.1}
    for f in (analysis or {}).get("findings") or []:
        n = int((f.get("n_with") or 0) + (f.get("n_without") or 0))
        out.append(item(
            f"drivers.{f['factor']}.{f['outcome']}", "finding",
            f"{f.get('factor_label') or f['factor']}: a {f.get('size') or 'clear'} effect on "
            f"your {f.get('label')}",
            f.get("sentence") or "",
            f"Nights with vs without, corrected for {analysis.get('comparisons')} comparisons "
            f"(q={f.get('q')}).", "drivers",
            importance=0.6 + size_w.get(f.get("size"), 0.0), actionability=0.6,
            confidence="high" if (f.get("q") or 1) < 0.01 and n >= 30 else "medium",
            subject=f"factor.{f['factor']}", evidence_={"n": n, "sentence": f.get("sentence")},
            action=_open("What moves your numbers", "drivers"),
            signature=f"{f.get('worse')}:{f.get('size')}"))
    return out


def _biomarkers(conn, today: date, off: List[dict]) -> List[dict]:
    out = []
    for m in off:
        latest = m.get("latest") or {}
        bad = m.get("unfavourable")
        word = "above" if m["status"] == "high" else "below"
        q = latest.get("quality")
        n = int((m.get("baseline") or {}).get("n") or 0)
        conf = "low" if q in ("low", "approximate") else "high" if n >= 14 and q == "good" \
            else "medium"
        out.append(item(
            f"biomarker.{m['key']}", "info" if bad is False else "finding",
            f"{m['name']} {word} your usual", m.get("explain") or "",
            f"Against your own {(m.get('baseline') or {}).get('window_days') or 30}-day range "
            f"({n} values).", "biomarkers",
            importance=0.3 if bad is False else 0.7 if bad else 0.55,
            actionability=0.3 if bad is False else 0.5, confidence=conf, metric_key=m["key"],
            subject=m["key"], evidence_={"n": n, "sentence": m.get("explain")},
            action=_open(m["name"], f"biomarker:{m['key']}"),
            signature=f"{m['status']}:{latest.get('date')}"))
    return out


def _last_night(conn, today: date) -> Optional[dict]:
    try:
        tab = outcomes.table(conn, days=2, today=today)
    except Exception:
        return None
    return tab[max(tab)] if tab else None


def _thermal(conn, today: date, last: Optional[dict]) -> List[dict]:
    frac = ((last or {}).get("vector") or {}).get("comfort_band_frac")
    if frac is None or frac >= 0.6:
        return []
    return [item(f"thermal.band.{last['date']}", "finding",
                 "The bed left your comfort range",
                 f"It was inside your comfort range {frac * 100:.0f}% of last night.",
                 "The bed's sensed temperature against the comfort band in force.", "thermal",
                 importance=0.6, actionability=0.4, confidence="medium",
                 metric_key="comfort_band_frac", subject="comfort_band",
                 action=_open("Last night", "last_night"), signature=last["date"])]


def _coverage(conn, today: date, last: Optional[dict]) -> List[dict]:
    out = []
    cov = (last or {}).get("coverage") or {}
    sig = cov.get("signal")
    low = cov.get("quality") == "low"
    # "partial" is only worth saying when the gap was actually seen (a known signal share)
    if last and cov.get("core_source") and (low or (cov.get("quality") == "partial"
                                                    and sig is not None)) \
            and (today - date.fromisoformat(last["date"])).days <= 1:
        body = ("Too little of it was measured, so it is left out of what the box learns."
                if low else "The night still counts, with less weight on what was missed.")
        if sig is not None:
            body += f" The Watch or the phone covered {sig * 100:.0f}% of it."
        if cov.get("missing"):
            body += " Missing: " + ", ".join(outcomes.COMPONENTS[k][0].lower()
                                             for k in cov["missing"]) + "."
        out.append(item(f"coverage.{last['date']}", "info", "Last night was only partly measured",
                        body, "Coverage score " + f"{cov.get('score', 0):.2f}" +
                        f" (needs {cov.get('threshold')}).", "coverage",
                        importance=0.5 if low else 0.35, actionability=0.5,
                        confidence="high", subject="coverage",
                        action=_open("Last night", "last_night"), signature=cov["quality"]))
    return out


def _experiments(repo, today: date, now: datetime, analysis: Optional[dict]) -> List[dict]:
    out = []
    conn = repo.conn
    for r in loop.results(conn, today):
        verdict = r.get("verdict")
        title = {"confirmed": "Your experiment found a difference",
                 "refuted": "Your experiment found no difference"}.get(
                     verdict, "Your experiment ended")
        out.append(item(f"experiment.result.{r['exp_id']}", "finding", title,
                        r.get("sentence") or "",
                        "Scored with the night-outcome score, cycle by cycle."
                        if r.get("scored_by") == "night_score" else
                        "Scored on the experiment's own measure, cycle by cycle.",
                        "experiments", importance=0.85, actionability=0.5,
                        confidence="high" if verdict else "low",
                        subject=f"factor.{r['factor']}" if r.get("factor")
                        else f"experiment.{r['exp_id']}",
                        evidence_={"n": r.get("n") or 0, "sentence": r.get("sentence")},
                        action=_open("Experiments", "experiments"), signature=str(verdict)))
    run = loop.running(repo)
    if run:
        out.append(item(f"experiment.running.{run['exp_id']}", "info",
                        f"Experiment running: {run['name']}",
                        f"Night {min(run['nights'], run['needed'])} of {run['needed']}. Follow "
                        "tonight's arm; the answer comes when both arms have their nights.",
                        "One experiment at a time keeps the comparison clean.", "experiments",
                        importance=0.4, actionability=0.5, confidence="high",
                        subject=f"experiment.{run['exp_id']}",
                        action=_open("Experiments", "experiments"),
                        signature=str(run["nights"] // 4)))
        return out
    try:
        p = loop.proposal(repo, now, analysis=analysis)
    except Exception:
        p = None
    if p:
        out.append(item(f"loop.propose.{p['factor']}", "action",
                        f"Test it: {p['name']}",
                        f"A {p['days']}-day experiment: \"{p['change']}\" against your usual, "
                        "judged on your night score.",
                        p.get("sentence") or "Your strongest confirmed driver.", "experiments",
                        importance=0.65, actionability=1.0, confidence="high",
                        subject=f"factor.{p['factor']}",
                        evidence_={"n": p.get("n") or 0, "sentence": p.get("sentence")},
                        action={"type": "start_experiment", "label": "Start the 2-week test",
                                "target": p["template"]}, signature=p["template"]))
    return out


def _records(conn, today: date, analysis: Optional[dict]) -> List[dict]:
    try:
        from sleepctl.learning import records
        rec = records.build(conn, today=today, findings=(analysis or {}).get("findings"))
    except Exception:
        return []
    out = []
    for key, s in (rec.get("streaks") or {}).items():
        cur, best = int(s.get("current") or 0), int(s.get("best") or 0)
        if cur >= 3 and cur >= best:
            out.append(item(f"record.streak.{key}", "info",
                            f"A personal best: {cur} in a row",
                            f"{s.get('label')}: {cur}, your longest run in {rec.get('days')} days.",
                            "Counted from your recorded nights.", "records", importance=0.45,
                            actionability=0.2, confidence="high", subject=f"streak.{key}",
                            action=_open("Records", "records"), signature=str(cur)))
    last = (today - timedelta(days=1)).isoformat()
    for b in rec.get("best_nights") or []:
        if b.get("date") == last:
            why = ", ".join(b.get("reasons") or []) or "Against your own 90-day range."
            out.append(item(f"record.best.{last}", "info",
                            "Last night was one of your best",
                            "One of your three best nights in 90 days.",
                            why[:1].upper() + why[1:], "records", importance=0.5,
                            actionability=0.2, confidence="medium", subject="best_night",
                            action=_open("Last night", "last_night"), signature=last))
    return out


def _reports(conn, today: date, now: datetime, active: Optional[str]) -> List[dict]:
    out = []
    try:
        if today.day <= 7:
            from sleepctl.learning import monthly_report
            rep = monthly_report.build(conn, today, active_experiment=active)
            focus = rep.get("focus") or {}
            if rep.get("metrics") and focus.get("title"):
                tpl = focus.get("template")
                out.append(item(
                    f"monthly.{(today - timedelta(days=today.day)).strftime('%Y-%m')}",
                    "action" if tpl else "info",
                    f"Your month: {focus['title']}", focus.get("text") or "",
                    rep.get("headline") or "The last 30 days against the 30 before.",
                    "reports", importance=0.55, actionability=0.8 if tpl else 0.4,
                    confidence="medium", subject="report.monthly",
                    action={"type": "start_experiment", "label": "Start the experiment",
                            "target": tpl} if tpl and not active
                    else _open("Monthly report", "/reports/monthly"),
                    signature=str(focus.get("key"))))
    except Exception:
        pass
    try:
        if today.weekday() in (6, 0):               # Sunday, Monday
            from sleepctl.learning import weekly_review
            wk_end = today if today.weekday() == 6 else today - timedelta(days=1)
            rv = weekly_review.build(conn, wk_end, active_experiment=active)
            sug = rv.get("suggestion") or {}
            if rv.get("nights", 0) >= 3 and sug.get("text"):
                tpl = sug.get("template")
                iso = wk_end.isocalendar()
                out.append(item(
                    f"weekly.{iso[0]}-w{iso[1]:02d}", "action" if tpl else "info",
                    "Your week of sleep", sug["text"],
                    rv.get("headline") or "The last 7 nights against the 4 weeks before.",
                    "reports", importance=0.5, actionability=0.8 if tpl else 0.4,
                    confidence="medium", subject="report.weekly",
                    action={"type": "start_experiment", "label": "Start the experiment",
                            "target": tpl} if tpl and not active
                    else _open("Weekly review", "weekly"), signature=str(sug.get("text"))))
    except Exception:
        pass
    return out


#: setup gap -> (the biomarker whose absence shows it, title, body, action)
SETUP = (
    ("wrist_temp_deviation", "Wear the Watch nightly for wrist temperature",
     "No wrist temperature for two weeks. It is the earliest sign of getting ill: wear the "
     "Watch to bed with Sleep Focus on.", _open("Watch setup", "setup:watch")),
    ("spo2_min", "Turn on blood-oxygen readings",
     "No overnight blood-oxygen readings for two weeks: turn on background Blood Oxygen on "
     "the Watch so the airway report can see dips.", _open("Watch setup", "setup:watch")),
    ("deceleration_capacity", "Overnight heartbeat capture is off",
     "Beat-by-beat markers (deceleration capacity, stable sleep) need the Watch's continuous "
     "overnight capture: start \"Going to sleep\" on the Watch.",
     _open("Watch setup", "setup:watch")),
)


def _setup(conn, today: date, analysis: Optional[dict]) -> List[dict]:
    out = []
    lo = (today - timedelta(days=14)).isoformat()
    try:
        have = {r[0] for r in conn.execute(
            "SELECT DISTINCT key FROM biomarkers WHERE date >= ?", (lo,)).fetchall()}
        any_bio = conn.execute("SELECT 1 FROM biomarkers LIMIT 1").fetchone() is not None
    except Exception:
        have, any_bio = set(), False
    if any_bio:
        for i, (key, title, body, action) in enumerate(SETUP):
            if key not in have:
                out.append(item(f"setup.{key}", "action", title, body,
                                "Nothing arrived for this marker in the last 14 days.", "setup",
                                importance=0.5 - 0.05 * i, actionability=0.9,
                                confidence="high", metric_key=key, subject=f"setup.{key}",
                                action=action, signature="missing"))
    try:
        n = conn.execute("SELECT COUNT(*) FROM context WHERE subjective_quality IS NOT NULL "
                         "AND date >= ?", ((today - timedelta(days=7)).isoformat(),)
                         ).fetchone()[0]
        nights = conn.execute("SELECT COUNT(*) FROM night_reference WHERE date >= ?",
                              ((today - timedelta(days=7)).isoformat(),)).fetchone()[0]
    except Exception:
        n, nights = None, 0
    if n == 0 and nights >= 3:
        out.append(item("setup.checkin", "action", "Tell the box how you slept",
                        "No morning check-in this week. Ten seconds a morning teaches the box "
                        "what a good night feels like to you.",
                        "The \"rested\" rating is part of the night score.", "setup",
                        importance=0.4, actionability=1.0, confidence="high",
                        subject="setup.checkin",
                        action={"type": "log", "label": "Check in", "target": "checkin"},
                        signature="missing"))
    # a factor a few logged days short of a verdict
    waiting = [w for w in (analysis or {}).get("not_enough") or []
               if w.get("factor") in ("caffeine", "alcohol", "late_meal")
               and 0 < min(w.get("n_with") or 0, w.get("n_without") or 0)]
    if waiting:
        w = max(waiting, key=lambda x: min(x["n_with"], x["n_without"]))
        need = int((analysis or {}).get("min_n") or 5) - min(w["n_with"], w["n_without"])
        target = {"caffeine": "caffeine", "alcohol": "drinks", "late_meal": "meal"}[w["factor"]]
        out.append(item(f"setup.log.{w['factor']}", "action",
                        f"{need} more logged night{'s' if need != 1 else ''} to learn "
                        f"what {w['label'].lower()} does",
                        f"Keep logging: {w['n_with']} nights with it and {w['n_without']} "
                        "without so far.",
                        "A personal effect needs 5 nights on each side.", "setup",
                        importance=0.35, actionability=0.9, confidence="high",
                        subject=f"factor.{w['factor']}",
                        action={"type": "log", "label": "Log it", "target": target},
                        signature=str(need)))
    return out


# ------------------------------------------------------------------ state, ranking
def _state(conn) -> Dict[str, dict]:
    try:
        ensure_schema(conn)
        rows = conn.execute("SELECT id, first_seen, signature, dismissed_signature, "
                            "snooze_until FROM insight_feed_state").fetchall()
    except Exception:
        return {}
    return {r[0]: {"first_seen": r[1], "signature": r[2], "dismissed_signature": r[3],
                   "snooze_until": r[4]} for r in rows}


def _sig(s: str) -> str:
    return hashlib.sha1(str(s).encode("utf-8", "replace")).hexdigest()[:12]


def rank(items: List[dict], state: Dict[str, dict], now: datetime, cap: int) -> List[dict]:
    """Score, hide dismissed / snoozed, de-duplicate, cap. Returns ranked raw items (with
    ``priority``); ``_new`` marks content not seen before."""
    today = now.date()
    scored = []
    hidden_subjects: set = set()
    for it in items:
        st = state.get(it["id"]) or {}
        sig = _sig(it["_signature"])
        snooze = st.get("snooze_until")
        hidden = st.get("dismissed_signature") in (sig, "*")   # "*": never listed before
        if snooze and not hidden:
            try:
                hidden = now < datetime.fromisoformat(snooze)
            except ValueError:
                hidden = False
        if hidden:
            hidden_subjects.add(it["_subject"])   # the same subject from another module too
            continue
        days = 0
        new = st.get("signature") != sig
        if not new and st.get("first_seen"):
            try:
                days = max(0, (today - date.fromisoformat(st["first_seen"][:10])).days)
            except ValueError:
                days = 0
        novelty = max(NOVELTY_FLOOR, 1.0 - NOVELTY_FADE_PER_DAY * days)
        pr = it["_importance"] * novelty * it["_actionability"] * CONFIDENCE[it["confidence"]]
        scored.append(dict(it, priority=round(pr, 3), _novelty=novelty, _new=new, _sig=sig))
    scored.sort(key=lambda x: (-x["priority"], x["id"]))
    # what an alert already says is not listed again, wherever it ranks
    covered = set()
    for it in scored:
        if it["kind"] == "alert":
            covered.update(it["_covers"])
    out, seen, per = [], set(hidden_subjects), {}
    for it in scored:
        subj = it["_subject"]
        if subj in seen or (subj in covered and it["kind"] != "alert"):
            continue
        seen.add(subj)                       # one item per subject: the strongest
        lim = PER_SOURCE.get(it["source"])
        if lim is not None and per.get(it["source"], 0) >= lim:
            continue
        covered.update(it["_covers"])
        per[it["source"]] = per.get(it["source"], 0) + 1
        out.append(it)
    return out[:max(0, int(cap))]


def public(it: dict) -> dict:
    """The contract's item: no ranking internals."""
    return {k: v for k, v in it.items() if not k.startswith("_")}


def _remember(conn, ranked: List[dict], now: datetime) -> None:
    try:
        for it in ranked:
            if not it.get("_new"):
                continue
            conn.execute(
                "INSERT INTO insight_feed_state (id, first_seen, signature, updated) VALUES "
                "(?,?,?,?) ON CONFLICT(id) DO UPDATE SET first_seen = excluded.first_seen, "
                "signature = excluded.signature, updated = excluded.updated",
                (it["id"], now.date().isoformat(), it["_sig"],
                 now.replace(microsecond=0).isoformat()))
        by: Dict[str, int] = {}
        for it in ranked:
            by[it["kind"]] = by.get(it["kind"], 0) + 1
        conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO "
                     "UPDATE SET value = excluded.value",
                     (KV_LAST, json.dumps({"items": len(ranked), "by_kind": by,
                                           "built": now.date().isoformat()})))
        conn.commit()
    except Exception:
        pass


def collect(repo, now: Optional[datetime] = None, extra: Optional[List[dict]] = None,
            use_cache: bool = True) -> List[dict]:
    """Every publisher's raw items (unranked)."""
    now = now or datetime.now()
    today = now.date()
    conn = repo.conn
    items: List[dict] = list(extra or [])
    try:
        from sleepctl.learning import drivers
        analysis = drivers.analyse(conn, today=today, use_cache=use_cache)
    except Exception:
        analysis = None
    try:
        loop.tick(repo, now)
    except Exception:
        pass
    last = _last_night(conn, today)
    active = (_safe(lambda: loop.running(repo)) or {}).get("name")
    for fn in (lambda: _drivers(conn, today, analysis),
               lambda: _biomarkers(conn, today, wiring.out_of_range(conn, today)),
               lambda: _thermal(conn, today, last),
               lambda: _coverage(conn, today, last),
               lambda: _experiments(repo, today, now, analysis),
               lambda: _records(conn, today, analysis),
               lambda: _reports(conn, today, now, active),
               lambda: _setup(conn, today, analysis),
               lambda: _hub(conn, today)):
        items += _safe(fn) or []
    return items


def _hub(conn, today: date) -> List[dict]:
    """Results of the things you tried from the brief (docs/HUB.md part 3)."""
    from sleepctl.hub import actions
    return actions.feed_items(conn, today)


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


def build(repo, now: Optional[datetime] = None, limit: int = 3,
          extra: Optional[List[dict]] = None, remember: bool = True,
          use_cache: bool = True) -> dict:
    """``GET /insights/feed``: ``{"generated", "items": [...], "more": int}`` (the contract in
    docs/INSIGHT_SPINE.md). ``extra`` = raw items the caller built with ``from_readiness`` /
    ``from_day_plan`` / ``from_illness``."""
    now = now or datetime.now()
    conn = repo.conn
    ranked = rank(collect(repo, now, extra, use_cache), _state(conn), now,
                  int(tunables.get(conn, "feed_cap")))
    if remember:
        _remember(conn, ranked, now)
    limit = max(0, int(limit))
    return {"generated": now.replace(microsecond=0).isoformat(),
            "items": [public(it) for it in ranked[:limit]],
            "more": max(0, len(ranked) - limit)}


def dismiss(conn, item_id: str, snooze_days: Optional[int] = None,
            now: Optional[datetime] = None) -> dict:
    """Hide an item: for ``snooze_days`` days, or (without) until its content changes."""
    now = now or datetime.now()
    ensure_schema(conn)
    iid = clean_id(item_id)
    row = conn.execute("SELECT signature FROM insight_feed_state WHERE id = ?", (iid,)).fetchone()
    sig = row[0] if row else None
    until = None
    if snooze_days is not None and int(snooze_days) > 0:
        until = (now + timedelta(days=int(snooze_days))).replace(microsecond=0).isoformat()
    conn.execute(
        "INSERT INTO insight_feed_state (id, first_seen, signature, dismissed_signature, "
        "snooze_until, updated) VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
        "dismissed_signature = excluded.dismissed_signature, "
        "snooze_until = excluded.snooze_until, updated = excluded.updated",
        (iid, now.date().isoformat(), sig, None if until else (sig or "*"), until,
         now.replace(microsecond=0).isoformat()))
    conn.commit()
    return {"ok": True}


# ------------------------------------------------------------------ the ONE thing for Home
def phase_of(now: datetime, session_running: bool = False) -> str:
    if session_running or now.hour >= 23 or now.hour < 5:
        return "night"
    if now.hour < 11:
        return "morning"
    if now.hour < 18:
        return "day"
    return "evening"


def now_view(now: datetime, *, session_running: bool = False, readiness: Optional[dict] = None,
             plan: Optional[dict] = None, audit: Optional[dict] = None,
             feed_items: Optional[List[dict]] = None, advice: Optional[dict] = None) -> dict:
    """``GET /insights/now``: ``{"phase", "headline", "detail", "primary_action"}``.
    morning: the readiness call; day: the next best action; evening: bedtime / wind-down;
    night: nothing."""
    phase = phase_of(now, session_running)
    out = {"phase": phase, "headline": None, "detail": None, "primary_action": None}
    if phase == "night":
        return out
    r, p = readiness or {}, plan or {}
    top = next((i for i in feed_items or [] if i.get("kind") in ("alert", "action")), None)
    if top and top.get("kind") == "alert":
        out.update(headline=top["title"], detail=top["body"],
                   primary_action=top.get("action"))
        return out
    if phase == "morning":
        if r.get("call"):
            out["headline"] = r["call"] + (f" · readiness {r['score']}"
                                           if r.get("score") is not None else "")
            out["detail"] = p.get("headline") or (_cap(r.get("advice")) + ".")
            out["primary_action"] = _open("Today", "today")
        elif p.get("headline"):
            out.update(headline=p["headline"], detail=(p.get("actions") or [None])[0],
                       primary_action=_open("Day plan", "day_plan"))
        return out
    if phase == "day":
        if top:
            out.update(headline=top["title"], detail=top["body"],
                       primary_action=top.get("action"))
        elif p.get("actions"):
            out.update(headline=p["actions"][0],
                       detail=p["actions"][1] if len(p["actions"]) > 1 else p.get("headline"),
                       primary_action=_open("Day plan", "day_plan"))
        return out
    # evening
    bed = (p.get("bedtime") or {})
    target = bed.get("target") or ((audit or {}).get("tonight") or {}).get("in_bed_by") \
        or (advice or {}).get("suggested_bed")
    wind = bed.get("wind_down") or ((audit or {}).get("tonight") or {}).get("lights_down_by")
    if target:
        out["headline"] = f"In bed by {target}"
        bits = []
        if wind:
            bits.append(f"Wind down from {wind}")
        if (advice or {}).get("regularity_note"):
            bits.append(advice["regularity_note"])
        out["detail"] = ". ".join(b.rstrip(".") for b in bits) + "." if bits else None
        out["primary_action"] = {"type": "open", "label": "Going to sleep", "target": "bedtime"}
    return out


def snapshot(conn) -> dict:
    """PUBLIC: how many items the last feed held, by kind, and how many are dismissed."""
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_LAST,)).fetchone()
        last = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        last = {}
    try:
        dismissed = conn.execute("SELECT COUNT(*) FROM insight_feed_state WHERE "
                                 "dismissed_signature IS NOT NULL OR snooze_until IS NOT NULL"
                                 ).fetchone()[0]
    except Exception:
        dismissed = 0
    return {"built": bool(last), "items": int(last.get("items") or 0),
            "by_kind": {k: int(v) for k, v in (last.get("by_kind") or {}).items()
                        if k in KINDS}, "dismissed": int(dismissed)}


__all__ = ["build", "collect", "rank", "dismiss", "item", "public", "now_view", "phase_of",
           "from_readiness", "from_day_plan", "from_illness", "snapshot", "KINDS",
           "PER_SOURCE"]
