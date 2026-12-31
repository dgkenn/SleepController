#!/usr/bin/env python3
"""One command that says what is wrong with SleepController, worst first, and where to look.

    python3 scripts/claude/triage.py              # fetch the public relay branches and CI, report
    python3 scripts/claude/triage.py --json
    python3 scripts/claude/triage.py --night 2026-12-30
    python3 scripts/claude/triage.py --file health.json    # offline: that report only

Reads the public ``health`` branch (latest.json), the ``night-data`` branch (night-*.json and,
when published, scorecard.json / usage.json / events.json) and, through ``gh api``, the latest CI
runs. Standard library only. Anything it cannot reach is listed as not checked, never as fine.

Adding a rule: write a function that takes a :class:`Ctx` and yields :func:`found` results (or
nothing), give it a row in ``RULES`` with the files to open, the test and the command.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPO_SLUG = "dgkenn/SleepController"
DEPLOY_BRANCH = "claude/confident-gates-rg7af0"
CRITICAL, PROBLEM, NOTICE = 3, 2, 1
LEVELS = {CRITICAL: "CRITICAL", PROBLEM: "PROBLEM", NOTICE: "NOTICE"}

STALE_MIN, DEAD_MIN = 20, 60          # publisher runs every 3 min; snapshots can lag ~10
DEPLOY_GRACE_MIN = 25
HR_PROBLEM, HR_CRITICAL = 0.5, 0.2    # share of in-night ticks that carry a heart rate
IN_BED_TICKS = 120                    # about an hour: shorter nights are not judged
WATCH_SILENT_H = 36                   # a whole night has passed with no Watch sample
HEALTH_SYNC_H = 24


# --------------------------------------------------------------------------- small helpers
def as_dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def as_list(v) -> list:
    return v if isinstance(v, list) else []


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse_time(s, naive_offset_s: float = 0.0):
    """An aware UTC datetime from an ISO string; naive stamps are box-local."""
    if not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc) - timedelta(seconds=naive_offset_s)
    return d.astimezone(timezone.utc)


def age_text(seconds) -> str:
    if seconds is None:
        return "age unknown"
    s = max(0.0, float(seconds))
    if s < 90:
        return f"{s:.0f} s ago"
    if s < 5400:
        return f"{s / 60:.0f} min ago"
    if s < 48 * 3600:
        return f"{s / 3600:.1f} h ago"
    return f"{s / 86400:.1f} days ago"


def clip(s, n: int = 220) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 3] + "..."


class Ctx:
    def __init__(self, health=None, nights=None, extras=None, ci=None, deploy=None,
                 now=None, night=None, notes=None):
        self.health = as_dict(health)
        self.nights = as_dict(nights)          # {"YYYY-MM-DD": night export}
        self.extras = as_dict(extras)          # {"scorecard"|"usage"|"events": parsed JSON}
        self.ci = ci                           # list of workflow runs, or None (not checked)
        self.deploy = deploy                   # {"sha": str, "committed": datetime} or None
        self.now = now or datetime.now(timezone.utc)
        self.night = night
        self.notes = list(notes or [])

    @property
    def report_age_s(self):
        t = parse_time(self.health.get("generated_utc"))
        return None if t is None else (self.now - t).total_seconds()

    def age_of(self, stamp, naive_offset_s: float = 0.0):
        t = parse_time(stamp, naive_offset_s)
        return None if t is None else (self.now - t).total_seconds()

    def check(self, cid: str) -> dict:
        for c in as_list(self.health.get("checks")):
            if as_dict(c).get("id") == cid:
                return c
        return {}

    def block(self, *path):
        v = self.health
        for k in path:
            v = as_dict(v).get(k)
        return v


def found(severity, what, evidence, cause, **override):
    """One finding. ``override`` may replace the row's files / test / run."""
    return dict(severity=severity, what=what, evidence=evidence, cause=cause, **override)


# --------------------------------------------------------------------------- rules
def rule_report(c):
    if not c.health:
        yield found(CRITICAL, "No health report could be read", "latest.json missing or not JSON",
                    "box off or offline, publisher failing, or the fetch failed (see notes)")
        return
    age = c.report_age_s
    if age is None:
        yield found(PROBLEM, "Health report has no readable time",
                    f"generated_utc={c.health.get('generated_utc')!r}", "publisher wrote a bad file")
    elif age > STALE_MIN * 60:
        yield found(CRITICAL if age > DEAD_MIN * 60 else PROBLEM,
                    "Health report is stale: the box may be down",
                    f"written {age_text(age)} (every ~3 min normally); everything below is that old",
                    "PC asleep/off/offline, watchdog task not running, or the git push failing")
    if c.health.get("error"):
        yield found(PROBLEM, "The box could not build a full health report",
                    clip(c.health.get("error")), "diagnostics failed to import or raised")


def rule_version(c):
    ran = str(c.block("version", "sha") or "")
    branch = c.block("version", "branch")
    if branch and branch != DEPLOY_BRANCH:
        yield found(PROBLEM, "The box is running another branch",
                    f"box branch {branch}, deploy branch {DEPLOY_BRANCH}", "manual checkout on the box")
    if not ran or not c.deploy or not c.deploy.get("sha"):
        return
    head = c.deploy["sha"]
    if head.startswith(ran) or ran.startswith(head):
        return
    committed = c.deploy.get("committed")
    age = None if committed is None else (c.now - committed).total_seconds()
    fresh = age is not None and age < DEPLOY_GRACE_MIN * 60
    yield found(NOTICE if fresh else PROBLEM,
                "A new version is on its way to the box" if fresh
                else "The box is not running the deploy branch's head",
                f"box {ran}, branch {head[:8]} committed {age_text(age)}",
                "self-updater still working" if fresh else
                "update deferred (someone in bed), replay gate or validation failed and it rolled "
                "back, or the updater is stuck")


#: check id -> (files, test) where the check's own module is not the whole story
CHECK_FILES = {
    "session_span": (["sleepctl/controller/bed_exit.py", "dashboard/daemon/live_daemon.py"],
                     "pytest tests/test_bed_exit.py tests/test_session_end_after_wake.py"),
    "preemption_ran": (["sleepctl/controller/wake_risk.py", "sleepctl/controller/precursor.py"],
                       "pytest tests/test_wake_prevention.py"),
    "preemption_dead_zone": (["sleepctl/controller/wake_risk.py", "sleepctl/controller/maintenance.py"],
                             "pytest tests/test_wake_prevention.py"),
    "staging_plausibility": (["sleepctl/controller/state_estimator.py", "docs/LIVE_STAGING_EVAL.md"],
                             "pytest tests/test_stage_consistency.py"),
    "prevention_timing": (["sleepctl/learning/prevention_timing.py", "sleepctl/controller/bed_delivery.py"],
                          "pytest tests/test_wake_prevention.py"),
    "bed_temperature": (["sleepctl/controller/thermal.py", "docs/THERMAL_WATER_LOOP_DEBUGGING.md"],
                        "pytest tests/test_bed_temp_reason.py"),
    "daemon_heartbeat": (["dashboard/daemon/live_daemon.py", "scripts/windows-watchdog.ps1"],
                         "pytest dashboard/api/tests/test_live_daemon.py"),
    "wake_alarm": (["dashboard/daemon/live_daemon.py", "sleepctl/adapters/eightsleep_cloud.py"],
                   "pytest tests/test_wake_alarm_delivery.py tests/test_pod_ring.py"),
    "verity_forwarder": (["scripts/verity_forwarder.py"],
                         "pytest tests/test_verity_forwarder_logging.py"),
}


def rule_checks(c):
    worst = False
    for chk in as_list(c.health.get("checks")):
        chk = as_dict(chk)
        status = chk.get("status")
        if status not in ("fail", "warn"):
            continue
        worst = True
        cid = str(chk.get("id") or "?")
        over = {}
        if cid in CHECK_FILES:
            files, test = CHECK_FILES[cid]
            over = {"files": ["dashboard/api/app/diagnostics.py"] + files, "test": test}
        yield found(CRITICAL if status == "fail" else PROBLEM,
                    f"Check {cid}: {chk.get('title') or cid}",
                    f"{status} {age_text(c.report_age_s)}: {clip(chk.get('detail') or '')}",
                    clip(chk.get("remedy") or "see the check's function (_check_...)"), **over)
    verdict = c.health.get("verdict")
    if verdict not in (None, "HEALTHY") and not worst:
        yield found(PROBLEM, f"Daemon verdict is {verdict}",
                    clip(c.health.get("headline") or "no headline"),
                    clip(c.health.get("primary_remedy") or "unknown"))


def rule_playbook(c):
    for m in as_list(c.health.get("playbook_matches")):
        pid = str(as_dict(m).get("id") or "?")
        note = ""
        cause = clip(as_dict(m).get("summary") or "see the entry's likely_cause and fix")
        severity = PROBLEM
        if pid == "calendar_ics_unreachable" and "no calendar configured" in str(
                c.check("calendar").get("detail")):
            severity, note = NOTICE, "; calendar check says none is configured"
            cause = ("likely a false match: the keyword 'ics' also matches words such as "
                     "'diagnostics' (see docs/KNOWN_ISSUES.md)")
        yield found(severity, f"Known-problem playbook matched: {pid}",
                    f"playbook_matches {age_text(c.report_age_s)}{note}", cause)


def rule_preflight(c):
    pf = as_dict(c.health.get("preflight"))
    if not pf:
        return
    if pf.get("available") is False:
        yield found(PROBLEM, "Preflight could not run", clip(pf.get("error") or "available=false"),
                    "sleepctl/preflight.py raised on the box")
        return
    verdict = pf.get("verdict")
    if verdict and verdict != "GO":
        items = as_list(pf.get("blocking")) + as_list(pf.get("degraded"))
        yield found(CRITICAL if verdict == "NO_GO" else PROBLEM, f"Tonight's preflight: {verdict}",
                    clip("; ".join(f"{as_dict(i).get('id')}: {as_dict(i).get('detail')}" for i in items)
                         or "no items listed"),
                    clip("; ".join(str(as_dict(i).get("remedy")) for i in items
                                   if as_dict(i).get("remedy")) or "see the items"))


def rule_bed(c):
    ctl = as_dict(c.health.get("controller"))
    age = age_text(c.report_age_s)
    delivery = as_dict(ctl.get("bed_delivery"))
    if delivery.get("state") == "failed":
        yield found(CRITICAL, "The bed did not take the last temperature sent",
                    f"bed_delivery={clip(json.dumps(delivery))} {age}",
                    "Eight Sleep cloud refused or ignored the write, or its schedule overrode it")
    pod = as_dict(ctl.get("pod"))
    for key, bad, text in (("online", False, "Pod is offline"), ("has_water", False, "Pod is out of water"),
                           ("needs_priming", True, "Pod needs priming"),
                           ("sensor_connected", False, "Pod cover sensor is not connected")):
        if pod.get(key) is bad:
            yield found(CRITICAL, text, f"controller.pod.{key}={bad} {age}", "hardware or its Wi-Fi")
    rep = as_dict(ctl.get("bed_report"))
    missed = num(rep.get("missed")) or 0
    if missed:
        yield found(PROBLEM, f"The bed missed {missed} of {rep.get('asked')} temperature requests",
                    f"night {rep.get('night')}: reached {rep.get('reached')}, slow {rep.get('slow')}, "
                    f"alerts {rep.get('alerts')}",
                    "cloud write not taken, the water too slow for the time given, or someone changed it")
    elif num(rep.get("slow")):
        yield found(NOTICE, f"The bed was slow {rep.get('slow')} time(s)",
                    f"night {rep.get('night')}: reach_min {rep.get('reach_min')}",
                    "water heating or cooling slower than expected")


def rule_alarm(c):
    alarm = as_dict(c.block("controller", "bed_alarm"))
    if alarm.get("state") == "still_on":
        yield found(CRITICAL, "An alarm turned off is still armed on the bed",
                    f"bed_alarm={clip(json.dumps(alarm))} {age_text(c.report_age_s)}",
                    "the skip did not take on the Pod (an alarm made in the Eight Sleep app)")


def _night_hr(night: dict):
    rows = [r for r in as_list(night.get("raw_samples"))
            if as_dict(r).get("controller_state") not in (None, "idle")]
    if len(rows) < IN_BED_TICKS:
        return None
    return sum(1 for r in rows if num(r.get("heart_rate"))) / len(rows), len(rows)


def rule_heart_rate(c):
    dates = [c.night] if c.night else sorted(c.nights, reverse=True)[:3]
    judged = [(d, _night_hr(as_dict(c.nights.get(d)))) for d in dates]
    judged = [(d, h) for d, h in judged if h]
    bad = [(d, h) for d, h in judged if h[0] < HR_PROBLEM]
    if not bad:
        return
    newest_bad = judged[0][1][0] < HR_PROBLEM
    worst = min(h[0] for _, h in bad)
    yield found(CRITICAL if newest_bad and worst < HR_CRITICAL else PROBLEM if newest_bad else NOTICE,
                "Little or no heart rate overnight" if newest_bad
                else "An earlier night had little heart rate",
                "; ".join(f"night {d}: heart rate on {h[0]:.0%} of {h[1]} ticks" for d, h in judged),
                "Watch stream not running (not worn, uncharged, app not started) and no armband backup")


def rule_watch(c):
    w = as_dict(c.health.get("wearable"))
    if not w:
        return
    hr = as_dict(w.get("hr_stage"))
    age = num(hr.get("age_s"))
    if age is not None and age + max(0.0, c.report_age_s or 0) > WATCH_SILENT_H * 3600:
        yield found(PROBLEM, "No live heart rate for more than a night",
                    f"last sample {age_text(age + max(0.0, c.report_age_s or 0))}; verdict "
                    f"{w.get('verdict')}; battery {w.get('battery_pct')}%",
                    "the Watch app is not streaming at bedtime (it starts only for a night at home)")
    problem = as_dict(w.get("watch_problem"))
    if problem.get("note"):
        yield found(PROBLEM, "The Watch says why it is not recording",
                    f"{clip(problem.get('note'))} ({age_text(c.age_of(problem.get('at')))})",
                    "see the note")


def rule_health_sync(c):
    ah = as_dict(c.health.get("apple_health"))
    if not ah or ah.get("error"):
        return
    age = c.age_of(ah.get("last_received"))
    if age is None:
        yield found(NOTICE, "No Apple Health upload on record", "apple_health.last_received empty",
                    "Health permission or the phone's upload never ran")
    elif age > HEALTH_SYNC_H * 3600:
        yield found(PROBLEM, "Apple Health has stopped syncing", f"last upload {age_text(age)}",
                    "phone app not opened, background refresh off, Health access revoked, or away")


def rule_staging(c):
    cons = as_dict(c.health.get("staging_consensus"))
    fitted = c.age_of(cons.get("fitted"))
    if fitted is not None and fitted > 72 * 3600:
        yield found(PROBLEM, "The sleep stager has not been refitted for days",
                    f"staging_consensus.fitted {age_text(fitted)}", "nightly fit failing or no new nights")
    trust = as_dict(c.block("controller", "staging_trust"))
    if trust and trust.get("trusted") is False:
        yield found(NOTICE, "Live sleep stages are not trusted to steer the bed",
                    f"{trust.get('reason')}",
                    "weak heart-rate coverage or a weak model; the gate is doing its job")


def rule_replay(c):
    gate = as_dict(c.health.get("replay_gate"))
    verdict = gate.get("verdict")
    if verdict in ("FAIL", "WARN"):
        yield found(CRITICAL if verdict == "FAIL" else NOTICE,
                    f"Replay gate {verdict} on the last update",
                    f"rules {gate.get('rules')}, counts {clip(json.dumps(gate.get('counts')))}",
                    "new code behaved badly on recorded nights (FAIL keeps the old code running)"
                    if verdict == "FAIL" else "too little data or time to judge fully")


#: top-level block -> (files, test) for an error found inside it
ERROR_FILES = {
    "biomarkers": (["sleepctl/biomarkers/engine.py"], "pytest tests/test_biomarker_engine.py"),
    "apple_health": (["dashboard/api/app/apple_health.py"],
                     "pytest dashboard/api/tests/test_apple_health.py"),
    "dreamt": (["scripts/dreamt_pipeline.py", "docs/DREAMT_TRAINING.md"],
               "pytest tests/test_dreamt_box_pipeline.py"),
    "data_center": (["dashboard/api/app/datacenter.py"],
                    "pytest dashboard/api/tests/test_datacenter_api.py"),
    "staging_consensus": (["sleepctl/learning/wearable_consensus.py"],
                          "pytest tests/test_staging_chain.py"),
}


def walk_errors(v, path=()):
    """Every non-empty ``error`` / ``*_error`` / ``errors`` anywhere below ``v``."""
    if isinstance(v, dict):
        for k, x in v.items():
            key = str(k)
            if key in ("log_tails", "checks", "app_crashes"):
                continue
            is_err = key in ("error", "errors") or key.endswith("_error")
            if is_err and ((isinstance(x, str) and x.strip()) or (key == "errors" and num(x))):
                yield path + (key,), x
            else:
                yield from walk_errors(x, path + (key,))
    elif isinstance(v, list):
        for i, x in enumerate(v):
            yield from walk_errors(x, path + (str(i),))


def rule_errors(c):
    seen = {}
    for source, data in [("health", c.health)] + sorted(c.extras.items()):
        for path, value in walk_errors(data):
            full = path if source == "health" else (source,) + path
            seen.setdefault((".".join(p for p in full if not p.isdigit()), str(value)), full[0])
    for (where, value), top in sorted(seen.items()):
        over = {}
        if top in ERROR_FILES:
            files, test = ERROR_FILES[top]
            over = {"files": files, "test": test}
        yield found(NOTICE if top == "dreamt" else PROBLEM, f"Error reported: {where}",
                    f"{clip(value, 160)!r} {age_text(c.report_age_s)}",
                    "a background job caught an exception; only its type is published", **over)


def rule_crashes(c):
    block = as_dict(c.health.get("app_crashes"))
    n = num(block.get("last_7_days"))
    if not n:
        return
    last = as_dict((as_list(block.get("recent")) or [{}])[0])
    builds = sorted({str(as_dict(r).get("build")) for r in as_list(block.get("recent"))})
    yield found(PROBLEM, f"The iPhone app crashed {n} time(s) in 7 days",
                f"latest {age_text(c.age_of(last.get('at')))}, build {last.get('build')}, "
                f"{last.get('exception')}; builds seen {', '.join(builds)}",
                "see the frames in app_crashes.recent (offsets, not symbolicated)")


def rule_ci(c):
    latest = {}
    for run in c.ci or []:
        run = as_dict(run)
        if run.get("conclusion") not in ("success", "failure", "timed_out", "startup_failure"):
            continue
        if run.get("name") == "CI retry":
            continue
        key = (str(run.get("name")), str(run.get("head_branch")))
        when = str(run.get("created_at") or "")
        if key not in latest or when > str(latest[key].get("created_at") or ""):
            latest[key] = run
    for (name, branch), run in sorted(latest.items()):
        if run.get("conclusion") == "success":
            continue
        newer = any(as_dict(r).get("status") not in (None, "completed") and as_dict(r).get("name") == name
                    and as_dict(r).get("head_branch") == branch
                    and str(as_dict(r).get("created_at")) > str(run.get("created_at"))
                    for r in c.ci or [])
        age = c.age_of(run.get("created_at"))
        if age is not None and age > 7 * 86400:
            continue
        sev = CRITICAL if branch == DEPLOY_BRANCH else PROBLEM if branch == "claude/glitch-test" else NOTICE
        yield found(sev, f"CI is red: {name} on {branch}",
                    f"run {run.get('id')} {str(run.get('head_sha'))[:8]} {age_text(age)}"
                    + ("; a newer run is still going" if newer else ""),
                    "a test or build failed (or no Mac ever picked the job up: check annotations)",
                    run=f"gh api repos/{REPO_SLUG}/actions/runs/{run.get('id')}/jobs "
                        "--jq '.jobs[]|[.id,.name,.conclusion]|@tsv'  # then "
                        f"gh api repos/{REPO_SLUG}/check-runs/JOB_ID/annotations")


def _evening(c):
    for src in (c.health.get("evening_check"), c.extras.get("events"), c.extras.get("usage")):
        d = as_dict(src)
        d = d if ("items" in d or "states" in d) and "checked_at" in d else as_dict(d.get("evening_check"))
        if d:
            return d
    return {}


def rule_evening(c):
    ev = _evening(c)
    items = as_list(ev.get("items")) or [       # the public report has states only, no wording
        {"key": k, "state": v, "detail": f"{k} is {v}", "fix": "wording: GET /evening-check"}
        for k, v in as_dict(ev.get("states")).items()]
    bad = [as_dict(i) for i in items if as_dict(i).get("state") in ("fail", "warn")]
    if not bad:
        return
    age = c.age_of(ev.get("checked_at"))
    if age is not None and age > 30 * 3600:
        return
    for i in bad:
        yield found(CRITICAL if i.get("state") == "fail" else PROBLEM,
                    f"Tonight's check: {i.get('title') or i.get('key')}",
                    f"{clip(i.get('detail'))} (checked {age_text(age)})", clip(i.get("fix") or "see the item"))


def rule_look_ahead(c):
    la = as_dict(as_dict(c.health.get("controller")).get("look_ahead"))
    if la.get("error"):
        yield found(PROBLEM, "Look-ahead steering could not be read", clip(la["error"]),
                    "steer_skill.policy raised; the moves stay at watch")
    off = [f"{k}: {clip(as_dict(v).get('why') or 'no reason given')}" for k, v in as_dict(la.get("moves")).items()
           if as_dict(v).get("status") == "off"]
    if off:
        yield found(NOTICE, f"Look-ahead moves switched off: {len(off)}", "; ".join(off),
                    "its own record says it did not help (expected behaviour, not a fault)")


def rule_scorecard(c):
    card = c.extras.get("scorecard") or c.health.get("scorecard")
    for i in as_list(as_dict(card).get("items")):
        i = as_dict(i)
        if i.get("change") == "worse":
            changes = "; ".join(f"{as_dict(x).get('date')} {as_dict(x).get('text')}"
                                for x in as_list(as_dict(card).get("changes"))[:3])
            yield found(PROBLEM, f"Worse than the last weeks: {i.get('label') or i.get('key')}",
                        f"this week {i.get('value')} vs {i.get('before')} {i.get('unit') or ''} "
                        f"({i.get('nights')} nights)",
                        clip("shipped recently: " + changes if changes else "compare what changed"))


def rule_events(c):
    events = c.extras.get("events")
    rows = as_list(events) or as_list(as_dict(events).get("events"))
    bad = []
    for e in rows:
        e = as_dict(e)
        if str(e.get("level") or e.get("severity")).lower() in ("error", "critical"):
            age = c.age_of(e.get("ts") or e.get("at"))
            if age is None or age < 36 * 3600:
                bad.append(e)
    if bad:
        codes = sorted({str(e.get("code") or e.get("kind") or e.get("source")) for e in bad})
        yield found(PROBLEM, f"{len(bad)} error event(s) in the last day",
                    "codes: " + ", ".join(codes)[:200], "see events.json on night-data")


def _play(files, test, run):
    return {"files": files, "test": test, "run": run}


_SHOW = "git show origin/health:latest.json | python3 -m json.tool"
_NIGHT = "git show origin/night-data:night-YYYY-MM-DD.json | python3 -m json.tool | less"

#: area -> (rule, what to open, what to run). The order is the tie-break within a severity.
RULES = [
    ("health report", rule_report, _play(
        ["scripts/publish-health.ps1", "dashboard/api/app/health_snapshot.py", "scripts/windows-watchdog.ps1"],
        "pytest dashboard/api/tests/test_health_snapshot.py",
        "git fetch origin health && git log -3 --format='%ci %s' origin/health")),
    ("preflight", rule_preflight, _play(
        ["sleepctl/preflight.py", "docs/PREFLIGHT_AND_MONITORING.md"], "pytest tests/test_preflight.py", _SHOW)),
    ("bed delivery", rule_bed, _play(
        ["sleepctl/controller/bed_delivery.py", "dashboard/api/app/bed_report.py",
         "dashboard/daemon/live_daemon.py"],
        "pytest dashboard/api/tests/test_bed_delivery_daemon.py dashboard/api/tests/test_bed_report.py",
        _SHOW)),
    ("alarm", rule_alarm, _play(
        ["dashboard/daemon/live_daemon.py", "sleepctl/adapters/eightsleep_cloud.py"],
        "pytest dashboard/api/tests/test_alarm_off_everywhere.py tests/test_pod_ring.py", _SHOW)),
    ("daemon and checks", rule_checks, _play(
        ["dashboard/api/app/diagnostics.py"], "pytest dashboard/api/tests/test_diagnostics.py", _SHOW)),
    ("heart-rate coverage", rule_heart_rate, _play(
        ["ios/Watch/HeartStreamer.swift", "dashboard/api/app/night_source.py", "docs/NO_WATCH.md"],
        "pytest dashboard/api/tests/test_watch_coverage.py dashboard/api/tests/test_night_source.py", _NIGHT)),
    ("Watch stream", rule_watch, _play(
        ["ios/Watch/HeartStreamer.swift", "ios/Shared/AutoOpen.swift", "ios/Watch/WatchModel.swift"],
        "pytest dashboard/api/tests/test_watch_coverage.py", _SHOW)),
    ("deployed version", rule_version, _play(
        ["scripts/windows-watchdog.ps1", "sleepctl/eval/update_gate.py", "docs/CLAUDE_REMOTE_OPS.md"],
        "pytest tests/test_watchdog_last_known_good.py tests/test_watchdog_replay_gate.py",
        "git fetch origin health && git show origin/health:latest.json | grep -A3 '\"version\"'")),
    ("replay gate", rule_replay, _play(
        ["sleepctl/eval/update_gate.py", "scripts/replay_verify.py"],
        "pytest dashboard/api/tests/test_update_gate.py", _SHOW)),
    ("CI", rule_ci, _play(
        [".github/workflows/ios.yml", ".github/workflows/box-windows.yml", "ios/scripts/ci_build.sh"],
        "read the failing job's annotations", "scripts/claude/watch_run.sh RUN_ID")),
    ("iPhone crashes", rule_crashes, _play(
        ["dashboard/api/app/app_crashes.py", "ios/CLAUDE.md", "docs/KNOWN_ISSUES.md"],
        "pytest dashboard/api/tests/test_app_crashes.py", _SHOW)),
    ("tonight's check", rule_evening, _play(
        ["ios/Shared/EveningCheck.swift", "dashboard/api/app/services.py"],
        "pytest tests/test_preflight.py", _SHOW)),
    ("Apple Health sync", rule_health_sync, _play(
        ["dashboard/api/app/apple_health.py", "docs/APPLE_WATCH.md"],
        "pytest dashboard/api/tests/test_apple_health.py", _SHOW)),
    ("sleep staging", rule_staging, _play(
        ["sleepctl/learning/wearable_consensus.py", "sleepctl/learning/personal_staging.py",
         "docs/LIVE_STAGING_EVAL.md"],
        "pytest tests/test_staging_chain.py tests/test_staging_metrics.py", _SHOW)),
    ("errors in the report", rule_errors, _play(
        ["dashboard/api/app/health_snapshot.py"],
        "pytest dashboard/api/tests/test_health_snapshot.py", _SHOW)),
    ("known problems", rule_playbook, _play(
        ["sleepctl/diagnostics_playbook.py"], "pytest tests/test_diagnostics_playbook.py", _SHOW)),
    ("look-ahead steering", rule_look_ahead, _play(
        ["docs/LOOK_AHEAD.md", "sleepctl/learning/steer_skill.py", "sleepctl/controller/look_ahead.py"],
        "pytest tests/test_look_ahead.py", _SHOW)),
    ("weekly scorecard", rule_scorecard, _play(
        ["sleepctl/insight/scorecard.py", "sleepctl/insight/night_facts.py", "ops/changes.json"],
        "pytest tests/", "git show origin/night-data:scorecard.json")),
    ("events", rule_events, _play(
        ["dashboard/api/app/night_export.py", "scripts/publish-night-data.ps1"],
        "pytest dashboard/api/tests/test_night_export.py", "git show origin/night-data:events.json")),
]


def has_data(area: str, c: Ctx) -> bool:
    """Whether there was anything for this area to judge: no data is never 'fine'."""
    h = c.health
    need = {
        "health report": bool(h), "preflight": bool(h.get("preflight")),
        "bed delivery": bool(h.get("controller")),
        "alarm": bool(c.block("controller", "bed_alarm")),
        "daemon and checks": bool(h.get("checks")),
        "heart-rate coverage": any(_night_hr(as_dict(n)) for n in c.nights.values()),
        "Watch stream": bool(h.get("wearable")),
        "deployed version": bool(h.get("version")) and bool(c.deploy),
        "replay gate": bool(h.get("replay_gate")), "CI": bool(c.ci),
        "iPhone crashes": bool(h.get("app_crashes")), "tonight's check": bool(_evening(c)),
        "Apple Health sync": bool(h.get("apple_health")),
        "sleep staging": bool(h.get("staging_consensus")),
        "errors in the report": bool(h), "known problems": "playbook_matches" in h,
        "look-ahead steering": bool(c.block("controller", "look_ahead")),
        "weekly scorecard": bool(c.extras.get("scorecard") or h.get("scorecard")),
        "events": bool(c.extras.get("events")),
    }
    return need.get(area, False)


def evaluate(c: Ctx) -> dict:
    findings, fine, skipped = [], [], []
    for order, (area, rule, play) in enumerate(RULES):
        try:
            got = list(rule(c))
        except Exception as exc:          # a rule must never take the report down with it
            got = [found(NOTICE, f"Triage rule '{area}' failed", f"{type(exc).__name__}: {clip(exc, 120)}",
                         "unexpected data shape", files=["scripts/claude/triage.py"],
                         test="pytest tests/test_claude_tools.py", run=_SHOW)]
        for f in got:
            row = {"area": area, "order": order, **play, **f}
            row["files"] = [p for p in row["files"] if os.path.exists(os.path.join(ROOT, p))]
            findings.append(row)
        if not got:
            (fine if has_data(area, c) else skipped).append(area)
    findings.sort(key=lambda f: (-f["severity"], f["order"]))
    for f in findings:
        del f["order"]
        f["level"] = LEVELS[f["severity"]]
    return {"generated_utc": c.health.get("generated_utc"), "report_age_s": c.report_age_s,
            "verdict": c.health.get("verdict"), "version": c.block("version", "sha"),
            "freeze": freeze_note(c.now.date()), "findings": findings, "fine": fine,
            "not_checked": skipped, "notes": c.notes}


def freeze_note(today: date):
    try:
        with open(os.path.join(ROOT, "ops", "freeze.json"), encoding="utf-8") as fh:
            f = json.load(fh)
        lo, hi = date.fromisoformat(f["from"]), date.fromisoformat(f["to"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if today > hi:
        return None
    return f"{'ON' if today >= lo else 'coming'}: fixes only {lo} to {hi} (ops/freeze.json)"


def render(r: dict) -> str:
    out = [f"SleepController triage -- box report {age_text(r['report_age_s'])}, "
           f"verdict {r['verdict']}, running {r['version']}"]
    if r["freeze"]:
        out.append(f"Feature freeze {r['freeze']}")
    out += [f"note: {n}" for n in r["notes"]]
    if not r["findings"]:
        out.append("\nNo issues found.")
    for i, f in enumerate(r["findings"], 1):
        out += [f"\n{i}. [{f['level']}] {f['what']}",
                f"   evidence: {f['evidence']}",
                f"   likely:   {f['cause']}",
                f"   open:     {', '.join(f['files']) or '-'}",
                f"   test:     {f['test']}",
                f"   run:      {f['run']}"]
    if r["fine"]:
        out.append("")
        out += [f"Looks fine: {a}" for a in r["fine"]]
    if r["not_checked"]:
        out.append("Not checked (no data): " + ", ".join(r["not_checked"]))
    return "\n".join(out)


# --------------------------------------------------------------------------- fetching
def _run(args, timeout=90):
    try:
        p = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", type(exc).__name__
    return p.returncode, p.stdout, p.stderr


def _show_json(ref_path: str):
    code, out, _ = _run(["git", "show", ref_path])
    if code:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def fetch(night: str | None = None) -> Ctx:
    notes = []
    for branch in ("health", "night-data", DEPLOY_BRANCH):
        code, _, _ = _run(["git", "fetch", "-q", "origin",
                           f"+refs/heads/{branch}:refs/remotes/origin/{branch}"])
        if code:
            notes.append(f"could not fetch '{branch}': using what was fetched before, if anything")
    health = _show_json("origin/health:latest.json")

    _, listing, _ = _run(["git", "ls-tree", "--name-only", "origin/night-data"])
    names = listing.split()
    dates = sorted((m.group(1) for n in names if (m := re.fullmatch(r"night-(\d{4}-\d\d-\d\d)\.json", n))),
                   reverse=True)
    wanted = [night] if night else dates[:4]
    nights = {d: n for d in wanted if (n := _show_json(f"origin/night-data:night-{d}.json"))}
    if night and night not in nights:
        notes.append(f"no night-data for {night} (published: {dates[-1] if dates else '-'} to "
                     f"{dates[0] if dates else '-'})")
    extras = {k: v for k in ("scorecard", "usage", "events")
              if f"{k}.json" in names and (v := _show_json(f"origin/night-data:{k}.json")) is not None}

    deploy = None
    code, out, _ = _run(["git", "log", "-1", "--format=%H %cI", f"origin/{DEPLOY_BRANCH}"])
    if not code and len(out.split()) == 2:
        sha, when = out.split()
        deploy = {"sha": sha, "committed": parse_time(when)}

    ci = None
    code, out, _ = _run(["gh", "api", f"repos/{REPO_SLUG}/actions/runs?per_page=60"], timeout=60)
    if not code:
        try:
            ci = json.loads(out)["workflow_runs"]
        except (ValueError, KeyError, TypeError):
            pass
    if ci is None:
        notes.append("CI not checked: gh api unavailable")
    return Ctx(health, nights, extras, ci, deploy, night=night, notes=notes)


def from_file(path: str, night: str | None = None) -> Ctx:
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            health = json.load(fh)
    except (OSError, ValueError):
        health = None
    return Ctx(health, night=night, notes=["offline (--file): night data, deploy branch and CI not read"])


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):     # a Windows console must not die on a stray character
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="What is wrong with SleepController, and where to look.")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--night", metavar="YYYY-MM-DD")
    ap.add_argument("--file", metavar="health.json", help="offline: judge this report only")
    a = ap.parse_args(argv)
    if a.night and not re.fullmatch(r"\d{4}-\d\d-\d\d", a.night):
        ap.error("--night takes YYYY-MM-DD")
    result = evaluate(from_file(a.file, a.night) if a.file else fetch(a.night))
    print(json.dumps(result, indent=2, default=str) if a.json else render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
