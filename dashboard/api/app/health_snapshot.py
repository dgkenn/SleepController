"""Health-snapshot publisher for the always-on Windows control machine.

The machine can PUSH to GitHub but the operator (off-site) can't reach the machine's
Tailscale funnel. So this module turns the operational self-diagnosis battery
(``app.diagnostics.run_diagnostics``) into a small, SCRUBBED JSON snapshot that
``scripts/publish-health.ps1`` commits to a public ``health`` branch of the same repo.
An off-box Claude then reads the machine's operational health straight from GitHub.

What's published is OPERATIONAL ONLY -- component up/down, heartbeat/tick ages, water
loop, thermal response, cloud errors, log sizes, credential PRESENCE (never values). No
passwords/tokens/emails, no HR/HRV/biometrics. ``run_diagnostics`` already avoids those,
but this module adds a belt-and-suspenders ``scrub`` pass so nothing secret-shaped can ever
leak into the public branch even if a future check starts echoing a value it shouldn't.

Everything here is defensive in the same spirit as ``diagnostics.py``: a diag hiccup, an
import failure, a bad db path -- none of it should stop a snapshot from being written. On a
hard failure ``write_snapshot`` still writes a minimal error snapshot to ``out_path`` before
signalling failure via ``SystemExit(1)`` (the PS layer decides success by exit code).
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone

# diagnostics.py is itself defensive (never raises out of run_diagnostics), so importing it at
# module top is safe -- but every CALL is still guarded so a broken import at runtime can't stop
# a snapshot from being written.
try:
    from app.diagnostics import run_diagnostics as _run_diagnostics
except Exception:  # pragma: no cover - import-time defensiveness
    _run_diagnostics = None


SCHEMA = "sleepctl.health/v1"

# ------------------------------------------------------------------ scrub (belt-and-suspenders)
# Dict keys whose VALUE must always be redacted regardless of shape (case-insensitive substring).
_SECRET_KEY_SUBSTRINGS = (
    "password", "secret", "token", "email", "recipient", "authorization", "cookie", "bearer",
    # the phone alarm's credentials: the ntfy topic, the Pushover user key and receipts
    "topic", "user_key", "receipt",
)

# String VALUES that LOOK secret-shaped get replaced wholesale with "[redacted]". Kept
# conservative so ordinary words / short git shas / statuses ("ok") are never mangled.
_SECRET_VALUE_PATTERNS = (
    # email address
    re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    # age1... public/secret key (bech32-ish; age keys are long)
    re.compile(r"age1[0-9a-z]{16,}", re.IGNORECASE),
    # bearer / authorization header value
    re.compile(r"\b(?:bearer|authorization)\b\s*[:=]?\s*\S+", re.IGNORECASE),
    # JWT: three dot-separated base64url segments starting with the classic eyJ header
    re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"),
    # any run of 32+ hex chars (api keys, full sha256/hmac, session ids, ...)
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    # inline password=/pwd=/secret=/token= style secrets
    re.compile(r"(?i)\b(?:password|passwd|pwd|secret|token|api[_\-]?key)\s*=\s*\S+"),
    # the phone alarm's generated ntfy topic (see app.phone_alarm.generate_topic)
    re.compile(r"sleepctl-[A-Za-z0-9_\-]{16,}"),
)

_REDACTED = "[redacted]"


def _key_is_secret(key) -> bool:
    if not isinstance(key, str):
        return False
    low = key.lower()
    return any(sub in low for sub in _SECRET_KEY_SUBSTRINGS)


def _scrub_string(value: str) -> str:
    for pat in _SECRET_VALUE_PATTERNS:
        if pat.search(value):
            return _REDACTED
    return value


def scrub(obj):
    """Recursively return a NEW structure with secret-shaped data redacted.

    - The value of any dict key whose name contains a secret substring
      (password/secret/token/email/recipient/authorization/cookie/bearer) becomes "[redacted]".
    - Any string value that matches a secret-shaped pattern (email, age1 key, bearer/auth
      header, JWT, 32+ hex run, inline password=) becomes "[redacted]".
    - Everything else (ordinary words, numbers, booleans, None, short hex like a 7-char git
      sha, statuses like "ok") is preserved unchanged.

    Never mutates ``obj`` in place -- builds and returns new containers.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _key_is_secret(k):
                out[k] = _REDACTED
            else:
                out[k] = scrub(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [scrub(v) for v in obj]
    if isinstance(obj, str):
        return _scrub_string(obj)
    # int / float / bool / None / other scalars pass through untouched
    return obj


# ------------------------------------------------------------------ snapshot assembly
# Per-check whitelist: copy ONLY these five keys from each diagnostics check.
_CHECK_KEYS = ("id", "title", "status", "detail", "remedy")
# Per-playbook-match whitelist: copy only these scalar/string fields if present.
_PLAYBOOK_KEYS = ("id", "title", "summary", "severity", "remedy", "confidence")


def _iso(now: datetime | None) -> str:
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


#: Checks whose detail quotes the night's sleep (stage minutes / percentages): the public
#: snapshot keeps their status and title and drops the detail. The local dashboard and the
#: token-gated /diag keep it whole.
_PERSONAL_DETAIL_CHECKS = frozenset({"staging_plausibility"})

#: Stage minutes ("rem (196.5 min)", "deep 42 min") are a night's sleep data: never public,
#: whichever check's text they turn up in.
_STAGE_MINUTES = re.compile(
    r"\b(deep|rem|light|core|awake|wake|n1|n2|n3)(\s*\(?\s*)\d+(?:\.\d+)?\s*min\)?", re.I)


def _scrub(text):
    if not isinstance(text, str):
        return text
    return _STAGE_MINUTES.sub(lambda m: f"{m.group(1)} (withheld)", text)


def _copy_checks(checks) -> list:
    out = []
    if not isinstance(checks, list):
        return out
    for c in checks:
        if not isinstance(c, dict):
            continue
        entry = {k: c.get(k) for k in _CHECK_KEYS}
        if c.get("id") in _PERSONAL_DETAIL_CHECKS:
            if entry.get("detail"):
                entry["detail"] = "detail withheld from the public snapshot (personal sleep data)"
            if entry.get("remedy"):
                entry["remedy"] = "see the dashboard's diagnostics (personal sleep data)"
        for k in ("title", "detail", "remedy"):
            entry[k] = _scrub(entry.get(k))
        out.append(entry)
    return out


def _copy_playbook_matches(matches) -> list:
    out = []
    if not isinstance(matches, list):
        return out
    for m in matches:
        if not isinstance(m, dict):
            continue
        entry = {k: m[k] for k in _PLAYBOOK_KEYS if k in m}
        out.append(entry)
    return out


#: Operational log tails published alongside the checks. Checks say WHAT is wrong; these say WHY,
#: and without them a remote operator has to ask someone to read a file off the box -- which is
#: exactly the loop this whole GitHub relay exists to remove. 2026-08-28: the wearable had been
#: silent for 26 h and the only record of what the BLE bridge was actually seeing each scan
#: ("no Polar/HR sensor found" vs "connecting to AA:BB..." vs a PMD refusal) sat in .run\verity.log
#: where nothing could reach it.
#:
#: Operational only, and everything still goes through ``scrub`` afterwards like every other
#: field. These logs carry device addresses and connection state, never physiology -- the
#: forwarder POSTs samples onward rather than logging them, and it already redacts the ingest
#: token (see verity_forwarder._redact).
_LOG_TAILS = (
    ("verity", "verity.log", 40),
    # The publisher's own log, so a snapshot that arrives late can explain WHY it was late. The
    # watchdog has fired publish-health every 3 minutes since that interval was lowered, yet
    # snapshots kept landing ~10 minutes apart -- and nothing published could say whether the
    # runs were failing, colliding with the night-data push, or not being fired at all.
    ("health_publish", "health-publish.log", 12),
    ("watchdog", "watchdog.log", 12),
    # The daemon's stderr: where a wedged event loop's thread stacks land (live_daemon's
    # faulthandler), and where an exception that escapes the loop is printed.
    ("daemon_err", "daemon.err", 40),
    # The DREAMT / MESA pipelines' own output (counts, stages and tracebacks; they never print
    # credentials, and the whole snapshot is scrubbed on top). A pipeline that dies before it
    # writes its status file is otherwise invisible.
    ("dreamt", "dreamt.log", 12),
    ("dreamt_err", "dreamt.err.log", 20),
    ("mesa_err", "mesa.err.log", 12),
    ("verity_err", "verity.err", 10),
    # The web UI's own output. A dashboard that will not load is invisible in every other
    # signal here -- port 3000 answers, the build is current, every check is green -- so the
    # only place the reason can appear is next.js's own stdout/stderr.
    ("web", "web.log", 15),
    ("web_err", "web.err", 15),
    # The controller's own log: alarm writes and their refusals, wake-ramp starts, session
    # restores. "The alarm doesn't work" (2026-09-19) could not be checked from off-box because
    # the one log that records the alarm write was the one log not published.
    ("daemon", "daemon.log", 20),
    ("daemon_err", "daemon.err", 10),
)


#: Log lines that carry the night's sleep itself: never public. Bed exits (the path light), sleep
#: onset and its heart-rate reference, the night summary ("onset 23:41, deep 42 / REM 61 /
#: light 120 min"), a quad tap meaning "I'm awake", the smart-wake time, waking. Deliberately
#: broad: losing an operational line that merely mentions "onset" costs little; publishing a
#: night's sleep times on a public branch cannot be undone.
_PERSONAL_LOG_LINE = re.compile(
    r"path light|out of bed|back in bed|onset|\bdeep\b|\brem\b|\blight\s+\d+(?:\.\d+)?\s*min"
    r"|asleep|awake at|i'?m awake|quad.?tap|smart.?wake|\bwoke|wake ?up at|\bhypnogram",
    re.I)


def _public_log_line(line: str) -> str | None:
    """A log line as published, or None when it carries personal sleep data."""
    if not line.strip() or _PERSONAL_LOG_LINE.search(line):
        return None
    return _scrub(line)


#: The only onset fields the public snapshot keeps: whether onset is confirmed and the shape
#: of the evidence. Never the heart-rate reference or the times (run start, last break).
_PUBLIC_ONSET_KEYS = ("confirmed", "run_len", "signals")


def _public_onset(onset):
    if not isinstance(onset, dict):
        return None
    return {k: onset.get(k) for k in _PUBLIC_ONSET_KEYS if k in onset}


def _log_tails(run_dir: str | None) -> dict:
    """Last N lines of each operational log, best-effort. Never raises, never blocks publishing."""
    out: dict = {}
    if not run_dir:
        # publish-health.ps1 invokes this with (db_path, out_path) and no run_dir, so it arrives
        # None in production -- resolving the same default diagnostics uses is what makes this
        # work on the real box rather than only when a caller happens to pass one.
        try:
            from app.diagnostics import _default_run_dir
            run_dir = _default_run_dir()
        except Exception:
            db = os.environ.get("SLEEPCTL_DB", "")
            run_dir = os.path.join(os.path.dirname(db) if db else os.getcwd(), ".run")
    if not run_dir:
        return out
    try:
        from app.diagnostics import read_tail_lines
    except Exception:
        def read_tail_lines(path, n):
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                return fh.readlines()[-n:]
    for label, name, n in _LOG_TAILS:
        path = os.path.join(run_dir, name)
        try:
            # Only the end of the file: daemon.log grows for as long as the daemon runs.
            lines = read_tail_lines(path, n)
            text = [kept for kept in (_public_log_line(ln.rstrip("\n")) for ln in lines)
                    if kept is not None]
            if text:
                out[label] = text
        except FileNotFoundError:
            continue
        except Exception as exc:
            out[label] = [f"<unreadable: {exc!r}>"]
    return out



def _lan_url(run_dir: str | None) -> str | None:
    """The http://<lan-ip>:3000 the watchdog last recorded, so the address to open is visible
    from off-box. A private address is not a secret and reaches nothing from the internet."""
    import json as _json
    try:
        if not run_dir:
            from app.diagnostics import _default_run_dir
            run_dir = _default_run_dir()
        with open(os.path.join(run_dir, "lan.state"), "r", encoding="utf-8-sig") as fh:
            return (_json.load(fh) or {}).get("url")
    except Exception:
        return None


def _learning_block(repo) -> dict:
    """Recovery-score coverage and the standing experiment program: counts, names, statuses."""
    out = {}
    try:
        from sleepctl.learning import recovery
        out["recovery"] = recovery.snapshot(repo.conn)
    except Exception as exc:
        out["recovery"] = {"error": type(exc).__name__}
    try:
        from sleepctl.learning import auto_experiments
        out["experiments"] = auto_experiments.snapshot(repo)
    except Exception as exc:
        out["experiments"] = {"error": type(exc).__name__}
    try:
        # the cached nightly result, reduced to metric names, n, r/rho and verdicts
        from sleepctl.learning import comfort_correlates
        out["comfort_correlates"] = comfort_correlates.snapshot(repo.conn)
    except Exception as exc:
        out["comfort_correlates"] = {"error": type(exc).__name__}
    try:
        # each temperature signal's job + the bed-surface loop's shadow: counts, gates, bounds
        # and control differences only (no night, no temperature, no wrist or fever per date)
        from sleepctl.learning import thermal_strategy
        out["thermal_strategy"] = thermal_strategy.snapshot(repo.conn)
    except Exception as exc:
        out["thermal_strategy"] = {"error": type(exc).__name__}
    return out


def _resolved_run_dir(run_dir: str | None) -> str | None:
    if run_dir:
        return run_dir
    try:
        from app.diagnostics import _default_run_dir
        return _default_run_dir()
    except Exception:
        db = os.environ.get("SLEEPCTL_DB", "")
        return os.path.join(os.path.dirname(db) if db else os.getcwd(), ".run")


def _api_reads_block(run_dir: str | None) -> dict:
    """The API's slow reads and its background notes (app/slow_reads.py): paths, seconds and
    step names only."""
    try:
        from app import slow_reads
        return slow_reads.load(_resolved_run_dir(run_dir))
    except Exception as exc:
        return {"error": type(exc).__name__}


def _db_block(repo) -> dict:
    """How big the box's database is: its size, about how many rows each table holds (the
    largest rowid, which costs one index step) and the indexes on apple_health. Counts only."""
    out: dict = {}
    conn = repo.conn
    try:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        out["size_mb"] = round(pages * size / 1e6, 1)
    except Exception:
        pass
    rows: dict = {}
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        for n in names:
            try:
                v = conn.execute(f'SELECT MAX(rowid) FROM "{n}"').fetchone()[0]
            except Exception:
                continue
            if v and v >= 10000:
                rows[n] = int(v)
        out["approx_rows"] = dict(sorted(rows.items(), key=lambda kv: -kv[1])[:20])
        out["apple_health_indexes"] = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'apple_health'")]
    except Exception as exc:
        out["error"] = type(exc).__name__
    return out


def _data_center_block(repo) -> dict:
    """The app's data center (docs/DATA_CENTER.md): how many nights each store holds, the Eight
    Sleep history backfill's progress, and the drivers analysis' counts. Counts only -- never a
    night's value, a date's physiology or which way a factor moves anything (public branch)."""
    out: dict = {"nights": {}}
    for key, sql in (("ours", "SELECT COUNT(*) FROM nightly_summaries"),
                     ("apple_reference", "SELECT COUNT(*) FROM night_reference"),
                     ("eightsleep", "SELECT COUNT(*) FROM eight_nights"),
                     ("eight_intervals", "SELECT COUNT(*) FROM eight_intervals")):
        try:
            out["nights"][key] = int(repo.conn.execute(sql).fetchone()[0])
        except Exception:
            out["nights"][key] = None
    try:
        from sleepctl.learning import eight_backfill
        out["eight_backfill"] = eight_backfill.snapshot(repo.conn)
    except Exception as exc:
        out["eight_backfill"] = {"error": type(exc).__name__}
    try:
        from sleepctl.learning import drivers
        out["drivers"] = drivers.snapshot(repo.conn)
    except Exception as exc:
        out["drivers"] = {"error": type(exc).__name__}
    return out


def _consensus_block(repo) -> dict:
    """Our stager vs Apple vs Bevel: agreement figures and the calibration's state only."""
    try:
        from sleepctl.learning import wearable_consensus
        return wearable_consensus.snapshot(repo.conn)
    except Exception as exc:
        return {"error": type(exc).__name__}


def _biomarkers_block(repo) -> dict:
    """Personal biomarkers: marker keys, status counts and coverage only -- never a value."""
    try:
        from sleepctl.biomarkers import engine as biomarkers
        return biomarkers.snapshot(repo.conn)
    except Exception as exc:
        return {"error": type(exc).__name__}


def _insight_block(repo) -> dict:
    """The insight spine (docs/INSIGHT_SPINE.md): feed items by kind, evidence-gate decisions,
    which reward Autopilot's nights used, experiment verdicts. Counts only -- never a value, a
    factor, a direction or a date (public branch)."""
    try:
        from app import insights_api
        return insights_api.snapshot(repo)
    except Exception as exc:
        return {"error": type(exc).__name__}


def _automation_block(repo) -> dict:
    """iPhone sleep-schedule automations: event counts and what the last one did, no times."""
    try:
        from app import automation
        return automation.summary(repo.conn)
    except Exception as exc:
        return {"error": type(exc).__name__}


def _apple_health_block(repo) -> dict:
    """Apple Watch uploads: counts and times only, never a value (the branch is public)."""
    try:
        from app import apple_health
        return apple_health.summary(repo.conn)
    except Exception as exc:
        return {"error": type(exc).__name__}


def _public_funnel_url(run_dir: str | None) -> str | None:
    """The Funnel URL as the PUBLIC snapshot may carry it: only while the dashboard login is on.

    With the login switched off (security.login_required() False -- the owner's choice since
    2026-11-18) the URL alone opens the dashboard and steers the bed, so publishing it on the
    public health branch would hand that to anyone who reads the repo. The rationale below
    ("the URL alone grants nothing") only holds while the login is on.
    """
    try:
        from app.security import login_required
        if not login_required():
            return None
    except Exception:
        return None
    return _funnel_url(run_dir)


def _funnel_url(run_dir: str | None) -> str | None:
    """The public Tailscale Funnel URL, if the watchdog recorded one.

    Published deliberately and with the operator's explicit approval. It IS an attack surface --
    the health branch is public -- but it is the difference between polling a 3-minute snapshot
    and actually debugging: with it, an off-site operator can query ``/api/diag?token=...`` live
    and on demand instead of only seeing whatever was pre-published. The dashboard behind it
    requires auth, and /diag returns 404 without DIAG_TOKEN, so the URL alone grants nothing.

    The scrub pass deliberately does NOT redact this: it is a hostname, not a credential, and
    the whole point is for it to travel.
    """
    if not run_dir:
        try:
            from app.diagnostics import _default_run_dir
            run_dir = _default_run_dir()
        except Exception:
            db = os.environ.get("SLEEPCTL_DB", "")
            run_dir = os.path.join(os.path.dirname(db) if db else os.getcwd(), ".run")
    try:
        with open(os.path.join(run_dir, "funnel.url"), "r", encoding="utf-8") as fh:
            url = fh.read().strip()
        return url or None
    except Exception:
        return None


def build_health_snapshot(repo, run_dir: str | None = None, now: datetime | None = None) -> dict:
    """Build the scrubbed operational-health snapshot dict for publishing.

    Runs the diagnostics battery, whitelist-copies only operational fields into a fixed schema,
    then runs the whole thing through ``scrub`` so nothing secret-shaped can leak. If diagnostics
    can't run (import broken / it somehow raised), returns a minimal ``verdict="unknown"``
    snapshot so publishing never fails on a diag hiccup.
    """
    generated = _iso(now)
    if _run_diagnostics is None:
        return {
            "schema": SCHEMA,
            "verdict": "unknown",
            "error": "run_diagnostics unavailable (app.diagnostics import failed)",
            "generated_utc": generated,
        }
    try:
        diag = _run_diagnostics(repo, run_dir)
    except Exception as exc:  # run_diagnostics shouldn't raise, but never let publishing fail
        return {
            "schema": SCHEMA,
            "verdict": "unknown",
            "error": repr(exc),
            "generated_utc": generated,
        }

    if not isinstance(diag, dict):
        diag = {}

    version = diag.get("version")
    if not isinstance(version, dict):
        version = {}

    snapshot = {
        "schema": SCHEMA,
        "generated_utc": generated,
        "verdict": diag.get("verdict"),
        "headline": _scrub(diag.get("headline")),
        "primary_remedy": _scrub(diag.get("primary_remedy")),
        "version": {"sha": version.get("sha"), "branch": version.get("branch")},
        "checks": _copy_checks(diag.get("checks")),
        "playbook_matches": _copy_playbook_matches(diag.get("playbook_matches")),
        "preflight": _preflight_block(repo, diag.get("checks")),
        "log_tails": _log_tails(run_dir),
        "api_reads": _api_reads_block(run_dir),
        "db": _db_block(repo),
        "funnel_url": _public_funnel_url(run_dir),
        "lan_url": _lan_url(run_dir),
        "wearable": _wearable_block(repo, run_dir),
        "controller": _controller_block(repo),
        "wake_light": _wake_light_block(repo),
        "control": _control_block(repo),
        "replay_gate": _replay_gate_block(_resolve_run_dir(run_dir)),
        "hds": _hds_block(run_dir),
        "phone_alarm": _phone_alarm_block(repo),
        "app_crashes": _app_crashes_block(repo),
        "apple_health": _apple_health_block(repo),
        "pod_raw": _pod_raw_block(repo),
        "sleep_automation": _automation_block(repo),
        "staging_consensus": _consensus_block(repo),
        "learning_program": _learning_block(repo),
        "data_center": _data_center_block(repo),
        "biomarkers": _biomarkers_block(repo),
        "insight": _insight_block(repo),
        "evening_check": _evening_check_block(repo),
        "dreamt": _dreamt_block(_resolve_run_dir(run_dir)),
        "mesa": _mesa_block(_resolve_run_dir(run_dir)),
    }
    return scrub(snapshot)


def _evening_check_block(repo) -> dict:
    """Tonight's check (app/evening_check.py): each item's key and state, no readings."""
    try:
        from app import evening_check
        return evening_check.public_summary(repo)
    except Exception as exc:
        return {"error": type(exc).__name__}


def _pod_raw_block(repo) -> dict:
    """The Pod's raw sensor stream (free-sleep): how fresh and which signals arrive. Field names
    and counts only -- no readings (movement and heart rate are biometrics)."""
    try:
        from app import services
        st = services.read_pod_raw_state(repo.conn, max_age_s=10 ** 9)
    except Exception as exc:
        return {"error": type(exc).__name__}
    if not st:
        return {"streaming": False}
    return {"streaming": (st.get("age_s") or 1e9) <= 30, "age_s": st.get("age_s"),
            "side": st.get("side"),
            "signals": sorted(k for k, v in st.items()
                              if v is not None and k not in ("age_s", "ts", "side"))}


def _resolve_run_dir(run_dir: str | None) -> str | None:
    """The box's .run folder. publish-health.ps1 passes no run_dir, so resolve it the way the
    log tails do; without this the pipeline blocks read ``None`` and were ALWAYS null in
    production (2026-09-25)."""
    if run_dir:
        return run_dir
    try:
        from app.diagnostics import _default_run_dir
        return _default_run_dir()
    except Exception:
        db = os.environ.get("SLEEPCTL_DB", "")
        return os.path.join(os.path.dirname(db) if db else os.getcwd(), ".run")


def _replay_gate_block(run_dir: str | None) -> dict | None:
    """The last update's replay gate (sleepctl/eval/update_gate.py): verdict, counts and rule
    names only, copied field by field; never a temperature or a time."""
    try:
        # utf-8-sig: PowerShell 5.1 may write the file with a byte-order mark
        with open(os.path.join(run_dir or "", "replay-gate.result"), encoding="utf-8-sig") as fh:
            st = json.load(fh)
        return {"verdict": st["verdict"] if st.get("verdict") in ("PASS", "WARN", "FAIL") else None,
                "rules": [r for r in st.get("rules") or []
                          if isinstance(r, str) and re.fullmatch(r"[a-z_]{1,40}", r)],
                "counts": {str(k): v for k, v in (st.get("counts") or {}).items()
                           if type(v) is int}}
    except Exception:
        return None


def _dreamt_block(run_dir: str | None) -> dict | None:
    """Progress of the on-box DREAMT staging pipeline: stage, counts and held-out scores only.
    The status file never holds data or credentials; this copies only known scalar fields."""
    if not run_dir:
        return None
    try:
        with open(os.path.join(run_dir, "dreamt.status.json")) as fh:
            st = json.load(fh)
    except Exception:
        # No status yet: say whether the watchdog has launched it at all, and when, so "never
        # started" and "started, then died before writing anything" can be told apart.
        out = {"stage": "no_status"}
        for key, name in (("last_launch", "dreamt.lastrun"), ("deps_ok_at", "dreamt-deps.ok")):
            try:
                out[key] = datetime.fromtimestamp(
                    os.path.getmtime(os.path.join(run_dir, name)), timezone.utc).isoformat()
            except OSError:
                out[key] = None
        out["installed"] = os.path.exists(os.path.join(run_dir, "staging_weights",
                                                       "stage4_hrv.json"))
        return out
    keep = ("stage", "source", "n_participants", "reduced", "failed", "of", "error",
            "last_error", "updated", "started", "finished", "scores", "verdict", "participants",
            "workers", "gb_read", "minutes", "zip_gb", "transfer_gb")
    return {k: st.get(k) for k in keep if k in st}


def _mesa_block(run_dir: str | None) -> dict | None:
    """Progress of the on-box MESA (NSRR) staging pipeline, like ``_dreamt_block``: stage,
    counts and held-out scores only. The pipeline scrubs its token from every message; this
    still copies only known fields."""
    if not run_dir:
        return None
    try:
        with open(os.path.join(run_dir, "mesa.status.json")) as fh:
            st = json.load(fh)
    except Exception:
        return None
    keep = ("stage", "source", "n_records", "of", "reduced", "failed", "skipped",
            "transfer_gb", "gb_downloaded", "error", "last_error", "updated", "started",
            "finished", "scores", "verdict", "participants")
    return {k: st.get(k) for k in keep if k in st}


def _hds_block(run_dir) -> dict:
    """What has reached the HDS listener (Apple Watch heart rate over Wi-Fi): per sender, verb,
    path and outcome -- LAN addresses and reading KINDS only, never a value."""
    try:
        d = _resolve_run_dir(run_dir)
        path = os.path.join(d, "hds_seen.json") if d else None
        if not path or not os.path.exists(path):
            return {"seen": []}
        with open(path) as fh:
            return {"seen": json.load(fh)}
    except Exception as exc:
        return {"error": type(exc).__name__}


def _control_block(repo) -> dict:
    """The GitHub command channel: last poll and the last replies (ids, commands, ok, short
    detail -- no payload values)."""
    try:
        from app import control_channel
        return control_channel.public_block(repo.conn)
    except Exception as exc:
        return {"error": type(exc).__name__}


def _wake_light_block(repo) -> dict:
    """Whether the wake light is set up, and what the last LAN scan found -- counts and
    protocol versions only. No device ids, addresses or keys: this snapshot is public."""
    out: dict = {}
    try:
        from app import services as _svc
        c = _svc._get_plug_config(repo)
        cfg = c.get("config") or {}
        out = {"enabled": bool(c.get("enabled")), "backend": c.get("backend"),
               "configured": bool(cfg),
               "has_address": bool(cfg.get("ip") or cfg.get("on_url")),
               "tinytuya_installed": _svc._tinytuya() is not None}
        scan = _svc._last_scan(repo)
        try:
            row = repo.conn.execute(
                "SELECT value FROM settings_kv WHERE key='wake_plug_scan'").fetchone()
            scanned_at = (json.loads(row[0]) or {}).get("ts") if row else None
        except Exception:
            scanned_at = None
        out["lan_scan"] = {"scanned_at": scanned_at,
                           "n_tuya_devices": sum(1 for d in scan if d.get("kind", "tuya") == "tuya"),
                           "n_wiz_plugs": sum(1 for d in scan if d.get("kind") == "wiz"),
                           "versions": sorted({str(d.get("version")) for d in scan
                                               if d.get("version")})}
    except Exception as exc:
        out["error"] = type(exc).__name__
    return out


def _app_crashes_block(repo) -> dict:
    """The phone app's crashes (MetricKit, app.app_crashes): build, exception, signal and frame
    offsets only -- enough to find the bug, nothing personal."""
    try:
        from app import app_crashes
        return app_crashes.public_block(repo.conn)
    except Exception as exc:
        return {"error": type(exc).__name__}


def _phone_alarm_block(repo) -> dict:
    """Whether the phone alarm is set up and switched on, and on which backend. Never the ntfy
    topic (it IS the credential), the Pushover keys or a receipt: this snapshot is public."""
    try:
        from app import phone_alarm as _pa
        return _pa.public_summary(repo)
    except Exception as exc:
        return {"error": type(exc).__name__}


def _controller_block(repo) -> dict:
    """The thermal anchors in force: the learned setpoint profile, the comfort band, and the
    profile the last decision was actually computed from. Operational numbers only (no
    physiology). The 2026-09-07 night ran every intent against a neutral nobody could see."""
    out: dict = {"available": True}
    try:
        sp = repo.latest_setpoints()
        out["learned_setpoints"] = ({
            "neutral_f": sp.neutral_f, "deep_bias_f": sp.deep_bias_f,
            "rem_warm_offset_f": sp.rem_warm_offset_f, "wake_ramp_f": sp.wake_ramp_f,
            "source": sp.source, "version": sp.version,
        } if sp is not None else None)
    except Exception as exc:
        out["learned_setpoints"] = {"error": repr(exc)}
    # The band the controller is STEERING against (the sweep moved by the morning anchor and
    # re-centred on your own choices), not the stored sweep row: on 2026-12-14 this block showed
    # the summer 67.0-69.5 F band while the bed ran the user's own 80-85 F one. The stored row
    # stays visible as ``comfort_band_stored`` -- it is the input, not what is in force.
    try:
        from sleepctl.learning.comfort_in_force import band_in_force
        band = band_in_force(repo) or {}
        out["comfort_band"] = {k: band.get(k) for k in (
            "cool_edge_f", "neutral_f", "warm_edge_f", "source", "user_chosen", "computed_at")}
    except Exception as exc:
        out["comfort_band"] = {"error": repr(exc)}
    try:
        prof = repo.get_comfort_profile() or {}
        out["comfort_band_stored"] = {k: prof.get(k) for k in ("cool_edge_f", "neutral_f", "warm_edge_f", "source")}
    except Exception as exc:
        out["comfort_band_stored"] = {"error": repr(exc)}
    try:
        # Whether in-night steering is allowed to ACT tonight, and why. Through 2026-09-07 the
        # steerer judged 136 ticks a night and actuated none; nothing off-site said which gate.
        from sleepctl.learning.deepening import deepening_records, learn_deepening
        recs = deepening_records(repo)
        pol = learn_deepening(recs)
        out["steering_policy"] = dict(pol.to_dict(), tonight="act" if pol.enabled else "observe",
                                      n_records=len(recs),
                                      n_delivered=sum(1 for r in recs if r.get("delivered")),
                                      n_undelivered=sum(1 for r in recs if r.get("delivered") is False))
    except Exception as exc:
        out["steering_policy"] = {"error": repr(exc)}
    try:
        # Whether the live stager has earned the right to move the bed (agreement with the
        # Apple / Eight Sleep consensus over recent nights). Counts and kappas only.
        from sleepctl.learning.wearable_consensus import staging_trust
        out["staging_trust"] = staging_trust(repo.conn)
    except Exception as exc:
        out["staging_trust"] = {"error": repr(exc)}
    try:    # ...question by question, and what each look-ahead move may do (docs/LOOK_AHEAD.md)
        from sleepctl.learning.steer_skill import snapshot as _steer_snapshot
        out["look_ahead"] = _steer_snapshot(repo)
    except Exception as exc:
        out["look_ahead"] = {"error": type(exc).__name__}
    try:
        from sleepctl.learning.wake_truth import wake_truth_profile
        from sleepctl.learning.hypnogram_priors import learn_transitions
        from sleepctl.controller.state_estimator import _get_stager
        st = _get_stager()
        hp = learn_transitions(repo, (st.hmm if st is not None else {}) or {})
        out["staging_personalization"] = {
            "wake_truth": wake_truth_profile(repo),
            "hmm": {k: hp.get(k) for k in ("personalized", "n_nights", "n_epochs", "rationale")},
        }
    except Exception as exc:
        out["staging_personalization"] = {"error": repr(exc)}
    try:
        row = repo.conn.execute(
            "SELECT value FROM settings_kv WHERE key='staging_consistency_latest'").fetchone()
        rec = json.loads(row[0]) if row and row[0] else None
        # Verdicts and which norms were missed only: the summary and shares carry the night's
        # stage minutes/percentages, which are personal sleep data and the branch is public.
        out["staging_plausibility"] = ({k: rec.get(k) for k in ("night_date",)}
                                       | {"n_outside_norms": len(rec.get("outside_norms") or [])}
                                       | {"verdicts": {s: v.get("verdict") for s, v in
                                                       (rec.get("verdicts") or {}).items()}}
                                       if rec else None)
    except Exception as exc:
        out["staging_plausibility"] = {"error": repr(exc)}
    try:
        from app import bed_report as _bed_report
        out["bed_report"] = _bed_report.public_summary(repo)
    except Exception as exc:
        out["bed_report"] = {"error": type(exc).__name__}
    try:
        from app import bridge as _bridge
        rt = _bridge.read_runtime_state(repo.conn, 180) or {}
        pg = (rt.get("extra") or {}).get("pod_guard")
        out["pod_guard"] = pg if isinstance(pg, dict) else None
        tt = (rt.get("extra") or {}).get("thermal_trial")
        out["thermal_trial_tonight"] = tt if isinstance(tt, dict) else None
        # The armed wake: the alarm the user set is the planner's ONLY schedule input (it arms
        # the night targets, the wake window and the thermal ramp), so whether tonight has one
        # must be visible off-box. A clock time is not physiology.
        # Bedroom temperature from the Pod's settled water (room_from_water); a plain number.
        out["room_temp_est_f"] = (rt.get("extra") or {}).get("room_temp_est_f")
        # What Eight Sleep's sleep-data feed returns on this account (key names, flags, an error
        # string): shows at once what a subscription change turned on.
        inv = (rt.get("extra") or {}).get("eight_sensors")
        out["eight_sensors"] = ({k: inv.get(k) for k in (
            "trends_keys", "stages", "presence", "trends_error", "checked", "nights_7d",
            "nights_7d_error", "day_keys", "api_side", "assigned_side", "reading_side", "away",
            "intervals", "devices_on_account", "device_choice", "device_model", "live",
            "session_gap_min")}
            if isinstance(inv, dict) else None)
        # The Pod's own status: is the cover's sensor connected to the hub, water, priming, its
        # schedule engine. Flags and levels only (no serials).
        dev = (rt.get("extra") or {}).get("device")
        out["pod"] = ({k: dev.get(k) for k in (
            "online", "has_water", "priming", "needs_priming", "sensor_connected",
            "firmware_version", "external_schedule", "device_level", "device_target_level")}
            if isinstance(dev, dict) else None)
        # Did the bed take the last temperature sent? And the split-sides state (a word only:
        # whether anyone is on the other side is not published).
        dv = (rt.get("extra") or {}).get("bed_delivery")
        out["bed_delivery"] = dv if isinstance(dv, dict) else None
        out["app_hold"] = (rt.get("extra") or {}).get("app_hold")
        sd = (rt.get("extra") or {}).get("sides")
        out["split_sides"] = sd.get("state") if isinstance(sd, dict) and \
            sd.get("state") not in ("needs_person", "unused") else None
        out["bed_alarm"] = ((rt.get("extra") or {}).get("wake_alert") or {}).get("bed")
        wk = (rt.get("extra") or {}).get("wake")
        out["wake_armed"] = wk if isinstance(wk, dict) else ({"set": bool(wk)} if wk else None)
    except Exception as exc:
        out["pod_guard"] = {"error": repr(exc)}
    try:
        import json as _json
        row = repo.conn.execute(
            "SELECT ts, log_payload FROM decisions ORDER BY id DESC LIMIT 1").fetchone()
        pl = _json.loads(row[1]) if row and row[1] else {}
        out["in_force"] = {"decision_ts": row[0] if row else None,
                           "thermal_profile": pl.get("thermal_profile"),
                           "onset": _public_onset(pl.get("onset"))}
    except Exception as exc:
        out["in_force"] = {"error": repr(exc)}
    return out


def _watch_problem(repo) -> "dict | None":
    try:
        row = repo.conn.execute("SELECT value FROM settings_kv WHERE key='watch_problem'").fetchone()
        rec = json.loads(row[0]) if row and row[0] else None
        return {"note": str(rec.get("note"))[:200], "at": rec.get("at")} if rec else None
    except Exception:
        return None


def _wearable_block(repo, run_dir) -> dict:
    """The armband pipeline verdict -- connected / streaming / consumed -- without biometrics.

    This branch is the off-site operator's only window into the box, and the question asked most
    often through it this month was "is the band streaming?". The checks answer it at a
    15-minute granularity with one word; ``services.wearable_pipeline`` answers it per stage. The
    values themselves (bpm, HRV, PIM) are physiology and stay out of this public snapshot: what
    ships is each stage's freshness and ok flag, the verdict, and the consumer checks."""
    try:
        from app.services import wearable_pipeline
        pl = wearable_pipeline(repo, run_dir=run_dir)
    except Exception as exc:
        return {"available": False, "error": repr(exc)}

    def _stage(d):
        d = d or {}
        return {"ok": bool(d.get("ok")), "age_s": d.get("age_s")}

    used = pl.get("used") or {}
    return {
        "available": True,
        "verdict": pl.get("verdict"), "headline": pl.get("headline"), "remedy": pl.get("remedy"),
        "streams": pl.get("streams") or [],
        "link": {k: (pl.get("link") or {}).get(k) for k in ("state", "streams", "age_s", "shape")},
        "hr_stage": _stage(pl.get("hr")), "ppi_stage": _stage(pl.get("ppi")),
        "acc_stage": _stage(pl.get("acc")),
        "battery_pct": (pl.get("battery") or {}).get("pct"),
        # why the Watch says it is not recording (its own words, scrubbed like everything here)
        "watch_problem": _watch_problem(repo),
        "receivers": [{k: r.get(k) for k in ("source", "state", "streams", "age_s")}
                      for r in (pl.get("receivers") or [])],
        "used": {
            "ticking": used.get("ticking"), "in_session": used.get("in_session"),
            "controller_state": used.get("controller_state"),
            "stage_source": used.get("stage_source"),
            "hr_source": used.get("hr_source"), "movement_source": used.get("movement_source"),
            "activity_units": used.get("activity_units"),
            "rr_history_n": used.get("rr_history_n"),
            "respiratory_rate_conf": used.get("respiratory_rate_conf"),
            "respiratory_source": used.get("respiratory_source"),
            "checks": used.get("checks") or [],
        },
    }


def _preflight_block(repo, checks) -> dict:
    """The GO / NO-GO verdict, alongside the raw checks.

    This branch is the ONLY window into the box from off-site, and a list of check statuses is not
    an answer to the question an off-site reader actually has: can it do its job tonight? The
    battery's own verdict doesn't answer it either — DEGRADED spans "the web UI is down" and "the
    bed is receiving no commands at all", and HEALTHY covers dry-run mode, where every check is
    green and nothing is being steered.

    Built from the checks ALREADY computed above rather than a second battery, so the verdict can
    never disagree with the checks published beside it. Operational metadata only: ids, titles and
    the same details already in ``checks``. Best-effort — a failure here degrades to
    ``available: false`` rather than costing us the whole snapshot."""
    try:
        from sleepctl.preflight import evaluate
    except Exception as exc:
        return {"available": False, "error": f"preflight unavailable: {exc!r}"}
    try:
        rep = evaluate(repo, want_sensor=True, checks=checks)
    except Exception as exc:
        return {"available": False, "error": repr(exc)}

    def _items(xs):
        return [{"id": i.id, "title": i.title, "detail": i.detail, "remedy": i.remedy}
                for i in xs]

    return {
        "available": True,
        "verdict": rep.verdict,
        "blocking": _items(rep.blocking),
        "degraded": _items(rep.degraded),
    }


def snapshot_json_bytes(snapshot: dict) -> bytes:
    """Deterministic, stable-ordered JSON encoding (+ trailing newline) for git-friendly diffs."""
    return json.dumps(snapshot, indent=2, sort_keys=True, default=str).encode("utf-8") + b"\n"


def _build_repo(db_path: str):
    """Open a sleepctl ``Repository`` (with the dashboard-only tables applied) over ``db_path``.

    Mirrors how the API's test fixtures / ``app.db`` build a repo: a ``Repository`` for the
    sleep-data reads (``.recent_events``/``.state_history``/``.conn``) with the dashboard DDL +
    migrations layered on so ``runtime_state`` and friends exist for ``read_runtime_state``.
    """
    from sleepctl.storage.repository import Repository
    from app import db as app_db

    repo = Repository(db_path, check_same_thread=False)
    try:
        repo.conn.executescript(app_db._DASHBOARD_DDL)
        app_db._apply_migrations(repo.conn)
        repo.conn.commit()
    except Exception:
        # dashboard tables are best-effort here -- diagnostics degrades gracefully if a table is
        # missing, so never fail snapshot construction over a DDL hiccup.
        pass
    return repo


def _write_error_snapshot(out_path: str, exc: BaseException) -> None:
    payload = {
        "schema": SCHEMA,
        "verdict": "unknown",
        "error": repr(exc),
        "generated_utc": _iso(None),
    }
    try:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    except Exception:
        pass
    with open(out_path, "wb") as fh:
        fh.write(snapshot_json_bytes(payload))


def write_snapshot(db_path: str, out_path: str, run_dir: str | None = None) -> str:
    """Build the snapshot from ``db_path`` and write the JSON to ``out_path``; return ``out_path``.

    A normal empty/degraded snapshot is a success (exit 0). A HARD failure (couldn't open the DB,
    couldn't write the file, etc.) still writes a minimal error snapshot to ``out_path`` and then
    raises ``SystemExit(1)`` so the PowerShell layer sees a non-zero exit and records a FAIL.
    """
    repo = None
    try:
        repo = _build_repo(db_path)
        snapshot = build_health_snapshot(repo, run_dir=run_dir)
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "wb") as fh:
            fh.write(snapshot_json_bytes(snapshot))
        return out_path
    except Exception as exc:
        # hard failure: still leave an error snapshot behind, then signal failure via exit code
        try:
            _write_error_snapshot(out_path, exc)
        except Exception:
            pass
        raise SystemExit(1)
    finally:
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass


if __name__ == "__main__":
    # A build that hangs dumps its stack to stderr before the publisher's time limit kills it
    # (publish-health.ps1), so the next publish log says where it hung.
    try:
        import faulthandler
        faulthandler.dump_traceback_later(150, repeat=False)
    except Exception:
        pass
    if len(sys.argv) < 3:
        sys.stderr.write("usage: python -m app.health_snapshot <db_path> <out_path> [run_dir]\n")
        raise SystemExit(2)
    _db_path = sys.argv[1]
    _out_path = sys.argv[2]
    _run_dir = sys.argv[3] if len(sys.argv) > 3 else None
    _result = write_snapshot(_db_path, _out_path, run_dir=_run_dir)
    print(_result)
