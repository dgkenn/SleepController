---
name: ios-without-mac
description: Build, test, ship and debug native iPhone and Apple Watch apps (SwiftUI, HealthKit, Bluetooth, GPS, watchOS) with no Mac, driving everything from the Claude mobile app through Claude Code cloud sessions (or Remote Control to a Windows PC). macOS builds run on GitHub Actions, installs go through TestFlight, and build reports, screenshots and TestFlight crash logs come back through the repo. Use this skill whenever the user wants to start, build, fix, test, release or debug an iOS or watchOS app from Windows, from their phone, or without Xcode — including Swift or xcodebuild errors in CI, code signing, provisioning or TestFlight upload failures, HealthKit, CoreBluetooth or watch behavior on a real device, or setting up a new iOS repo — even if they don't name this skill or mention "no Mac".
---

> **THIS REPOSITORY (dgkenn/SleepController) IS PUBLIC — overrides for this repo, read first.**
> - Do **not** run `scripts/bootstrap.sh` or install the template workflows: the app already lives in
>   `ios/` (XcodeGen spec `ios/project.yml`, rules in `ios/CLAUDE.md`), built unsigned by
>   `.github/workflows/ios.yml` and shipped by `.github/workflows/ios-testflight.yml`.
> - **Never** create a `signing` branch or store any certificate key, encrypted or not. Signing is
>   Apple-managed cloud signing via the App Store Connect API key (`ios/scripts/testflight.sh`).
> - **Never** publish TestFlight crash logs, feedback, screenshots or a `ci-reports` branch here:
>   results come back as check-run annotations only (`docs/ios/TESTFLIGHT.md`). For device bugs,
>   ask the owner to copy the app's diagnostics into the chat.
> - `gh` may not be authenticated in a cloud session: trigger builds with a `[testflight]` commit and
>   read results with unauthenticated `curl` of the commit's check-runs and annotations.
> - A push to `claude/confident-gates-rg7af0` also restarts the bed's software: never push during a
>   night session (root `CLAUDE.md`).
>
> - **How a release goes here (Dec 2026)**, full detail in `ios/CLAUDE.md`:
>   1. Push to `claude/glitch-test`. The Linux `names` check, then build + unit tests on one Mac
>      (Intel on a retry). `ci-retry.yml` re-runs jobs GitHub drops; don't push to retry.
>   2. The release gate is build + Glitch lane + Watch lane. The full iPhone crawl doesn't block.
>      Rerun just the failing iPhone tests with the `only` dispatch input, and read the
>      uploaded `uitest-*` log.
>   3. Merge glitch-test into the deploy branch (normal merge, no night in session), then check
>      `SMOKE PASS` and the new `version.sha` in `origin/health:latest.json`.
>   4. TestFlight: `workflow_dispatch` of `ios-testflight.yml` on the deploy branch.
>   Never wait in a loop for hours: after two dropped attempts, change strategy.
> - A box feature that is new in a deploy may show "Not available" in the app until its first
>   job runs (biomarkers, drivers: the morning close-out). Read its block in
>   `origin/health:latest.json` before suspecting the app.
>
> The references below (error catalog, debugging, build loop) still apply; `tools/ci.sh` and the
> template paths they mention do not exist here.


# iOS and watchOS apps from the Claude app (no Mac)

The user writes, ships and debugs Apple apps without ever touching a Mac or Xcode. You do the engineering in a Claude Code session; a cloud Mac compiles; TestFlight puts the app on their iPhone and watch. They are usually on a phone, so they cannot open Xcode, read a 5,000-line log, or run a command. Everything you need must come back to you as text or images in the repo, and everything you ask of them must be a few taps.

## How the pieces fit

```
Claude app (Code tab) ──► Claude Code session (cloud: Ubuntu VM with the repo; or local via Remote Control)
   edit Swift ──► Core tests on Linux (seconds) ──► git push
                                               │
GitHub Actions ◄───────────────────────────────┘
   ios-ci      macOS-26 runner: XcodeGen → xcodebuild (iOS + embedded watch app, simulator)
               optional: unit tests [test], simulator screenshots [shots]
   testflight  sign with App Store Connect API key → IPA → upload → TestFlight on the phone
   asc         App Store Connect queries: build status, TestFlight crash logs, tester feedback, provisioning
   every lane ──► writes a report to the `ci-reports` branch ──► `tools/ci.sh report` reads it
```

Why it is shaped this way:
- A cloud session is Linux. It can't run Xcode, so every Apple compile happens in CI and every on-device test happens through TestFlight.
- A cloud session's network is limited by default. Git and `api.github.com` always work through the GitHub proxy, but Actions log downloads and artifacts redirect to blob storage that is usually blocked. So CI pushes its findings to a git branch, and you read them with git.
- `gh pr …` and `gh issue …` use GraphQL, which the proxy rejects. `tools/ci.sh` uses only REST (`gh api`) and git. For pull requests, use the session's built-in GitHub tools.
- Apple credentials live only in GitHub Secrets. They never enter the session, the repo or the chat.

## Step 0: orient yourself (every session)

1. `echo $CLAUDE_CODE_REMOTE`. If it prints `true`, you're in a cloud session and everything goes through CI. Otherwise you're on the user's machine (usually Windows via Remote Control). The same loop works there, and `references/alternatives.md` describes extra local options such as xtool with a USB iPhone.
2. Look for `project.yml`, `tools/ci.sh` and `.github/workflows/ios-ci.yml` in the repo.
   - Missing: this repo hasn't been bootstrapped. Read `references/setup.md` and run `scripts/bootstrap.sh` from this skill's directory.
   - Present: read the repo's `CLAUDE.md`, then `tools/ci.sh report` to see the state of the last build before changing anything.
3. If the user reports a problem, classify it with the debugging table below before editing code.

## Ground rules

- **`project.yml` is the only project file.** XcodeGen generates the `.xcodeproj`, `Info.plist` and `.entitlements` files, and git ignores them. Change bundle IDs, capabilities, Info.plist keys, targets and packages in `project.yml`. Hand edits to generated files vanish on the next CI run.
- **Put logic in `Core`.** `Core/` is a plain Swift package (Foundation only, no UIKit, SwiftUI, HealthKit or CoreBluetooth) that builds and tests on Linux in seconds. Algorithms, parsers, zone math, scoring and state machines belong there. Keep Apple-framework code in the app targets thin and wrap it behind protocols so Core can be tested with fakes. This is the single biggest speed-up in a no-Mac workflow.
- **Nothing is done until CI says so.** The user can't check your work in Xcode. Finish every change with a pushed commit, a green `tools/ci.sh wait` and a read of the report. Never tell the user something works because it "should compile".
- **Spend macOS minutes deliberately.** They're the scarce resource (see `references/build-loop.md`). Batch related fixes into one push, use `[skip mac]` for Core-only changes, and run tests and screenshots only when they answer a question.
- **Keep secrets out of the repo, the session and the chat.** If the user offers to paste an API key or `.p8` file into chat, steer them to GitHub Secrets instead.
- **Write for a phone.** Report results in a few lines: what changed, CI result, build number, what to tap. Tell the user exactly what you need from them (a TestFlight install, a repro, a copied Diagnostics log) and nothing more.

## The core loop (every code change)

```bash
tools/ci.sh lint                 # YAML parses, purpose strings match the frameworks used, no generated files committed
tools/ci.sh core-test            # swift test for Core in Docker (falls back to CI if Docker isn't available)
git add -A && git commit -m "Short summary [test]"   # lane tags: none | [test] | [shots] | [skip mac]
git push -u origin HEAD
tools/ci.sh wait                 # 0 green · 1 red · 2 still running (call again) · 3 nothing ran
tools/ci.sh report               # summary.md for this branch: RESULT line, errors with file:line, test failures
tools/ci.sh fetch-report         # whole report into .ci-report/ci/ (screenshots, logs)
```

Fix every error in the report in one pass, then repeat. If the same error survives three attempts, stop guessing: gather more evidence (full log via `fetch-report`, a minimal reproduction in Core, Apple's documentation through WebFetch), then explain the situation to the user plainly. `references/build-loop.md` covers lanes, minute budgeting and what to do when CI doesn't trigger.

## Adding a device feature (Bluetooth sensor, HealthKit, GPS, audio cues, watch workouts)

1. Put the model and logic in Core, behind a protocol (e.g. `HeartRateSource`), with a fake implementation for tests and demo mode.
2. Write a thin adapter in the app target that implements the protocol with the framework. Make framework delegate callbacks `nonisolated` and hop to the main actor (`references/error-catalog.md` §3).
3. In `project.yml`, add the purpose strings, background modes and entitlements the code needs; `tools/ci.sh lint` checks the common ones. For a new capability, add it to `CAPABILITIES` in `.github/workflows/asc.yml` and run `tools/ci.sh asc provision`.
4. Record a `DiagnosticsLog` event at every state transition (checklists in `references/debugging.md`).
5. In `--demo` mode, use the fake source so screenshots work without permissions or hardware.
6. Ship to TestFlight and give the user a short, exact test script plus "then copy the Diagnostics log here".

## Shipping to the user's phone

```bash
tools/ci.sh testflight           # dispatches the testflight workflow (or pushes a [testflight] marker commit)
tools/ci.sh wait 1700            # signing, archiving and uploading take 10–20 min; run this in the background
tools/ci.sh report testflight    # build number, IPA inspection (bundle IDs, entitlements, embedded watch app), upload result
tools/ci.sh asc status           # later: has App Store Connect finished processing the build?
```

Then tell the user: "Build 0.1.0 (42) is uploading. TestFlight will show it in about 5–30 minutes. Update it from the TestFlight app; the watch app installs from the Watch app if automatic install is off." Before the first upload, check that the one-time setup in `references/setup.md` is done (API key secrets, `asc provision`, an App Store Connect app record).

## Debugging: where to look

| Symptom | First move | Read |
|---|---|---|
| Swift or xcodebuild compile error | `tools/ci.sh report`: build errors with file:line | `references/error-catalog.md` |
| Test failure | Report "Failing tests"; reproduce in Core with a failing unit test first | `references/debugging.md` |
| "Looks wrong" or layout issues | Commit with `[shots]`, `fetch-report`, view the JPEGs with Read (light and dark) | `references/debugging.md` |
| Signing, provisioning or upload failure | `report testflight`: steps log and IPA inspection | `references/error-catalog.md` |
| Crash on the device | `tools/ci.sh asc crashes`, then `fetch-report asc/crashes` and read the `.crash` files | `references/debugging.md` |
| Works in the simulator, not on the phone or watch (Bluetooth, HealthKit, GPS, background, watch workouts) | Add DiagnosticsLog events, ship to TestFlight, ask the user to copy the Diagnostics log into chat | `references/debugging.md` |
| User says nothing changed | Compare the build number in the app's Diagnostics screen with `asc status`. TestFlight may still be processing. | `references/debugging.md` |
| CI didn't run, push rejected, `gh` 403 | Session and GitHub section of the catalog | `references/error-catalog.md` |

The app template has a **Diagnostics screen**: version and build, plus `DiagnosticsLog` events persisted across launches, with Copy and Share buttons. It also includes **MetricKit crash and hang reports** from earlier runs. On a phone-only workflow this is your console: log every state transition in code you can't test in the simulator, then ask the user to copy the log into the chat.

## What only the user can do

Keep these few and spell them out tap by tap when they come up:
- Apple web portals: create the App Store Connect API key, create the app record, manage TestFlight testers.
- GitHub: add repository secrets, install or authorize the Claude GitHub App on the repo.
- Claude app: change the cloud environment's network access or setup script.
- Device actions: install from TestFlight, reproduce a bug, copy the Diagnostics log, attach screenshots to the chat.

## Reference map

- `references/setup.md`: one-time setup (repo bootstrap, Apple API key, GitHub secrets, provisioning, first TestFlight build, cloud environment). Read it when the repo has no `project.yml`, or before the first TestFlight upload.
- `references/build-loop.md`: `tools/ci.sh` commands and exit codes, lanes and commit tags, macOS-minute budget, branches and pull requests from a cloud session.
- `references/debugging.md`: debugging workflows by symptom, device-only issues, crash logs, logging checklists for Bluetooth, HealthKit, location, audio and watch.
- `references/error-catalog.md`: error message, cause and fix tables for the session, CI, Swift 6 concurrency, signing, upload, watch packaging and runtime frameworks.
- `references/alternatives.md`: the research behind this setup and the other routes (Remote Control with xtool, Expo/EAS, Codemagic, Xcode Cloud, a rented or used Mac), with costs and when to switch.
- `scripts/bootstrap.sh`: scaffolds a repo from `assets/template` (XcodeGen project, Core package, iOS and watch app shells with Diagnostics, three workflows, `tools/ci.sh`, `CLAUDE.md`) and installs this skill into `.claude/skills/` so every future session in that repo has it.
