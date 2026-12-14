#!/usr/bin/env python3
"""sleepctl -- run the SleepController server.

    sleepctl status              what is running, read-only or live, address, memory
    sudo sleepctl setup          join Tailscale (one click) and open the HTTPS address
    sudo sleepctl import         receive the PC's history + settings (prints the PC command)
    sudo sleepctl go-live        take over the bed (only once the PC has handed it over)
    sudo sleepctl read-only      stop writing to the bed (hand it back)
    sudo sleepctl password       show the dashboard sign-in (user + password)
    sudo sleepctl backup-key     make the key that encrypts the off-server backups
    sudo sleepctl update-now     check for and deploy new code now
    sleepctl logs [api|daemon|web|supervisor] [-f]
"""
from __future__ import annotations

import datetime as dt
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.request

ROOT = os.environ.get("SLEEPCTL_ROOT", "/home/sleepctl/SleepController")
RUN = os.path.join(ROOT, ".run")
ENVF = os.path.join(ROOT, "deploy", ".env")
HERE = os.path.dirname(os.path.realpath(__file__))
UNITS = ("sleepctl-api", "sleepctl-web", "sleepctl-daemon", "sleepctl-supervisor.timer")
PC_HEALTH_URL = "https://raw.githubusercontent.com/dgkenn/SleepController/health/latest.json"
PC_FRESH_MIN = 15


def need_root():
    if os.geteuid() != 0:
        sys.exit("run it with sudo")


def run(args, **kw):
    """Never raises for a missing program (e.g. tailscale before 'setup'): returncode 127."""
    try:
        return subprocess.run(args, text=True, capture_output=True, **kw)
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))


def env() -> dict:
    out = {}
    try:
        for raw in open(ENVF, encoding="utf-8"):
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def set_env(key: str, value: str) -> None:
    lines = open(ENVF, encoding="utf-8").read().splitlines()
    done = False
    for i, line in enumerate(lines):
        if line.split("=", 1)[0].strip() == key:
            lines[i] = f"{key}={value}"
            done = True
    if not done:
        lines.append(f"{key}={value}")
    with open(ENVF, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(ENVF, 0o600)
    run(["chown", "sleepctl:sleepctl", ENVF])


def funnel_url() -> str | None:
    r = run(["tailscale", "status", "--json"])
    try:
        dns = json.loads(r.stdout)["Self"]["DNSName"].rstrip(".")
        return f"https://{dns}" if dns else None
    except Exception:
        return None


def readonly_now() -> bool:
    return os.path.exists(os.path.join(RUN, "readonly")) or env().get("SLEEPCTL_DRY_RUN", "1") != "0"


# --------------------------------------------------------------------------------- commands
def status():
    e = env()
    print("SleepController server")
    for u in UNITS:
        state = run(["systemctl", "is-active", u]).stdout.strip() or "?"
        print(f"  {u:<28} {state}")
    imp = os.path.join(RUN, "imported")
    if os.path.exists(imp):
        try:
            info = json.load(open(imp))
            print(f"  data: imported {info.get('imported_at')} ({info.get('nights', '?')} nights, "
                  f"last {info.get('last_night', '?')})")
        except Exception:
            print("  data: imported")
    else:
        print("  data: not imported yet  ->  sudo sleepctl import")
    print(f"  bed: {'READ-ONLY (the PC drives it)' if readonly_now() else 'LIVE (this server drives it)'}")
    url = funnel_url()
    print(f"  address: {url or 'not set up  ->  sudo sleepctl setup'}")
    if url:
        print(f"  app: Settings -> Home address and Away address: {url}/api")
    try:
        hb = time.time() - os.path.getmtime(os.path.join(RUN, "daemon.heartbeat"))
        print(f"  daemon heartbeat: {hb:.0f} s ago")
    except OSError:
        pass
    try:
        h = json.load(open(os.path.join(RUN, "host.json")))
        print(f"  memory: {h['mem_used_pct']}% now, 95th pct 24 h {h.get('mem_p95_24h')}% "
              f"(Oracle's idle line is 20%){'  <- NEAR THE LINE' if h.get('near_idle_line') else ''}")
    except Exception:
        pass
    for name in ("update.result", "smoke.result"):
        try:
            print(f"  {name}: {open(os.path.join(RUN, name)).read().strip()[:160]}")
        except OSError:
            pass
    print(f"  code: {run(['git', '-c', f'safe.directory={ROOT}', '-C', ROOT, 'log', '-1', '--format=%h %s']).stdout.strip()[:100]}")


def setup():
    need_root()
    if run(["which", "tailscale"]).returncode != 0:
        print("installing Tailscale...")
        subprocess.run("curl -fsSL https://tailscale.com/install.sh | sh", shell=True, check=True)
    state = json.loads(run(["tailscale", "status", "--json"]).stdout or "{}").get("BackendState")
    if state != "Running":
        print("\nJoin this server to your Tailscale account: open the link below, sign in, approve.\n")
        subprocess.run(["tailscale", "up", "--hostname", "sleepctl"], check=False)
    print("opening the HTTPS address (Tailscale Funnel)...")
    for args in (["tailscale", "funnel", "--bg", "--yes", "3000"],
                 ["tailscale", "funnel", "--bg", "--yes", "--set-path", "/api", "http://127.0.0.1:8000"]):
        r = run(args)
        if r.returncode != 0:
            print(r.stdout + r.stderr)
            print("If it asks you to enable HTTPS or Funnel for your tailnet, open that link, "
                  "approve, then run 'sudo sleepctl setup' again.")
            return
    url = funnel_url()
    print(f"\nThis server: {url}")
    print(f"In the iPhone app: Settings -> Home address AND Away address = {url}/api")
    print("Next: sudo sleepctl import")


def import_():
    need_root()
    url = funnel_url()
    if not url:
        sys.exit("set up the address first: sudo sleepctl setup")
    token = secrets.token_urlsafe(32)
    tok_file = os.path.join(RUN, "import.token")
    with open(tok_file, "w") as fh:
        fh.write(token)
    os.chmod(tok_file, 0o600)
    r = run(["tailscale", "funnel", "--bg", "--yes", "--set-path", "/import", "http://127.0.0.1:8099"])
    if r.returncode != 0:
        os.remove(tok_file)
        sys.exit("could not open /import: " + (r.stdout + r.stderr)[-300:])
    print("\nOn the PC, open PowerShell and run (one line):\n")
    print(f"  powershell -ExecutionPolicy Bypass -File $HOME\\SleepController\\scripts\\move-to-cloud.ps1 "
          f"-Url {url} -Token {token}\n")
    print("It copies your history and settings straight here (never through GitHub), checks it, and")
    print("prints the result. This token works for this one import only.\n")
    try:
        code = subprocess.call([sys.executable, os.path.join(HERE, "import_receiver.py"),
                                "--token-file", tok_file])
    finally:
        run(["tailscale", "funnel", "--bg", "--yes", "--set-path", "/import", "off"])
        try:
            os.remove(tok_file)
        except OSError:
            pass
    if code == 0:
        print("\nImported. The server is READ-ONLY: the PC still drives the bed.")
        print("When you're ready to switch (daytime): on the PC run move-to-cloud.ps1 again with")
        print("-HandOver (fresh data + the PC goes read-only), then here: sudo sleepctl go-live")


def go_live():
    need_root()
    if not os.path.exists(os.path.join(RUN, "imported")):
        sys.exit("import the PC's data first: sudo sleepctl import")
    # Two controllers must never write to the Pod at once: the PC must say it is read-only
    # (its published health), or have been silent long enough to be off.
    try:
        with urllib.request.urlopen(PC_HEALTH_URL, timeout=15) as r:
            pc = json.load(r)
        age_min = (dt.datetime.now(dt.timezone.utc)
                   - dt.datetime.fromisoformat(pc["generated_utc"])).total_seconds() / 60
        live = next((c for c in pc.get("checks", []) if c.get("id") == "live_mode"
                     or c.get("name") == "live_mode"), {})
        detail = str(live.get("detail") or live.get("summary") or "")
    except Exception as exc:
        sys.exit(f"could not read the PC's health ({exc}); not going live")
    if age_min <= PC_FRESH_MIN and "dry_run=True" not in detail:
        sys.exit(f"the PC is still driving the bed ({detail}). Hand it over first: on the PC run\n"
                 "  move-to-cloud.ps1 -Url ... -Token ... -HandOver   (or create .run\\readonly there)")
    if age_min > PC_FRESH_MIN and "--pc-off" not in sys.argv:
        sys.exit(f"the PC's last report is {age_min:.0f} min old. If the PC is OFF, run "
                 "'sudo sleepctl go-live --pc-off'.")
    print("The PC reports read-only." if age_min <= PC_FRESH_MIN else "The PC is treated as off.")
    if input("Type LIVE to let this server drive the bed: ").strip() != "LIVE":
        sys.exit("not changed")
    set_env("SLEEPCTL_DRY_RUN", "0")
    try:
        os.remove(os.path.join(RUN, "readonly"))
    except OSError:
        pass
    subprocess.run(["systemctl", "restart", "sleepctl-daemon.service"])
    print("Live. This server drives the bed. To hand it back: sudo sleepctl read-only")


def read_only():
    need_root()
    with open(os.path.join(RUN, "readonly"), "w") as fh:
        fh.write(f"read-only since {dt.datetime.now().isoformat(timespec='seconds')}\n")
    set_env("SLEEPCTL_DRY_RUN", "1")
    print("Read-only within a few seconds: this server no longer writes to the bed.")


def password():
    need_root()
    e = env()
    print(f"dashboard / app sign-in:  {e.get('DASHBOARD_USER', 'admin')}  /  {e.get('DASHBOARD_PASSWORD', '?')}")
    print("(after an import these are the PC's; a password changed in the dashboard wins over this)")


def backup_key():
    need_root()
    key = os.path.join(RUN, "backup-age.key")
    if run(["which", "age-keygen"]).returncode != 0:
        sys.exit("age is not installed (apt-get install age)")
    r = run(["age-keygen"])
    pub = next((l.split(":", 1)[1].strip() for l in (r.stdout + r.stderr).splitlines()
                if "public key" in l.lower()), None)
    secret = next((l for l in r.stdout.splitlines() if l.startswith("AGE-SECRET-KEY")), None)
    if not pub or not secret:
        sys.exit("age-keygen failed")
    set_env("BACKUP_AGE_RECIPIENT", pub)
    print("\nBackups are now encrypted to this key and pushed off the server daily.")
    print("SAVE THE LINE BELOW somewhere safe (a password manager). Without it the backups")
    print("cannot be opened -- and it is NOT kept on this server:\n")
    print("  " + secret + "\n")
    if os.path.exists(key):
        os.remove(key)


def logs():
    name = (sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("-") else "daemon")
    files = {"api": "api.log", "daemon": "daemon.err", "web": "web.err", "supervisor": "watchdog.log"}
    path = os.path.join(RUN, files.get(name, "daemon.err"))
    args = ["tail", "-n", "60"] + (["-f"] if "-f" in sys.argv else []) + [path]
    os.execvp("tail", args)


def update_now():
    need_root()
    os.execvp(sys.executable, [sys.executable, os.path.join(HERE, "supervisor.py"), "update-now"])


COMMANDS = {"status": status, "setup": setup, "import": import_, "go-live": go_live,
            "read-only": read_only, "password": password, "backup-key": backup_key,
            "logs": logs, "update-now": update_now}

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    COMMANDS[cmd]()
