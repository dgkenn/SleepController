# The build loop in detail

Contents: tools/ci.sh · Lanes and commit tags · Reading reports · Waiting · macOS minute budget · Branches and pull requests · When CI doesn't trigger · Working locally instead of in the cloud

## tools/ci.sh

| Command | What it does | Exit codes |
|---|---|---|
| `lint` | YAML parses; purpose strings exist for frameworks the code uses; no generated files tracked; watch bundle ID prefix | 0 ok · 1 problems listed |
| `core-test` | `swift test` for `Core/` locally (toolchain, else Docker `swift:6.2`, else skips and relies on CI) | swift's exit code |
| `status` | Workflow runs for HEAD (skipped runs hidden) | 3 none yet |
| `wait [sec]` | Polls until HEAD's runs finish (default 540 s) | 0 green · 1 red · 2 still running · 3 nothing ran after 2 min |
| `report [lane]` | Prints `summary.md` from the `ci-reports` branch. Lanes: `ci` (this branch), `testflight`, `asc/status`, `asc/crashes`, `asc/feedback`, `asc/provision` | 3 no report |
| `fetch-report [lane]` | Extracts the whole report folder to `.ci-report/<lane>/` and lists files | 3 no report |
| `annotations` | Compiler errors attached to HEAD's failed ios-ci jobs. Use it when the report job itself failed | |
| `testflight` | Starts the TestFlight lane for HEAD | |
| `asc <cmd>` | Starts an App Store Connect lane: `status`, `crashes`, `feedback`, `provision` | |

Triggering: `testflight` and `asc` first try `workflow_dispatch` through `gh api`. If the session's GitHub token isn't allowed to dispatch, they push an empty marker commit (`[testflight]`, `[asc:crashes]`) that the workflow recognizes. Marker commits are harmless; squash them when merging if you like.

## Lanes and commit tags

The `ios-ci` workflow runs on every push that touches Swift, `project.yml`, `App/`, `Watch/`, `Core/` or the CI scripts.

| Tag in head commit message | Adds | Typical extra macOS time |
|---|---|---|
| (none) | Linux Core tests + macOS build of the iPhone app with the embedded watch app (simulator, unsigned) | build: 4–8 min |
| `[test]` | iOS unit tests on a simulator | +3–5 min |
| `[shots]` | Simulator screenshots, light and dark, app launched with `--demo` | +3–4 min |
| `[shots-watch]` | `[shots]` plus a watch simulator screenshot | +2 min |
| `[skip mac]` | Linux Core tests only (no macOS minutes) | 0 |

`testflight` (signed archive and upload) takes about 10–20 min of macOS time. `asc` runs on Linux and costs almost nothing.

Only the **head** commit's message counts. When pushing several commits at once, put the tag on the last one.

## Reading reports

- `summary.md` starts with `RESULT: PASS|FAIL`, the commit, the per-job results, then sections: Core errors, build errors (file:line, relative paths), failing tests, IPA inspection, first warnings, a screenshot list, and the Xcode version. Log tails appear only when no error lines could be extracted.
- If the report's commit isn't HEAD, `report` says so. CI is probably still running or was cancelled by a newer push (concurrency cancels older runs on the same branch).
- `fetch-report` gives you the files. View screenshots with the Read tool. They're JPEGs downscaled to 1400 px, cheap to look at, and you should actually look before claiming a UI change worked. Full logs are `apple/build.log`, `apple/test.log`, `testflight/archive.log`, `testflight/signing.log` and `testflight/upload.log`.
- The report branch holds only the latest report per lane plus a 50-line `history.md`. It's one orphan commit that's replaced each time, so it never bloats the repo. `git fetch origin ci-reports` is all you need.

## Waiting

- The Bash tool's foreground limit is 2 min by default and up to 10. `wait` defaults to 540 s and returns `2` if CI is still running. Call it again.
- For TestFlight (10–20 min), run `tools/ci.sh wait 1700` in the background and check back, or poll with short waits while doing other work.
- Don't spin on `wait` without reading the report when it returns 1. The report explains the failure; re-running won't.

## macOS minute budget

GitHub-hosted macOS runners are the scarce resource:
- **Public repos**: standard runners (including `macos-26`) are free.
- **Private repos on GitHub Free**: the monthly included Actions allowance is consumed roughly 10× faster by macOS than Linux. Expect on the order of 200 macOS minutes a month: roughly 25–40 plain builds, or 10 TestFlight uploads plus 15 builds. Check usage at github.com → Settings → Billing.

Spend it well:
1. Put logic in `Core` and iterate with `tools/ci.sh core-test` (free, seconds) before touching the macOS lane.
2. Batch related fixes into one push. Fix every error in a report before pushing again.
3. Use `[skip mac]` for Core-only or docs-only commits.
4. Use `[test]` and `[shots]` only when they answer a question you have.
5. When minutes run out, CI jobs fail to start with a billing or spending-limit message. Options: wait for the monthly reset, make the repo public, add a spending limit, or move macOS builds to Codemagic's free 500 M2 minutes (see alternatives.md).

## Branches and pull requests from a cloud session

- Cloud sessions work on their own branch (usually `claude/…`). Push it; CI runs on every branch except `ci-reports` and `signing`.
- `gh pr create`, `gh pr view` and `gh issue` fail because the proxy blocks GraphQL. Use the session's built-in GitHub tools to open or update pull requests, or `gh api repos/{owner}/{repo}/pulls -f title=… -f head=… -f base=main`.
- TestFlight can ship from any branch. Ship from `main` only if the user wants a release discipline.
- Never push to `ci-reports` or `signing` by hand. The workflows own them.

## When CI doesn't trigger

`wait` returns 3, or `status` shows nothing:
1. Is HEAD pushed? (`git status -sb`)
2. Did the commit touch watched paths? Docs-only commits don't trigger `ios-ci` by design.
3. Is Actions enabled for the repo (Settings → Actions)? Were the workflow files actually pushed? (`git ls-files .github`)
4. Was the push of `.github/workflows` rejected earlier? See the error catalog.
5. Out of minutes or a spending limit? `status` may show runs that completed instantly with `failure`. Their annotations or the run page say why.

## Working locally instead of in the cloud

If you're running on the user's Windows PC (Remote Control, `CLAUDE_CODE_REMOTE` not `true`):
- `gh` is authenticated with the user's own token, so `gh run view --log-failed` and `gh run download` work too. `tools/ci.sh` still works the same.
- Git Bash runs `tools/ci.sh`. Docker Desktop, if installed, makes `core-test` work.
- With an iPhone plugged in over USB and xtool set up in WSL, you can also install debug builds directly. See alternatives.md. This is optional; TestFlight remains the path that works from anywhere.
