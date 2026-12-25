"""Self-diagnosis battery for the sleepctl dashboard.

Goal: when anything breaks, ONE query (``run_diagnostics()``) gives a precise, structured
"what's wrong + the fix" — instead of a human having to read raw log tails through a lossy
summarizer. This module runs a battery of small, independent CHECKS against:

  * the daemon's ``runtime_state`` snapshot (via ``bridge.read_runtime_state`` — the SAME
    dict ``health_monitor.evaluate_health`` consumes, so this reuses that pure evaluator as
    one input rather than re-deriving the same logic twice),
  * the ``.run`` heartbeat/log files the watchdog + daemon write,
  * local process/port state (is something listening on 3000?),
  * deploy config presence (Eight Sleep creds, calendar/shift),
  * the deployed git commit + web-build freshness.

Every check is defensive: a missing file, a malformed runtime_state, an import that fails —
none of it should ever raise out of ``run_diagnostics``. Each check degrades to "info" with
an explanatory detail instead. This is what makes it safe to wire into a hot, publicly
reachable endpoint (``/diag``).

Kept easy to unit-test: pass a real ``repo`` (any object exposing ``.conn``, most likely a
``sleepctl.storage.repository.Repository`` over a temp DB) whose ``runtime_state`` you've
seeded with ``bridge.write_runtime_state``, plus a ``run_dir`` pointing at a temp directory
with fake heartbeat/log files.
"""

from __future__ import annotations

import io
import json
import os
import re
import socket
import time
from datetime import datetime, timedelta, timezone

# ------------------------------------------------------------------ thresholds / constants
#: Mirrors AppConfig.tunables.comfort_clamp_margin_f, which widens the personal comfort band on
#: BOTH sides before clamping. Kept here so this module stays import-light.
COMFORT_CLAMP_MARGIN_F = 0.0
#: Level change between consecutive ~1-minute samples that the bed cannot physically achieve.
#: Measured slew is ~1.5 levels/min cooling and ~4 warming (docs/THERMAL_LATENCY.md), so this is
#: several times the fastest real movement -- anything above it is a bad read or an external
#: write, never the bed responding to us.
IMPLAUSIBLE_LEVEL_JUMP = 20
DAEMON_HEARTBEAT_STALE_S = 90     # daemon writes .run/daemon.heartbeat roughly every ~2s
WATCHDOG_HEARTBEAT_STALE_S = 60   # watchdog writes .run/watchdog.heartbeat roughly every ~15s
LOG_SIZE_WARN_BYTES = 50 * 1024 * 1024  # 50MB — a runaway/looping log
CLOUD_ERROR_TAIL_LINES = 500
CLOUD_ERROR_WARN_COUNT = 10   # >= this many hits in the tail -> treat as a real outage (fail)
# daemon-crash.log is append-only/historical, so its LAST line can be a crash from hours ago
# that was already recovered from. Only treat a crash as a live FAIL when the crash log was
# modified within this window (or the daemon heartbeat is currently stale) -- otherwise a long-
# fixed crash would pin the whole diagnosis to DEGRADED forever.
RECENT_CRASH_WINDOW_S = 15 * 60   # 15 min
# Pre-emption failures older than this are HISTORY, not a live fault. The learner deliberately
# analyses 30 days (a stable timing/dose split needs that many events), but the diagnostics
# battery reports current health -- and a cause that was fixed weeks ago must not keep the whole
# verdict at DEGRADED until it ages out of the learner's window.
PREVENTION_RECENT_DAYS = 7.0
CLOUD_ERROR_PATTERNS = (
    "RequestError", " 504", "Timeout", "timeout", "ConnectionError", "ClientError",
)

# Checks whose FAILURE means the system is effectively DOWN (not merely degraded). Kept
# narrow on purpose — everything else (no water, thermal stalled, missing creds, ...) is a
# real problem worth flagging but the daemon+API are still up and reachable, so DEGRADED.
DOWN_TRIGGER_IDS = {"daemon_heartbeat", "api"}
# Checks whose WARN is informational for the verdict: reported, never DEGRADED on their own.
NON_VERDICT_IDS = {"remote_access"}

# Rendering/aggregation order (stable, readable; doesn't affect verdict logic).
_CHECK_ORDER = [
    "daemon_heartbeat", "watchdog_heartbeat", "watchdog_code", "api", "web", "runtime_state_fresh",
    "device_water", "device_online", "bed_follows", "priming", "thermal_response",
    "thermal_capacity", "external_conflict", "frozen_telemetry", "recent_errors",
    "cloud_errors", "live_mode", "phone_sensor", "cardiac_sensor", "wearable_reachable",
    "actigraphy", "wearable_receivers", "thermal_trial",
    "wake_alarm", "wake_cue", "degraded", "calibration", "prevention_timing", "session_span",
    "staging_plausibility",
    "maintenance_acted",
    "verity_forwarder",
    "eight_sleep_creds", "version", "auto_update", "self_update", "publishers",
    "lan_access", "remote_access",
    "log_sizes",
    "calendar", "shift",
]

# History window handed to the thermal-capacity/conflict/frozen-telemetry detectors — plenty
# to confirm a stuck prime (>6 min) or a frozen window (>5 min) without pulling the whole 7-day
# state_history table on every /diag hit.
_THERMAL_HISTORY_HOURS = 1
_THERMAL_HISTORY_LIMIT = 200


def _check(id: str, title: str, status: str, detail: str, remedy: str | None = None) -> dict:
    return {"id": id, "title": title, "status": status, "detail": detail, "remedy": remedy}


# ------------------------------------------------------------------ small file/io helpers
def _default_run_dir() -> str:
    """Same resolution ``app.main._run_dir``/``app.bridge.run_dir`` use — duplicated (not
    imported) so this module has no import-time dependency on the rest of the app and degrades
    gracefully if that import ever fails."""
    try:
        from app.bridge import run_dir as _bridge_run_dir
        return _bridge_run_dir()
    except Exception:
        db = os.environ.get("SLEEPCTL_DB", "")
        root = os.path.dirname(db) if db else os.getcwd()
        return os.path.join(root, ".run")


def _repo_root() -> str:
    """The checkout root (parent of ``dashboard/``), derived from this file's own location so
    it works regardless of cwd or how the API was launched (uvicorn --app-dir, docker, etc)."""
    here = os.path.abspath(os.path.dirname(__file__))  # .../dashboard/api/app
    return os.path.abspath(os.path.join(here, "..", "..", ".."))


def _file_age_s(path: str, now: float) -> float | None:
    try:
        return now - os.path.getmtime(path)
    except OSError:
        return None


def read_tail_lines(path: str, n: int, block: int = 65536) -> list[str]:
    """``readlines()[-n:]`` of a UTF-8 text file, reading only as much of its end as needed.

    daemon.log is redirected stdout that is never rotated while the daemon runs, and the battery
    plus the health snapshot tail it several times per publish; reading it whole each time cost
    seconds and memory proportional to the daemon's uptime. The read starts just after a ``\\n``
    byte, which is always a line boundary (it ends ``\\n`` and ``\\r\\n`` alike, and never occurs
    inside a UTF-8 sequence), so the lines returned are exactly the whole-file ones. Raises like
    ``open`` does."""
    if n <= 0:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.readlines()[-n:]
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        data = b""
        while pos > 0 and data.count(b"\n") <= n:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            data = fh.read(step) + data
    if pos > 0:
        data = data[data.index(b"\n") + 1:]
    text = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace")
    return text.readlines()[-n:]


def _tail_lines(path: str, n: int) -> list[str] | None:
    try:
        return read_tail_lines(path, n)
    except FileNotFoundError:
        return None
    except Exception:
        return None


def _human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.0f}TB"


def _age_seconds_iso(updated: str | None) -> float | None:
    if not updated:
        return None
    try:
        ts = datetime.fromisoformat(updated)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds()
    except Exception:
        return None


# ------------------------------------------------------------------ git / version
def _read_packed_ref(git_dir: str, ref: str) -> str | None:
    try:
        with open(os.path.join(git_dir, "packed-refs"), "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line[0] in "#^":
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
    except Exception:
        pass
    return None


def _git_head_info(repo_root: str) -> dict:
    """Deployed commit SHA + branch + (best-effort) commit time. Reads ``.git/HEAD`` + refs
    directly first (works even where a ``git`` binary isn't installed, e.g. some minimal
    container images); falls back to shelling out to ``git`` only if that fails."""
    info: dict = {"sha": None, "branch": None, "full_sha": None, "commit_time": None}
    git_dir = os.path.join(repo_root, ".git")
    try:
        with open(os.path.join(git_dir, "HEAD"), "r", encoding="utf-8") as fh:
            content = fh.read().strip()
        if content.startswith("ref:"):
            ref = content.split(" ", 1)[1].strip()
            # Strip only the "refs/heads/" PREFIX -- never rsplit on "/", which silently truncates
            # any branch with a slash in it ("claude/confident-gates-rg7af0" -> "confident-gates-
            # rg7af0"). That was merely cosmetic for the version display, but _check_auto_update
            # builds "origin/<branch>" from this value, so a truncated name looks up a ref that
            # doesn't exist and the check reports "no origin ref yet" forever instead of the
            # deploy lag it was written to catch -- on exactly the slash-containing branch this
            # box actually deploys from.
            if ref.startswith("refs/heads/"):
                info["branch"] = ref[len("refs/heads/"):]
            else:
                info["branch"] = ref.rsplit("/", 1)[-1]
            ref_path = os.path.join(git_dir, ref)
            if os.path.exists(ref_path):
                with open(ref_path, "r", encoding="utf-8") as fh:
                    info["full_sha"] = fh.read().strip()
                info["commit_time"] = os.path.getmtime(ref_path)
            else:
                info["full_sha"] = _read_packed_ref(git_dir, ref)
        else:
            # detached HEAD: the file content IS the sha
            info["full_sha"] = content
            info["branch"] = "(detached)"
            info["commit_time"] = os.path.getmtime(os.path.join(git_dir, "HEAD"))
    except Exception:
        pass
    if info["full_sha"]:
        info["sha"] = info["full_sha"][:7]
    if not info["sha"] or info["commit_time"] is None:
        # best-effort git-binary fallback (short timeout — never let this hang the request)
        try:
            import subprocess
            if not info["sha"]:
                out = subprocess.run(["git", "-C", repo_root, "rev-parse", "--short", "HEAD"],
                                     capture_output=True, text=True, timeout=3)
                if out.returncode == 0 and out.stdout.strip():
                    info["sha"] = out.stdout.strip()
            if not info["branch"]:
                br = subprocess.run(["git", "-C", repo_root, "rev-parse", "--abbrev-ref", "HEAD"],
                                    capture_output=True, text=True, timeout=3)
                if br.returncode == 0 and br.stdout.strip():
                    info["branch"] = br.stdout.strip()
            if info["commit_time"] is None:
                ct = subprocess.run(["git", "-C", repo_root, "log", "-1", "--format=%ct"],
                                    capture_output=True, text=True, timeout=3)
                if ct.returncode == 0 and ct.stdout.strip():
                    info["commit_time"] = float(ct.stdout.strip())
        except Exception:
            pass
    return info


def _last_web_commit_time(repo_root: str) -> float | None:
    """Unix time of the most recent commit that touched ``dashboard/web`` — so the version check
    can tell whether the ``.next`` build is actually behind the UI SOURCE, not merely behind some
    unrelated backend/infra commit. Best-effort via the git binary; returns None if git isn't
    available or the call fails (caller then falls back to the HEAD commit time)."""
    try:
        import subprocess

        out = subprocess.run(
            ["git", "-C", repo_root, "log", "-1", "--format=%ct", "--", "dashboard/web"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            return float(out.stdout.strip())
    except Exception:
        pass
    return None


def _check_version(repo_root: str) -> dict:
    info = _git_head_info(repo_root)
    sha = info.get("sha") or "unknown"
    branch = info.get("branch") or "unknown"
    detail = f"commit {sha} on {branch}"
    status, remedy = "info", None

    web_next = os.path.join(repo_root, "dashboard", "web", ".next")
    build_id = os.path.join(web_next, "BUILD_ID")
    build_mtime = None
    if os.path.exists(build_id):
        build_mtime = os.path.getmtime(build_id)
    elif os.path.isdir(web_next):
        build_mtime = os.path.getmtime(web_next)

    # Compare the .next build against the last commit that actually TOUCHED the web UI source
    # (dashboard/web), not merely the latest HEAD commit -- otherwise an unrelated backend/infra
    # deploy falsely flags the UI as stale. Falls back to the HEAD commit time if the git binary
    # isn't available.
    web_commit_time = _last_web_commit_time(repo_root)
    ref_time = web_commit_time if web_commit_time is not None else info.get("commit_time")
    if build_mtime is None:
        detail += "; no production web build found (.next missing)"
        status = "warn"
        remedy = "run `npm run build` in dashboard/web — the UI has never been built for production"
    elif ref_time is not None and build_mtime < ref_time:
        age_h = (ref_time - build_mtime) / 3600.0
        detail += f"; web build is {age_h:.1f}h older than the web UI source"
        status = "warn"
        remedy = ("web build is older than the web UI source — rebuild the UI "
                  "(npm run build in dashboard/web; the watchdog only builds it if .next is "
                  "entirely missing)")
    else:
        detail += "; web build is up to date"

    return _check("version", "Deployed version", status, detail, remedy)


def _check_auto_update(repo_root: str) -> dict:
    """Is the deployed checkout keeping up with its own branch on origin?

    windows-watchdog.ps1's Check-AutoUpdate fetches origin/<branch> every ~10 min and, when
    strictly behind, self-deploys. If local HEAD ever DIVERGES from origin (extra local commits),
    the auto-poll refuses to blindly discard them and used to just sit there silently, wedged,
    until a human happened to notice -- exactly what let this box run six commits stale for
    hours undetected (found 2026-08-25). Check-AutoUpdate now self-heals a divergence (tags the
    diverged commit(s) under a local rescue/* ref, then deploys anyway), but THIS check exists so
    a still-behind or still-diverged box is visible on the next health snapshot instead of only
    being discoverable by someone happening to compare shas by hand.

    Uses only ALREADY-FETCHED local refs (no network call here) -- origin/<branch> is kept fresh
    by the watchdog's own periodic fetch, so this stays fast and safe to run on every /diag call.
    """
    branch = (_git_head_info(repo_root).get("branch") or "").strip()
    if not branch or branch == "(detached)":
        return _check("auto_update", "Auto-update currency", "info",
                      "not on a named branch -- skipping", None)
    try:
        import subprocess

        def _count(rng: str) -> int | None:
            out = subprocess.run(["git", "-C", repo_root, "rev-list", "--count", rng],
                                 capture_output=True, text=True, timeout=5)
            if out.returncode != 0:
                return None
            return int(out.stdout.strip())

        behind = _count(f"HEAD..origin/{branch}")
        ahead = _count(f"origin/{branch}..HEAD")
    except Exception as exc:
        return _check("auto_update", "Auto-update currency", "info",
                      f"could not compare against origin/{branch}: {exc!r}", None)

    if behind is None or ahead is None:
        return _check("auto_update", "Auto-update currency", "info",
                      f"no origin/{branch} ref found locally yet (first boot?)", None)
    if ahead > 0:
        return _check(
            "auto_update", "Auto-update currency", "fail",
            f"local HEAD is {ahead} commit(s) ahead of origin/{branch} (diverged) and "
            f"{behind} behind -- self-update tags the diverged commit(s) as a local rescue/* "
            "ref and deploys anyway, but this shouldn't persist across ticks",
            "check .run\\watchdog.log for the most recent 'auto-update:' / rescue/* line",
        )
    if behind > 0:
        return _check("auto_update", "Auto-update currency", "warn",
                      f"{behind} commit(s) behind origin/{branch} -- should self-deploy within "
                      "one auto-update cycle (~10 min) unless SLEEPCTL_AUTO_UPDATE=0",
                      None)
    return _check("auto_update", "Auto-update currency", "ok",
                  f"up to date with origin/{branch}", None)


def _check_self_update(run_dir: str) -> dict:
    """What happened on the LAST self-update attempt, and is an alert outstanding?

    The watchdog already records every deploy outcome to ``.run/update.result``, every smoke-test
    verdict to ``.run/smoke.result``, and raises ``.run/watchdog.alert`` on any CRITICAL (a failed
    update, a failed smoke test, an auto-rollback). None of that was ever published, so from
    off-box a wedged or self-rolled-back deploy was indistinguishable from a deploy that simply
    hadn't been requested -- the box just silently sat on an old commit and the only way to find
    out why was to ask someone to read the logs by hand (2026-08-25: cost most of a night).

    Publishing these makes the failure MODE visible, not just the symptom. Content is short,
    operational, and passes the health snapshot's scrub like every other check's detail.
    """
    import json as _json

    parts: list[str] = []
    status = "ok"

    result_path = os.path.join(run_dir, "update.result")
    if os.path.exists(result_path):
        try:
            # windows-watchdog.ps1 writes this via `ConvertTo-Json | Set-Content -Encoding UTF8`
            # -- Windows PowerShell 5.1's "UTF8" encoding always prepends a BOM (unlike PS7+ or
            # most other writers), which plain "utf-8" rejects. utf-8-sig strips a BOM if present
            # and is a no-op otherwise, so this reads either way.
            with open(result_path, "r", encoding="utf-8-sig") as fh:
                rec = _json.load(fh)
            summary = str(rec.get("summary") or "").strip()
            when = str(rec.get("timestamp") or "").strip()
            parts.append(f"last self-update: {summary or 'no summary'} (at {when or 'unknown'})")
            if not rec.get("git_ok", True) or "FAIL" in summary.upper():
                status = "warn"
        except Exception as exc:
            parts.append(f"update.result unreadable ({exc!r})")
            status = "warn"
    else:
        parts.append("no self-update has been attempted on this box yet")

    smoke_path = os.path.join(run_dir, "smoke.result")
    if os.path.exists(smoke_path):
        try:
            with open(smoke_path, "r", encoding="utf-8") as fh:
                smoke = fh.read().strip()[:300]
            parts.append(f"last smoke test: {smoke}")
            if smoke.upper().startswith("SMOKE FAIL"):
                status = "fail"
        except Exception:
            pass

    # An outstanding alert is the strongest signal something needed a human and never got one.
    alert_path = os.path.join(run_dir, "watchdog.alert")
    if os.path.exists(alert_path):
        try:
            with open(alert_path, "r", encoding="utf-8") as fh:
                alert = fh.read().strip()
            alert = alert[-400:] if len(alert) > 400 else alert
            parts.append(f"OUTSTANDING watchdog alert: {alert}")
            status = "fail"
        except Exception:
            parts.append("watchdog.alert exists but could not be read")
            status = "fail"

    remedy = None
    if status != "ok":
        remedy = ("check .run\\update.result / .run\\watchdog.log on the box; clear "
                  ".run\\watchdog.alert once the cause is understood")
    return _check("self_update", "Self-update / deploy history", status, " | ".join(parts), remedy)



def _check_actigraphy(repo) -> dict:
    """Is the WEARABLE's own accelerometer reaching the wake detector?

    This is a different question from "is the band streaming". ``cardiac_sensor`` goes green on
    heart rate alone, but the accelerometer is a separate PMD stream that can be refused
    independently -- and it is the one that actually catches awakenings: measured 6/6 against
    message-timestamp ground truth versus 2/6 for the HR-based stager, which called three of its
    misses REM. So a night can look perfectly healthy while the single best wake signal is
    silently absent, which is exactly what every night before 2026-08-28 looked like.

    ``_actigraphy_wake`` additionally REQUIRES ``activity_units == "counts"``: the phone's 0..1
    index is a ~17x different scale and a PIM threshold applied to it would be nonsense. So this
    reports the units too -- counts (the armband) enable the detector, phone_index does not.
    """
    try:
        from app import bridge
        rows = bridge.recent_actigraphy(repo.conn, minutes=15.0)
    except Exception as exc:
        return _check("actigraphy", "Wearable accelerometer", "info",
                      f"not readable ({exc!r})", None)
    if not rows:
        return _check(
            "actigraphy", "Wearable accelerometer", "info",
            "no accelerometer counts in the last 15 min -- the actigraphy wake detector "
            "(6/6 vs the stager's 2/6) is inactive; HR-only staging is in use",
            "check the forwarder log for 'start ACC ... ok'; PMD ACC can be refused "
            "independently of PPI/HR")
    latest = max(t for t, _ in rows)
    age_s = max(0.0, time.time() - latest)
    if age_s > 300:
        return _check("actigraphy", "Wearable accelerometer", "warn",
                      f"{len(rows)} counts but the newest is {age_s / 60:.0f} min old", None)
    return _check("actigraphy", "Wearable accelerometer", "ok",
                  f"{len(rows)} accelerometer count batches in the last 15 min "
                  f"(newest {age_s:.0f}s ago) -- the actigraphy wake detector is live", None)


#: A non-idle sample newer than this means the session is still running, and a night in
#: progress is not judged by the "did it reach MAINTENANCE" / "did pre-emption run" checks.
_SESSION_LIVE_WITHIN_MIN = 45.0


def _session_in_progress(repo) -> str | None:
    """night_date of a session whose newest non-idle sample is recent, else None. Never raises."""
    try:
        row = repo.conn.execute(
            "SELECT night_date, MAX(ts) FROM raw_samples WHERE controller_state IS NOT NULL "
            "AND controller_state NOT IN ('idle', 'None') AND night_date IS NOT NULL").fetchone()
        if not row or not row[0] or not row[1]:
            return None
        last = datetime.fromisoformat(str(row[1]))
        if last.tzinfo is not None:
            last = last.astimezone().replace(tzinfo=None)   # raw_samples.ts is naive local
        age_min = (datetime.now() - last).total_seconds() / 60.0
        return str(row[0]) if 0 <= age_min <= _SESSION_LIVE_WITHIN_MIN else None
    except Exception:
        return None


#: A run of non-idle samples interrupted by no sample at all for this long is two sessions.
_SESSION_GAP_SPLIT_H = 2.0
#: A session that STARTED in the daytime and was shorter than this is a nap or a lie-down,
#: not a night: it is not judged by the "did the night reach MAINTENANCE" check.
_NAP_MAX_H = 3.0
_DAY_FROM_H, _DAY_TO_H = 7, 19


def _recent_sessions(repo, since_night: str):
    """The individual SESSIONS in ``raw_samples`` from ``since_night`` on, oldest first:
    ``[{"night", "start", "end", "hours", "states"}]``. A session is a run of non-idle samples;
    an idle sample (or no sample for ``_SESSION_GAP_SPLIT_H``) ends it, and it is labelled
    with the night of its first sample. Raises when the table has no ``ts`` (callers fall back
    to the per-night counts).

    Grouping by ``night_date`` alone merged every session of a night into one: an evening
    lie-down at 17:30 and the night that followed read as a single 14-hour "session", and a
    nap on a night with no other session read as a night that never reached MAINTENANCE."""
    rows = repo.conn.execute(
        "SELECT night_date, ts, controller_state FROM raw_samples "
        "WHERE night_date IS NOT NULL AND night_date >= ? ORDER BY rowid ASC",
        (since_night,)).fetchall()
    out, cur = [], None
    for night, ts, state in rows:
        try:
            t = datetime.fromisoformat(str(ts))
        except Exception:
            continue
        if t.tzinfo is not None:
            t = t.astimezone().replace(tzinfo=None)
        idle = state is None or str(state) in ("idle", "None", "calibration")
        if cur is not None and (idle or (t - cur["end"]).total_seconds() / 3600.0
                                > _SESSION_GAP_SPLIT_H):
            out.append(cur)
            cur = None
        if idle:
            continue
        if cur is None:
            cur = {"night": str(night), "start": t, "end": t, "states": set()}
        cur["end"] = max(cur["end"], t)
        cur["states"].add(str(state))
    if cur is not None:
        out.append(cur)
    for sess in out:
        sess["hours"] = max(0.0, (sess["end"] - sess["start"]).total_seconds() / 3600.0)
    return out


def _is_nap_like(sess) -> bool:
    """Started in the daytime and short: a nap or an evening lie-down, not a night's sleep."""
    return (_DAY_FROM_H <= sess["start"].hour < _DAY_TO_H) and sess["hours"] < _NAP_MAX_H


def _check_maintenance_reached(repo) -> dict:
    """Did the controller actually reach MAINTENANCE on recent nights?

    MAINTENANCE is the load-bearing state of the whole system. Awakening PREVENTION runs
    only there (``SleepController.decide`` gates the wake-risk assessor, the precursor
    detector and the micro-arousal vote on ``sm.state is MAINTENANCE``), and the in-night
    steerer is MAINTENANCE-only too. A night that never gets past INDUCTION therefore runs
    with no wake protection whatsoever -- and every other check stays green while it happens,
    because the sensors are fine, the daemon is looping and the bed is being commanded.

    Measured on the three captured nights (2026-08-25/26/27): NOT ONE reached MAINTENANCE
    live. States were idle/wake_recovery, idle/induction/wake_window, and idle/induction.
    The cause was the sleep-onset persistence run resetting on a single noisy sample, so
    onset could not confirm and the INDUCTION -> MAINTENANCE transition never fired.
    """
    # LOCAL date, for the same reason as above: date('now') is UTC and would shift the
    # seven-day boundary by the UTC offset, silently dropping or adding a night.
    since = (datetime.now() - timedelta(days=7)).date().isoformat()
    try:
        rows = repo.conn.execute(
            "SELECT night_date, controller_state, COUNT(*) FROM raw_samples "
            "WHERE night_date IS NOT NULL AND night_date >= ? "
            "GROUP BY night_date, controller_state", (since,)).fetchall()
    except Exception as exc:
        return _check("maintenance_reached", "Sleep maintenance reached", "info",
                      f"not readable ({exc!r})", None)
    if not rows:
        return _check("maintenance_reached", "Sleep maintenance reached", "info",
                      "no nights recorded in the last 7 days", None)
    by_night: dict = {}
    for night, state, n in rows:
        by_night.setdefault(night, {})[str(state)] = n
    # Only judge nights that actually ran a session; a day spent entirely idle is not a failure.
    ran = {d: st for d, st in by_night.items()
           if any(k not in ("idle", "None") for k in st)}
    if not ran:
        return _check("maintenance_reached", "Sleep maintenance reached", "info",
                      f"{len(by_night)} night(s) recorded but none started a session", None)
    # ...and only SESSIONS that were a night. A nap (or an evening lie-down that ended before
    # sleep) is not a night without wake protection, but grouped by night_date it was judged as
    # one whenever it was the only session under its label -- e.g. the label after a session
    # that ran on past noon, or a night slept elsewhere.
    naps_only: list = []
    try:
        sessions = _recent_sessions(repo, since)
    except Exception:
        sessions = None
    if sessions:
        judged = {}
        for sess in sessions:
            if "maintenance" in sess["states"] or not _is_nap_like(sess):
                judged.setdefault(sess["night"], set()).update(sess["states"])
        naps_only = sorted(d for d in ran if d not in judged)
        ran = {d: {k: 1 for k in judged[d]} for d in ran if d in judged}
        if not ran:
            return _check("maintenance_reached", "Sleep maintenance reached", "info",
                          f"only nap-length daytime sessions in the last 7 days "
                          f"({', '.join(naps_only)}) -- not judged as nights", None)
    reached = [d for d, st in ran.items() if st.get("maintenance")]
    # A session STILL RUNNING has not failed to reach anything yet. At 20:27 on 2026-09-18 this
    # check warned "NONE of 1 recent session night(s) reached MAINTENANCE" about a night whose
    # session had begun at 20:06 -- the sleeper was not yet asleep -- and that warning sat in the
    # published report beside the real ones. A night is judged once its session has ended.
    live = _session_in_progress(repo)
    if live and live not in reached:
        ran.pop(live, None)
        if not ran:
            return _check("maintenance_reached", "Sleep maintenance reached", "info",
                          f"{live}: session in progress (still in induction) -- judged once it "
                          f"ends; no completed session night in the last 7 days", None)
    missed = sorted(d for d in ran if d not in reached)
    if not reached:
        return _check(
            "maintenance_reached", "Sleep maintenance reached", "warn",
            f"NONE of {len(ran)} recent session night(s) reached MAINTENANCE "
            f"({', '.join(missed)}) -- awakening prevention and in-night steering both run "
            f"ONLY in that state, so those nights had no wake protection at all",
            "check sleep-onset confirmation: MAINTENANCE is entered from INDUCTION on "
            "onset_confirmed, so an onset that never confirms strands the whole night")
    naps_note = (f" ({len(naps_only)} night label(s) held only a nap-length daytime session, "
                 f"not judged: {', '.join(naps_only)})" if naps_only else "")
    if missed:
        return _check("maintenance_reached", "Sleep maintenance reached", "warn",
                      f"{len(reached)}/{len(ran)} session night(s) reached MAINTENANCE; "
                      f"no wake protection on {', '.join(missed)}{naps_note}", None)
    return _check("maintenance_reached", "Sleep maintenance reached", "ok",
                  f"all {len(ran)} recent session night(s) reached MAINTENANCE -- awakening "
                  f"prevention and steering were able to run{naps_note}", None)


#: A session longer than this is not a night. The longest genuine span in the published record
#: is 8.7 hours (2026-08-23); the phantom ones ran 11.0, 13.8 and 14.8.
_MAX_PLAUSIBLE_SESSION_H = 11.0


def _check_session_outlived_the_night(repo) -> dict:
    """Did a session keep commanding the bed after the sleeper got up?

    Three separate defects let this happen and none of them showed up in any other check,
    because from the inside a phantom session looks exactly like a real one:

      * nothing could END a session on wearable evidence -- ``arousal.py`` reaches OUT_OF_BED
        only via ``presence is False``, which this account never reports,
      * WAKE_WINDOW had no upper bound and no exit, making it terminal,
      * the abandoned-session clock lived in process memory, so a redeploy reset it.

    Measured before the fixes: 2026-08-25 held WAKE_RECOVERY from 12:00 to 18:37 on 786 ticks
    with no heart rate at all, and 2026-08-27 ran induction/maintenance to 11:21 through a
    morning at 102-124 bpm. This check is how a regression gets noticed the next morning rather
    than three weeks later.
    """
    # One span per SESSION, not per night label: an evening lie-down and the night after it
    # are two sessions, and their combined span is not a session that outlived the night.
    since = (datetime.now() - timedelta(days=7)).date().isoformat()
    long_nights = []
    try:
        sessions = _recent_sessions(repo, since)
        n_sessions = len(sessions)
        for sess in sorted(sessions, key=lambda x: x["start"], reverse=True):
            if sess["hours"] > _MAX_PLAUSIBLE_SESSION_H:
                long_nights.append((sess["night"], sess["hours"],
                                    f"from {sess['start']:%H:%M}, last tick {sess['end']:%H:%M}"))
    except Exception:
        try:
            rows = repo.conn.execute(
                "SELECT night_date, MIN(ts), MAX(ts), COUNT(*) FROM raw_samples "
                "WHERE controller_state IS NOT NULL AND controller_state != 'idle' "
                "AND night_date >= ? GROUP BY night_date "
                "ORDER BY night_date DESC", (since,)).fetchall()
        except Exception as exc:
            return _check("session_span", "Session ended when you got up", "info",
                          f"not readable ({exc!r})", None)
        n_sessions = len(rows)
        for night, lo, hi, _n in rows:
            try:
                hours = (datetime.fromisoformat(str(hi))
                         - datetime.fromisoformat(str(lo))).total_seconds() / 3600.0
            except Exception:
                continue
            if hours > _MAX_PLAUSIBLE_SESSION_H:
                long_nights.append((str(night), hours, f"last tick {str(hi)[11:16]}"))
    rows = n_sessions
    if not rows:
        return _check("session_span", "Session ended when you got up", "info",
                      "no session nights in the last 7 days", None)
    if not long_nights:
        return _check("session_span", "Session ended when you got up", "ok",
                      f"all {rows} recent session(s) ended within "
                      f"{_MAX_PLAUSIBLE_SESSION_H:.0f}h of starting", None)
    worst = max(long_nights, key=lambda x: x[1])
    detail = ", ".join(f"{d} {h:.1f}h ({t})" for d, h, t in long_nights[:4])
    return _check(
        "session_span", "Session ended when you got up", "warn",
        f"{len(long_nights)} of {rows} recent session(s) ran longer than "
        f"{_MAX_PLAUSIBLE_SESSION_H:.0f}h -- {detail}. The bed was being conditioned for "
        f"nobody, and every statistic for {worst[0]} includes waking daytime physiology",
        "check the bed-exit detector (sleepctl/controller/bed_exit.py), the wake-window close "
        "(wake_window_close_min) and session_abandon_min")


def _check_preemption_ran(repo) -> dict:
    """Did awakening PRE-EMPTION actually fire on the most recent night?

    Detection and prevention are different questions, and only the second one matters to a
    person who keeps waking up. The ``interventions`` ledger records a narrower class of
    correction than pre-emption produces, so a pre-emptive nudge that resolved to a small or
    held command left no trace anywhere -- on 2026-08-27 the only way to establish that
    prevention had run was to replay the night through the controller offline and inspect
    ``_preempt_cool`` by hand. That is now recorded per tick in the decision payload, and this
    reads it back.
    """
    try:
        # The most recent night that actually RAN A SESSION, not simply the most recent
        # night_date. Judged the latter way this check condemns the evening in progress: at
        # 20:00 on 2026-09-01 it reported "the controller never entered MAINTENANCE, so
        # pre-emption had no opportunity to run" about a night that had not started yet, and
        # that warning sat next to five real ones.
        row = repo.conn.execute(
            "SELECT night_date FROM decisions WHERE night_date IS NOT NULL "
            "AND state IS NOT NULL AND state != 'idle' ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return _check("preemption_ran", "Awakening pre-emption", "info",
                          "no night with a session recorded yet", None)
        night = row[0]
        rows = repo.conn.execute(
            "SELECT state, log_payload FROM decisions WHERE night_date = ?", (night,)).fetchall()
    except Exception as exc:
        return _check("preemption_ran", "Awakening pre-emption", "info",
                      f"not readable ({exc!r})", None)
    # COUNT THE SAME TICKS ON BOTH SIDES OF THE RATIO.
    #
    # `pre` used to count every decision whose payload said preempting, INCLUDING ticks the
    # controller spent IDLE, while `maint` counted only maintenance ones. The result was a
    # ratio with a numerator drawn from a different population: 2026-09-04 reported
    # "pre-emption engaged on 2712/246 maintenance tick(s)". Pre-emption cannot act outside a
    # session, so an idle tick that computes a wake risk is telemetry, not prevention.
    maint = pre = pre_outside = 0
    reasons: dict = {}
    for state, payload in rows:
        in_session = str(state) in ("maintenance", "wake_recovery")
        if in_session:
            maint += 1
        try:
            pl = json.loads(payload) if payload else {}
        except Exception:
            continue
        p = pl.get("preemption") or {}
        if not p.get("preempting"):
            continue
        if not in_session:
            pre_outside += 1
            continue
        pre += 1
        for r in (p.get("precursor_reasons") or []) + (p.get("risk_reasons") or []):
            reasons[r] = reasons.get(r, 0) + 1
    if not maint:
        if _session_in_progress(repo) == night:
            return _check("preemption_ran", "Awakening pre-emption", "info",
                          f"{night}: session in progress and not yet in MAINTENANCE -- "
                          f"pre-emption is judged once the night ends", None)
        return _check("preemption_ran", "Awakening pre-emption", "warn",
                      f"{night}: the controller never entered MAINTENANCE, so pre-emption had "
                      f"no opportunity to run", "see the maintenance_reached check")
    if pre == 0:
        return _check(
            "preemption_ran", "Awakening pre-emption", "warn",
            f"{night}: {maint} maintenance tick(s) but pre-emption NEVER engaged -- no wake "
            f"risk, precursor or micro-arousal vote fired all night",
            "either the night was genuinely undisturbed, or the precursor/wake-risk thresholds "
            "are not reachable on this sensor set -- compare against the awakenings actually "
            "recorded in raw_samples.wake_event")
    top = ", ".join(f"{k} x{v}" for k, v in
                    sorted(reasons.items(), key=lambda kv: -kv[1])[:4]) or "no reasons recorded"
    aside = (f"; {pre_outside} further tick(s) computed a pre-empt while OUT of session, where "
             f"it cannot act" if pre_outside else "")
    return _check("preemption_ran", "Awakening pre-emption", "ok",
                  f"{night}: pre-emption engaged on {pre}/{maint} maintenance tick(s) "
                  f"({top}){aside}", None)


def _check_preemption_dead_zone(repo) -> dict:
    """Maintenance ticks that passed, with wake evidence, before pre-emption first engaged.

    This is structural, not a bug on its face: for the first 70 minutes after onset the only
    vulnerability term the risk model has is ``light_stage`` (+0.10) against a 0.5 threshold --
    ``cycle_boundary`` needs 70 minutes since onset, ``back_half`` 270, and the circadian window
    starts at 03:30. The first sleep cycle is normally the deepest and most protected, so having
    no structural alarm there is a reasonable default.

    It stops being reasonable when awakenings actually happen in that window. On 2026-08-27
    pre-emption did not engage until 00:49, 92 minutes after maintenance began, and five
    awakening ticks fell inside the gap. Reported alongside the precursor score distribution so
    the fix is decidable from evidence: near-miss precursors mean the threshold is wrong, flat
    ones mean there was genuinely nothing to act on and the gap is not the problem.
    """
    try:
        # The newest night that actually SLEPT. The daemon ticks all day, and from noon on an
        # idle afternoon tick carries the next night_date -- picking the newest night_date of
        # ANY decision swapped last night's result for "ok" on a night that has not happened.
        row = repo.conn.execute(
            "SELECT night_date FROM decisions WHERE night_date IS NOT NULL "
            "AND state IN ('maintenance', 'wake_recovery') "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return _check("preemption_dead_zone", "Pre-emption dead zone", "info",
                          "no maintenance decisions recorded yet", None)
        night = row[0]
        rows = repo.conn.execute(
            "SELECT state, log_payload FROM decisions WHERE night_date = ? ORDER BY id",
            (night,)).fetchall()
    except Exception as exc:
        return _check("preemption_dead_zone", "Pre-emption dead zone", "info",
                      f"not readable ({exc!r})", None)
    ticks = wakes = 0
    best_precursor = 0.0
    seen = False
    for state, payload in rows:
        if str(state) not in ("maintenance", "wake_recovery"):
            continue
        try:
            pl = json.loads(payload) if payload else {}
        except Exception:
            continue
        pre = pl.get("preemption") or {}
        if pre.get("preempting"):
            seen = True
            break
        ticks += 1
        if pl.get("wake_signals"):
            wakes += 1
        try:
            best_precursor = max(best_precursor, float(pre.get("precursor_score") or 0.0))
        except (TypeError, ValueError):
            pass
    if not ticks:
        return _check("preemption_dead_zone", "Pre-emption dead zone", "ok",
                      f"{night}: pre-emption was available from the first maintenance tick", None)
    if not seen:
        return _check("preemption_dead_zone", "Pre-emption dead zone", "warn",
                      f"{night}: pre-emption NEVER engaged across {ticks} maintenance tick(s)",
                      "see the preemption_ran check")
    if not wakes:
        return _check("preemption_dead_zone", "Pre-emption dead zone", "ok",
                      f"{night}: {ticks} maintenance tick(s) before pre-emption engaged, but no "
                      f"wake evidence in that window -- nothing to have acted on", None)
    return _check(
        "preemption_dead_zone", "Pre-emption dead zone", "warn",
        f"{night}: {wakes} tick(s) with wake evidence occurred in the {ticks}-tick window before "
        f"pre-emption first engaged; the highest precursor score reached in that window was "
        f"{best_precursor:.2f}",
        "the first ~70 min after onset has no structural vulnerability term, so only the "
        "precursor path can fire there -- if that peak score sits just under the precursor "
        "threshold the threshold is the thing to change, and if it is far below it there was no "
        "signal to act on and the gap is not the problem")


def _check_comfort_band_pinning(repo) -> dict:
    """Is the night being spent PINNED at an edge of the personal comfort band?

    The clamp working is not the same as the setpoint being right. On 2026-08-27 the band was
    65.0-68.5 F (cool_edge 65.5 and warm_edge 68.0, each widened by comfort_clamp_margin_f) and
    the commanded water sat at exactly 65.0 F -- the floor -- for the entire night, while the
    user woke 12 times. Every one of those awakenings happened at that floor.

    Two things make that worth reporting rather than treating as normal:

      * The margin widens the band on BOTH sides, so the effective floor is 0.5 F BELOW the
        learned cool edge -- the coldest temperature still rated comfortable. On the cold side
        that turns a learned limit into a suggestion, and this profile's own evidence records
        "cold_end_awakenings" at 63-64 F, only ~1 F further down.
      * The same evidence records best sleep at 69 F (a 160-minute unbroken stretch), which is
        ABOVE the band's ceiling of 68.5 F -- so the clamp cannot reach the temperature this
        user actually slept best at.

    Pinning is not itself a bug; a genuinely hot night should ride the cool edge. It is a signal
    that the band and the thermal intents disagree, and that the band is the thing deciding the
    night. Which way to move it is the user's call, so this reports and does not act.

    When the band in force was set from the sleeper's OWN choices (``comfort_revealed``; see
    ``sleepctl.learning.comfort_in_force``), sitting at its warm edge is their preference being
    honoured: reported as info, never as advice to lower anything. Sitting at its cold floor
    still warns -- that is the controller holding the bed under what they choose.
    """
    # Judge the night against the band the controller actually ran: the one the daemon
    # recorded when it attached it (the sweep moved by the comfort anchor, then re-centred on
    # what you have been choosing in bed), else the stored band moved by the anchor. Judging
    # the stored summer sweep instead "warned" on 2026-12-14 that 100% of a night spent on the
    # sleeper's own 80-85 F band sat at a 73 F ceiling, and told a cold sleeper to go colder.
    try:
        from sleepctl.learning.comfort_in_force import band_in_force
        band = band_in_force(repo)
    except Exception as exc:
        return _check("comfort_band", "Comfort-band pinning", "info",
                      f"no comfort profile readable ({exc!r})", None)
    if not band or band.get("cool_edge_f") is None or band.get("warm_edge_f") is None:
        return _check("comfort_band", "Comfort-band pinning", "info",
                      "no personal comfort band learned yet", None)
    _neutral = float(band.get("neutral_f") or 0)
    cool_edge, warm_edge = float(band["cool_edge_f"]), float(band["warm_edge_f"])
    # Your own choices set this band (comfort_revealed): its edges are your preference, not a
    # learned limit, and the stored sweep's edges are not what sets them.
    yours = bool(band.get("user_chosen"))
    try:
        row = repo.conn.execute(
            "SELECT night_date FROM raw_samples WHERE night_date IS NOT NULL "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return _check("comfort_band", "Comfort-band pinning", "info",
                          "no nights recorded", None)
        night = row[0]
        levels = [r[0] for r in repo.conn.execute(
            "SELECT commanded_level FROM raw_samples WHERE night_date = ? "
            "AND commanded_level IS NOT NULL AND controller_state IN "
            "('maintenance','wake_recovery')", (night,)).fetchall()]
    except Exception as exc:
        return _check("comfort_band", "Comfort-band pinning", "info",
                      f"not readable ({exc!r})", None)
    if not levels:
        return _check("comfort_band", "Comfort-band pinning", "info",
                      f"{night}: no in-maintenance commands to judge", None)
    try:
        from sleepctl.controller.calibration import level_to_fahrenheit
        temps = [level_to_fahrenheit(v) for v in levels]
    except Exception as exc:
        return _check("comfort_band", "Comfort-band pinning", "info",
                      f"level conversion unavailable ({exc!r})", None)
    lo = cool_edge - COMFORT_CLAMP_MARGIN_F
    hi = warm_edge + COMFORT_CLAMP_MARGIN_F
    # The controller opens the warm side to the neutral plus comfort_clamp_warm_allowance_f
    # (controller.decide). Judging against the sweep's edge alone called every tick above
    # 70 F "pinned at the warm ceiling" on 2026-12-02, a night spent at 71-72 F under a 73 F
    # ceiling.
    try:
        from sleepctl.config import AppConfig
        allow = float(AppConfig.default().tunables.comfort_clamp_warm_allowance_f or 0.0)
    except Exception:
        allow = 0.0
    if allow > 0 and _neutral:
        hi = max(hi, _neutral + allow)
    # Tolerance matches the DEVICE's resolution, not an arbitrary epsilon. The Eight Sleep
    # level table is coarse (68.0 F and 68.5 F are the same level, -58, which reads back as
    # 68.0 F), so a band edge on a half-degree is often not exactly reachable. A tolerance
    # tighter than one level step would report "never pinned" for a night spent welded to the
    # edge -- the failure mode this check exists to catch.
    edge_tol = 0.5
    # ...but never so loose that the NEUTRAL counts as an edge. With the evidence-corrected band
    # (67.0 / 69.0 / 69.5) the warm half is only 0.5 F wide, so a night held exactly at neutral
    # -- the intended resting point -- read as "100% pinned at the WARM ceiling" on 2026-09-07.
    # Pinned means beyond neutral, on the edge side.
    lo_thr = lo + edge_tol
    hi_thr = hi - edge_tol
    if _neutral:
        lo_thr = min(lo_thr, _neutral - 0.01)
        hi_thr = max(hi_thr, _neutral + 0.01)
    at_lo = sum(1 for t in temps if t <= lo_thr)
    at_hi = sum(1 for t in temps if t >= hi_thr)
    n = len(temps)
    if yours and at_lo / n >= 0.8:
        return _check(
            "comfort_band", "Comfort-band pinning", "warn",
            f"{night}: {at_lo}/{n} maintenance ticks ({100*at_lo/n:.0f}%) sat at the COLD floor "
            f"({lo:.1f}F) of the band set from your own choices (neutral {_neutral:.1f}F, "
            f"band {cool_edge:.1f}-{warm_edge:.1f}F) -- the controller held the bed below the "
            f"temperature you have been choosing",
            "if you are waking cold, the cooling intents (deep bias / settle) are pulling the "
            "bed under your own choice; setting it warmer in bed moves the band with you. The "
            "stored sweep's cool_edge_f does not set this floor")
    if yours and at_hi / n >= 0.8:
        # Not a fault: the bed ran as warm as you have chosen. Reported so the pinning is
        # visible, never as a reason to lower anything.
        return _check("comfort_band", "Comfort-band pinning", "info",
                      f"{night}: {at_hi}/{n} maintenance ticks ({100*at_hi/n:.0f}%) sat at the "
                      f"warm edge ({hi:.1f}F) of the band set from your own choices (neutral "
                      f"{_neutral:.1f}F, band {cool_edge:.1f}-{warm_edge:.1f}F) -- your "
                      f"preference in force, not a ceiling overriding it", None)
    if at_lo / n >= 0.8:
        return _check(
            "comfort_band", "Comfort-band pinning", "warn",
            f"{night}: {at_lo}/{n} maintenance ticks ({100*at_lo/n:.0f}%) sat at the COLD floor "
            f"of the comfort band ({lo:.1f}F; cool_edge {cool_edge:.1f}F minus the "
            f"{COMFORT_CLAMP_MARGIN_F:.1f}F margin) -- the band, not the controller, decided "
            f"this night, and it decided cold",
            f"if you are waking cold, raise cool_edge_f (currently {cool_edge:.1f}F) or drop "
            f"comfort_clamp_margin_f so the learned cold edge is a floor rather than a "
            f"suggestion; check whether your best-sleep temperature is even inside "
            f"{lo:.1f}-{hi:.1f}F")
    if at_hi / n >= 0.8:
        return _check("comfort_band", "Comfort-band pinning", "warn",
                      f"{night}: {at_hi}/{n} maintenance ticks ({100*at_hi/n:.0f}%) sat at the "
                      f"WARM ceiling of the comfort band ({hi:.1f}F)",
                      f"if you are waking hot, lower warm_edge_f (currently {warm_edge:.1f}F)")
    return _check("comfort_band", "Comfort-band pinning", "ok",
                  f"{night}: commands ranged {min(temps):.1f}-{max(temps):.1f}F inside the "
                  f"{lo:.1f}-{hi:.1f}F band{' set from your own choices' if yours else ''} "
                  f"without pinning to an edge", None)


#: Samples an excursion may last and still be a spike (a bad read) rather than a setpoint step.
SPIKE_MAX_SAMPLES = 3


def _check_device_level_glitches(repo) -> dict:
    """Device-reported heating levels that the bed could not physically have reached.

    ``raw_samples.commanded_level`` is populated from ``user.heating_level`` -- the DEVICE's
    readback, not our command (the model's own docstring says "level sent", which is wrong and
    misled an earlier analysis). The bed slews about 1.5 levels/min cooling and 4 warming, so a
    change of tens of levels between consecutive ~1-minute samples is not something the hardware
    can do. It is a bad cloud read, or an external setpoint change we did not make.

    Either way it silently corrupts everything computed from the series. On 2026-08-27 a single
    tick at level -100 (55 F) landed in the middle of a wake ramp that was otherwise a smooth
    66 -> 74 F climb, and made the night's reported water range read "55.0-74.0 F" -- a 19 F
    excursion that never happened.
    """
    try:
        # "T" separator, to match how raw_samples.ts is written. With a space separator the
        # string compare put EVERY sample from the cutoff day inside the window ("2026-09-16T..."
        # sorts after "2026-09-16 21:15"), which is how a -100 read from 10:57 on 2026-09-16 was
        # still being reported as a 2-day-window glitch at 21:15 on 2026-09-18.
        cutoff = (datetime.now() - timedelta(days=2)).isoformat("T", "seconds")
        rows = repo.conn.execute(
            "SELECT ts, commanded_level FROM raw_samples WHERE ts >= ? "
            "AND commanded_level IS NOT NULL ORDER BY id", (cutoff,)).fetchall()
    except Exception as exc:
        return _check("device_level_glitch", "Device level glitches", "info",
                      f"not readable ({exc!r})", None)
    if len(rows) < 3:
        return _check("device_level_glitch", "Device level glitches", "info",
                      "not enough level samples to judge", None)
    # A jump this large between consecutive samples exceeds any physical slew over a poll
    # interval, with generous headroom for a slow poll.
    jumps = []
    prev = None
    for ts, lv in rows:
        if prev is not None and abs(int(lv) - int(prev)) >= IMPLAUSIBLE_LEVEL_JUMP:
            jumps.append((ts, prev, lv))
        prev = lv
    if not jumps:
        return _check("device_level_glitch", "Device level glitches", "ok",
                      f"no implausible level jumps in {len(rows)} samples", None)

    # WHICH KIND OF GLITCH, because the two have completely different remedies and the check
    # used to offer both at once. A SPIKE is one sample at an impossible level with the series
    # returning to where it was -- a bad cloud read, nothing to chase. A STEP is a jump that
    # STAYS: the bed really is at a new setpoint, which the bed cannot have slewed to, which
    # means something else wrote it. Measured on 2026-08-29/30, all three excursions are spikes
    # to exactly -100 (the device floor) reverting within one sample, twice while IDLE, and two
    # of them share a timestamp with their neighbour -- the signature of a duplicated bad read,
    # not of the Eight Sleep app running a schedule.
    # Classify the EXCURSION, not each edge of it. A spike is two jumps -- out and back -- and
    # counting them separately makes every spike look like one spike plus one sustained step.
    levels = [int(lv) for _ts, lv in rows]
    spikes = steps = 0
    i = 1
    while i < len(levels):
        if abs(levels[i] - levels[i - 1]) >= IMPLAUSIBLE_LEVEL_JUMP:
            # Look a few samples ahead for the series coming back to where it was: raw_samples
            # carries two rows per tick, so a one-tick bad read can occupy two samples.
            base = levels[i - 1]
            back = None
            for j in range(i + 1, min(i + 1 + SPIKE_MAX_SAMPLES, len(levels))):
                if abs(levels[j] - base) < IMPLAUSIBLE_LEVEL_JUMP:
                    back = j
                    break
            if back is not None:
                spikes += 1
                i = back + 1    # skip the return edge; it is the same excursion
                continue
            steps += 1
        i += 1

    worst = max(jumps, key=lambda j: abs(int(j[2]) - int(j[1])))
    shape = (f"{spikes} one-sample spike(s) that reverted"
             + (f" and {steps} sustained step(s)" if steps else ""))
    if steps == 0:
        return _check(
            "device_level_glitch", "Device level glitches", "info",
            f"{len(jumps)} device-level jump(s) larger than {IMPLAUSIBLE_LEVEL_JUMP} levels -- "
            f"all {shape}, i.e. bad cloud reads rather than another controller. Worst: "
            f"{worst[1]} -> {worst[2]} at {str(worst[0])[:19]}",
            "no action needed beyond treating these samples as suspect in any range/exposure "
            "analysis; a spike that reverts within one sample cannot be a real setpoint change")
    return _check(
        "device_level_glitch", "Device level glitches", "warn",
        f"{len(jumps)} device-level jump(s) larger than {IMPLAUSIBLE_LEVEL_JUMP} levels between "
        f"consecutive samples -- {shape}. A sustained step is not something the bed can slew to, "
        f"so something else wrote it. Worst: {worst[1]} -> {worst[2]} at {str(worst[0])[:19]}",
        "check for another controller (the Eight Sleep app's own schedule) writing to the pod; "
        "treat these samples as suspect in any range/exposure analysis")



#: Maintenance ticks a night needs before "the controller never moved the water" is a verdict
#: rather than a short night.
MAINT_ACTED_MIN_TICKS = 120
#: A commanded range under this across the whole of maintenance is "never moved".
MAINT_ACTED_MIN_RANGE_F = 0.6


def _normalize_reason(reason: str) -> str:
    """Collapse a decision reason to its pattern: numbers out, trailing data-quality note out."""
    r = re.sub(r"\[data_quality=[^\]]*\]", "", reason or "")
    r = re.sub(r"\d+(\.\d+)?", "#", r)
    return re.sub(r"\s+", " ", r).strip()[:120]


def _check_maintenance_acted(repo) -> dict:
    """Did the controller ever MOVE the water during last night's maintenance, and if not, what
    did every tick say instead?

    2026-09-07: 482 maintenance ticks, 162 of them pre-empting and 136 with a deepen verdict,
    and the commanded water never left 69.0-69.5 F. Every per-tick check was green -- the
    pre-empt ran, steering judged, the band was respected -- and the one question that mattered
    ("did anything happen?") was not asked. The reason histogram is the diagnosis: the same
    text that explains each individual hold, counted across the night."""
    try:
        night = repo.conn.execute(
            "SELECT night_date FROM decisions WHERE night_date IS NOT NULL AND state IN "
            "('maintenance','wake_recovery') ORDER BY id DESC LIMIT 1").fetchone()
        if not night:
            return _check("maintenance_acted", "Maintenance moved the water", "info",
                          "no maintenance decisions recorded yet", None)
        night = night[0]
        rows = repo.conn.execute(
            "SELECT target_temp_f, action, reason, thermal_intent FROM decisions "
            "WHERE night_date = ? AND state IN ('maintenance','wake_recovery')",
            (night,)).fetchall()
    except Exception as exc:
        return _check("maintenance_acted", "Maintenance moved the water", "info",
                      f"not readable ({exc!r})", None)
    n = len(rows)
    temps = [float(r[0]) for r in rows if r[0] is not None]
    hist: dict = {}
    intents: dict = {}
    for r in rows:
        key = _normalize_reason(r[2] or "")
        hist[key] = hist.get(key, 0) + 1
        intents[r[3] or "?"] = intents.get(r[3] or "?", 0) + 1
    top = sorted(hist.items(), key=lambda kv: -kv[1])[:4]
    top_txt = "; ".join(f"{c}x '{k}'" for k, c in top)
    intents_txt = ", ".join(f"{k} x{v}" for k, v in sorted(intents.items(), key=lambda kv: -kv[1]))
    if n < MAINT_ACTED_MIN_TICKS or not temps:
        return _check("maintenance_acted", "Maintenance moved the water", "info",
                      f"{night}: only {n} maintenance tick(s) -- too short to judge", None)
    rng = max(temps) - min(temps)
    moved = sum(1 for r in rows if (r[1] or "hold") != "hold")
    active_intents = sum(v for k, v in intents.items() if k not in ("stabilize", "?"))
    if rng < MAINT_ACTED_MIN_RANGE_F and active_intents > 0 and not _settle_cooling_allowed():
        # 2026-09-20: settle_cool and deep_bias_cool BOTH resolve to neutral under the
        # no-cooling policy (68 F woke this user), so a night of "active" intents landing on
        # one temperature is the design, not a layer swallowing the moves. Saying otherwise
        # would pin the battery to DEGRADED every night for doing exactly what was asked.
        return _check(
            "maintenance_acted", "Maintenance moved the water", "info",
            f"{night}: {n} maintenance ticks held {min(temps):.1f}-{max(temps):.1f}F "
            f"(range {rng:.1f}F). {active_intents} tick(s) asked for a cooling intent "
            f"(intents: {intents_txt}) and every one resolved to neutral: settle cooling is "
            f"switched off for this user, so holding IS the action.", None)
    if rng < MAINT_ACTED_MIN_RANGE_F and active_intents > 0:
        return _check(
            "maintenance_acted", "Maintenance moved the water", "warn",
            f"{night}: {n} maintenance ticks commanded {min(temps):.1f}-{max(temps):.1f}F "
            f"(range {rng:.1f}F) with {active_intents} tick(s) asking for something other than "
            f"a hold (intents: {intents_txt}) -- the controller judged all night and never "
            f"moved the water. Reasons: {top_txt}",
            "the reasons above name the layer that swallowed the moves (clamp, cap, stabilizer, "
            "guardrail, data quality); fix that layer rather than the detector")
    return _check("maintenance_acted", "Maintenance moved the water", "ok",
                  f"{night}: {n} maintenance ticks, {moved} moved the water, commanded "
                  f"{min(temps):.1f}-{max(temps):.1f}F (intents: {intents_txt})", None)

#: Days of samples with NO bed temperature ever before it is reported as a standing account
#: limitation (info) rather than a feedback fault (warn).
BED_TEMP_PERMANENT_AFTER_DAYS = 7.0


def _check_bed_temperature(repo, extra: dict | None = None) -> dict:
    """Is the controller getting a MEASURED bed temperature at all?

    This is the primary feedback signal of the whole thermal loop. With it,
    ``ThermalPlanner.resolve`` closes the loop on the composite (bed+ambient) temperature:
    error in felt degrees nudges the commanded water, and an overshoot corrects itself.
    Without it, ``resolve`` falls through to ``required_water_open_loop`` -- pure feedforward
    that INVERTS the blend, dividing (target - ambient) by ``composite_bed_weight``. That
    amplifies every degree of demanded cooling by 1/a with nothing measuring the result.

    Measured across the three captured nights (2026-08-25/26/27): ``bed_temp_f`` was NULL on
    6835 of 6835 samples. The closed loop has never once engaged; every night has run fully
    open-loop. What that actually looks like is a STEADY overnight command of about -60 to
    -70 rather than a runaway (2026-08-25 touched the -100 floor for exactly one tick, so do
    not read this as saturation) -- but it is a steady level nothing is checking against a
    measurement, for a user whose reported reason for waking is that the bed gets too cold.
    Nothing in this report said a word about it, which is why this check exists.

    The reading comes from the trends session timeseries (``tempBedC``), the same Eight Sleep
    surface that supplies ``presence`` -- also permanently None here -- so a total absence is
    most likely an account/membership limitation rather than a transient gap. That is worth
    stating plainly rather than leaving the loop silently open.
    """
    try:
        # LOCAL cutoff, computed in Python. `raw_samples.ts` is NAIVE LOCAL (see the timestamp
        # convention at the top of storage/schema.py) while SQLite's datetime('now') is UTC, so a
        # bare `ts >= datetime('now','-2 days')` compares the two conventions and shifts the
        # window by the machine's whole UTC offset -- the exact class of bug that docstring warns
        # about, and which already cost this project a capacity detector that never fired.
        # "T" separator, to match how raw_samples.ts is written. With a space separator the
        # string compare put EVERY sample from the cutoff day inside the window ("2026-09-16T..."
        # sorts after "2026-09-16 21:15"), which is how a -100 read from 10:57 on 2026-09-16 was
        # still being reported as a 2-day-window glitch at 21:15 on 2026-09-18.
        cutoff = (datetime.now() - timedelta(days=2)).isoformat("T", "seconds")
        row = repo.conn.execute(
            "SELECT COUNT(*), COUNT(bed_temp_f), MAX(ts) FROM raw_samples WHERE ts >= ?",
            (cutoff,)).fetchone()
    except Exception as exc:
        return _check("bed_temperature", "Bed temperature feedback", "info",
                      f"not readable ({exc!r})", None)
    total, measured, _last = (row[0] or 0), (row[1] or 0), row[2]
    if not total:
        return _check("bed_temperature", "Bed temperature feedback", "info",
                      "no samples in the last 2 days", None)
    if measured == 0:
        why = (extra or {}).get("bed_temp_reason")
        because = f" -- reason: {why}" if why else ""
        # NEVER measured, over weeks of samples, is an account limitation rather than a fault
        # that appeared: the trends timeseries that carries tempBedC is the same surface as
        # presence, unavailable here since day one. A permanent fact belongs on the page as
        # information; carried as a WARN it kept the report DEGRADED every day for a month and
        # taught the reader to skim past the warnings that change.
        try:
            ever = repo.conn.execute(
                "SELECT COUNT(bed_temp_f), MIN(ts), MAX(ts) FROM raw_samples").fetchone()
            span_days = ((datetime.fromisoformat(str(ever[2])) -
                          datetime.fromisoformat(str(ever[1]))).total_seconds() / 86400.0
                         if ever and ever[1] and ever[2] else 0.0)
            permanent = (ever[0] or 0) == 0 and span_days >= BED_TEMP_PERMANENT_AFTER_DAYS
        except Exception:
            permanent = False
        if permanent:
            return _check(
                "bed_temperature", "Bed temperature feedback", "info",
                f"no measured bed temperature on this account in {span_days:.0f} days of "
                f"samples -- the thermal loop runs open-loop by design here (tempBedC is on "
                f"the same paywalled surface as presence){because}",
                "nothing to do on the box: the cooling floor is kept conservative and the "
                "commanded water is trusted; an independent bed sensor can close the loop "
                "via /bedtemp/ingest")
        return _check(
            "bed_temperature", "Bed temperature feedback", "warn",
            f"NO measured bed temperature in {total} samples over the last 2 days -- the "
            f"thermal loop is running fully OPEN-LOOP, so the commanded water is never checked "
            f"against a measurement{because}",
            "bed temp comes from the trends session timeseries (tempBedC), the same surface as "
            "presence -- which is also permanently unavailable on this account. Until it is "
            "readable, keep the cooling floor conservative rather than trusting the inversion")
    frac = measured / total
    if frac < 0.25:
        return _check("bed_temperature", "Bed temperature feedback", "warn",
                      f"measured on only {measured}/{total} samples ({frac:.0%}) in the last "
                      f"2 days -- the loop is open more often than it is closed", None)
    return _check("bed_temperature", "Bed temperature feedback", "ok",
                  f"measured on {measured}/{total} samples ({frac:.0%}) -- the composite "
                  f"feedback loop is closing", None)


def strap_enabled() -> bool:
    """Is the chest/arm strap (Polar Verity) switched on? The same test the watchdog uses to
    launch its forwarder (scripts/windows-watchdog.ps1): SLEEPCTL_VERITY set and not 0/false/off/no."""
    v = (os.environ.get("SLEEPCTL_VERITY") or "").strip().lower()
    return bool(v) and v not in ("0", "false", "off", "no")


#: What to tell the user when the Apple Watch's overnight stream is the missing piece. The Watch
#: streams only inside its overnight session (ios/Watch/HeartStreamer.swift), which the user
#: starts, or the phone starts when it sees a night running (``services._watch_stream``).
WATCH_STREAM_REMEDY = ("start \"Going to sleep\" on the Watch (or open the Home Base app, which "
                       "starts the Watch stream when a night is running); keep the Watch on your "
                       "wrist")


def wearable_source(repo) -> dict:
    """Which wearable is the heart-rate source: ``{"source": "apple_watch" | "verity",
    "watch": {"live", "age_s"}}``.

    The Apple Watch when the strap is switched off (SLEEPCTL_VERITY is not 1), or when the Watch
    has sent anything in the last hour (``services._watch_stream`` looks back an hour; its
    ``live`` is the same < 180 s test the phone and the Watch use). Otherwise the Verity, and every
    Verity-era message and policy applies unchanged. Never raises."""
    try:
        from app.services import _watch_stream
        watch = _watch_stream(repo)
    except Exception:
        watch = {"live": False, "age_s": None}
    recent = watch.get("age_s") is not None
    src = "apple_watch" if (recent or not strap_enabled()) else "verity"
    return {"source": src, "watch": watch}


def _check_verity_forwarder(run_dir: str, now: float) -> dict:
    """Is the BLE bridge PROCESS alive, as distinct from data arriving?

    ``cardiac_sensor`` answers "is physiology reaching the controller". This answers the
    different question underneath it: is the forwarder still looping at all. The two separate
    because a BLE link can stay open long after notifications stop -- the forwarder then sits in
    a session that will never produce another sample, and the supervisor's process check passes
    because a wedged process is still a process (2026-08-26: 25 samples at 19:00, then ten hours
    of nothing).

    The forwarder touches ``verity.heartbeat`` every loop, INCLUDING while it is deliberately
    idle during its not-worn release backoff, so a stale file means wedged rather than resting.
    """
    auto = os.path.exists(os.path.join(run_dir, "verity.auto"))     # the backup setting is "auto"
    if not strap_enabled() and not auto:
        # 2026-12-13: the band was retired and the Apple Watch became the only heart-rate
        # source, but a four-day-old heartbeat file kept this check (and the verdict) at FAIL.
        return _check("verity_forwarder", "Verity forwarder process", "info",
                      "switched off (SLEEPCTL_VERITY is not 1): the Apple Watch app is the "
                      "heart-rate source", None)
    hb = os.path.join(run_dir, "verity.heartbeat")
    age = _file_age_s(hb, now)
    if age is None:
        return _check("verity_forwarder", "Verity forwarder process", "info",
                      "no forwarder heartbeat yet (not started, or an older build that "
                      "predates the heartbeat)", None)
    if age <= 300:
        return _check("verity_forwarder", "Verity forwarder process", "ok",
                      f"looping (heartbeat {int(age)}s ago)", None)
    if age <= 1500:
        return _check("verity_forwarder", "Verity forwarder process", "warn",
                      f"heartbeat {int(age / 60)} min stale — the bridge may be wedged",
                      "the watchdog kills a forwarder whose heartbeat passes 25 min; "
                      "check .run\\verity.log")
    if auto and not strap_enabled():
        # a backup that is not looping is worth saying, never worth failing the night's verdict
        return _check("verity_forwarder", "Armband backup process", "warn",
                      f"heartbeat {int(age / 60)} min stale — the backup armband is not "
                      f"looping (the Watch is unaffected)",
                      "check .run\\verity.log; or switch the armband backup off in Settings")
    return _check("verity_forwarder", "Verity forwarder process", "fail",
                  f"heartbeat {int(age / 60)} min stale — the bridge is not looping",
                  "check .run\\verity.log and that SLEEPCTL_VERITY=1; the watchdog should be "
                  "killing and relaunching it")


def _check_lan_access(run_dir: str) -> dict:
    """Can a phone on the same network actually open the dashboard?

    Everything else answers "is the box working"; this answers "can you reach it", which is a
    different question with its own failure mode. The inbound rule for port 3000 was created
    once, for the PRIVATE profile only, so when Windows re-categorises the network as PUBLIC
    the phone is blocked while api/web/daemon all stay green -- the box looks perfect and the
    site is simply gone. The watchdog now re-checks this every 5 minutes (Ensure-LanAccess)
    and records what it found here, including the URL to open.
    """
    import json as _json

    path = os.path.join(run_dir, "lan.state")
    if not os.path.exists(path):
        return _check("lan_access", "Dashboard reachable on your network", "info",
                      "no LAN state recorded yet (watchdog older than this check)", None)
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            st = _json.load(fh)
    except Exception as exc:
        return _check("lan_access", "Dashboard reachable on your network", "info",
                      f"lan.state unreadable ({exc!r})", None)
    url = st.get("url")
    profiles = ", ".join(st.get("profiles") or []) or "unknown"
    rules = ", ".join(st.get("rules") or []) or "none"
    if not url:
        return _check("lan_access", "Dashboard reachable on your network", "warn",
                      f"the box has no usable LAN address (profiles: {profiles})",
                      "check the machine's network connection; without a LAN address only "
                      "the box itself can open the dashboard")
    detail = f"open {url} on the same network -- network profile: {profiles}; port-3000 rules: {rules}"
    # `covered` is measured from the rules as Windows actually holds them (enabled, allow, and
    # matching the profile this machine is on right now), not from what the watchdog intended
    # to create -- the rule that caused this was made once for one profile and never revisited.
    if st.get("covered") is False:
        return _check("lan_access", "Dashboard reachable on your network", "warn",
                      detail + ". No enabled allow-rule covers the profile this machine is on, "
                      "so inbound port 3000 is blocked and only the box itself can open the "
                      "dashboard",
                      "on the box: set this network to Private (Settings > Network), or run the "
                      "watchdog elevated so it can add the rule itself")
    if st.get("public"):
        return _check("lan_access", "Dashboard reachable on your network", "ok",
                      detail + ". Windows marks this network PUBLIC, so port 3000 is open to "
                      "the local subnet only", None)
    return _check("lan_access", "Dashboard reachable on your network", "ok", detail, None)


def _check_remote_access(run_dir: str) -> dict:
    """Is the Tailscale funnel (remote UI / live /diag) up, and if not, why?

    Remote access is NOT sleep control: the bed is steered by the daemon whether or not the
    funnel exists. So a broken funnel is a WARN with the remedy, never a FAIL -- and never
    something the watchdog storms over. On 2026-09-18 the watchdog ran `tailscale up` every
    16 seconds against a backend that was not logged in, tripped its own restart-storm hold
    twice in ten minutes, and raised a CRITICAL alert that put the whole report on DEGRADED
    for a component that has no bearing on tonight's sleep. The watchdog now records the
    backend's own state here instead of retrying blindly (see Ensure-Tailscale).
    """
    path = os.path.join(run_dir, "tailscale.state")
    if not os.path.exists(path):
        return _check("remote_access", "Remote access (Tailscale funnel)", "info",
                      "no tailscale state recorded yet (watchdog older than this check, or "
                      "tailscale not installed)", None)
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            text = fh.read().strip()[:400]
    except Exception as exc:
        return _check("remote_access", "Remote access (Tailscale funnel)", "info",
                      f"tailscale.state unreadable ({exc!r})", None)
    state = text.split()[0] if text else ""
    if state.lower() == "running":
        return _check("remote_access", "Remote access (Tailscale funnel)", "ok",
                      f"tailscale {text}", None)
    remedy = None
    if os.path.exists(os.path.join(run_dir, "tailscale-login.url")):
        # The URL itself is a credential (it would let anyone join the tailnet), so it is NOT
        # published here -- the dashboard serves it to an authenticated session instead.
        return _check(
            "remote_access", "Remote access (Tailscale funnel)", "warn",
            f"remote UI unreachable: tailscale {text or 'state unknown'}; a browser login is "
            f"waiting to re-attach this machine",
            "open the dashboard on your own network and use the one-tap link on Diagnostics "
            "(or put TS_AUTHKEY from the Tailscale admin console into deploy\\.env for an "
            "automatic re-attach). Sleep control does not depend on this")
    if state.lower() in ("needslogin", "needsmachineauth"):
        remedy = ("the tailscale backend on the box needs a login: run `tailscale login` (or "
                  "`tailscale up`) in a shell there and approve in the browser; nothing about "
                  "sleep control depends on it")
    elif state.lower() == "stopped":
        remedy = "run `tailscale up` on the box; the watchdog retries this at most every 10 min"
    elif state.lower() == "nofunnel":
        remedy = "run `tailscale funnel --bg 3000` on the box; the watchdog retries every 10 min"
    return _check("remote_access", "Remote access (Tailscale funnel)", "warn",
                  f"remote UI unreachable: tailscale {text or 'state unknown'}", remedy)


def _check_wearable_receivers(repo) -> dict:
    """Which receivers have held a link to the band recently, and what each delivers.

    Redundant capture means TWO radios (the Windows box and a Pi at the bedside) each holding a
    link: the band accepts two centrals, its PMD channel serves one, and the API referees which
    receiver takes the accelerometer/PPI and which stands by on heart rate. This is where that
    arrangement becomes visible, so "only heart rate" can be read as "the PMD holder went away
    and nobody stepped up" rather than as a band fault.
    """
    try:
        from app.services import wearable_receivers
        rx = wearable_receivers(repo, max_age_s=3600.0)
    except Exception as exc:
        return _check("wearable_receivers", "Wearable receivers", "info",
                      f"not readable ({exc!r})", None)
    if not rx:
        return _check("wearable_receivers", "Wearable receivers", "info",
                      "no receiver has reported a link in the last hour", None)
    live = [r for r in rx if r.get("state") == "connected"
            and r.get("age_s") is not None and r["age_s"] < 600]
    parts = []
    for r in rx:
        streams = ", ".join(r.get("streams") or []) or "no streams"
        parts.append(f"{r['source']}: {r.get('state')} ({streams}; {r.get('age_s', 0) / 60:.0f} min ago)")
    detail = f"{len(rx)} receiver(s) seen in the last hour -- " + " | ".join(parts)
    if len(rx) == 1:
        return _check("wearable_receivers", "Wearable receivers", "info",
                      detail + ". One radio, no redundancy: a dropped link is a gap until it "
                      "reconnects", "a second receiver (deploy/PI_BRIDGE.md) holds a parallel "
                      "link and takes over the streams the first one loses")
    pmd = [r for r in live if any(("ACC" in x.upper() or "PPI" in x.upper())
                                  for x in (r.get("streams") or []))]
    if live and not pmd:
        return _check("wearable_receivers", "Wearable receivers", "warn",
                      detail + ". Receivers are linked but none holds the PMD streams",
                      "the standby receiver steps up after 3 min without PMD data; if this "
                      "persists the band's PMD channel is held by a third central (phone)")
    return _check("wearable_receivers", "Wearable receivers", "ok", detail, None)


def _check_publishers(run_dir: str) -> dict:
    """Are the two GitHub relay publishers actually succeeding?

    These branches are the ONLY channel an off-box operator has to this machine (the sandbox
    can't reach its funnel -- see windows-watchdog.ps1). `health` carries operational status;
    `night-data` carries the per-night sensor/staging/steering detail. Each publisher records a
    one-line verdict to ``.run/<name>-publish.result`` ("OK <ts> ..." / "FAIL <reason>"), but
    nothing published those verdicts -- so a publisher that started failing looked exactly like a
    quiet night: no new data, no explanation, and no way to tell the difference from off-box.
    A broken night-data publisher in particular is a total blackout of the data channel, so it
    must be loud on the channel that still works.
    """
    parts: list[str] = []
    status = "ok"
    now = time.time()
    for label, fname in (("health", "health-publish.result"),
                         ("night-data", "night-data-publish.result")):
        path = os.path.join(run_dir, fname)
        if not os.path.exists(path):
            # Benign, not a fault: a freshly-set-up box (or one that just deployed the publisher
            # for the first time) hasn't had a cycle yet. Absence is NOT the signal -- staleness
            # below is, because that's what "it was working and silently stopped" looks like.
            parts.append(f"{label}: never run")
            status = _worse(status, "info")
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                verdict = fh.read().strip()[:200]
        except Exception as exc:
            parts.append(f"{label}: result unreadable ({exc!r})")
            status = _worse(status, "warn")
            continue
        age_min = (now - os.path.getmtime(path)) / 60.0
        parts.append(f"{label}: {verdict} ({age_min:.0f} min ago)")
        if verdict.upper().startswith("FAIL"):
            status = _worse(status, "fail")
        elif age_min > _PUBLISH_STALE_MIN:
            # Both publishers run on a ~10 min cadence; several missed cycles means the publisher
            # (or the watchdog tick that launches it) has stopped, even though the last verdict
            # it managed to write still says OK.
            parts[-1] += " -- STALE, publisher appears to have stopped"
            status = _worse(status, "warn")
    remedy = None
    if status not in ("ok", "info"):
        remedy = ("run scripts\\publish-night-data.ps1 (or publish-health.ps1) by hand to see the "
                  "error; check .run\\night-data-publish.log")
    return _check("publishers", "GitHub relay publishers", status, " | ".join(parts), remedy)


# Both relay publishers fire on a ~10 min watchdog cadence; allow several missed cycles before
# calling it stopped, so a slow git push or one skipped tick isn't reported as a fault.
_PUBLISH_STALE_MIN = 45.0

# "info" outranks "ok" so a check that is partly "nothing to report yet" surfaces as info rather
# than claiming everything is fine -- but it stays below warn/fail, and (like every other info
# check, e.g. version) it does NOT drag the overall verdict off HEALTHY.
_SEVERITY_RANK = {"ok": 0, "info": 1, "warn": 2, "fail": 3}


def _worse(a: str, b: str) -> str:
    """The more severe of two check statuses (ok < info < warn < fail)."""
    return a if _SEVERITY_RANK.get(a, 0) >= _SEVERITY_RANK.get(b, 0) else b


# ------------------------------------------------------------------ process / port liveness
def _check_daemon_heartbeat(run_dir: str, now: float) -> dict:
    age = _file_age_s(os.path.join(run_dir, "daemon.heartbeat"), now)
    remedy = "daemon down — watchdog should restart it; if it keeps flapping, run doctor.ps1"
    if age is None:
        return _check("daemon_heartbeat", "Control daemon heartbeat", "fail",
                      "daemon.heartbeat not found — the daemon has never checked in", remedy)
    if age > DAEMON_HEARTBEAT_STALE_S:
        return _check("daemon_heartbeat", "Control daemon heartbeat", "fail",
                      f"last heartbeat {age:.0f}s ago (> {DAEMON_HEARTBEAT_STALE_S}s)", remedy)
    return _check("daemon_heartbeat", "Control daemon heartbeat", "ok",
                  f"last heartbeat {age:.0f}s ago", None)


def _check_watchdog_heartbeat(run_dir: str, now: float) -> dict:
    age = _file_age_s(os.path.join(run_dir, "watchdog.heartbeat"), now)
    remedy = "watchdog not looping — check watchdog.log; the Scheduled Task may need a restart"
    if age is None:
        return _check("watchdog_heartbeat", "Watchdog heartbeat", "fail",
                      "watchdog.heartbeat not found — the watchdog may not be running", remedy)
    if age > WATCHDOG_HEARTBEAT_STALE_S:
        return _check("watchdog_heartbeat", "Watchdog heartbeat", "fail",
                      f"last heartbeat {age:.0f}s ago (> {WATCHDOG_HEARTBEAT_STALE_S}s)", remedy)
    return _check("watchdog_heartbeat", "Watchdog heartbeat", "ok",
                  f"last heartbeat {age:.0f}s ago", None)



def _check_watchdog_code(repo_root: str, run_dir: str, now: float) -> dict:
    """Is the watchdog PROCESS running the watchdog SCRIPT that was deployed? A self-update
    swaps the file, not the process, so a settings change (publish cadence, BT-reset handling)
    can deploy and never take effect -- exactly why health snapshots stayed 10 min apart for
    eleven days after the interval was cut to 3. See ``app.watchdog_code``.

    On the cloud server (SLEEPCTL_HOST=cloud) there is no long-running watchdog: systemd starts
    deploy/cloud/supervisor.py fresh from disk every minute, so it is always the deployed code."""
    if (os.environ.get("SLEEPCTL_HOST") or "").strip().lower() == "cloud":
        return _check("watchdog_code", "Watchdog code currency", "ok",
                      "cloud server: the supervisor runs fresh from disk every minute")
    try:
        from app.watchdog_code import assess
        a = assess(repo_root, run_dir, now)
    except Exception as exc:
        return _check("watchdog_code", "Watchdog code currency", "info", f"could not assess: {exc!r}")
    since = f" (process started {a['running_since']})" if a.get("running_since") else " (start time unknown)"
    if a["stale"] is None:
        return _check("watchdog_code", "Watchdog code currency", "info", a["reason"] + since)
    if not a["stale"]:
        return _check("watchdog_code", "Watchdog code currency", "ok", a["reason"] + since)
    changed = f"; script on disk changed {a['script_changed']}" if a.get("script_changed") else ""
    if a["safe_to_self_restart"]:
        return _check("watchdog_code", "Watchdog code currency", "warn",
                      a["reason"] + since + changed + " -- the API asks it to restart itself automatically (at most every 30 min)",
                      "Wait for the next restart request; if this persists, POST /diag/action/restart-watchdog.")
    return _check("watchdog_code", "Watchdog code currency", "warn",
                  a["reason"] + since + changed
                  + " -- this process predates the 2026-08-05 self-restart fix, so a restart request could strand the stack; not requested automatically",
                  "On the box: end the SleepController scheduled task and start it again (or run scripts\\windows-always-on.ps1).")

def _check_api() -> dict:
    # If this function is running at all, a request made it through the API process — so this
    # is definitionally "ok". It exists as an explicit check for symmetry/readability and so the
    # verdict aggregation has a named, always-present anchor for "the API itself is up".
    return _check("api", "API process", "ok", "this request was served, so the API is up", None)


def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _check_web() -> dict:
    if _port_open("127.0.0.1", 3000):
        return _check("web", "Web UI (port 3000)", "ok",
                      "something is listening on 127.0.0.1:3000", None)
    return _check("web", "Web UI (port 3000)", "warn",
                  "nothing is listening on 127.0.0.1:3000",
                  "the Next.js server isn't up — the watchdog should start it; "
                  "check web.log/web.err/web-build.log")


def _check_runtime_state_fresh(rt: dict, stale_seconds: int) -> dict:
    updated = rt.get("updated")
    remedy = "daemon not publishing state — it may be stuck or dead; check daemon.log/daemon.err"
    if updated is None:
        return _check("runtime_state_fresh", "Runtime state freshness", "fail",
                      "no runtime_state has ever been published", remedy)
    age = _age_seconds_iso(updated)
    age_txt = f"{age:.0f}s ago" if age is not None else "unknown age"
    if bool(rt.get("stale")):
        return _check("runtime_state_fresh", "Runtime state freshness", "fail",
                      f"last update {age_txt} (stale threshold {stale_seconds}s)", remedy)
    return _check("runtime_state_fresh", "Runtime state freshness", "ok",
                  f"last update {age_txt}", None)


# ------------------------------------------------------------------ device / control state
def _check_device_water(extra: dict) -> dict:
    device = extra.get("device") or {}
    has_water = device.get("has_water") if isinstance(device, dict) else None
    if has_water is False:
        return _check("device_water", "Water reservoir", "fail",
                      "has_water=false — the bed can't heat or cool",
                      "fill the Hub reservoir + PRIME")
    if has_water is None:
        return _check("device_water", "Water reservoir", "info",
                      "unknown (no device telemetry yet)", None)
    return _check("device_water", "Water reservoir", "ok", "reservoir has water", None)


def _check_device_online(extra: dict) -> dict:
    device = extra.get("device") or {}
    online = device.get("online") if isinstance(device, dict) else None
    if online is False:
        return _check("device_online", "Device online", "fail",
                      "the bed/hub is reporting offline",
                      "check the Hub's network connection/power; verify Eight Sleep cloud status")
    if online is None:
        return _check("device_online", "Device online", "info",
                      "unknown (no device telemetry yet)", None)
    return _check("device_online", "Device online", "ok", "device reports online", None)


def _check_bed_follows(extra: dict) -> dict:
    """Did the bed take the last temperature we sent it, on the side we are reading?"""
    name = "Bed takes its temperatures"
    dv = extra.get("bed_delivery")
    if not isinstance(dv, dict) or not dv.get("state"):
        return _check("bed_follows", name, "info", "not reported yet", None)
    side = ((extra.get("eight_sensors") or {}).get("assigned_side")
            if isinstance(extra.get("eight_sensors"), dict) else None)
    where = f" (account on: {side})" if side else ""
    reads = "off" if dv.get("side_off") else dv.get("bed_target_level")
    if dv["state"] == "failed":
        return _check("bed_follows", name, "fail",
                      f"asked for {dv.get('asked_level')}, the bed reads {reads}{where}",
                      "in the Eight Sleep app: check the side is on and that you are set to the "
                      "side you sleep on (or both)")
    if dv["state"] == "pending":
        return _check("bed_follows", name, "info",
                      f"waiting for the bed to show {dv.get('asked_level')} (reads {reads})", None)
    return _check("bed_follows", name, "ok", f"the last temperature was taken{where}", None)


def _check_priming(extra: dict) -> dict:
    device = extra.get("device") or {}
    if not isinstance(device, dict):
        device = {}
    if device.get("priming"):
        return _check("priming", "Priming state", "warn", "the Pod is currently priming",
                     "wait for priming to finish; normal control resumes automatically")
    if device.get("needs_priming"):
        return _check("priming", "Priming state", "warn", "the Pod reports it needs priming",
                     "run PRIME from the dashboard controls (or POST /control/prime)")
    return _check("priming", "Priming state", "ok", "not priming / doesn't need priming", None)


#: The snapshot key saying whether the controller is commanding the bed at all right now.
#: Absent on a snapshot written before 2026-09-21, which is read as "yes" so the checks
#: behave exactly as they did on older data.
def _driving_the_bed(extra: dict) -> bool:
    v = (extra or {}).get("driving")
    return True if v is None else bool(v)


def _check_thermal_response(extra: dict) -> dict:
    thermal = extra.get("thermal_health") or {}
    if not isinstance(thermal, dict):
        thermal = {}
    state = thermal.get("state")
    reason = thermal.get("reason")
    if not _driving_the_bed(extra):
        # Outside a session the bed belongs to the Eight Sleep app; we stopped writing to it
        # by day on 2026-09-20. A device level that does not follow our last decision is that
        # policy working, and reporting it as a stalled loop would leave the battery DEGRADED
        # every daylight hour -- which is how a real fault gets missed.
        return _check("thermal_response", "Thermal response", "info",
                      f"not judged: the bed is not being commanded right now "
                      f"(state={state or 'unknown'})", None)
    if state == "stalled":
        why = reason or "bed temperature is not responding to commands"
        return _check("thermal_response", "Thermal response", "fail",
                      f"thermal control appears stalled: {why}",
                      "power-cycle the Hub, check the hose for kinks, or run the on-bed self-test")
    if state in ("ok", "ramping"):
        detail = f"state={state}" + (f" ({reason})" if reason else "")
        return _check("thermal_response", "Thermal response", "ok", detail, None)
    return _check("thermal_response", "Thermal response", "info",
                  f"state={state or 'unknown'}", None)


# ------------------------------------------------------------------ water-loop / capacity / conflict / frozen
# Three checks built on ``sleepctl.diagnostics_thermal`` (pure detection engine) fed by the
# ``state_history`` table (see ``Repository.record_state_snapshot``/``state_history``) — this
# is the trend data the daemon already records every ~60s, so no new sampling is needed. These
# close the loop on failure modes that were previously only found by manually reading logs: an
# air-bound water loop, a prime that starts but never finishes, a low reservoir, the Eight
# Sleep app's own schedule fighting this controller, and telemetry frozen by a crash-looping
# daemon.
def _check_thermal_capacity(repo, extra: dict, history: list | None = None) -> dict:
    device = extra.get("device") or {}
    if not isinstance(device, dict):
        device = {}
    try:
        from sleepctl.diagnostics_thermal import analyze_thermal_capacity
        if history is None:
            history = repo.state_history(hours=_THERMAL_HISTORY_HOURS, limit=_THERMAL_HISTORY_LIMIT)
        now_iso = datetime.now(timezone.utc).isoformat()
        result = analyze_thermal_capacity(device, history, now_iso)
    except Exception as exc:
        return _check("thermal_capacity", "Water-loop / thermal capacity", "info",
                     f"check could not run: {exc!r}", None)

    status = result.get("status")
    reason = result.get("reason") or "no water-loop/thermal-capacity issue detected."
    remedy = result.get("remedy") or None
    detail = f"{status}: {reason}"
    if status in ("stuck_prime", "reduced_capacity"):
        return _check("thermal_capacity", "Water-loop / thermal capacity", "fail", detail, remedy)
    if status == "low_water":
        return _check("thermal_capacity", "Water-loop / thermal capacity", "warn", detail, remedy)
    if status == "insufficient_data":
        return _check("thermal_capacity", "Water-loop / thermal capacity", "info", reason, None)
    return _check("thermal_capacity", "Water-loop / thermal capacity", "ok", reason, None)


def _check_external_conflict(repo, extra: dict, history: list | None = None) -> dict:
    device = extra.get("device") or {}
    if not isinstance(device, dict):
        device = {}
    try:
        from sleepctl.diagnostics_thermal import detect_external_conflict
        if history is None:
            history = repo.state_history(hours=_THERMAL_HISTORY_HOURS, limit=_THERMAL_HISTORY_LIMIT)
        result = detect_external_conflict(device, history)
    except Exception as exc:
        return _check("external_conflict", "External controller conflict", "info",
                     f"check could not run: {exc!r}", None)

    status = result.get("status")
    reason = result.get("reason") or "no external-controller conflict detected."
    remedy = result.get("remedy") or None
    detail = f"{status}: {reason}"
    if status == "external_setpoint_conflict" and not _driving_the_bed(extra):
        return _check("external_conflict", "External controller conflict", "info",
                      f"{detail} | the bed is not being commanded right now, so the device "
                      f"following someone else is expected rather than a conflict", None)
    # The pod guard (Settings > Exclusive control): the daemon writes our level back whenever
    # the device's accepted target disagrees with it. Its count is the direct measure of how
    # often something else is touching the bed -- and whether it is being held off.
    guard = extra.get("pod_guard") if isinstance(extra.get("pod_guard"), dict) else None
    # Writes by something ELSE: the Pod applying a level we parked on it is not one.
    others = 0
    if guard is not None:
        n = int(guard.get("reasserts_24h") or 0)
        others = n - int(guard.get("parked_reasserts_24h") or 0)
        if not guard.get("enabled", True):
            detail += " | exclusive control is OFF (Settings) -- external writes are not overridden"
        elif n:
            detail += (f" | exclusive control overrode {n} external write(s) to the bed in the "
                       f"last 24 h (last: device held {guard.get('last_observed_level')} against "
                       f"our {guard.get('last_commanded_level')}"
                       + (" -- the level we had parked on the Pod ourselves)"
                          if guard.get("last_was_parked") else ")"))
        else:
            detail += " | exclusive control is on; no external writes overridden in 24 h"
    if status == "external_setpoint_conflict" and guard is not None and guard.get("user_override_active"):
        # The device disagrees with our last level because a person set it and the daemon is
        # honouring that (Settings > Exclusive control adopts a hand on the phone). Not a fight.
        detail += (f" | the bed is at a level set by hand ({guard.get('user_override_level')}) "
                   f"and the daemon is honouring it")
        return _check("external_conflict", "External controller conflict", "info", detail, None)
    if status == "parked_level":
        return _check("external_conflict", "External controller conflict", "info", detail, None)
    if status == "external_setpoint_conflict":
        return _check("external_conflict", "External controller conflict", "warn", detail, remedy)
    if guard is not None and guard.get("enabled", True) and others >= 3:
        return _check("external_conflict", "External controller conflict", "warn", detail,
                      "the guard is holding the level, but something keeps writing to the bed: "
                      "turn the schedule / Autopilot off in the Eight Sleep app, or leave the "
                      "guard on and accept the ~1 min excursions")
    if status == "insufficient_data":
        return _check("external_conflict", "External controller conflict", "info", detail, None)
    return _check("external_conflict", "External controller conflict", "ok", detail, None)


def _check_frozen_telemetry(repo, history: list | None = None) -> dict:
    try:
        from sleepctl.diagnostics_thermal import detect_frozen_telemetry
        if history is None:
            history = repo.state_history(hours=_THERMAL_HISTORY_HOURS, limit=_THERMAL_HISTORY_LIMIT)
        result = detect_frozen_telemetry(history)
    except Exception as exc:
        return _check("frozen_telemetry", "Frozen telemetry", "info",
                     f"check could not run: {exc!r}", None)

    status = result.get("status")
    reason = result.get("reason") or "telemetry is updating normally."
    remedy = result.get("remedy") or None
    detail = f"{status}: {reason}"
    if status == "frozen_telemetry":
        return _check("frozen_telemetry", "Frozen telemetry", "fail", detail, remedy)
    if status == "insufficient_data":
        return _check("frozen_telemetry", "Frozen telemetry", "info", reason, None)
    return _check("frozen_telemetry", "Frozen telemetry", "ok", reason, None)


def _check_phone_sensor(repo, extra: dict) -> dict:
    """Phone (Sensor Logger) ingest liveness -- METADATA ONLY: streaming yes/no, seconds since the
    last sample, count in the last hour, in-bed, fusing. NEVER the physiology VALUES (HR/HRV/
    movement), so it's safe in the scrubbed public health snapshot. Lets an off-box operator
    confirm the iPhone stream is actually reaching the server without exposing any biometrics."""
    from app.bridge import read_sensor_sample
    sample = read_sensor_sample(repo.conn)
    cnt = None
    try:
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        row = repo.conn.execute(
            "SELECT COUNT(*) c FROM sensor_samples WHERE ts >= ?", (since,)).fetchone()
        cnt = row["c"] if row is not None else None
    except Exception:
        cnt = None
    if sample is None and not cnt:
        return _check("phone_sensor", "Phone sensor (iPhone)", "info",
                      "no phone sensor data received yet (Sensor Logger not streaming)",
                      "point Sensor Logger at /bcg/ingest — see deploy/IPHONE_SENSOR.md")
    age = sample.get("age_seconds") if sample else None
    in_bed = (extra.get("bed_presence") is True)
    streaming = bool(age is not None and age < 120)
    fusing = bool(age is not None and age < 90 and in_bed)
    age_txt = f"{age:.0f}s ago" if age is not None else "unknown"
    cnt_txt = f"{cnt} samples in last hr" if cnt is not None else "count unavailable"
    if streaming:
        detail = (f"phone STREAMING (last sample {age_txt}; {cnt_txt}); "
                  f"in_bed={in_bed}, fusing={fusing}")
        status = "ok"
    else:
        detail = f"phone not currently streaming (last sample {age_txt}; {cnt_txt})"
        status = "info"
    return _check("phone_sensor", "Phone sensor (iPhone)", status, detail, None)


def _check_live_mode(extra: dict) -> dict:
    live = extra.get("live")
    dry_run = extra.get("dry_run")
    if dry_run:
        return _check("live_mode", "Live / dry-run mode", "warn",
                      f"live={live} dry_run={dry_run}",
                      "read-only: SLEEPCTL_DRY_RUN=1, not actuating the bed — "
                      "unset it in deploy/.env once you trust the decisions")
    return _check("live_mode", "Live / dry-run mode", "info",
                  f"live={live} dry_run={dry_run}", None)


# ------------------------------------------------------------------ logs
def _check_cloud_errors(run_dir: str) -> dict:
    lines = _tail_lines(os.path.join(run_dir, "daemon.log"), CLOUD_ERROR_TAIL_LINES)
    if lines is None:
        return _check("cloud_errors", "Eight Sleep cloud errors", "info",
                      "daemon.log not found", None)
    hits = [ln for ln in lines if any(p in ln for p in CLOUD_ERROR_PATTERNS)
            and "(settle timeout)" not in ln]      # the steady hold's own wait, not the cloud
    if not hits:
        return _check("cloud_errors", "Eight Sleep cloud errors", "ok",
                      f"no cloud/timeout errors in the last {len(lines)} log lines", None)
    latest = hits[-1].strip()[:300]
    status = "fail" if len(hits) >= CLOUD_ERROR_WARN_COUNT else "warn"
    return _check("cloud_errors", "Eight Sleep cloud errors", status,
                 f"{len(hits)} cloud/timeout error line(s) in the last {len(lines)} log lines; "
                 f"latest: {latest}",
                 "Eight Sleep's cloud API looks flaky/down — the daemon retries automatically; "
                 "if this persists, check status.eightsleep.com")


#: A daemon.err untouched for longer than this is history, not a live fault.
RECENT_ERROR_WINDOW_S = 6 * 3600


def _error_signature(line: str) -> str:
    """Collapse an error line to what makes it the SAME error, so repeats can be counted.

    Timestamps, request ids and device ids differ every time; the exception type and message
    shape are what identify a recurring fault.
    """
    import re as _re
    out = _re.sub(r"\d", "#", line)
    return out[-160:].strip()


def _check_recent_errors(run_dir: str, now: float, daemon_heartbeat_age: float | None) -> dict:
    err_lines = [l for l in (_tail_lines(os.path.join(run_dir, "daemon.err"), 200) or [])
                 if l.strip()]
    crash_path = os.path.join(run_dir, "daemon-crash.log")
    crash_lines = [l for l in (_tail_lines(crash_path, 200) or []) if l.strip()]
    if not err_lines and not crash_lines:
        return _check("recent_errors", "Recent daemon errors", "ok",
                      "daemon.err and daemon-crash.log are empty", None)

    # A crash is only a live problem if it is RECENT (crash log touched within the window) or
    # the daemon is currently unhealthy (heartbeat stale/missing). daemon-crash.log is append-
    # only history, so an old-but-recovered crash must not FAIL a daemon that's healthy now.
    daemon_healthy = (daemon_heartbeat_age is not None
                      and daemon_heartbeat_age <= DAEMON_HEARTBEAT_STALE_S)
    parts = []
    status = "warn" if err_lines else "ok"
    remedy = None
    if crash_lines:
        last = crash_lines[-1].strip()[:300]
        crash_age = _file_age_s(crash_path, now)  # None if unreadable -> treat as recent
        crash_recent = crash_age is None or crash_age <= RECENT_CRASH_WINDOW_S
        if crash_recent or not daemon_healthy:
            parts.append(f"daemon-crash.log last: {last}")
            status = "fail"
            remedy = "read the daemon.err/daemon-crash.log tails below for the full traceback"
        else:
            parts.append(f"last crash {crash_age / 60:.0f}m ago "
                         f"(stale; daemon healthy since): {last}")
    if err_lines:
        # RECENCY AND VOLUME, not mere existence. daemon.err is append-only, so any error ever
        # written held the whole report at DEGRADED forever. The one that did it was a HANDLED
        # transient -- "device update failed, using stale data: EightSleepRequestError(...
        # TimeoutError())" -- an Eight Sleep cloud timeout the controller recovered from by
        # design, reported for days as the headline finding of the entire system.
        #
        # An old error with nothing since is history. A repeating one is a live problem, and
        # what makes it one is how often it recurs, which the single last line could not show.
        last = err_lines[-1].strip()[:300]
        err_age = _file_age_s(os.path.join(run_dir, "daemon.err"), now)
        signature = _error_signature(last)
        repeats = sum(1 for line in err_lines if _error_signature(line.strip()) == signature)
        if err_age is not None and err_age > RECENT_ERROR_WINDOW_S:
            parts.append(f"last daemon.err entry {err_age / 3600:.1f}h ago "
                         f"(nothing since): {last}")
            if status == "warn":
                status = "info"
        else:
            hint = (f" (x{repeats} in the last {len(err_lines)} log lines)"
                    if repeats > 1 else "")
            parts.append(f"daemon.err last{hint}: {last}")
            if remedy is None:
                remedy = ("read the daemon.err/daemon-crash.log tails below for the full "
                          "traceback")
    return _check("recent_errors", "Recent daemon errors", status, " | ".join(parts), remedy)


def _check_log_sizes(run_dir: str) -> dict:
    names = ["daemon.log", "daemon.err", "daemon-crash.log", "watchdog.log", "api.log",
             "web-build.log"]
    sizes: dict[str, int] = {}
    over = []
    for n in names:
        try:
            sz = os.path.getsize(os.path.join(run_dir, n))
        except OSError:
            continue
        sizes[n] = sz
        if sz > LOG_SIZE_WARN_BYTES:
            over.append(n)
    if not sizes:
        return _check("log_sizes", "Log file sizes", "info", "no log files found in run dir", None)
    detail = ", ".join(f"{n}={_human_bytes(sz)}" for n, sz in sizes.items())
    if over:
        return _check("log_sizes", "Log file sizes", "warn", detail,
                     f"{', '.join(over)} > 50MB — rotate/truncate to avoid disk pressure")
    return _check("log_sizes", "Log file sizes", "ok", detail, None)


# ------------------------------------------------------------------ deploy config presence
def _check_eight_sleep_creds() -> dict:
    if not os.environ.get("EIGHTSLEEP_EMAIL") or not os.environ.get("EIGHTSLEEP_PASSWORD"):
        return _check("eight_sleep_creds", "Eight Sleep credentials", "warn",
                      "EIGHTSLEEP_EMAIL/EIGHTSLEEP_PASSWORD not both set",
                      "daemon will fall back to SIMULATOR — set both in deploy/.env for live control")
    return _check("eight_sleep_creds", "Eight Sleep credentials", "ok",
                  "EIGHTSLEEP_EMAIL/EIGHTSLEEP_PASSWORD are set", None)


def _check_calendar(repo) -> dict:
    from app import services
    cfg = services._get_calendar_config(repo)
    if cfg.get("enabled") and cfg.get("ics_url"):
        return _check("calendar", "Work calendar (ICS)", "info",
                      "calendar feed is configured and enabled", None)
    if cfg.get("ics_url"):
        return _check("calendar", "Work calendar (ICS)", "info",
                      "calendar URL is set but disabled", None)
    return _check("calendar", "Work calendar (ICS)", "info", "no calendar configured", None)


def _check_shift(repo) -> dict:
    from app import services
    cfg = services._get_shift_config(repo)
    if cfg.get("enabled") and cfg.get("next_shift"):
        return _check("shift", "Shift plan", "info",
                      f"enabled, next_shift={cfg.get('next_shift')} kind={cfg.get('kind')}", None)
    return _check("shift", "Shift plan", "info", "no upcoming shift configured", None)


# ------------------------------------------------------------------ thermal dose-response trial
def _check_thermal_trial(repo) -> dict:
    """n-of-1 thermal dose-response trial (``sleepctl.ml.thermal_trial``) status. Metadata only
    -- enablement + night counts + which arm (if any) is currently auto-stopped -- never raw
    wake_events/HRV/etc. OFF by default (``ThermalTrialConfig.enabled``), so the common case is
    just an informational note that nothing is running."""
    try:
        from sleepctl.config import AppConfig
        tc = AppConfig.default().thermal_trial
    except Exception as exc:
        return _check("thermal_trial", "Thermal dose-response trial", "info",
                      f"check could not run: {exc!r}", None)

    # The dashboard toggle wins over the shipped default, so this reports what the daemon
    # will actually do tonight rather than what the config file says.
    enabled = bool(getattr(tc, "enabled", False))
    try:
        row = repo.conn.execute(
            "SELECT value FROM settings_kv WHERE key='thermal_trial'").fetchone()
        if row and row[0] not in (None, ""):
            enabled = bool(json.loads(row[0]))
    except Exception:
        pass
    if not enabled:
        return _check("thermal_trial", "Thermal dose-response trial", "info",
                      "switched off (Settings) -- the bed runs today's fixed policy", None)

    min_n = int(getattr(tc, "min_nights_before_verdict", 8))
    try:
        n_resolved = len(repo.thermal_trial_rows(resolved_only=True))
    except Exception:
        n_resolved = 0

    # An auto-stopped arm logs a "thermal_trial"/"auto_stop" warn event every night it's
    # suppressed (see sleepctl.ml.thermal_trial._log_auto_stop) -- a RECENT one means an arm is
    # currently being forced back to control, not just a historical blip from a trend that's
    # since cleared.
    stopped_arm = None
    try:
        from datetime import datetime, timedelta
        cutoff = (datetime.now() - timedelta(hours=24)).isoformat()
        events = repo.recent_events(limit=10, category="thermal_trial", severity="warn",
                                    since_iso=cutoff)
        for e in events:
            if e.get("code") == "auto_stop":
                data = e.get("data") or {}
                stopped_arm = data.get("arm")
                if stopped_arm:
                    break
    except Exception:
        stopped_arm = None

    if stopped_arm:
        return _check("thermal_trial", "Thermal dose-response trial", "warn",
                      f"arm {stopped_arm} auto-stopped (trending worse than control on "
                      "wake_events)",
                      "no action needed -- that offset resolves to control automatically "
                      "until the trend clears")
    return _check("thermal_trial", "Thermal dose-response trial", "ok",
                  f"enabled, collecting: {n_resolved} resolved night(s) so far "
                  f"(>= {min_n} nights/arm needed for a verdict)", None)


# ------------------------------------------------------------------ aggregation
def _aggregate(checks: list[dict]) -> tuple[str, str, str | None]:
    """verdict, headline, primary_remedy from the check battery.

    DOWN if a ``DOWN_TRIGGER_IDS`` check failed (daemon dead / api down — the system can't be
    doing anything useful). DEGRADED if anything else failed or warned. Otherwise HEALTHY.
    "Most important problem" = the first FAIL among the down-triggers, else the first FAIL,
    else the first WARN, in ``_CHECK_ORDER``.
    """
    by_id = {c["id"]: c for c in checks}
    ordered = [by_id[i] for i in _CHECK_ORDER if i in by_id]
    ordered += [c for c in checks if c["id"] not in _CHECK_ORDER]  # any unknown extras, still shown

    down_fails = [c for c in ordered if c["id"] in DOWN_TRIGGER_IDS and c["status"] == "fail"]
    other_fails = [c for c in ordered if c["id"] not in DOWN_TRIGGER_IDS and c["status"] == "fail"]
    # Checks that are shown but never decide the verdict: remote access is how the operator
    # LOOKS at the system, not part of it, and the bed is steered identically with it down.
    warns = [c for c in ordered if c["status"] == "warn" and c["id"] not in NON_VERDICT_IDS]

    if down_fails:
        top = down_fails[0]
        return "DOWN", f"{top['title']}: {top['detail']}", top.get("remedy") or "see checks below"
    if other_fails or warns:
        top = (other_fails or warns)[0]
        verdict = "DEGRADED"
        return verdict, f"{top['title']}: {top['detail']}", top.get("remedy") or "see checks below"
    return "HEALTHY", "all systems nominal", None


def _check_wake_alarm(repo) -> dict:
    """Whether the Pod will actually buzz, or the wake has fallen back to light + warmth.

    The Pod's vibration alarm works (verified on the bed 2026-12-01) and the controller rings it
    at the smart-wake moment. If Eight Sleep ever refuses the alarm WRITE (402/403) the controller
    keeps waking you with the thermal ramp and the lights — both of which it drives itself — but
    the tactile cue is gone. For someone who needs silence that is the ONLY
    cue they had, so it earns its own line rather than being one entry in a skip tally."""
    try:
        from app import bridge
        rt = bridge.read_runtime_state(repo.conn, 180)
        extra = rt.get("extra") or {}
    except Exception as exc:
        return _check("wake_alarm", "Wake alarm (vibration)", "info",
                      f"not readable ({exc!r})", None)
    if extra.get("alarm_write_denied"):
        return _check(
            "wake_alarm", "Wake alarm (vibration)", "warn",
            "the Pod refused the alarm write — vibration is UNAVAILABLE; "
            "waking via the thermal ramp + dawn light only",
            "confirm with GET /diag/alarm-probe. If it reports the API still accepts writes, this "
            "was transient. If not, make sure the Hue dawn light is configured — with vibration "
            "gone it is the main wake cue left.")
    return _check("wake_alarm", "Wake alarm (vibration)", "ok",
                  "no alarm-write refusal recorded", None)


def _check_wake_cue(repo) -> dict:
    """What will ACTUALLY wake you tomorrow -- an inventory, not a per-channel status.

    When the Pod refuses the alarm write, ``wake_alarm`` says waking happens "via the thermal
    ramp + dawn light only". Nothing checked whether there IS a dawn light. If the
    Hue is unconfigured and vibration is gone, the entire wake system is a bed that gets warm,
    and no check on this page would say so -- each individual channel is behaving correctly, and
    the failure exists only in the total.

    That matters more here than the arithmetic suggests: this user works rotating clinical
    shifts and needs silence, so an audible alarm is not the fallback it would be for most
    people.
    """
    channels: list[str] = []
    missing: list[str] = []
    unreadable = False
    # 1) the bed itself -- always present, but on its own the weakest cue we have.
    channels.append("thermal ramp")
    # 2) vibration, unless the Pod refused the write.
    try:
        from app import bridge
        extra = (bridge.read_runtime_state(repo.conn, 180) or {}).get("extra") or {}
        if extra.get("alarm_write_denied"):
            missing.append("Pod vibration (alarm write refused)")
        else:
            channels.append("Pod vibration")
    except Exception:
        unreadable = True
        missing.append("Pod vibration (state unreadable)")
    # 3) the dawn light and 4) the bright therapy lamp, on either transport. A channel counts
    # only if it can actually be driven: a Hue bridge that was never paired has no token, and
    # a plug switched "on" with no address/key is a toggle, not a lamp.
    try:
        from app import services as _svc
        hue = _svc._get_hue_config(repo)
        plug = _svc._get_plug_config(repo)
        hue_ok = bool(hue.get("enabled") and hue.get("bridge_ip") and hue.get("token"))
        pcfg = plug.get("config") or {}
        plug_ok = bool(plug.get("enabled") and (
            (pcfg.get("ip") and pcfg.get("local_key")) or pcfg.get("on_url")
            or (plug.get("backend") == "wiz" and pcfg.get("ip"))))
        if hue_ok and hue.get("target_ids"):
            channels.append(f"dawn light ({len(hue['target_ids'])} Hue lamp(s))")
        elif hue.get("enabled") and hue.get("bridge_ip") and not hue.get("token"):
            missing.append("dawn light (Hue bridge not paired)")
        else:
            missing.append("dawn light (Hue not configured)")
        if (hue_ok and hue.get("therapy_ids")) or plug_ok:
            channels.append("bright therapy lamp")
        elif plug.get("enabled"):
            missing.append("bright therapy lamp (plug has no address/key)")
        else:
            missing.append("bright therapy lamp")
    except Exception as exc:
        unreadable = True
        missing.append(f"light channels (unreadable: {exc!r})")
    # 5) the phone alarm (ntfy / Pushover), which rings until "I'm awake". Listed only once it
    # is switched on: a phone alarm never set up is a preference, like a Hue never bought.
    try:
        from app import phone_alarm as _pa
        pa = _pa.get_config(repo)
        if pa.get("enabled"):
            if _pa.is_configured(pa):
                channels.append(f"phone alarm ({pa.get('backend')})")
            else:
                missing.append(f"phone alarm ({pa.get('backend')} not set up)")
    except Exception as exc:
        unreadable = True
        missing.append(f"phone alarm (unreadable: {type(exc).__name__})")

    detail = f"available: {', '.join(channels)}"
    if missing:
        detail += f" | unavailable: {', '.join(missing)}"
    has_vibration = "Pod vibration" in channels
    has_light = any(c.startswith("dawn light") or c == "bright therapy lamp" for c in channels)
    has_phone = any(c.startswith("phone alarm") for c in channels)

    # SEVERITY TRACKS WHAT IS LOST, NOT WHAT IS UNCONFIGURED. A light that was never set up is a
    # preference; a wake system with nothing but a warming bed in it is a missed shift. Grading
    # every unconfigured channel as a warning would leave this permanently amber for anyone who
    # simply does not own a Hue, and an alert that is always on is one nobody reads.
    # A read error is not evidence that a channel is gone -- say so, do not fail on it.
    if unreadable and not (has_vibration and (has_light or has_phone)):
        return _check("wake_cue", "Wake cues available", "info",
                      f"could not read every wake channel -- {detail}",
                      "re-run diagnostics; if this persists, check the database is readable")
    if not has_vibration and not has_light and not has_phone:
        return _check("wake_cue", "Wake cues available", "fail",
                      f"the ONLY thing left to wake you is a warming bed -- {detail}",
                      "set up the phone alarm (Tonight > Phone alarm), the Hue dawn light or a "
                      "Wi-Fi therapy plug; with the vibration alarm refused, a warming bed "
                      "alone is easily slept through")
    if not has_vibration:
        primary = "light" if has_light else "the phone alarm"
        return _check("wake_cue", "Wake cues available", "warn", detail,
                      f"vibration is gone, so {primary} is now the primary cue -- worth "
                      "confirming it actually fires (Test alarm) before relying on this for a "
                      "clinical shift")
    if missing:
        return _check("wake_cue", "Wake cues available", "info", detail,
                      "a dawn light would add a second independent cue; vibration is currently "
                      "the only one that does not depend on the bed")
    return _check("wake_cue", "Wake cues available", "ok", detail, None)


def _check_degraded(repo) -> dict:
    """Subsystems that failed QUIETLY and were skipped.

    The control loop wraps every optional subsystem so a failure degrades that feature instead of
    killing the night. The blind spot that creates: a feature can be absent for eight hours while
    every other check stays green, because nothing IS broken — the loop is healthy, it just isn't
    doing the thing. See ``sleepctl.degradation``."""
    try:
        from sleepctl.degradation import recent, summarize

        agg = recent(repo, hours=24.0)
        status, detail = summarize(agg)
    except Exception as exc:
        return _check("degraded", "Silently skipped subsystems", "info",
                      f"not computable ({exc!r})", None)
    remedy = None
    if status == "warn":
        remedy = ("these ran into an error every time and were skipped — read the daemon.log tail "
                  "for the traceback; the night ran WITHOUT them")
    return _check("degraded", "Silently skipped subsystems", status, detail, remedy)


#: Minutes of one stage that may rest on a contradicted signature before it is a warning.
STAGING_UNSUPPORTED_WARN_MIN = 60.0


def _check_staging_plausibility(repo) -> dict:
    """The latest night's stage calls against their physiological signatures.

    Written by the night export (sleepctl/eval/stage_consistency). There is no PSG here, so
    this is the only statement about staging that rests on the night's own signals rather
    than on the model grading itself: a stage whose signature fails is one the thermal
    steering and the architecture numbers should not lean on."""
    try:
        row = repo.conn.execute(
            "SELECT value FROM settings_kv WHERE key='staging_consistency_latest'").fetchone()
        rec = json.loads(row[0]) if row and row[0] else None
    except Exception as exc:
        return _check("staging_plausibility", "Sleep staging plausibility", "info",
                      f"check could not run: {exc!r}", None)
    if not rec:
        return _check("staging_plausibility", "Sleep staging plausibility", "info",
                      "no night audited yet (written by the morning export)", None)
    verdicts = rec.get("verdicts") or {}
    bad = [(s, v) for s, v in verdicts.items() if v.get("verdict") == "unsupported"]
    heavy = [(s, v) for s, v in bad if float(v.get("minutes") or 0) >= STAGING_UNSUPPORTED_WARN_MIN]
    detail = f"{rec.get('night_date')}: {rec.get('summary')}"
    if heavy:
        names = ", ".join(f"{s} ({v.get('minutes')} min)" for s, v in heavy)
        return _check("staging_plausibility", "Sleep staging plausibility", "warn", detail,
                      f"{names} rest on a contradicted signature -- treat those minutes as "
                      f"unknown; a beat-interval model trained on sleep-lab labels "
                      f"(docs/DREAMT_TRAINING.md) is the fix, not a threshold")
    return _check("staging_plausibility", "Sleep staging plausibility", "ok" if not bad else "info",
                  detail, None)


def _check_calibration(repo) -> dict:
    """The three measurements that turn evidence PRIORS into this user's physics.

    Everything the controller does with timing is sized off the thermal self-test, and every
    thermal intent is expressed RELATIVE to the comfort sweep's neutral. Missing, the system still
    runs — on generic numbers — which is invisible in every other check because nothing is broken.
    This is the check that says so out loud, with the command to fix each one."""
    missing: list[str] = []
    have: list[str] = []

    try:
        cal = repo.get_thermal_calibration() or {}
    except Exception:
        cal = {}
    if cal.get("cool_lag_min") is not None or cal.get("cool_f_per_min") is not None:
        have.append("thermal self-test")
    else:
        missing.append("thermal self-test (bed's real heat/cool rates + lags — sizes the pre-cool "
                       "lead, onset cascade and wake ramp; without it those use generic presets)")

    try:
        comfort = repo.get_comfort_profile() or {}
    except Exception:
        comfort = {}
    if comfort.get("neutral_f") is not None:
        have.append("comfort sweep")
    else:
        missing.append("comfort sweep (your neutral °F — every thermal intent is an offset from "
                       "it, so a wrong neutral shifts the whole night)")

    try:
        n_checkins = repo.conn.execute(
            "SELECT COUNT(*) c FROM context WHERE subjective_quality IS NOT NULL"
        ).fetchone()["c"]
    except Exception:
        n_checkins = 0
    if n_checkins >= 5:
        have.append(f"{n_checkins} morning check-ins")
    else:
        missing.append(f"morning check-ins ({n_checkins}/5 — they are the ground truth the "
                       "felt-recovery learners personalize against)")

    if not missing:
        return _check("calibration", "Personal calibration", "ok",
                      "all three personalizing measurements present: " + "; ".join(have), None)
    # INFO, never warn: nothing is broken — the controller runs correctly on priors, it just
    # isn't yours yet. Degrading the verdict for a setup step the user can only do in bed would
    # pin the dashboard to DEGRADED for weeks and teach them to ignore the verdict entirely.
    # Readiness belongs in the preflight (scripts/preflight.py), not in the health gate.
    status = "info"
    detail = f"{len(missing)} of 3 missing — the controller is running on evidence priors: " \
             + " | ".join(missing)
    if have:
        detail += f"  (have: {', '.join(have)})"
    return _check("calibration", "Personal calibration", status, detail,
                  "in bed: POST /diag/action/self-test, then the comfort sweep from the "
                  "dashboard; log a check-in each morning (`sleepctl checkin`). Fix the water "
                  "loop first — both in-bed batteries need a loop that can move heat.")


def _settle_cooling_allowed() -> bool:
    try:
        from sleepctl.config import AppConfig
        return bool(getattr(AppConfig.default().tunables, "settle_cooling_allowed", True))
    except Exception:
        return True


def _check_prevention_timing(repo) -> dict:
    """Whether pre-emptive cooling can physically arrive before the awakening it targets.

    A prevention loop that is timing-limited looks identical to a weak one in the prevention-rate
    number the settle learner reads, so surface the split explicitly (see
    ``sleepctl.learning.prevention_timing``)."""
    try:
        from sleepctl.learning.prevention_timing import from_repo as _timing_from_repo
        rep = _timing_from_repo(repo)
    except Exception as exc:
        return _check("prevention_timing", "Awakening pre-emption timing", "info",
                      f"not computable yet ({exc!r})", None)

    if rep.verdict == "no_thermal_data":
        # Being blind is not a thermal fault. Reporting it as one would send the user to the water
        # loop over a missing Autopilot membership; `thermal_response` is the check that actually
        # judges the actuator, and it works without one.
        return _check("prevention_timing", "Awakening pre-emption timing", "info",
                      rep.detail, rep.remedy)
    if rep.verdict == "no_thermal_response":
        return _check("prevention_timing", "Awakening pre-emption timing", "fail",
                      rep.detail, rep.remedy)
    if rep.verdict == "timing_limited" and not _settle_cooling_allowed():
        # 2026-09-20: pre-emption no longer cools this user (settle_cooling_allowed=False), so
        # "the bed had not moved before the awakening" is the design, not a fault. Every future
        # failure would count as unmoved and pin the verdict to DEGRADED for good.
        return _check("prevention_timing", "Awakening pre-emption timing", "info",
                      f"{rep.detail} — pre-emption warms on this configuration (since "
                      f"2026-12-02 timed by the bed's measured reach time and judged at 45 min; "
                      f"docs/WAKE_PREVENTION.md). Episodes from before, which held neutral, read "
                      f"as unmoved and age out of this 30-day window", None)
    if rep.verdict == "timing_limited":
        # The learner's window is 30 days, which is right for a stable timing/dose split but wrong
        # for CURRENT health: a cause that was fixed weeks ago keeps producing this verdict until
        # it ages out. The 2026-08 events were dominated by an external Eight Sleep schedule
        # fighting the setpoint and a stalled thermal loop -- both since resolved -- yet the same
        # warning kept pinning the whole battery to DEGRADED. Same hazard the daemon-crash check
        # already guards against with RECENT_CRASH_WINDOW_S: only report a live WARN when the
        # problem is still happening, and say plainly how long it has been quiet when it is not.
        stale_days = None
        if rep.last_failure_ts is not None:
            try:
                stale_days = (datetime.now() - rep.last_failure_ts).total_seconds() / 86400.0
            except Exception:
                stale_days = None
        if stale_days is not None and stale_days > PREVENTION_RECENT_DAYS:
            return _check(
                "prevention_timing", "Awakening pre-emption timing", "info",
                f"{rep.detail} — but the most recent of these was {stale_days:.0f} days ago, so "
                f"this is history rather than a live fault (window is 30 days)",
                None)
        return _check("prevention_timing", "Awakening pre-emption timing", "warn",
                      rep.detail, rep.remedy)
    if rep.verdict == "insufficient_data":
        return _check("prevention_timing", "Awakening pre-emption timing", "info",
                      rep.detail or "no resolved pre-cool events yet", None)
    return _check("prevention_timing", "Awakening pre-emption timing", "ok",
                  rep.detail, rep.remedy)


def _other_hr_fresh(repo, max_age_s: float = 300.0) -> bool:
    """Is the controller getting heart rate from anywhere (the frames it records) right now?"""
    try:
        row = repo.conn.execute(
            "SELECT ts FROM raw_samples WHERE heart_rate IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row or not row[0]:
            return False
        t = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
        if t.tzinfo is not None:
            t = t.astimezone().replace(tzinfo=None)
        return (datetime.now() - t).total_seconds() <= max_age_s
    except Exception:
        return False


def _check_cardiac_sensor(repo) -> dict:
    """Heart-rate wearable freshness: the Polar Verity Sense (-> /hr/ingest) or, since the band
    was retired, the Apple Watch app (-> /watch/ingest). Both land in ``live_cardiac``. Metadata
    only — reports streaming state, not raw HR/HRV.

    Carries two extra keys beside the usual five, for the preflight's policy (the published
    snapshot copies only the five): ``source`` (``wearable_source``) and ``in_session``."""
    from app import bridge
    src = wearable_source(repo)
    if src["source"] == "apple_watch":
        return _check_watch_hr(repo, bridge.read_cardiac_sample(repo.conn), src["watch"])

    def _verity(status, detail, remedy=None, in_session=False):
        c = _check("cardiac_sensor", "Cardiac sensor (Verity)", status, detail, remedy)
        c.update(source="verity", in_session=in_session)
        return c

    s = bridge.read_cardiac_sample(repo.conn)
    if not s:
        return _verity("info", "no cardiac-sensor data yet (Polar Verity Sense not streaming)",
                       "run scripts/verity_forwarder.py -- see deploy/VERITY_SENSOR.md")
    age = s.get("age_seconds")
    if age is not None and age < 120:
        return _verity("ok", f"streaming (last HR sample {int(age)}s ago)")

    # Severity depends on WHETHER A NIGHT IS RUNNING. Idle during the day, a silent band is
    # unremarkable; mid-session it means the controller is steering blind, because on this
    # deployment the wearable is the ONLY source of stage, HR and movement (the Pod's own
    # biometrics are subscription-gated). This used to report "info" unconditionally, so on
    # 2026-08-06 the band disconnected at 00:01 and the battery stayed green through SIX HOURS
    # of a live MAINTENANCE session with no cardiac data at all. Nothing surfaced it; the
    # forwarder logged "no Polar/HR sensor found" ~2,200 times into a file nobody was reading.
    ago = f"{int(age)}s ago" if age is not None else "at an unknown time"
    state, in_session = _session_state(repo)
    if in_session and _other_hr_fresh(repo):
        # Not blind: heart rate is arriving from another source (the Apple Watch over Wi-Fi).
        # 2026-12-03 this check failed the whole system ("steering blind") through a night the
        # watch delivered heart rate every minute.
        return _verity("info", f"not in use tonight (last sample {ago}); heart rate is coming "
                       "from another source", in_session=True)
    if in_session:
        return _verity("fail",
                       f"NOT STREAMING during an active {state} session (last sample {ago}) — "
                       "the controller is steering blind: no stage, HR or movement",
                       "power-cycle the Verity (hold the button until it re-advertises); it can "
                       "stop advertising after a dropped connection even with charge remaining",
                       in_session=True)
    return _verity("info", f"not currently streaming (last sample {ago})")


#: Controller states that mean a night is running (the wearable is then load-bearing).
_SESSION_STATES = ("induction", "maintenance", "wake_recovery", "wake_window")


def _session_state(repo) -> tuple[str, bool]:
    """``(state, in_session)`` from the daemon's runtime snapshot; ``("", False)`` if unreadable."""
    state = ""
    try:
        from app import bridge as _b
        state = str((_b.read_runtime_state(repo.conn) or {}).get("state") or "").lower()
    except Exception:
        pass
    return state, state in _SESSION_STATES


def _check_watch_hr(repo, s: dict | None, watch: dict) -> dict:
    """``cardiac_sensor`` when the Apple Watch is the source (2026-12-13 the band was retired).

    The Watch streams only inside its overnight session, so outside a night "not streaming" is
    simply what it looks like -- never a fault, and nothing about a band or verity-setup applies.
    Mid-session, no stream means the controller is steering blind, the same as with the band."""
    title = "Heart-rate sensor (Apple Watch)"

    def _c(status, detail, remedy=None, in_session=False):
        c = _check("cardiac_sensor", title, status, detail, remedy)
        c.update(source="apple_watch", in_session=in_session)
        return c

    age = (s or {}).get("age_seconds")
    w_age = watch.get("age_s")
    if watch.get("live") or (age is not None and age < 120):
        last = min(a for a in (age, w_age) if a is not None)
        return _c("ok", f"Apple Watch streaming (last sample {int(last)}s ago)")

    known = [a for a in (age, w_age) if a is not None]
    ago = f"last sample {int(min(known))}s ago" if known else "no sample yet"
    state, in_session = _session_state(repo)
    if in_session and _other_hr_fresh(repo):
        return _c("info", f"Apple Watch not streaming ({ago}); heart rate is coming from "
                  "another source", WATCH_STREAM_REMEDY, in_session=True)
    if in_session:
        # A night without the Watch is not "steering blind" while something else is reading the
        # night (the armband, the bed's own sensors, the learned curve): app/night_source.py says
        # which, in one calm line. It stays a FAIL when nothing works, or when a Watch that was
        # worn and charged stopped sending.
        from app import night_source
        h = night_source.health(night_source.gather(repo))
        if h["level"] == "info":
            return _c("info", f"{h['detail']} (Watch: {ago})", WATCH_STREAM_REMEDY, in_session=True)
        if night_source.watch_dropped(night_source.gather(repo)):
            return _c("fail", f"{h['detail']} ({ago})", WATCH_STREAM_REMEDY, in_session=True)
        return _c("fail",
                  f"Apple Watch stream NOT RUNNING during an active {state} session ({ago}) — "
                  "the controller is steering blind: no stage, HR or movement",
                  WATCH_STREAM_REMEDY, in_session=True)
    idle = (f"Apple Watch stream idle ({ago}) — expected outside a night; it starts "
            "with tonight's session")
    try:
        from app import night_source
        d = night_source.decide(night_source.gather(repo))
        if d["source"] not in (None, night_source.WATCH):
            idle += f". {d['line']}"
    except Exception:
        pass
    return _c("info", idle, None)


#: A gap shorter than this is an ordinary day out of bed, not a fault.
_WEARABLE_GAP_OK_H = 6.0
#: A gap this long has spanned a night's sleep opportunity.
_WEARABLE_GAP_NIGHT_H = 18.0
#: ...and this long has spanned two.
_WEARABLE_GAP_TWO_NIGHTS_H = 42.0
#: Consecutive reconnect failures that mean the band is being actively refused rather than
#: simply not worn. The forwarder retries roughly every 45 s, so 100 is over an hour of trying.
_WEARABLE_REFUSED_FAILURES = 100


def _verity_consecutive_failures(run_dir: str) -> int | None:
    """How many reconnects in a row the forwarder has failed, from its own log.

    The forwarder already prints this ("consecutive failures: 837"); nothing has ever read it.

    A successful reconnect does NOT print a new counter line -- it just prints "connected" -- so
    the last count in the log outlives the outage it described. Read naively, this reported "the
    band is not merely unworn, it is unreachable" at the same moment the band was streaming a
    sample a second old (2026-09-01 21:36). Anything after the newest count is therefore
    inspected for a success, and a success clears it.
    """
    lines = _tail_lines(os.path.join(run_dir, "verity.log"), 200)
    if not lines:
        return None
    marker = "consecutive failures:"
    for idx in range(len(lines) - 1, -1, -1):
        i = lines[idx].find(marker)
        if i < 0:
            continue
        if any("connected" in later and "connecting" not in later
               for later in lines[idx + 1:]):
            return 0
        try:
            return int(lines[idx][i + len(marker):].strip().rstrip(")").strip())
        except ValueError:
            return None
    return None


def _verity_link_shape(run_dir: str) -> tuple:
    """``(shape, detail)`` describing HOW the forwarder is currently failing, or ``(None, None)``.

    "Cannot see the band" and "can see the band but it refuses the connection" have completely
    different remedies, and nothing distinguished them. On 2026-09-05 the log read

        found 'Polar Sense 16961D33' at 24:AC:AC:16:96:1D
        connecting to 24:AC:AC:16:96:1D ...
        session error (TimeoutError: ); reconnecting in 25s (consecutive failures: 153)

    over and over -- the band advertising healthily, on the wrist, and every connect timing out.
    That is the signature of the band already being held by ANOTHER central (the phone's Polar
    app is the usual one); a Bluetooth stack reset on this side cannot fix it, and the forwarder
    had already escalated to that rung twice. Meanwhile every check on the page was green or
    informational, because the last sample was only a couple of hours old.
    """
    lines = [ln.strip() for ln in (_tail_lines(os.path.join(run_dir, "verity.log"), 60) or [])
             if ln.strip()]
    if not lines:
        return None, None
    tail = lines[-30:]
    if any("connected" in ln and "connecting" not in ln for ln in tail):
        return None, None                      # a live session in the recent past; not stuck
    seen = sum(1 for ln in tail if ln.startswith("found ") or " found '" in ln)
    timeouts = sum(1 for ln in tail if "session error" in ln)
    if seen and timeouts:
        return ("refusing",
                "the band is advertising and being found, but every connection attempt times "
                "out -- something else is holding it (most often the Polar app on your phone)")
    if timeouts and not seen:
        return ("absent", "the band is not advertising at all")
    return None, None


def _check_wearable_reachable(repo, run_dir: str) -> dict:
    """How long has it been since the band delivered ANYTHING?

    Nothing asked this question, and the gap it leaves is wide. ``verity_forwarder`` watches the
    forwarder's own heartbeat, which stays green while it retries a band that is not there.
    ``cardiac_sensor`` and ``actigraphy`` look at a short recent window, which is legitimately
    empty whenever you are out of bed -- so they report "info" all day and cannot tell a normal
    afternoon from a dead sensor.

    Measured: the Verity's last sample was 2026-09-01 04:41 and by that evening the forwarder had
    logged 837 consecutive connection failures -- more than a day and a whole night with no
    physiology at all -- while every check on the page was green or informational, and the
    headline complaint was about the alarm.

    The band being off is a legitimate choice, so this never escalates on a short gap. What it
    refuses to stay quiet about is a gap that has already swallowed a night.
    """
    from app import armband_backup
    if armband_backup.backup_only(run_dir):
        return _check("wearable_reachable", "Wearable reachable", "info",
                      "the armband is only the backup for the Watch: not worn or charging is "
                      "fine", None)
    try:
        from app import bridge
        s = bridge.read_cardiac_sample(repo.conn)
    except Exception as exc:
        return _check("wearable_reachable", "Wearable reachable", "info",
                      f"not readable ({exc!r})", None)
    # Advice about the armband only while the armband is what reads the night.
    band = wearable_source(repo)["source"] == "verity"
    age = (s or {}).get("age_seconds")
    if not s or age is None:
        return _check("wearable_reachable", "Wearable reachable", "info",
                      "no wearable sample on record yet", None)
    hours = float(age) / 3600.0
    # A band that is RIGHT THERE and refusing connections is a different fault from one that is
    # simply unworn, and it will not fix itself: report it whatever the age of the last sample,
    # because the alternative is a green page an hour before bed and no feed all night.
    shape, shape_detail = _verity_link_shape(run_dir) if band else (None, None)
    if shape == "refusing":
        return _check(
            "wearable_reachable", "Wearable reachable", "warn",
            f"last sample {hours:.1f}h ago -- {shape_detail}",
            "disconnect the band from anything else holding it (close the Polar app, or turn "
            "the phone's Bluetooth off), then power-cycle the band by holding its button until "
            "it re-advertises")
    fails = _verity_consecutive_failures(run_dir) if band else None
    # A fresh sample settles the question by itself: whatever the log says about past attempts,
    # data arriving a second ago is data arriving. The failure count only characterises a gap.
    refused = (fails is not None and fails >= _WEARABLE_REFUSED_FAILURES
               and hours >= _WEARABLE_GAP_OK_H)
    tail = (f"; the forwarder has failed to connect {fails} times in a row" if refused else "")
    remedy = ("power-cycle the Verity (hold the button until it re-advertises) and check it is "
              "not held by the Polar app -- a band connected elsewhere stops advertising")
    if not band:
        remedy = ("charge the Apple Watch, wear it to bed and start the night (\"Going to "
                  "sleep\") on the Watch or in the app")
    if hours >= _WEARABLE_GAP_TWO_NIGHTS_H:
        return _check("wearable_reachable", "Wearable reachable", "fail",
                      f"no wearable data for {hours:.0f}h -- that is two nights with no stage, "
                      f"heart rate or movement{tail}", remedy)
    if hours >= _WEARABLE_GAP_NIGHT_H:
        return _check("wearable_reachable", "Wearable reachable", "warn",
                      f"no wearable data for {hours:.0f}h -- a whole night's sleep opportunity "
                      f"has passed with no physiology{tail}", remedy)
    if refused:
        return _check("wearable_reachable", "Wearable reachable", "warn",
                      f"last sample {hours:.1f}h ago and the forwarder has failed to connect "
                      f"{fails} times in a row -- the band is not merely unworn, it is "
                      f"unreachable", remedy)
    if hours >= _WEARABLE_GAP_OK_H:
        return _check("wearable_reachable", "Wearable reachable", "info",
                      f"last sample {hours:.1f}h ago (an ordinary gap out of bed)", None)
    return _check("wearable_reachable", "Wearable reachable", "ok",
                  f"last sample {hours:.1f}h ago", None)


def _hours_until_wake(repo) -> float | None:
    """Hours from now until tonight's required wake time, or None when none is set."""
    try:
        from app import services as _svc
        iso = (_svc.schedule_brief(repo) or {}).get("required_wake_time")
        if not iso:
            return None
        wake = datetime.fromisoformat(str(iso))
        now = datetime.now(wake.tzinfo) if wake.tzinfo else datetime.now()
        hrs = (wake - now).total_seconds() / 3600.0
        if hrs < 0:                      # the deadline has passed; the next one is tomorrow
            hrs += 24.0
        return hrs
    except Exception:
        return None


_BATTERY_MARGIN_H = 1.0
#: A battery reading older than this is from a band that is no longer in use.
_BATTERY_STALE_H = 72.0


def _check_wearable_battery(repo) -> dict:
    """Will the band still be running at wake time?

    A percentage against a fixed threshold could only ever say "32% -- unlikely to last the
    night", which is a guess dressed as a finding: unlikely compared to what, and by how much?
    The band reports its level once per connection, so two connections give a discharge RATE,
    and a rate plus the wake deadline answers the question the user actually has.

    The fallback when there is no measured rate is the night it died: 25.5 h of continuous
    streaming from full to flat on 2026-08-06, scaled by the current level.

    Note the projection is deliberately compared against the WAKE TIME rather than a nominal
    eight hours. A band that dies at 05:30 has lost the back half of the night -- which for this
    user is the half that matters, and the half every prevention change is measured on.
    """
    from app import services as _svc
    try:
        b = _svc.wearable_battery(repo)
    except Exception as exc:
        return _check("wearable_battery", "Wearable battery", "info",
                      f"check could not run: {exc!r}", None)
    if not b:
        return _check("wearable_battery", "Wearable battery", "info",
                      "no battery reading yet (reported once per sensor connection)", None)
    pct, age_h = b["pct"], b.get("age_h")
    from app import armband_backup
    if armband_backup.backup_only() and b.get("source") != "apple_watch":
        return _check("wearable_battery", "Wearable battery", "info",
                      f"backup armband at {pct}% -- charge it if you want it as a backup", None)
    stamp = f" (read {age_h:.1f}h ago)" if isinstance(age_h, (int, float)) else ""
    if wearable_source(repo)["source"] != "verity":
        return _check("wearable_battery", "Wearable battery", "info",
                      f"the armband is not in use (last reading {pct}%{stamp}): the Apple Watch "
                      "is the sensor. Charge it before bed and start the night on it.", None)
    if isinstance(age_h, (int, float)) and age_h > _BATTERY_STALE_H:
        # The band has not connected in days (the Watch over Wi-Fi replaced it): a two-month-old
        # 2% says nothing about tonight, and kept the whole system DEGRADED for no reason.
        return _check("wearable_battery", "Wearable battery", "info",
                      f"last band reading {pct}%{stamp} -- the band is not in use", None)
    try:
        left_h, basis = _svc.wearable_runtime_left_h(repo)
    except Exception:
        left_h, basis = None, "runtime estimate unavailable"
    remedy = ("Charge the band BEFORE bed, powered OFF (on the charger while running it "
              "may not gain net charge). It died mid-sleep at 00:01 on 2026-08-06 after "
              "25.5h of continuous streaming.")
    if left_h is None:
        if b["low"]:
            return _check("wearable_battery", "Wearable battery", "warn",
                          f"{pct}%{stamp} -- unlikely to last the night", remedy)
        return _check("wearable_battery", "Wearable battery", "ok", f"{pct}%{stamp}", None)

    detail = f"{pct}%{stamp} -- about {left_h:.1f}h of streaming left ({basis})"
    until_wake = _hours_until_wake(repo)
    if until_wake is not None:
        detail += f"; {until_wake:.1f}h until wake"
        if left_h + _BATTERY_MARGIN_H < until_wake:
            return _check(
                "wearable_battery", "Wearable battery", "fail",
                f"{detail} -- it will die about {until_wake - left_h:.1f}h BEFORE you wake, "
                f"taking the back half of the night with it", remedy)
        if left_h < until_wake + _BATTERY_MARGIN_H:
            return _check("wearable_battery", "Wearable battery", "warn",
                          f"{detail} -- that is cutting it fine", remedy)
        return _check("wearable_battery", "Wearable battery", "ok", detail, None)
    if b["low"]:
        return _check("wearable_battery", "Wearable battery", "warn",
                      f"{detail} -- unlikely to last a full night", remedy)
    return _check("wearable_battery", "Wearable battery", "ok", detail, None)


# ------------------------------------------------------------------ entry point
def run_diagnostics(repo, run_dir: str | None = None) -> dict:
    """Run the full diagnostic battery. Never raises.

    ``repo`` — anything exposing ``.conn`` (a ``sleepctl.storage.repository.Repository``) so
    the daemon's live ``runtime_state`` + calendar/shift config can be read.
    ``run_dir`` — override the ``.run`` directory (defaults to alongside the SQLite DB, same
    resolution as ``app.main._run_dir``); tests pass a temp dir with fake heartbeat/log files.
    """
    now = time.time()
    run_dir = run_dir or _default_run_dir()
    repo_root = _repo_root()

    try:
        from app.config import settings
        stale_seconds = settings.runtime_stale_seconds
    except Exception:
        stale_seconds = 180

    rt: dict = {"updated": None, "stale": True}
    extra: dict = {}
    try:
        from app import bridge
        rt = bridge.read_runtime_state(repo.conn, stale_seconds)
        extra = rt.get("extra") or {}
        if not isinstance(extra, dict):
            extra = {}
    except Exception:
        pass  # degrade to the "never reported" defaults above

    checks: list[dict] = []

    def add(id_: str, title: str, fn) -> None:
        try:
            checks.append(fn())
        except Exception as exc:  # a single buggy/failing check must never break the battery
            checks.append(_check(id_, title, "info", f"check crashed: {exc!r}", None))

    add("version", "Deployed version", lambda: _check_version(repo_root))
    add("auto_update", "Auto-update currency", lambda: _check_auto_update(repo_root))
    add("self_update", "Self-update / deploy history", lambda: _check_self_update(run_dir))
    add("publishers", "GitHub relay publishers", lambda: _check_publishers(run_dir))
    add("lan_access", "Dashboard reachable on your network",
        lambda: _check_lan_access(run_dir))
    add("remote_access", "Remote access (Tailscale funnel)",
        lambda: _check_remote_access(run_dir))
    add("wearable_receivers", "Wearable receivers", lambda: _check_wearable_receivers(repo))
    add("actigraphy", "Wearable accelerometer", lambda: _check_actigraphy(repo))
    add("verity_forwarder", "Verity forwarder process",
        lambda: _check_verity_forwarder(run_dir, now))
    add("wearable_reachable", "Wearable reachable",
        lambda: _check_wearable_reachable(repo, run_dir))
    add("daemon_heartbeat", "Control daemon heartbeat", lambda: _check_daemon_heartbeat(run_dir, now))
    add("watchdog_heartbeat", "Watchdog heartbeat", lambda: _check_watchdog_heartbeat(run_dir, now))
    add("watchdog_code", "Watchdog code currency",
        lambda: _check_watchdog_code(repo_root, run_dir, now))
    add("api", "API process", _check_api)
    add("web", "Web UI (port 3000)", _check_web)
    add("runtime_state_fresh", "Runtime state freshness",
        lambda: _check_runtime_state_fresh(rt, stale_seconds))
    add("device_water", "Water reservoir", lambda: _check_device_water(extra))
    add("device_online", "Device online", lambda: _check_device_online(extra))
    add("bed_follows", "Bed takes its temperatures", lambda: _check_bed_follows(extra))
    add("priming", "Priming state", lambda: _check_priming(extra))
    add("thermal_response", "Thermal response", lambda: _check_thermal_response(extra))
    # thermal_capacity/external_conflict/frozen_telemetry all read the same state_history window;
    # fetch it once here instead of each check re-querying it (3x the same SELECT per /diag call).
    try:
        _thermal_history = repo.state_history(hours=_THERMAL_HISTORY_HOURS,
                                              limit=_THERMAL_HISTORY_LIMIT)
    except Exception:
        _thermal_history = []
    add("thermal_capacity", "Water-loop / thermal capacity",
        lambda: _check_thermal_capacity(repo, extra, history=_thermal_history))
    add("external_conflict", "External controller conflict",
        lambda: _check_external_conflict(repo, extra, history=_thermal_history))
    add("frozen_telemetry", "Frozen telemetry",
        lambda: _check_frozen_telemetry(repo, history=_thermal_history))
    add("live_mode", "Live / dry-run mode", lambda: _check_live_mode(extra))
    add("phone_sensor", "Phone sensor (iPhone)", lambda: _check_phone_sensor(repo, extra))
    add("cloud_errors", "Eight Sleep cloud errors", lambda: _check_cloud_errors(run_dir))
    daemon_hb_age = _file_age_s(os.path.join(run_dir, "daemon.heartbeat"), now)
    add("recent_errors", "Recent daemon errors",
        lambda: _check_recent_errors(run_dir, now, daemon_hb_age))
    add("eight_sleep_creds", "Eight Sleep credentials", _check_eight_sleep_creds)
    add("cardiac_sensor", "Cardiac sensor", lambda: _check_cardiac_sensor(repo))
    add("bed_temperature", "Bed temperature feedback",
        lambda: _check_bed_temperature(repo, extra))
    add("device_level_glitch", "Device level glitches",
        lambda: _check_device_level_glitches(repo))
    add("maintenance_reached", "Sleep maintenance reached",
        lambda: _check_maintenance_reached(repo))
    add("session_span", "Session ended when you got up",
        lambda: _check_session_outlived_the_night(repo))
    add("preemption_ran", "Awakening pre-emption", lambda: _check_preemption_ran(repo))
    add("comfort_band", "Comfort-band pinning", lambda: _check_comfort_band_pinning(repo))
    add("maintenance_acted", "Maintenance moved the water",
        lambda: _check_maintenance_acted(repo))
    add("preemption_dead_zone", "Pre-emption dead zone",
        lambda: _check_preemption_dead_zone(repo))
    add("wearable_battery", "Wearable battery", lambda: _check_wearable_battery(repo))
    add("thermal_trial", "Thermal dose-response trial", lambda: _check_thermal_trial(repo))
    add("wake_alarm", "Wake alarm (vibration)", lambda: _check_wake_alarm(repo))
    add("wake_cue", "Wake cues available", lambda: _check_wake_cue(repo))
    add("degraded", "Silently skipped subsystems", lambda: _check_degraded(repo))
    add("calibration", "Personal calibration", lambda: _check_calibration(repo))
    add("staging_plausibility", "Sleep staging plausibility",
        lambda: _check_staging_plausibility(repo))
    add("prevention_timing", "Awakening pre-emption timing",
        lambda: _check_prevention_timing(repo))
    add("calendar", "Work calendar (ICS)", lambda: _check_calendar(repo))
    add("shift", "Shift plan", lambda: _check_shift(repo))
    add("log_sizes", "Log file sizes", lambda: _check_log_sizes(run_dir))

    verdict, headline, primary_remedy = _aggregate(checks)
    git_info = _git_head_info(repo_root)
    playbook_matches = _match_known_issues(repo, checks, run_dir)

    return {
        "verdict": verdict,
        "headline": headline,
        "primary_remedy": primary_remedy,
        "checks": checks,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "version": {"sha": git_info.get("sha"), "branch": git_info.get("branch")},
        "playbook_matches": playbook_matches,
    }


# ------------------------------------------------------------------ known-issue playbook (#9)
def _match_known_issues(repo, checks: list[dict], run_dir: str) -> list[dict]:
    """Run the engine-side known-issue playbook (``sleepctl.diagnostics_playbook``) against
    this battery's checks + recent structured events. Defensive: never raises, degrades to no
    matches rather than breaking ``run_diagnostics``."""
    try:
        from sleepctl.diagnostics_playbook import match_playbook
        events: list[dict] = []
        try:
            events = repo.recent_events(limit=100)
        except Exception:
            events = []
        return match_playbook({"checks": checks}, events=events, run_dir=run_dir)
    except Exception:
        return []


# ------------------------------------------------------------------ plaintext rendering
_STATUS_ORDER = {"fail": 0, "warn": 1, "ok": 2, "info": 3}
_STATUS_LABEL = {"fail": "FAIL", "warn": "WARN", "ok": "OK", "info": "INFO"}


def render_diagnosis_text(report: dict) -> str:
    """Render a ``run_diagnostics()`` dict as the plaintext block ``/diag`` prepends: fails
    first, then warns, then ok/info — each with its fix inline so nothing needs a second
    lookup."""
    lines = [f"=== DIAGNOSIS: {report.get('verdict', 'UNKNOWN')} ==="]
    headline = report.get("headline") or "unknown"
    lines.append(f"! {headline}")
    remedy = report.get("primary_remedy")
    if remedy:
        lines.append(f"-> {remedy}")
    checks = sorted(report.get("checks") or [],
                    key=lambda c: _STATUS_ORDER.get(c.get("status"), 9))
    for c in checks:
        label = _STATUS_LABEL.get(c.get("status"), str(c.get("status")).upper())
        line = f"[{label:<4}] {c.get('id')}: {c.get('detail')}"
        if c.get("remedy"):
            line += f"  (fix: {c['remedy']})"
        lines.append(line)

    matches = report.get("playbook_matches") or []
    if matches:
        lines.append("")
        lines.append("=== LIKELY CAUSES & FIXES ===")
        for m in matches:
            lines.append(f"- {m.get('symptom')}")
            lines.append(f"    cause: {m.get('likely_cause')}")
            lines.append(f"    fix:   {m.get('fix')}")
    return "\n".join(lines)
