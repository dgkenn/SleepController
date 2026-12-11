# Debugging without a Mac

You have no debugger, no device console and no Xcode. You do have: compiler output from CI, Linux unit tests, simulator screenshots and logs from CI, the app's own Diagnostics log (persisted on the device), MetricKit crash and hang reports, and TestFlight crash logs through the App Store Connect API. Pick the cheapest channel that can answer the question.

Contents: Principles · 1 Compile errors · 2 Test failures · 3 UI problems · 4 Device-only behavior · 5 Crashes · 6 Watch-specific · 7 "Nothing changed" · 8 When stuck

## Principles
- **Reproduce in Core first.** If the bug is in logic (math, parsing, state transitions, scheduling), write a failing test in `Core/Tests`, fix it, and confirm with `tools/ci.sh core-test`. That's seconds and zero macOS minutes. Move logic into Core whenever a bug makes you wish it were testable.
- **Gather evidence before changing code.** One instrumented TestFlight build plus a Diagnostics log from the user usually beats three speculative fixes.
- **Change one thing per device round-trip.** A TestFlight cycle costs 20–40 minutes of wall time and the user's attention. Make each one count: ship the fix *and* the logging that will confirm it.
- **Tell the user exactly what to do and what to send back.** For example: "Update to build 43 in TestFlight. Open the app, connect the sensor, start a run, walk 2 minutes, stop. Then Settings → Diagnostics → Copy log, and paste it here."

## 1. Compile errors
1. `tools/ci.sh report`: the "Errors: build" section lists `path:line:col: error: …` with repo-relative paths.
2. Fix **all** of them before pushing. Errors cascade, so the first error in each file is usually the real one.
3. `error: no such module 'X'` or "missing package product": check `packages:` and the target's `dependencies:` in `project.yml`, and run `tools/ci.sh lint`.
4. Errors in generated files (`Info.plist`, `.entitlements`, `.xcodeproj`): the cause is in `project.yml`.
5. Swift 6 concurrency diagnostics have their own section in error-catalog.md.
6. If the summary only has log tails, `tools/ci.sh fetch-report` then search `apple/build.log` for `error:`.

## 2. Test failures
- Core tests fail on Linux: the report's "Core (Linux) errors" section, or run `tools/ci.sh core-test` locally for the full output.
- iOS unit tests (`[test]` lane) fail: the "Failing tests" section shows `FAILED Suite/testName` plus assertion messages, with a log-grep fallback below.
- Watch for platform differences: Core tests run on Linux (swift-corelibs-foundation). Date formatting, locale, `NSRegularExpression` edge cases and floating-point formatting can differ from Apple platforms. If a test passes on Linux but fails in the `[test]` lane (or the reverse), suspect Foundation differences and make the test locale- and timezone-explicit.

## 3. UI problems
- Commit with `[shots]` (or `[shots-watch]`), push, wait, then `tools/ci.sh fetch-report` and **look** at `.ci-report/ci/apple/shots/*.jpg` with the Read tool: light and dark, two moments after launch (about 4 s and 9 s).
- The app is launched with `--demo`. Make demo mode show representative sample data and skip permission prompts and network. A HealthKit or Bluetooth prompt over the screen makes the screenshot useless, and unsigned simulator builds can't use HealthKit anyway.
- To capture a specific screen, add a launch-argument route (e.g. `--screen=diagnostics`) that the app reads at startup, and put it in `SHOTS_ARGS` (env of the Screenshots step in `ios-ci.yml`) for that run. Dynamic Type: `-UIPreferredContentSizeCategoryName UICTContentSizeCategoryAccessibilityXL` in `SHOTS_ARGS`.
- `shots/simulator-log-tail.txt` has the app's unified log from the simulator run (uncaught exceptions, `Logger` output).
- Ask the user for a phone screenshot attached to the chat when the issue is device-specific (size classes, Dynamic Island, real data).

## 4. Device-only behavior (Bluetooth, HealthKit data, GPS, background, audio, watch workouts)
The simulator has no Bluetooth, no real Health data, and no real background or GPS behavior. So:
1. **Instrument.** Add `DiagnosticsLog.shared.record(category, message)` at every state transition on the suspect path (checklists below). The log persists across launches (`diagnostics.log` in Application Support), so events before a crash survive.
2. **Ship** with `tools/ci.sh testflight`. Tell the user the build number.
3. **Ask for a reproduction** with precise steps, then for **Diagnostics → Copy log** pasted into the chat. Share log → Save to Files and attaching works too.
4. **Read the log against the code path**: which transition was expected and didn't happen?

Logging checklists (keep messages short, `key=value`):
- **Bluetooth (CoreBluetooth / Polar SDK)**: central `state` changes (and `.unauthorized` reasons); scan start/stop with service UUID filter; each discovery (name, RSSI, identifier); connect attempt, success, failure and disconnect **with the error**; services and characteristics discovered; notify enabled; first sample received and then sample rate per minute; reconnect attempts; app background/foreground transitions while connected.
- **HealthKit**: `HKHealthStore.isHealthDataAvailable()`; authorization request result per type (note that HealthKit hides *read* denial, so a denied read just returns no samples; log sample counts); query start, anchor, sample count and date range; observer and background delivery callbacks; save results with errors.
- **Location**: authorization status and accuracy authorization; `allowsBackgroundLocationUpdates`; updates per minute, `horizontalAccuracy` distribution, pauses (`pausesLocationUpdatesAutomatically`), errors.
- **Audio coaching**: `AVAudioSession` category, options and activation result; route changes; interruptions (begin/end, `shouldResume`); speech start and finish; whether other audio was ducked.
- **Lifecycle**: `scenePhase` changes, background task begin/expiry, memory warnings, launch reason (`--demo`, notification, background relaunch).
- **Watch**: `HKWorkoutSession` state changes and errors; `HKLiveWorkoutBuilder` collected types and statistics callbacks; `WCSession` activation state, reachability, and each message and transfer sent and received.

## 5. Crashes on the device
Two complementary sources:
- **MetricKit** (built into the template as `CrashDiagnostics`): iOS delivers crash and hang diagnostics from earlier runs at a later launch. They land in the Diagnostics log as `[crash] {json}` and `[hang] {json}`. Ask the user to open the app again, then copy the log. The JSON has `callStackTree` frames with binary names and offsets, plus `exceptionType`, `signal` and `terminationReason`.
- **TestFlight crash feedback**: when the app crashes, TestFlight offers to send feedback. If the tester taps Share, `tools/ci.sh asc crashes` → `tools/ci.sh fetch-report asc/crashes` → read `.ci-report/asc/crashes/crashes/*.crash`. Builds uploaded by the testflight lane include symbols, so app frames are usually symbolicated.

Reading a crash:
| Signature | Usual cause |
|---|---|
| `EXC_BREAKPOINT` / `SIGTRAP` in your code | Swift runtime trap: force-unwrap of nil, array index out of range, `fatalError`, failed `precondition`, integer overflow. The top app frame is the line. |
| `Termination Reason: TCC …` / "attempted to access privacy-sensitive data without a usage description" | Missing Info.plist purpose string. Add it in `project.yml`; `tools/ci.sh lint` catches common ones. |
| `0x8badf00d` (watchdog) | Main thread blocked too long (sync I/O, a semaphore wait, heavy work in `body`, HealthKit or Bluetooth calls waiting on the main thread). |
| `EXC_RESOURCE` / jetsam / `per-process-limit` | Memory: unbounded arrays of samples, images, leaks from retain cycles in closures or delegates. |
| `Dispatch queue: com.apple.main-thread` + `_dispatch_assert_queue_fail` | Main-actor-isolated code called off the main thread (often a framework callback). Hop to `@MainActor` or mark the callback `nonisolated` and dispatch. |
| `NSInvalidArgumentException` / `NSInternalInconsistencyException` | An ObjC API misuse, e.g. setting `allowsBackgroundLocationUpdates = true` without the `location` background mode, or saving HealthKit types you didn't request. |

## 6. Watch-specific
- **Watch app missing on the watch**: check `report testflight` → IPA inspection shows `Watch/<App>Watch.app` with the right bundle ID (`<app>.watchkitapp`) and `WKCompanionAppBundleIdentifier`. Then the user checks the Watch app on the iPhone → Available Apps → Install, or turns on Automatic App Install.
- **HealthKit on the watch**: the watch app requests its own authorization; data sync between watch and phone is delayed and not instant. Log sample timestamps on both sides.
- **Workouts**: `HKWorkoutSession` needs `WKBackgroundModes: [workout-processing]` in the watch target's info in `project.yml`. Without it, the session ends when the wrist drops.
- **WatchConnectivity**: `sendMessage` needs the counterpart reachable (app in foreground); use `transferUserInfo` or `updateApplicationContext` for background delivery. Log activation state and reachability.

## 7. "Nothing changed" / "still broken"
1. Ask for the version and build from the app's Diagnostics screen.
2. Compare with `tools/ci.sh report testflight` (the build number) and `tools/ci.sh asc status` (processing state).
3. Common causes: TestFlight still processing (5–30 min); automatic updates off in TestFlight; the watch app not yet updated; the fix landed on a branch that wasn't shipped.

## 8. When stuck
After three failed attempts on the same problem:
- Stop changing code. Write down what you know, what you've ruled out, and the next experiment that would discriminate between hypotheses.
- Check Apple's documentation for the API (WebFetch developer.apple.com) and the framework's known limits, especially background execution, HealthKit privacy and Bluetooth state restoration.
- Shrink the problem: a minimal reproduction screen behind a launch argument, or a Core test.
- Tell the user plainly what's going on and what you'll try next. If the fastest path is a Mac (Instruments, a live debugger, simulator UI testing at scale), say so and point to alternatives.md.
