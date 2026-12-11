# The research behind this setup, and the other routes

Researched December 2026. Prices, quotas and tool versions change, so re-check before quoting numbers to the user.

## The hard constraints
- Writing Swift works anywhere. **Compiling and signing** need Apple's SDK on macOS, and since **April 28, 2026** App Store Connect only accepts uploads built with **Xcode 26 or later**.
- The **iOS Simulator runs only on macOS**. Exceptions: CI runners, and Expo's cloud EAS Simulator, which is in limited preview.
- A **free Apple account** can only do development signing through Xcode on a Mac: 7-day installs, 3 apps per device, 10 App IDs per 7 days. HealthKit and Background Modes are allowed on free accounts. **Cloud signing, TestFlight and the App Store need the paid program** ($99/yr).
- **watchOS** has no Windows- or Linux-native path. Watch apps are built on a Mac (CI counts) and delivered through TestFlight or Xcode.

## Routes compared

| Route | What runs where | Cost | Good for | Limits |
|---|---|---|---|---|
| **This skill**: native Swift + XcodeGen + GitHub Actions macOS + TestFlight, driven from Claude Code cloud sessions | Code and Core tests in the cloud VM; Apple builds on `macos-26` runners; install via TestFlight | $99/yr Apple; Actions free for public repos; private repos ~200 macOS min/mo on Free | Full native: SwiftUI, HealthKit, CoreBluetooth, watchOS; works from a phone | Minutes-per-iteration loop; no live debugger; device testing through TestFlight |
| **Remote Control to a Windows PC + xtool** | Claude Code on the PC; xtool (WSL) builds Swift packages into iOS apps and installs over USB | Free (paid account → 1-year installs) | Fast iPhone loop when the phone is plugged into the PC | SwiftPM projects only; no watchOS; no storyboards; asset catalogs and app extensions limited; no simulator or debugger; no App Store upload; USB into WSL needs usbipd-win; setup needs Xcode.xip once |
| **Expo / React Native + EAS** (Expo connector in the Claude app) | JS/TS anywhere; EAS builds on Expo's Macs; Expo MCP lets Claude start builds, submit to TestFlight, read crashes | EAS Free: 15 iOS builds/mo (low-priority queue, 45-min timeout); Starter $19/mo | Cross-platform (Android too); the most "phone-native" agent tooling | Watch apps and custom native code (Polar SDK) are Swift compiled only in the cloud; `expo-apple-targets` (watch targets) is experimental |
| **Codemagic** instead of GitHub Actions | Same native project; codemagic.yaml builds on M2 Macs | 500 free M2 min/mo (personal), then about $0.095/min | More free macOS minutes than private-repo Actions | Reading logs from a cloud session needs its API host allowed or a network secret (`x-auth-token` header on `api.codemagic.io`) |
| **Xcode Cloud** | Apple's CI | 25 compute hours/mo included with the paid program | Cheap, deeply integrated | The first workflow must be created in Xcode on a Mac |
| **Rented cloud Mac** (Scaleway M4 from about €0.22/h, AWS mac-m4 about $1.23/h; both have a 24 h minimum) or **used Mac mini** (M1 around $450–500 refurbished) | Claude Code runs on the Mac (SSH or Remote Control); XcodeBuildMCP gives simulator build, run, test, screenshots and taps | As listed | Highest fidelity: simulator UI automation, Instruments, debugger, free-account device installs | Money; the rented option is awkward to keep running |
| **EAS Simulator** (Expo, preview) | Cloud iOS Simulator streamed to a browser; agent mode lets Claude tap and take screenshots | Waitlist | Interactive UI checks without a Mac | Preview access only |
| **OpenFruit** (experimental) | Builds unmodified Xcode projects into signed iOS apps on Windows | Free | Watch list | The author calls it experimental |

## When to switch
- **Android matters too**, or the user wants to drive builds from the Claude app chat without Code sessions: Expo/EAS with the Expo connector.
- **macOS minutes keep running out** on a private repo: make the repo public, or move the macOS jobs to Codemagic (keep `tools/ci.sh` and the report branch by having codemagic.yaml run the same scripts and push the same reports).
- **The UI needs many quick iterations** (animations, gestures): a Mac (rented or used) with XcodeBuildMCP, or EAS Simulator if available. Screenshot rounds through CI are slow for this.
- **Deep performance or memory work**: Instruments needs a Mac.
- **The user is at their PC with the phone plugged in** and wants a sub-minute iPhone loop: xtool through Remote Control (iPhone app only).

## Codemagic sketch (if you migrate the macOS jobs)
```yaml
workflows:
  ios-ci:
    instance_type: mac_mini_m2
    triggering: { events: [push], branch_patterns: [{ pattern: '*', include: true }] }
    environment: { xcode: latest }
    scripts:
      - brew install xcodegen && xcodegen generate
      - SCHEME=<App> bash .github/scripts/xc.sh build
      # publish: give the workflow a GitHub token with contents:write, then run publish-report.sh
```
Codemagic has built-in App Store Connect signing (`environment.ios_signing`) and publishing (`publishing.app_store_connect`), which replace `testflight.sh` there.

## Sources (December 2026)
- xtool: github.com/xtool-org/xtool (v1.24.0, Oct 2026; 2.0 beta adds hot reload and Xcode project builds); Swift Forums launch thread (limitations)
- Expo: docs.expo.dev/agents/claude, docs.expo.dev/eas/ai/mcp, expo.dev/pricing, expo.dev/blog/apple-developer-program-explained-free-vs-paid, expo.dev/blog/build-ios-apps-on-windows-with-cloud-simulators
- Apple: developer.apple.com/support/compare-memberships, developer.apple.com/xcode-cloud, App Store Connect API "Beta feedback crash submissions"
- GitHub: macOS 26 runners GA (Feb 2026); docs.github.com Actions billing
- Codemagic: docs.codemagic.io/billing/pricing; codemagic-cli-tools 0.73
- Claude Code: code.claude.com/docs (cloud environments, Remote Control, Windows setup)
- XcodeGen: github.com/yonaskolb/XcodeGen (watchOS app embedding into `Watch/`)
