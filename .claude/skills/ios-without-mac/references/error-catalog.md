# Error catalog: message → cause → fix

Search this file for a distinctive fragment of the error. Sections: 1 Session and GitHub · 2 CI and xcodebuild · 3 Swift 6 concurrency · 4 Signing and provisioning · 5 Upload and TestFlight · 6 Watch packaging · 7 Runtime: HealthKit, Bluetooth, location, audio · 8 Simulator and screenshots

## 1. Session and GitHub (cloud sessions)

| Message / symptom | Cause | Fix |
|---|---|---|
| `refusing to allow an OAuth App (or GitHub App) to create or update workflow .github/workflows/… without workflow(s) scope/permission` | The session's GitHub credential can't write workflow files. | Retry once; newer setups allow it. Otherwise push everything except `.github/workflows/` and get the three workflow files in another way: (a) a Remote Control session on the user's PC, where git uses their own credentials; (b) the user runs `/web-setup` in a terminal so cloud sessions use their `gh` token (which must have the `workflow` scope); (c) the user creates each file on github.com (Add file → Create new file, path `.github/workflows/ios-ci.yml`) while you give them the content in a chat code block. |
| `git push` → `403` / "Resource not accessible by integration" | The Claude GitHub App isn't installed on this repo (only OAuth-authorized), or has read-only access. | The user reconnects GitHub for the repo at claude.ai/code (install the app on the repository). |
| `GitHub GraphQL is not available from Claude Code sessions` (from `gh pr …`, `gh issue …`) | The proxy blocks GraphQL. | Use `gh api repos/{owner}/{repo}/…` (REST) or the built-in GitHub tools. `tools/ci.sh` already avoids GraphQL. |
| `GitHub access to … is not enabled for this session` | The repo isn't attached to the session. | Start the session with that repo, or add it to the session. |
| `[agent-proxy] … connect_rejected, HTTP 403 (this session's network settings don't allow this host)` | The host isn't on the environment's allowlist. | Don't route around it. Use the repo-based reports. If a host is truly needed (e.g. `download.swift.org`), the user adds it under the environment's Network access → Allowed domains, or uses Full. |
| `gh run view --log` / `gh run download` fails or hangs | Logs and artifacts redirect to blob storage hosts that aren't allowlisted. | Use `tools/ci.sh report` / `fetch-report` (git) or `annotations` (REST). |
| `wait` exits 3 | No workflow run for HEAD. | See "When CI doesn't trigger" in build-loop.md. |
| `docker: Cannot connect to the Docker daemon` | dockerd isn't running in the VM. | `tools/ci.sh core-test` starts it when root. Otherwise rely on the CI core job. |

## 2. CI and xcodebuild

| Message | Cause | Fix |
|---|---|---|
| `xcodegen: command not found` / spec errors like `Decoding failed at "…"` | XcodeGen install or a YAML structure error. | `tools/ci.sh lint`. Fix indentation; see XcodeGen ProjectSpec for the key. XcodeGen warns about unknown keys; read them in `build.log`. |
| `xcodebuild: error: The project … does not contain a scheme named …` | Target renamed but `SCHEME` env in the workflows not updated, or the target lacks `scheme:`. | Keep the `SCHEME:` value in `ios-ci.yml` and `testflight.yml` equal to the iOS target name; the target needs `scheme:` in `project.yml`. |
| `Unable to find a destination matching the provided destination specifier` | Simulator runtime or device not on the runner image. | `xc.sh` picks the newest available simulator; for builds it uses `generic/platform=iOS Simulator`. If you hard-coded a device name, remove it. |
| `Could not resolve package dependencies` / `failed to clone` | Network hiccup, bad version pin, or stale cache. | Re-run. Check the `from:` version exists. Bump the cache key by touching `project.yml`. |
| `Multiple commands produce …/Info.plist` | A plist is both generated and included as a resource. | Don't put `Info.plist` inside a `sources` path that's copied as a resource; keep `info.path` outside resource folders or exclude it. |
| `Cycle in dependencies between targets` | The watch target depends on the iOS target, or Core depends on app code. | Only iOS → Watch and both → Core. |
| `No such module 'Core'` | Target lacks `- package: Core`, or the package name differs. | Add the dependency in `project.yml`. |
| `Missing required module …` while compiling tests | Test target missing a dependency, or `@testable import` of a module built without testability (Release). | Tests run in Debug (the lanes do). Add dependencies to the test target. |
| `warning: The iOS Simulator deployment target 'IPHONEOS_DEPLOYMENT_TARGET' is set to …` | A package declares an old minimum. | Harmless; ignore unless it's an error. |
| Job ends with "The job was not started because your account is locked due to a billing issue" or a spending-limit message | Out of Actions minutes / budget. | See the macOS minute budget in build-loop.md. |

## 3. Swift 6 concurrency (the template uses Swift 6 mode with MainActor-by-default app targets)

| Message | Fix |
|---|---|
| `Main actor-isolated property/method '…' can not be referenced from a nonisolated context` | Call it from `@MainActor` code (`await MainActor.run { … }` or a `@MainActor` closure/Task), or mark the member `nonisolated` if it touches no main-actor state. |
| `Sending '…' risks causing data races` / `Passing closure as a 'sending' parameter risks causing data races` | Don't capture non-Sendable mutable state in a `Task`/escaping closure. Copy values into `let`s, make the type `Sendable` (value type or immutable final class), or keep the work on one actor. |
| `Capture of '…' with non-Sendable type '…' in a '@Sendable' closure` | Same as above. For framework delegates (CoreBluetooth, CLLocationManager, HealthKit queries), handle the callback `nonisolated`, extract plain values, then hop: `Task { @MainActor in model.update(value) }`. |
| `Static property 'shared' is not concurrency-safe because non-'Sendable' type …` | Make the type `Sendable` (actor, or `final class` with a lock marked `@unchecked Sendable`), or isolate it: `@MainActor static let shared`. |
| `Main actor-isolated conformance of '…' to '…' cannot be used in nonisolated context` / delegate protocol conformance errors | Delegate callbacks (`CBCentralManagerDelegate`, `CLLocationManagerDelegate`, `MXMetricManagerSubscriber`, `WCSessionDelegate`) come from other threads. Put the delegate in a `nonisolated final class … @unchecked Sendable` (like `CrashDiagnostics`), or mark each delegate method `nonisolated` and forward to the main actor. |
| `Call to main actor-isolated initializer in a synchronous nonisolated context` | Construct the object on the main actor, or make the init `nonisolated`. |

Don't silence these with `@preconcurrency import` or `nonisolated(unsafe)` unless you can explain why it's safe in a comment.

## 4. Signing and provisioning (testflight lane, `testflight/signing.log`)

| Message | Cause | Fix |
|---|---|---|
| `no 'signing' branch` | Provision never ran. | `tools/ci.sh asc provision`. |
| `could not decrypt the signing key` | `SIGNING_PASSPHRASE` secret changed or is missing. | Restore the original passphrase. If it's lost: delete the `signing` branch, revoke the Apple Distribution certificate made by CI (developer.apple.com → Certificates), run provision again. |
| `401` / `NOT_AUTHORIZED` / "Authentication credentials are missing or invalid" | Wrong `ASC_KEY_ID`, `ASC_ISSUER_ID`, or malformed `ASC_PRIVATE_KEY`. | Re-paste the secrets. The private key must include the BEGIN/END lines. The key must not be revoked. |
| `403` / `FORBIDDEN_ERROR` / "does not have sufficient permissions" | API key role too low. | Create a key with the **Admin** role. |
| "There is a problem with the request entity – You already have a current Distribution certificate or a pending certificate request" / certificate limit | Too many distribution certificates (often from earlier experiments). | The user revokes unused Apple Distribution certificates at developer.apple.com → Certificates, then re-run. Keep `SIGNING_PASSPHRASE` and the `signing` branch stable so CI reuses one certificate. |
| `No profiles for '<bundle id>' were found` / `requires a provisioning profile` | Bundle ID not registered, or profiles weren't applied. | `asc provision`. Make sure `PRODUCT_BUNDLE_IDENTIFIER` in `project.yml` matches `BUNDLE_ID` in the workflows exactly. |
| `Provisioning profile "…" doesn't include the com.apple.developer.healthkit entitlement` (or any capability) | Capability not enabled on the App ID, or a profile created before it was enabled. | Add the capability to `CAPABILITIES` in `asc.yml`, run `asc provision`, then re-run TestFlight (new profiles are created when the old ones become invalid). If it persists, the user deletes the stale profile at developer.apple.com → Profiles. |
| `Provisioning profile … doesn't match the entitlements file's value for the … entitlement` | The entitlement value in `project.yml` differs from what the App ID allows (e.g. `healthkit.access` values, app group names). | Align `project.yml` with the enabled capability configuration. |
| Watch target: `No profile for team … matching '<bundle>.watchkitapp'` | Watch bundle ID not registered. | `WATCH_BUNDLE_ID` in `asc.yml` set → `asc provision`. |

## 5. Upload and TestFlight (`testflight/upload.log`)

| Message | Cause | Fix |
|---|---|---|
| `ITMS-90683: Missing purpose string in Info.plist` | The code (or a linked SDK) references a protected API without its `NS…UsageDescription`. | Add the key to the right target's `info.properties` in `project.yml`, with a sentence a user would understand. |
| `ITMS-90717: Invalid large app icon … can't be transparent or contain an alpha channel` | The 1024 px icon has alpha. | Replace `icon-1024.png` with an RGB PNG (no alpha). |
| Missing app icon errors | No `AppIcon` in the target's asset catalog, or `ASSETCATALOG_COMPILER_APPICON_NAME` mismatch. | Keep `Assets.xcassets/AppIcon.appiconset` in each target's resources (iOS and watch). |
| `ITMS-90189: Redundant Binary Upload` / "bundle version … has already been used" | Build number reused. | The lane uses the testflight workflow's run number. If higher numbers were uploaded some other way, add a first step in the upload job: `echo "BUILD_NUMBER=$((GITHUB_RUN_NUMBER + 100))" >> "$GITHUB_ENV"`. |
| `ITMS-90062: The value for key CFBundleShortVersionString … must contain a higher version than that of the previously approved version` | A version was already approved on the App Store. | Bump `MARKETING_VERSION` in `project.yml`. |
| "No suitable application records were found" / app not found | No App Store Connect app record for this bundle ID. | The user creates it (setup.md step 8). |
| "Invalid Bundle. The bundle … does not support the minimum OS Version specified" / Xcode version too old | SDK or Xcode requirements changed. | Apple has required Xcode 26+ for uploads since April 28, 2026; `macos-26` runners provide it. Bump deployment targets only if required. |
| Build uploads but never appears in TestFlight | Still processing, or processing failed (an email to the Account Holder explains). Export compliance is missing if `ITSAppUsesNonExemptEncryption` was removed. | `tools/ci.sh asc status`. Keep `ITSAppUsesNonExemptEncryption: false` (if true, answer the compliance questions in App Store Connect). |
| Tester sees "This beta isn't accepting any new testers" / no Install button | Not added to an internal group, or the build isn't assigned to the group. | App Store Connect → TestFlight → Internal Testing group → enable automatic distribution or add the build. |

## 6. Watch packaging

| Message | Fix |
|---|---|
| `WatchKit App's bundle identifier … must be prefixed with the companion app's bundle identifier` | `<app id>.watchkitapp` in `project.yml`; lint checks it. |
| `A value for the key "WKApplication", or "WKWatchKitApp" if your project has a WatchKit App Extension target, is required` | Keep `WKApplication: true` in the watch target's info (single-target watch app). |
| `CFBundleVersion of the watch app does not match the parent app` / version mismatch warnings | Both targets inherit `MARKETING_VERSION`/`CURRENT_PROJECT_VERSION` from project settings; don't override them per target. |
| IPA inspection: "no Watch/ folder inside the app bundle" | The iOS target's `dependencies` must include `- target: <App>Watch` (XcodeGen embeds watchOS apps into `$(CONTENTS_FOLDER_PATH)/Watch`). |
| "Watch-Only Application Stubs are not available when building for watchOS Simulator" | Leftover dual-target or watch-only stub configuration; use one `type: application` + `platform: watchOS` target. |

## 7. Runtime: HealthKit, Bluetooth, location, audio

| Symptom | Cause | Fix |
|---|---|---|
| Crash on first HealthKit/Bluetooth/location access | Missing purpose string. | Add the key (section 5, ITMS-90683). |
| HealthKit queries return no samples, no error | Read access denied (HealthKit hides read denial), wrong type, or the date range has no data on this device (watch data syncs late). | Log counts and ranges. Ask the user to check Settings → Health → Data Access & Devices → the app. |
| `Missing com.apple.developer.healthkit entitlement` | Entitlement not in the signed app (check IPA inspection) or a simulator build without signing (screenshots lane). | Enable HealthKit via provision and keep the entitlements in `project.yml`. Skip HealthKit in `--demo`. |
| HealthKit background delivery never fires | Missing `com.apple.developer.healthkit.background-delivery` entitlement, or `enableBackgroundDelivery` not called after each launch. | Add the entitlement (uncomment in `project.yml`), call it at launch, and complete the observer's `completionHandler`. |
| Bluetooth scan finds nothing | Scanning before `.poweredOn`, permission denied, or in the background without a service UUID filter. | Wait for `centralManagerDidUpdateState == .poweredOn`; in the background, scan only with explicit service UUIDs (Heart Rate `180D`) and add `bluetooth-central` to `UIBackgroundModes`. |
| Sensor disconnects when the screen locks | No background mode, or the app was suspended. | `UIBackgroundModes: [bluetooth-central]`; consider state restoration (`CBCentralManagerOptionRestoreIdentifierKey`). |
| Crash: `Invalid parameter not satisfying: !stayUp || CLClientIsBackgroundable(...)` | `allowsBackgroundLocationUpdates = true` without the `location` background mode. | Add `location` to `UIBackgroundModes`. |
| GPS stops after some minutes in the background | `pausesLocationUpdatesAutomatically` is true, or there's no Always/background session. | Set it to false for workouts; use `CLBackgroundActivitySession` (iOS 17+) or the background mode. |
| Spoken cues are silent with the screen locked, or stop music | Audio session not configured. | Use `.playback` category with `.duckOthers` (or `.mixWithOthers`) and `.interruptSpokenAudioAndMixWithOthers` for speech, `UIBackgroundModes: [audio]`, activate before speaking and deactivate with `.notifyOthersOnDeactivation`. |

## 8. Simulator and screenshots

| Symptom | Fix |
|---|---|
| Screenshots show a permission alert | `--demo` must skip permission requests. |
| Screenshots blank or show the home screen | The app crashed at launch. Read `shots/simulator-log-tail.txt`; usually a missing resource, or code that assumes HealthKit or Bluetooth exists. |
| Watch screenshot skipped | No watch simulator on the runner image, or the watch app didn't build for the simulator; see `shots/notes.txt`. |
