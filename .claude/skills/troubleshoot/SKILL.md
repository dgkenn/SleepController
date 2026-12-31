---
name: troubleshoot
description: Find out what is wrong with SleepController (the bed, the box, the iPhone and Watch apps, CI) and fix it. Use for "the bed didn't respond", "the bed is too hot/cold", "the alarm didn't work", "no heart rate", "the Watch isn't recording", "app won't load", "Data tab is empty", "what's wrong", "how did last night go", "is it up?", "why is CI red", "did my change reach the bed?".
---

# Troubleshoot SleepController

This repo is public and runs live on a bed. Read `CLAUDE.md` once; the rules at the bottom hold.

## 1. Run triage first

```bash
python3 scripts/claude/triage.py                     # worst first: evidence, files, test, command
python3 scripts/claude/triage.py --night 2026-12-30  # judge one night's data
python3 scripts/claude/triage.py --json
```

Then search `docs/KNOWN_ISSUES.md` for what it names. "Not checked (no data)" is not "fine".
A stale report (first finding) means everything after it is old: fix that first.

## 2. Symptom to files, tests, evidence

Paths are from the repo root. `health` = `git show origin/health:latest.json` (box, every ~3 min).

| Symptom | Files | Tests | Live evidence |
|---|---|---|---|
| Box not answering / nothing updates | `scripts/windows-watchdog.ps1`, `scripts/publish-health.ps1` | `tests/test_watchdog_*.py` | `health.generated_utc`, `log_tails.watchdog` |
| Change not on the bed | `sleepctl/eval/update_gate.py`, the watchdog | `tests/test_watchdog_replay_gate.py`, `dashboard/api/tests/test_update_gate.py` | `health.version`, `replay_gate`, checks `self_update` |
| Bed didn't respond / wrong temperature | `sleepctl/controller/bed_delivery.py`, `dashboard/daemon/live_daemon.py`, `dashboard/api/app/bed_report.py` | `dashboard/api/tests/test_bed_*.py` | `controller.bed_report`, `bed_delivery`, `pod`, `pod_guard`; night `raw_samples.commanded_level`, `bed_temp_f` |
| Too warm / cold in Auto | `sleepctl/controller/controller.py`, `thermal.py`, `sleepctl/learning/comfort_in_force.py` | `tests/test_bedtime_to_morning.py`, `test_cool_after_hold.py` | `controller.comfort_band`, `in_force` |
| Alarm didn't stop / didn't ring | `dashboard/daemon/live_daemon.py`, `sleepctl/adapters/eightsleep_cloud.py` | `dashboard/api/tests/test_alarm_off_everywhere.py`, `tests/test_pod_ring.py`, `test_wake_alarm_delivery.py` | `controller.bed_alarm`, checks `wake_alarm` |
| No heart rate / Watch not recording | `ios/Watch/HeartStreamer.swift`, `ios/Shared/AutoOpen.swift`, `dashboard/api/app/night_source.py`, `scripts/verity_forwarder.py` (backup) | `dashboard/api/tests/test_watch_coverage.py`, `test_hr_ingest.py`, `ios/Tests/AutoOpenTests.swift` | `wearable.*` (ages in seconds), `watch_problem`, night `raw_samples.heart_rate` |
| Apple Health not syncing | `dashboard/api/app/apple_health.py` | `dashboard/api/tests/test_apple_health.py` | `apple_health.last_received`, `recent_uploads` |
| App won't load / screen empty / slow | `ios/CLAUDE.md`, `ios/Shared/APIClient.swift`, `dashboard/api/app/main.py`, `ready_reply.py` | `ios/scripts/contract_check.sh`, `dashboard/api/tests/test_read_queue.py` | `api_reads`, `checks` `web`/`api`, `log_tails.web_err` |
| App crashes | `dashboard/api/app/app_crashes.py`, `ios/` | `dashboard/api/tests/test_app_crashes.py` | `app_crashes.recent` (build, frames) |
| Sleep stages look wrong / not steering | `sleepctl/controller/state_estimator.py`, `sleepctl/learning/wearable_consensus.py`, `docs/LIVE_STAGING_EVAL.md` | `tests/test_staging_*.py` | `controller.staging_trust`, `staging_consensus` |
| Bed moved (or didn't) ahead of time; is steering helping? | `docs/LOOK_AHEAD.md`, `sleepctl/controller/look_ahead.py`, `sleepctl/learning/steer_skill.py` | `tests/test_look_ahead.py` | `controller.look_ahead` (status and why per move); `scorecard.json` on `night-data` |
| Night didn't end / started by itself | `sleepctl/controller/bed_exit.py`, `session_recovery.py` | `tests/test_bed_exit.py`, `test_session_end_after_wake.py` | checks `session_span`; night `bed_exit_events` |
| Data tab values missing | `sleepctl/biomarkers/engine.py`, `dashboard/api/app/datacenter.py` | `tests/test_biomarker_engine.py`, `dashboard/api/tests/test_datacenter_api.py` | `biomarkers`, `data_center` |
| CI red | `.github/workflows/`, `ios/scripts/ci_build.sh` | the failing one | check-run annotations (below) |

More on the box itself: `docs/CLAUDE_REMOTE_OPS.md` (`/diag*`, needs the token), `scripts/doctor.ps1`.

## 3. How did last night go (`night-data`)

```bash
git fetch origin health night-data
git ls-tree --name-only origin/night-data            # night-YYYY-MM-DD.json: noon to noon, box time
git show origin/night-data:night-2026-12-30.json > /tmp/night.json
```

Look at: `raw_samples` (each tick: `controller_state`, `heart_rate`, `stage`, `bed_temp_f`,
`commanded_level`, `presence`), `induction_trace`/`onset_events` (falling asleep),
`preemption_summary`, `steering_summary`, `bed_exit_events`, `wake_log`, `signal_coverage`,
`staging`. `local_utc_offset_s` turns local stamps into UTC. It is personal data on a public
branch: analyse it, never copy values into code, tests, commits or issues.

## 4. Full checks

```bash
python3 -m pytest tests/ -q                          # engine
python3 -m pytest dashboard/api/tests -q             # API
bash ios/scripts/linux_unit_tests.sh                 # iOS logic, no Mac
bash ios/scripts/contract_check.sh                   # the app's decoders against the real API
```

On GitHub: `box-windows.yml` (Windows), `api-contract.yml` (Linux), `ios.yml` (Macs).
Without `gh run`: `gh api repos/dgkenn/SleepController/actions/runs?per_page=20`, then
`.../actions/runs/ID/jobs`, then `.../check-runs/JOB_ID/annotations` (errors and results).

## 5. Test on the simulators, deploy, ship

All in `scripts/claude/`; each takes `--dry-run` where it writes to GitHub.

```bash
scripts/claude/emulator_run.sh [--quick] [--only Class/test] [--cancel-push]   # prints a run id
scripts/claude/watch_run.sh RUN_ID                   # PASSED or REAL FAILURE
scripts/claude/deploy_box.sh -m msg.txt COMMIT       # to the bed; refuses when unsafe
scripts/claude/deploy_watch.sh                       # until the box runs it and SMOKE PASS
scripts/claude/testflight.sh --ref BRANCH            # read ios/CLAUDE.md's release gate first
scripts/claude/testflight_watch.sh UPLOAD_RUN_ID
```

- `deploy_box.sh` needs "Box on Windows" and "API contract" green on the commit, nobody in bed on
  a fresh report, an `ops/changes.json` entry (the user's words) and no freeze (`ops/freeze.json`).
  `--fix "reason"` passes only the last two, for a real fix. Don't work around a refusal.
- UI lanes: `scripts/claude/ui_shards.py` says which test runs where; a new test runs in
  `iphone-3` by itself. `ui_shards.py check` must pass.

## 6. Acting on the box without shell access

The box runs commands from `requests.json` on the `control` branch (every 30 s, each id once,
ignored after 30 min): `ping`, `restart` (`payload.target` daemon|api|web|all), `update`, and the
dashboard's commands. Source of truth: `dashboard/api/app/control_channel.py`. Replies appear in
`health.control.replies`.

```bash
git fetch origin control
printf '[{"id":"ping-%s","cmd":"ping","payload":{},"issued":"%s"}]\n' "$(date +%s)" "$(date -u +%FT%TZ)" > /tmp/requests.json
blob=$(git hash-object -w /tmp/requests.json)
tree=$( (git ls-tree origin/control | grep -v 'requests.json$'; printf '100644 blob %s\trequests.json\n' "$blob") | git mktree)
git push origin "$(git commit-tree "$tree" -p origin/control -m control)":refs/heads/control
```

A `restart` or a temperature command touches the night: check `wearable.used.in_session` is false,
and ask the owner before changing what the bed does.

## Never

- Commit or print secrets, `deploy\.env`, tokens, login URLs, the funnel hostname, or anyone's
  health data. The repo and the `health` and `night-data` branches are public.
- Force-push the deploy branch, `git reset --hard` by hand, or edit the box's live checkout.
- Restart or deploy while someone is in bed or falling asleep.
- Reset Bluetooth beyond the watchdog's own; create or type in credentials; touch the funnel's
  other routes (`/api`, `/mcp` belong to another project).
