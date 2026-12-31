# Operating SleepController (read this first)

This repo runs live on an always-on Windows PC that controls an Eight Sleep Pod overnight. Code
pushed to the deploy branch reaches the bed within minutes, so treat every push as a deploy.

**This repository is PUBLIC.** Never commit or push secrets, tokens, `deploy\.env` contents,
login URLs, or personal/biometric data. The `health` branch is public too (scrubbed on purpose).

## Start here when something is wrong

```bash
python3 scripts/claude/triage.py      # what is wrong, worst first: evidence, files, test, command
```

Then: `.claude/skills/troubleshoot/SKILL.md` (symptom to files, tests and evidence; how to deploy
and ship), `docs/KNOWN_ISSUES.md` (what broke before and what is still open), and
`scripts/claude/` (watch CI, deploy, TestFlight, simulator runs; each refuses when unsafe).

## The box

- Live checkout: `$HOME\SleepController` on the box. Deploy branch = the repo's default branch
  (currently `claude/confident-gates-rg7af0`; confirm with `git symbolic-ref refs/remotes/origin/HEAD`).
- The live checkout is a **deploy target, not a workspace**: the self-updater runs
  `git reset --hard origin/<branch>` and tags any diverged local commits `rescue/*`. Never edit or
  commit there. Work in a worktree or clone, push, and let the box deploy.
- Scheduled Task `SleepController` (boot/logon/every 5 min, elevated) runs
  `scripts\windows-watchdog.ps1`, which supervises: API `:8000`, web UI `:3000` (proxies `/api/*`
  to 8000), the control daemon, the Polar Verity forwarder, a health publisher (every 3 min, to the
  `health` branch), the self-updater (checks origin every 2 min, validates, restarts, smoke-tests,
  rolls back on failure), Tailscale keep-alive, and daily DB backups.
- Scheduled Task `SleepController-RemoteControl` keeps `claude remote-control` running
  (`scripts\windows-remote-control.ps1`), so claude.ai/code and the Claude app can open sessions here.
- Logs and state: `.run\` -- `watchdog.log`, `daemon.log`, `daemon.err`, `verity.log`,
  `health-publish.log/.result`, `smoke.result`, `update.result`, `remote-control.log`.
- One-shot health report (prints secret *presence* only, safe to run and share):
  `powershell -ExecutionPolicy Bypass -File scripts\doctor.ps1`

## Getting in

| From | How | Latency |
|---|---|---|
| A session on this PC (incl. Remote Control `sleepctl-box`) | Full local access | instant |
| Any session with repo push access (e.g. cloud) | Push to the deploy branch; read `git show origin/health:latest.json` (`generated_utc`, `verdict`, `headline`, `primary_remedy`, `checks`) | ~2 min deploy, ~3-6 min to see it in health |
| Anything with the funnel URL + `DIAG_TOKEN` | Token-gated `/diag*` API, see `docs/CLAUDE_REMOTE_OPS.md` | instant |

Funnel caveat: the same Tailscale funnel also serves another project, which owns `/api` (:8010)
and `/mcp` (:8011). SleepController's routes are `:8443` (whole dashboard) and `/sleep` -> :8000
(API, e.g. `/sleep/diag/all?token=...`), once the owner has enabled them. Do not change the other
project's routes.

## Rules

- Never print `deploy\.env`, tokens, passwords, `.netrc`, or Tailscale login URLs. Check presence only.
- Never force-push the deploy branch, `git reset --hard` by hand, or delete files you didn't create.
- Admin (elevated) commands: give the owner the exact command; don't try to elevate.
- Don't create or enter credentials; say what's missing.
- **Nights:** a deploy or restart restarts the daemon. The self-updater defers while the daemon
  marks the session `protect` (induction / armed nap). Don't force restarts while someone is
  falling asleep; check `.run\session.state` first.
- Bluetooth: never reset it beyond what the watchdog already does (at most hourly).
- After any change, verify: `GET http://localhost:8000/health` is ok, port 3000 listens,
  `.run\daemon.heartbeat` < 90 s old, `watchdog.log` shows `SMOKE PASS`, and a fresh health push.

## iPhone / Apple Watch app

`ios/` is the native app (SwiftUI, built on GitHub's Macs, sideloaded from the box). Read
`ios/CLAUDE.md` before touching it: never edit `.pbxproj`/`.xcodeproj` (XcodeGen spec only).

## Tests

`pytest tests/` (engine) and `pytest dashboard/api/tests` (API). Run the relevant ones before pushing.
