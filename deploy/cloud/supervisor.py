#!/usr/bin/env python3
"""SleepController supervisor for the Linux server: the Windows watchdog's jobs, on systemd.

Run every minute by ``sleepctl-supervisor.timer`` (as root; git / pip / npm run as the service
user). systemd itself restarts a crashed service; this adds what systemd cannot see:

* **self-update** from origin/DEPLOY_BRANCH every 2 minutes, with the PC's safeguards: never
  while the daemon marks the night ``protect`` (falling asleep, an armed nap; at most 3 h), a
  smoke test after every deploy, a rollback to the previous commit if it fails, and no retry of
  the failed commit for 6 hours unless origin moves on;
* **wedge restarts**: a daemon whose heartbeat stopped while systemd still calls it active;
* **daily backup** (13:00 local, 7 kept) and, when ``BACKUP_AGE_RECIPIENT`` is set, an
  encrypted copy pushed off the server (branch ``BACKUP_BRANCH``);
* **health snapshot** every 5 minutes to branch ``HEALTH_BRANCH`` (needs ``GIT_PUSH_TOKEN``);
* **Tailscale Funnel**: ``/`` -> the dashboard, ``/api`` -> the API;
* **Oracle idle watch**: memory / CPU use, so an Always Free server is never reclaimed as idle
  without warning (``.run/host.json``).

Stdlib only. Never writes a token, a URL or a hostname into ``watchdog.log`` (its tail is
published in the health snapshot)."""
from __future__ import annotations

import base64
import datetime as dt
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request

ROOT = os.environ.get("SLEEPCTL_ROOT", "/home/sleepctl/SleepController")
SVC = os.environ.get("SLEEPCTL_USER", "sleepctl")
RUN = os.path.join(ROOT, ".run")
STATE = os.path.join(RUN, "supervisor.json")
LOG = os.path.join(RUN, "watchdog.log")      # the PC's name: the snapshot's log tail reads it
ENVF = os.path.join(ROOT, "deploy", ".env")

UPDATE_EVERY_S = 120
HEALTH_EVERY_S = 300
FAILED_RETRY_H = 6
PROTECT_MAX_H = 3
WEDGE_S = 180
STORM_MAX, STORM_WINDOW_S = 4, 1800
BACKUP_HOUR = 13
BACKUP_KEEP = 7
HOST_KEEP_S = 7 * 86400
DEFAULT_BRANCH = "claude/confident-gates-rg7af0"
DEPS_FILES = ("pyproject.toml", "dashboard/api/requirements.txt")


# ------------------------------------------------------------------------------- plumbing
def log(msg: str) -> None:
    os.makedirs(RUN, exist_ok=True)
    try:
        if os.path.getsize(LOG) > 10 * 1024 * 1024:
            os.replace(LOG, LOG + ".1")
    except OSError:
        pass
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    print(line, flush=True)


def load_env() -> dict:
    out = {}
    try:
        with open(ENVF, encoding="utf-8-sig") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def sh(args, as_svc=False, cwd=None, timeout=600, env=None, check=False):
    """Run a command; returns (code, combined output). Never logs the command line."""
    if as_svc and os.geteuid() == 0:
        # runuser keeps root's HOME: npm and pip would write their caches under /root and fail
        home = f"/home/{SVC}"
        cmd = ["runuser", "-u", SVC, "--", "env", f"HOME={home}", f"npm_config_cache={home}/.npm",
               *args]
    else:
        cmd = list(args)
    try:
        p = subprocess.run(cmd, cwd=cwd, timeout=timeout, env=env, capture_output=True, text=True)
        out = (p.stdout or "") + (p.stderr or "")
        if check and p.returncode != 0:
            raise RuntimeError(out[-400:])
        return p.returncode, out
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except FileNotFoundError as exc:
        return 127, str(exc)


def git(*args, timeout=300):
    return sh(["git", "-C", ROOT, *args], as_svc=True, timeout=timeout)


def systemctl(*args):
    return sh(["systemctl", *args], timeout=120)


def active(unit: str) -> bool:
    return systemctl("is-active", "--quiet", unit)[0] == 0


def load_state() -> dict:
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(st: dict) -> None:
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    os.replace(tmp, STATE)


def touch(name: str, text: str | None = None) -> None:
    path = os.path.join(RUN, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text if text is not None else dt.datetime.now().isoformat())


def file_age_s(name: str) -> float | None:
    try:
        return time.time() - os.path.getmtime(os.path.join(RUN, name))
    except OSError:
        return None


def imported() -> bool:
    return os.path.exists(os.path.join(RUN, "imported"))


def head_sha() -> str:
    return git("rev-parse", "HEAD")[1].strip()


# ------------------------------------------------------------------------------- smoke test
def http_ok(url: str, timeout: float = 5.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def smoke(restarted_daemon: bool) -> tuple[bool, str]:
    """API answers, the web listens (when built), the daemon beats (when it runs)."""
    deadline = time.time() + 90
    while time.time() < deadline and not http_ok("http://127.0.0.1:8000/health"):
        time.sleep(3)
    if not http_ok("http://127.0.0.1:8000/health"):
        return False, "api /health did not answer within 90 s"
    if os.path.exists(os.path.join(ROOT, "dashboard/web/.next/BUILD_ID")):
        deadline = time.time() + 60
        while time.time() < deadline and not http_ok("http://127.0.0.1:3000/", 8.0):
            time.sleep(3)
        if not http_ok("http://127.0.0.1:3000/", 8.0):
            return False, "web did not answer on :3000 within 60 s"
    if restarted_daemon and imported():
        deadline = time.time() + 150
        while time.time() < deadline:
            age = file_age_s("daemon.heartbeat")
            if age is not None and age < 30 and active("sleepctl-daemon.service"):
                break
            time.sleep(5)
        else:
            return False, "daemon heartbeat not fresh within 150 s"
    return True, "api, web and daemon up"


# ------------------------------------------------------------------------------- deploy
def install_units() -> None:
    src = os.path.join(ROOT, "deploy", "cloud", "systemd")
    for name in sorted(os.listdir(src)):
        with open(os.path.join(src, name), encoding="utf-8") as fh:
            text = fh.read().replace("@ROOT@", ROOT).replace("@USER@", SVC)
        dest = os.path.join("/etc/systemd/system", name)
        try:
            with open(dest, encoding="utf-8") as fh:
                if fh.read() == text:
                    continue
        except OSError:
            pass
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(text)
    systemctl("daemon-reload")


def install_deps(changed: list) -> tuple[bool, bool]:
    """(ok, web_rebuilt) after a code change."""
    if any(f in changed for f in DEPS_FILES):
        log("deploy: python dependencies changed -- pip install")
        venv_pip = os.path.join(ROOT, ".venv/bin/pip")
        for args in (["install", "-q", "-e", f"{ROOT}[eightsleep]"],
                     ["install", "-q", "-r", os.path.join(ROOT, "dashboard/api/requirements.txt")]):
            code, out = sh([venv_pip, *args], as_svc=True, timeout=1200)
            if code != 0:
                log(f"deploy: pip failed: {out.strip().splitlines()[-1:] if out else ''}")
                return False, False
    web = os.path.join(ROOT, "dashboard/web")
    if any(f.startswith("dashboard/web/") for f in changed) or not os.path.exists(
            os.path.join(web, ".next/BUILD_ID")):
        log("deploy: web changed -- npm ci + build")
        if any(f in changed for f in ("dashboard/web/package.json", "dashboard/web/package-lock.json")) \
                or not os.path.isdir(os.path.join(web, "node_modules")):
            code, out = sh(["npm", "ci", "--no-audit", "--no-fund"], as_svc=True, cwd=web, timeout=1500)
            if code != 0:
                log("deploy: npm ci failed")
                return False, False
        env = dict(os.environ, NODE_OPTIONS="--max-old-space-size=1536", NEXT_TELEMETRY_DISABLED="1")
        code, out = sh(["npm", "run", "build"], as_svc=True, cwd=web, timeout=1500, env=env)
        with open(os.path.join(RUN, "web-build.log"), "w", encoding="utf-8") as fh:
            fh.write(out[-20000:])
        if code != 0:
            log("deploy: web build FAILED (see .run/web-build.log)")
            return False, False
        return True, True
    return True, False


def deploy(target: str, changed: list, why: str) -> tuple[bool, str]:
    code, out = git("reset", "--hard", target)
    if code != 0:
        return False, "git reset failed"
    if any(f.startswith("deploy/cloud/systemd/") for f in changed):
        install_units()
    ok, web_rebuilt = install_deps(changed)
    if not ok:
        return False, "dependencies or web build failed"
    systemctl("restart", "sleepctl-api.service")
    if web_rebuilt or any(f.startswith("deploy/cloud/systemd/sleepctl-web") for f in changed):
        systemctl("restart", "sleepctl-web.service")
    restarted = False
    if imported():
        systemctl("restart", "sleepctl-daemon.service")
        restarted = True
    ok, detail = smoke(restarted)
    touch("smoke.result", f"{'SMOKE PASS' if ok else 'SMOKE FAIL'} {dt.datetime.now().isoformat()} {detail}")
    log(f"smoke test: {'SMOKE PASS' if ok else 'SMOKE FAIL -- ' + detail}")
    return ok, detail


def protect_active(st: dict) -> bool:
    """The daemon appends ' protect' to .run/session.state while a restart would damage the
    night (induction, an armed nap). Defer -- but never more than PROTECT_MAX_H."""
    try:
        age = file_age_s("session.state")
        with open(os.path.join(RUN, "session.state"), encoding="utf-8") as fh:
            sess = fh.read().strip()
    except OSError:
        st.pop("defer_since", None)
        return False
    if age is not None and age < 180 and "protect" in sess:
        since = st.setdefault("defer_since", time.time())
        if time.time() - since < PROTECT_MAX_H * 3600:
            if time.time() - st.get("defer_logged", 0) > 3600:
                log(f"auto-update: a restart would damage this session ({sess}) -- deferring")
                st["defer_logged"] = time.time()
            return True
        log(f"auto-update: session '{sess}' protected for over {PROTECT_MAX_H} h -- deploying anyway")
    st.pop("defer_since", None)
    return False


def check_update(st: dict, env: dict, force: bool = False) -> None:
    if not force and time.time() - st.get("update_at", 0) < UPDATE_EVERY_S:
        return
    st["update_at"] = time.time()
    branch = env.get("DEPLOY_BRANCH") or DEFAULT_BRANCH
    if git("fetch", "--prune", "--quiet", "origin", branch)[0] != 0:
        return
    head = head_sha()
    remote = git("rev-parse", f"origin/{branch}")[1].strip()
    if not head or not remote or head == remote:
        return
    failed = st.get("deploy_failed") or {}
    if failed.get("sha") == remote and time.time() - failed.get("at", 0) < FAILED_RETRY_H * 3600:
        return
    if protect_active(st):
        return
    if git("merge-base", "--is-ancestor", "HEAD", f"origin/{branch}")[0] != 0:
        tag = f"rescue/{dt.datetime.now():%Y%m%d-%H%M%S}"
        git("tag", tag, "HEAD")
        log(f"CRITICAL: local HEAD diverged from origin -- kept as local tag {tag}, deploying anyway")
    changed = [f for f in git("diff", "--name-only", head, remote)[1].split() if f]
    log(f"auto-update: {head[:8]} -> {remote[:8]} ({len(changed)} file(s))")
    ok, detail = deploy(remote, changed, "update")
    if ok:
        st["last_known_good"] = remote
        st.pop("deploy_failed", None)
        touch("update.result", json.dumps({"ok": True, "sha": remote, "at": dt.datetime.now().isoformat(),
                                           "detail": f"update to '{branch}' succeeded"}))
        return
    log(f"CRITICAL: deploy of {remote[:8]} failed ({detail}) -- rolling back to {head[:8]}")
    ok2, detail2 = deploy(head, changed, "rollback")
    st["deploy_failed"] = {"sha": remote, "at": time.time()}
    touch("update.result", json.dumps({"ok": False, "sha": remote, "rolled_back_to": head,
                                       "rollback_ok": ok2, "at": dt.datetime.now().isoformat(),
                                       "detail": detail}))
    touch("watchdog.alert", f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  deploy of {remote[:8]} failed: {detail}")


# ------------------------------------------------------------------------------- wedge
def check_wedge(st: dict) -> None:
    if not imported() or not active("sleepctl-daemon.service"):
        return
    code, out = systemctl("show", "-p", "ActiveEnterTimestampMonotonic", "--value", "sleepctl-daemon.service")
    try:
        up_s = time.monotonic() - int(out.strip()) / 1e6
    except ValueError:
        up_s = 0
    age = file_age_s("daemon.heartbeat")
    if up_s < 300 or age is None or age < WEDGE_S:
        return
    hist = [t for t in st.get("wedge_restarts", []) if time.time() - t < STORM_WINDOW_S]
    if len(hist) >= STORM_MAX:
        if time.time() - st.get("storm_logged", 0) > 1800:
            log("CRITICAL: daemon keeps wedging -- holding restarts (see .run/daemon.err)")
            touch("watchdog.alert", f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  daemon restart storm")
            st["storm_logged"] = time.time()
        return
    log(f"daemon heartbeat {int(age)} s stale while systemd calls it active -- restarting it")
    systemctl("restart", "sleepctl-daemon.service")
    st["wedge_restarts"] = hist + [time.time()]


# ------------------------------------------------------------------------------- git artifacts
def push_single_commit(env: dict, workdir: str, branch: str, message: str) -> bool:
    """Commit ``workdir``'s files as ONE parentless commit and force-push it to ``branch``
    (artifact branches keep no history: it would grow forever). The token travels as an HTTP
    header for this command only -- never in a URL, a config file or a log line."""
    token = env.get("GIT_PUSH_TOKEN")
    if not token:
        return False
    origin = git("remote", "get-url", "origin")[1].strip()
    if not origin.startswith("https://"):
        return False
    g = ["git", "-C", workdir, "-c", "user.name=SleepController Health Bot (cloud)",
         "-c", "user.email=sleepcontroller-bot@users.noreply.github.com"]
    if not os.path.isdir(os.path.join(workdir, ".git")):
        sh(["git", "init", "-q", workdir])
    sh(g + ["add", "-A"])
    code, tree = sh(g + ["write-tree"])
    if code != 0:
        return False
    code, sha = sh(g + ["commit-tree", tree.strip(), "-m", message])
    if code != 0:
        return False
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    code, out = sh(["git", "-C", workdir, "-c", f"http.extraheader=AUTHORIZATION: basic {basic}",
                    "push", "-q", "-f", origin, f"{sha.strip()}:refs/heads/{branch}"], timeout=180)
    return code == 0


def publish_health(st: dict, env: dict) -> None:
    if time.time() - st.get("health_at", 0) < HEALTH_EVERY_S or not env.get("GIT_PUSH_TOKEN"):
        return
    st["health_at"] = time.time()
    db = env.get("SLEEPCTL_DB") or os.path.join(ROOT, "sleepctl.db")
    stage = os.path.join(RUN, "health-staging")
    os.makedirs(stage, exist_ok=True)
    out_path = os.path.join(stage, "latest.json")
    penv = dict(os.environ, **env, PYTHONPATH=f"{ROOT}:{ROOT}/dashboard/api")
    code, out = sh([os.path.join(ROOT, ".venv/bin/python"),
                    os.path.join(ROOT, "dashboard/api/app/health_snapshot.py"), db, out_path],
                   as_svc=True, timeout=180, env=penv)
    plog = os.path.join(RUN, "health-publish.log")
    stamp = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}"
    if code != 0:
        with open(plog, "a", encoding="utf-8") as fh:
            fh.write(f"{stamp}  FAIL: snapshot builder exited {code}\n")
        touch("health-publish.result", f"FAIL snapshot builder exited {code}")
        return
    repo = os.path.join(RUN, "health-repo")
    os.makedirs(repo, exist_ok=True)
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    shutil.copy(out_path, os.path.join(repo, "latest.json"))
    shutil.copy(out_path, os.path.join(repo, f"health-{ts}.json"))
    snaps = sorted(f for f in os.listdir(repo) if f.startswith("health-") and f.endswith(".json"))
    for old in snaps[:-20]:
        os.remove(os.path.join(repo, old))
    branch = env.get("HEALTH_BRANCH") or "health-cloud"
    ok = push_single_commit(env, repo, branch, f"health {ts} (cloud; single-commit artifact branch)")
    with open(plog, "a", encoding="utf-8") as fh:
        fh.write(f"{stamp}  {'OK: pushed' if ok else 'FAIL: push to'} {branch} health-{ts}.json\n")
    touch("health-publish.result", f"{'OK' if ok else 'FAIL'} {ts}")


# ------------------------------------------------------------------------------- backups
def backup(st: dict, env: dict) -> None:
    now = dt.datetime.now()
    today = now.strftime("%Y-%m-%d")
    if st.get("backup_day") == today or now.hour < BACKUP_HOUR or not imported():
        return
    st["backup_day"] = today
    db = env.get("SLEEPCTL_DB") or os.path.join(ROOT, "sleepctl.db")
    bdir = os.path.join(ROOT, "backups")
    os.makedirs(bdir, exist_ok=True)
    raw = os.path.join(bdir, f"sleepctl-{today}.db")
    try:
        src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=60)
        dst = sqlite3.connect(raw)
        src.backup(dst)
        dst.close()
        src.close()
        with open(raw, "rb") as fi, gzip.open(raw + ".gz", "wb", compresslevel=6) as fo:
            shutil.copyfileobj(fi, fo)
        os.remove(raw)
    except Exception as exc:
        log(f"backup FAILED: {exc!r}")
        return
    kept = sorted(f for f in os.listdir(bdir) if f.startswith("sleepctl-") and f.endswith(".db.gz"))
    for old in kept[:-BACKUP_KEEP]:
        os.remove(os.path.join(bdir, old))
    size = os.path.getsize(raw + ".gz") / 1e6
    log(f"backup: sleepctl-{today}.db.gz ({size:.0f} MB), {min(len(kept), BACKUP_KEEP)} kept")
    rcpt = env.get("BACKUP_AGE_RECIPIENT")
    if rcpt and env.get("GIT_PUSH_TOKEN"):
        work = os.path.join(RUN, "backup-repo")
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        code, _ = sh(["age", "-r", rcpt, "-o", os.path.join(work, f"sleepctl-{today}.db.gz.age"),
                      raw + ".gz"], timeout=900)
        if code == 0:
            ok = push_single_commit(env, work, env.get("BACKUP_BRANCH") or "db-backups-cloud",
                                    f"backup {today} (encrypted; single-commit artifact branch)")
            log(f"backup: offsite copy {'pushed' if ok else 'FAILED to push'}")
        shutil.rmtree(work, ignore_errors=True)
    elif not st.get("offsite_warned_day") == today:
        st["offsite_warned_day"] = today
        log("backup: no offsite copy (set BACKUP_AGE_RECIPIENT in deploy/.env: 'sudo sleepctl backup-key')")


# ------------------------------------------------------------------------------- tailscale
def tailscale_state() -> str:
    code, out = sh(["tailscale", "status", "--json"], timeout=20)
    if code == 127:
        return "NotInstalled"
    try:
        return json.loads(out).get("BackendState") or "Unknown"
    except ValueError:
        return "Unknown"


def ensure_funnel(st: dict) -> None:
    if time.time() - st.get("funnel_at", 0) < 300:
        return
    st["funnel_at"] = time.time()
    state = tailscale_state()
    touch("tailscale.state", f"{state} {dt.datetime.now():%Y-%m-%d %H:%M:%S}")
    if state != "Running":
        return
    code, out = sh(["tailscale", "funnel", "status", "--json"], timeout=20)
    have = out if code == 0 else ""
    if "127.0.0.1:3000" not in have and "localhost:3000" not in have:
        sh(["tailscale", "funnel", "--bg", "--yes", "3000"], timeout=30)
    if "127.0.0.1:8000" not in have and "localhost:8000" not in have:
        sh(["tailscale", "funnel", "--bg", "--yes", "--set-path", "/api", "http://127.0.0.1:8000"],
           timeout=30)


# ------------------------------------------------------------------------------- oracle idle
def _cpu_times():
    with open("/proc/stat") as fh:
        parts = fh.readline().split()[1:]
    vals = [int(x) for x in parts]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def _pctl(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def host_stats(st: dict) -> None:
    """Oracle reclaims an Always Free server as idle when, over 7 days, CPU (95th percentile),
    network and (on ARM) memory all stay under 20%. Memory is the one this workload keeps up;
    record it so a drift toward the line is seen days before it matters."""
    mem = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            k, v = line.split(":", 1)
            mem[k] = int(v.split()[0])
    total = mem.get("MemTotal", 1)
    used_pct = 100.0 * (total - mem.get("MemAvailable", total)) / total
    tot, idle = _cpu_times()
    prev = st.get("cpu_prev")
    cpu_pct = None
    if prev and tot > prev[0]:
        cpu_pct = 100.0 * (1 - (idle - prev[1]) / (tot - prev[0]))
    st["cpu_prev"] = [tot, idle]
    path = os.path.join(RUN, "host-samples.jsonl")
    now = time.time()
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps([round(now), round(used_pct, 1), None if cpu_pct is None else round(cpu_pct, 1)]) + "\n")
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if now - r[0] <= HOST_KEEP_S:
                rows.append(r)
    if len(rows) % 60 == 0:      # trim the file about hourly
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in rows)
    day = [r for r in rows if now - r[0] <= 86400]
    mem7 = _pctl([r[1] for r in rows], 0.95)
    mem1 = _pctl([r[1] for r in day], 0.95)
    cpu7 = _pctl([r[2] for r in rows if r[2] is not None], 0.95)
    out = {"updated": dt.datetime.now().isoformat(timespec="seconds"),
           "mem_total_mb": round(total / 1024), "mem_used_pct": round(used_pct, 1),
           "mem_p95_24h": mem1, "mem_p95_7d": mem7, "cpu_p95_7d": cpu7,
           "samples_7d": len(rows),
           # all of Oracle's three must be under 20% to count as idle; memory is our margin
           "idle_risk": bool(mem7 is not None and mem7 < 20 and (cpu7 or 0) < 20),
           "near_idle_line": bool(mem1 is not None and mem1 < 25)}
    touch("host.json", json.dumps(out))
    if out["near_idle_line"] and time.time() - st.get("idle_warned", 0) > 6 * 3600:
        st["idle_warned"] = time.time()
        log(f"WARN: memory use {mem1}% (95th percentile, 24 h) is near Oracle's 20% idle line")


# ------------------------------------------------------------------------------- main
def tick(force_update: bool = False) -> None:
    os.makedirs(RUN, exist_ok=True)
    touch("watchdog.heartbeat")
    st = load_state()
    env = load_env()
    for name, fn in (("host stats", lambda: host_stats(st)),
                     ("wedge check", lambda: check_wedge(st)),
                     ("update", lambda: check_update(st, env, force_update)),
                     ("funnel", lambda: ensure_funnel(st)),
                     ("backup", lambda: backup(st, env)),
                     ("health publish", lambda: publish_health(st, env))):
        try:
            fn()
        except Exception as exc:          # one failing duty never stops the others
            log(f"supervisor: {name} failed: {exc!r}"[:300])
        finally:
            save_state(st)
            touch("watchdog.heartbeat")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "tick"
    if cmd == "tick":
        tick()
    elif cmd == "update-now":
        tick(force_update=True)
    else:
        print("usage: supervisor.py tick | update-now")
        sys.exit(2)
