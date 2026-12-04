# iOS / watchOS development with Claude Code — research and how this repo applies it

Research supplied by the owner (2026-12-04), kept verbatim in substance, followed by how each
point is applied here. The one big difference from the research: **there is no Mac**. Builds
run on GitHub's macOS runners (free for a public repo) and the app is signed and installed
from the always-on Windows box with Sideloadly using a free Apple ID. Everything below is
adapted to that.

## The research

**Short version:** run Claude Code in a terminal beside Xcode, give it build/simulator tools via
MCP, and keep signing/project settings in your own hands. You need a Mac for all of this.

**The stack**
- **Claude Code CLI + an Xcode MCP server.** Claude Code has no native Xcode plugin; it runs as a
  CLI in Terminal alongside Xcode.
- **XcodeBuildMCP (Sentry-maintained)** invokes xcodebuild directly, so builds, tests and
  simulator operations run without opening Xcode:
  `claude mcp add XcodeBuildMCP -- npx -y xcodebuildmcp@latest mcp`. Claude can launch the
  simulator, screenshot it, read the accessibility tree and send taps to verify its own UI work.
- **Apple's bridge (`xcrun mcpbridge`)** needs a running Xcode: 20 tools on Xcode 26.3, 54 on
  Xcode 27.2, including documentation search and SwiftUI preview rendering. One practitioner
  runs both servers (self-reported, unverified).
- **Xcode's built-in agent** (Claude Agent SDK, Xcode 26.3) runs inline edits without hooks or
  CLAUDE.md loading: use it for quick edits, the CLI for real work.
- **Skills.** Xcode 27 bundles seven Apple agent skills (including swiftui-specialist),
  exportable with `xcrun agent skills export`. Axiom is a community set of ~290 skills (Swift 6
  concurrency, SwiftUI, performance, accessibility); it does not mention HealthKit.

**Tips that matter most**
- **CLAUDE.md:** per-file purpose annotations in the file tree are the highest-leverage content;
  negative rules ("never edit .pbxproj") work better than soft preferences. Pin the minimum iOS
  version, since models suggest stale patterns (Core Data where SwiftData fits).
- **Protect the project file:** a PreToolUse hook that blocks writes to .pbxproj/.xcodeproj is
  the most important safeguard. Or use XcodeGen to generate the project from a spec.
- **Auto-format:** a PostToolUse hook on Write/Edit runs swiftformat after each .swift change.
- **Plan first:** plan mode (Shift+Tab), refine, then auto-accept and let Claude execute.
- **Make it verify:** ask for whole features ("add X, build, fix until green"), review every
  diff, have it screenshot the simulator; check dark mode and large text sizes yourself.
- **Division of labour:** Claude does Swift, builds and tests; you do signing, capabilities,
  entitlements, archiving and App Store Connect. Agents are weak at hand-editing .pbxproj, code
  signing and visual debugging.

**Free account**
- Personal Team: 10 App IDs, 3 test devices per platform, 7-day expiry; at most 3 apps on a
  device; rebuild after the profile expires.
- HealthKit, Background Modes and App Groups work on free. Push notifications, iCloud, in-app
  purchase and Sign in with Apple are blocked.
- A daily-use watch app makes the weekly re-sign the main pain; free accounts can have trouble
  launching watch apps the first time — test early. The $99 program unlocks TestFlight/App
  Store and removes the 7-day expiry.

## How it is applied here (no Mac)

| Practice | Here |
|---|---|
| Xcode + XcodeBuildMCP + mcpbridge | Not available without a Mac. **GitHub Actions `macos` runners** build every push under `ios/` (`.github/workflows/ios.yml`); compile errors are turned into check-run annotations Claude reads back through the GitHub API, so "build, fix until green" still works. If a Mac ever appears, add XcodeBuildMCP exactly as above. |
| Never hand-edit .pbxproj | **XcodeGen**: the project is generated from `ios/project.yml` in CI; no `.xcodeproj` is committed. A PreToolUse hook (`.claude/hooks/guard_xcodeproj.py`) also blocks any write to `.pbxproj`/`.xcodeproj`. |
| swiftformat after edits | PostToolUse hook `.claude/hooks/swiftformat.py`: runs `swiftformat` on the edited file when it is installed (it is a no-op on the Linux/Windows sessions); CI runs `swiftformat --lint` as a warning. |
| CLAUDE.md with per-file purpose + negative rules + pinned versions | `ios/CLAUDE.md`. Minimum **iOS 17.0**, **watchOS 10.0**; SwiftUI + Observation (`@Observable`), async/await, no Core Data (SwiftData only if persistence is ever needed — today the box is the store). |
| Plan first | Each feature is planned in the conversation/plan mode before code; the task list tracks it. |
| Simulator screenshots / visual checks | Not possible without a Mac. The CI build runs the unit tests on an iOS simulator; the owner checks dark mode and Dynamic Type on the phone. |
| Signing, capabilities, entitlements by the owner | Entitlements are declared in `project.yml`; **signing is done by the owner** in Sideloadly with their Apple ID (Claude never signs in or handles credentials). |
| Free-account limits | HealthKit + Background Modes + App Groups only. **No APNs**: alarms are *local* notifications scheduled from the box's armed wake, with Snooze / I'm awake action buttons; the box's web push / ntfy keep working alongside. The 7-day expiry is handled by Sideloadly's automatic refresh on the always-on box. Watch app installation via sideloading is the riskiest part — tested first. |
