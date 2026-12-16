# SleepCtl for iPhone + Apple Watch (read this first)

Native client for the SleepController box. The box (Windows PC, `dashboard/api`) stays the
brain and the store; the app is a remote control, an alarm with real buttons, a Health uploader,
a widget and a Watch app. Research and rationale: `docs/ios/BEST_PRACTICES.md`. Install:
`docs/ios/INSTALL.md`.

## Hard rules (negative rules work best — follow them exactly)

- **Never create or edit `.pbxproj` / `.xcodeproj`.** The project is generated from
  `ios/project.yml` by XcodeGen (in CI). A hook blocks it anyway. Add files by putting them in
  the right folder; change targets/settings/entitlements/Info.plist keys in `project.yml`.
- **Never commit `Info.plist` or `.entitlements` files** — XcodeGen writes them from
  `project.yml` (git-ignored).
- **`project.yml` holds only capabilities a free Apple ID can sign** (the Sideloadly IPA must keep
  working): HealthKit (+ background delivery), Background Modes, App Groups. Paid-only ones go in
  `scripts/testflight.sh`, added to the generated entitlements at signing: today Push
  (`aps-environment`), Time Sensitive and HomeKit. Never add iCloud, In-App Purchase, Sign in with Apple,
  Associated Domains or Critical Alerts. Code that uses a paid-only capability must degrade
  quietly without it (e.g. `RemotePush`: a sideloaded build just fails to register).
- **Never put secrets, tokens, the owner's Apple ID, emails, IPs other than the documented
  default, or the funnel hostname in code.** The repo is PUBLIC. Users type addresses and
  sign in at runtime; the token lives in the Keychain/App Group.
- **No Core Data, no Combine for new code, no UIKit views** except where SwiftUI has no
  equivalent (WKWebView). Use SwiftUI + Observation (`@Observable`) + async/await.
- **No third-party packages** (no SPM deps): every dependency is one more thing that can break
  the unsigned CI build.
- **Never change `dashboard/` API behaviour from here** without the API tests
  (`pytest dashboard/api/tests`); the web app and the box depend on it.
- Pinned: **iOS 17.0**, **watchOS 10.0**, Swift 5 language mode, iPhone only (no iPad).
  Owner's Watch: Apple Watch Ultra (1st gen), watchOS 26.

## Build / verify (there is no Mac)

- Push to the deploy branch with changes under `ios/` → GitHub Actions `iOS app` workflow
  (`.github/workflows/ios.yml`) runs `ios/scripts/ci_build.sh build` and `... test` on
  `macos-15`.
- Read the result without a Mac: `curl -s https://api.github.com/repos/dgkenn/SleepController/commits/<sha>/check-runs`
  then `.../check-runs/<id>/annotations` — compile errors arrive as annotations (12 per
  annotation, `%0A`-separated). Fix until both jobs are green.
- The artifact `SleepCtl-ipa` is what the owner installs with Sideloadly.
- "The job was not acquired by Runner" = GitHub's macOS runners were out of capacity: retry by
  pushing an ios/ change (an empty commit does not pass the `paths: ios/**` filter).
- UI lanes (`[ui]`): permission sheets (notifications, Health, microphone) cover the app and swallow
  every tap in the simulator — never request permissions automatically when `Store.testBox` is set.
  The Watch lane's request failures were measured on the pre-2026-12-15 Watch app too (baseline).
- **TestFlight (paid Apple Developer Program, since 2026-12-11):** a commit with `[testflight]`
  in its message runs `.github/workflows/ios-testflight.yml` → `ios/scripts/testflight.sh`:
  Apple-managed cloud signing with the App Store Connect API key (GitHub Secrets only), archive,
  upload. Setup and the owner's steps: `docs/ios/TESTFLIGHT.md`. Skill:
  `.claude/skills/ios-without-mac` (read its PUBLIC-repo overrides first).
- **Never** store a signing certificate, key or profile in the repo or on a branch (encrypted or
  not), and never publish TestFlight crash logs or feedback here: the repo is PUBLIC.
- Every push to the deploy branch also restarts the box's services: don't push while a night
  session is running (check `/tonight` state first; see the root CLAUDE.md).

## The Watch follows the day

`Shared/DayContext.swift` decides the phase from the clock, `GET /watch/today` and whether a
night is running: morning, day, evening, bedtime, night. Home vs away is "does the box's HOME
address answer" (no location permission). `Watch/WatchContext.swift` lays out each phase. Keep
phase logic pure and covered by `Tests/DayContextTests.swift`; views only read it.

## Showing a number (every tab)

One grammar, in `App/Views/MetricViews.swift` (logic in `Shared/MetricGrammar.swift`): a value
with its unit, your usual range as a bar with the band shaded and today's dot, the trend as an
arrow and words, and a colour ONLY when the value is outside your own range. Never invent
another layout for a metric; use these, from plain values:

```swift
MetricRow(title: "Resting heart rate", value: 52, unit: "bpm", low: 50, high: 58,
          goodDirection: "lower", slopePerWeek: -0.4, history: last30Days)
MetricTile(title: "HRV", value: 61, unit: "ms", low: 40, high: 56, goodDirection: "higher")
MetricTileGrid { MetricTile(...); MetricTile(...) }       // two across, one at the largest text
Sparkline(values: last30Days, low: 50, high: 58)
```

Without `low` / `high` the row says "Not enough data yet" (pass `readings:` to say how many it
has). Work out long series off the main actor (`MetricGrammar.display` / `.spark`) and pass
`MetricRow(display:spark:)`.

## File map (purpose of every file)

```
ios/
  project.yml                 XcodeGen spec: targets, bundle IDs, Info.plist keys, entitlements, schemes
  CLAUDE.md                   this file
  scripts/ci_build.sh         CI: xcodegen, unsigned device build -> dist/SleepCtl.ipa, simulator tests, error annotations
  scripts/testflight.sh       CI: cloud-signed archive + upload to TestFlight (results as annotations)
  Shared/                     compiled into the app, the widget and the Watch app (Foundation only)
    Dial.swift                Eight Sleep dial (-10..+10) <-> device level <-> water °F; mirrors sleepctl/controller/calibration.py
    Models.swift              Codable mirrors of the box's JSON (/status), all fields optional; JSON coders (snake_case)
    Store.swift               box addresses, token (Keychain + App Group copy), last status cache
    APIClient.swift           every box endpoint the app uses; tries last-good / home / away address in turn
    Actigraphy.swift          movement counts (pim/zcm/mad/std/pmax/n), identical to scripts/polar_pmd.py
    HubAPI.swift              presence, room climate, breathing, experiments endpoints
    Wellness.swift            nights, disruptors, body clock, travel plan: models + endpoints
    DayModels.swift           daytime wellness models + endpoints: caffeine on board, daylight score, meal timing, alcohol & mood insights (/day/caffeine, /day/light, /day/meals, /insights/alcohol, /insights/mood)
    DayContext.swift          which part of the day it is (pure, tested), GET /watch/today, home-vs-away probe
    DayCoach.swift            the day's endpoints + models: nap coach (+ arm), shower window, work-room air (POST /room/climate with room), monthly report
    StressCheck.swift         daytime stress check (pure, tested): HR raised at rest, quiet hours, <= 3 prompts a day
    DayPlan.swift             the morning's day plan + energy headline (in /watch/today), GET /day/energy, EnergyMath (chart times, pure)
    NightCoverage.swift       whole-night coverage (pure, tested): WristCheck (Watch on the wrist?) and PhoneFallback (when the nightstand phone stands in for the Watch)
    SyncPlans.swift           pure rules (tested): HealthBackfillPlan (history windows, batches, backoff) and BeatRunPlan (the Watch's 5-min heartbeat runs: when, parts, the Settings switch)
    Movement.swift            fitness trend, movement target, busy blocks: models + endpoints; MovementPlanner (pure, tested): break/meal-walk times, pace
    DataCenterModels.swift    Data tab models + endpoints (/biomarkers, /biomarkers/{key}?days=, /datacenter/last-night|today|trends|drivers|records); every field decoded on its own (a wrong type drops that field, a bad list entry drops that entry); JSONValue for loosely typed parts
    DataCenterMath.swift      Data tab logic (pure, tested): hypnogram [[t, stage]] -> segments, range bar / effect bar layout, status tone (colour only outside your range), trend line, biomarker groups, DCFormat
    MetricGrammar.swift       the ONE grammar every number is shown in (pure, tested): MetricDisplay from plain values (value + unit, your range, tone only outside it, trend arrow + words, "not enough data"), SparkLayout, your usual ranges by measure key
    NightTimeline.swift       a night on one time axis (pure, tested): GET /datacenter/night-timeline, each 1-minute series thinned to <= 600 chart points (runs break at gaps), stage segments, markers, "every value at this minute" readout, hour ticks; the same from /nights/{date}/samples for an older box
    SystemModels.swift        the System screen's read (pure, tested): GET /datacenter/system; SystemMath turns health / Pod / controller / learning / alerts into rows of words
  App/                        the iPhone app
    SleepCtlApp.swift         @main, app delegate: notifications, background refresh, Watch link, Health background delivery
    AppModel.swift            observable app state; 5 s polling while open; all user actions
    DataCenterStore.swift     the Data tab's replies cached in memory (5 min); each section loads when first shown; 404 = "collecting data"; pull-to-refresh; also a night's report + timeline by date (last 6 opened), your usual ranges, trend sparklines, the System read, the nights history
    AlarmNotifications.swift  local wake/snooze notifications with Snooze / I'm awake buttons (no APNs on a free account)
    CrashReporter.swift       MetricKit crash reports on next launch -> Settings > About + POST /app/crash (docs/ios/CRASHES.md)
    RemotePush.swift          Apple push: registers, sends the device token to POST /push/apns/register (TestFlight build only)
    HealthSync.swift          HealthKit -> POST /apple/shortcut (anchored queries, background delivery); workouts + State of Mind too; heartbeat series + ECG voltage -> POST /signals/ingest; VO2max, HR recovery, cycle; walking/mobility, exercise + stand time, headphone levels, effort; one-time 3-year history backfill (resumable, backs off; docs/BIOSIGNALS.md)
    HealthLog.swift           the app's own Health entries: caffeine, drinks, mood (State of Mind, iOS 18)
    MovementCoach.swift       movement breaks + walk after meals: local notifications planned ahead, re-planned on new steps (docs/MOVEMENT.md); hourly steps/active energy -> POST /apple/shortcut
    BackgroundRefresh.swift   BGAppRefreshTask: status, alarm notification, Health sync, widget reload
    WatchBridge.swift         phone -> Watch: addresses, token, latest status (WatchConnectivity)
    NightstandMonitor.swift   overnight: on-device sound classifier (snore/cough/talk), noise level/spikes, pickups -> POST /nightstand/ingest (labels only); 1 Hz loudness + 19 kHz sonar (whenever the box says the Watch isn't covering the night) -> POST /signals/ingest; also auto-started by AppModel (foreground only) on a night without the Watch
    Bedtime.swift             one bedtime routine (Home button, Siri, Shortcuts/NFC, Action button): nightstand + Watch + bed; App Intents
    LiveNight.swift           starts/updates/ends the night Live Activity; uploads its push token (the box updates it overnight)
    WakeAlarm.swift           iOS 26 AlarmKit alarm (I'm awake / Snooze to the box); #if canImport(AlarmKit), else notifications
    Assets.xcassets           app icon (PNG generated in CI from dashboard/web/public/icon-512.png)
    Views/RootView.swift      sign-in gate + tab bar (Home, Tonight, Data, Today, Settings); LoginView
    Views/HomeView.swift      dial card (+/-, bed now, heading to, room), snooze card, alarm, session buttons
    Views/TonightView.swift   alarm time/window/vibration, Auto/Manual/View, manual dial temperature, power
    Views/DashboardView.swift the web dashboard in a WKWebView, signed in with the app's token: "Advanced (web)", for what has no native screen yet (see SystemView.swift's header)
    Views/HealthView.swift    Health permission, sync now, last result (reached from Today)
    Views/TodayView.swift     Today tab: caffeine / drink / meal / mood taps, PulseCheckView (camera fingertip pulse), body clock, TravelView (jet-lag plan); links CaffeineView, shows DaylightCard + MealTimingCard
    Views/CaffeineView.swift  caffeine on board: the day's mg curve with threshold + "last coffee by" cutoff lines, late-caffeine review (#11); DaylightCard (#12) and MealTimingCard (#13) for Today
    Views/MoodReport.swift    InsightsReportView: "what lifts your mood" (#19) and your personal alcohol dose-response (#14), with CIs and n; linked from Data > What moves you
    Views/DayCard.swift       top of Home follows the day like the Watch: readiness + why, caffeine/daylight, bedtime, early-meeting alarm
    Views/DayPlanCard.swift   top of Home, morning + day: Push / Maintain / Recover, training (for Zone), caffeine cutoff, bed + wind-down, 1-2 actions
    Views/EnergyChart.swift   Swift Charts energy forecast (GET /day/energy): focus window, afternoon dip, calendar events (inside DayPlanCard)
    Views/ExperimentsView.swift  your n-of-1 experiments (start from a template, results, stop)
    Views/HomeSettings.swift  Settings: "This is home" (geofence) and the HomeKit bedroom sensor
    HomePresence.swift        geofence around home -> POST /presence (home/away only)
    RoomSensors.swift         HomeKit bedroom temperature/humidity -> POST /room/climate (TestFlight build)
    WorkRoomAir.swift         HomeKit work room -> POST /room/climate with room "work"; "open a window" notification from the box's reply
    Views/DataCenterView.swift  Data tab (was Sleep): section chips Last night · Today · Trends · Biomarkers · What moves you · Records; top left System, top right Advanced (web dashboard)
    Views/MetricViews.swift   ONE VISUAL GRAMMAR, for every tab: MetricRow, MetricTile (+ MetricTileGrid), Sparkline; initialisers take plain values; colour only outside your range; wraps at large text; one VoiceOver element each
    Views/NightTimelineView.swift  the aligned night timeline: stages / heart rate / bed + set-to + comfort band / room / movement on one axis, marker strip, scrub (drag, tap or slider) with a readout of every value at that minute, marker list; lanes are Equatable (scrubbing redraws no chart)
    Views/SystemView.swift    Data > System: health verdict + checks, the Pod, controller + sensors, what has been learned, alerts, Nights (history -> a night's timeline), Advanced (web); `SystemView()` works in any NavigationStack
    Views/DataCenterComponents.swift  Data tab pieces: range bar, banded chart (your range shaded), status tag, effect bar, "collecting data", loose cards
    Views/DataLastNightSection.swift  Last night: NightReportContent (shared with NightDetailView): summary tiles against your ranges, the aligned timeline, awakenings + causes, heart/HRV/breathing/SpO2, bed + room, coverage, notes; sleep window + recent nights
    Views/NightDetailView.swift  any night (nights list, Records, System > Nights, Home): the same content as Last night, by date; SleepWindowCard (CBT-I sleep window coach)
    Views/DataTodaySection.swift  Today: readiness, plan, energy, movement, daylight, caffeine, last meal, stress, air (loosely typed cards)
    Views/DataTrendsSection.swift  Trends (30 d / 90 d / 1 y): each measure as a MetricRow with its sparkline -> MetricDetailView; week over week, weekly review, month, fitness, nightly charts
    Views/DataBiomarkersSection.swift  Biomarkers by group (Heart, Heart & breathing, Rhythm, Daytime), each a MetricRow; MetricDetailView: 90 days, what it is, why it matters (citations, unverified marked), baseline, what moves it
    Views/DataDriversSection.swift  What moves you: findings with effect + 95% CI + n, still-collecting progress; disruptors + mood & alcohol
    Views/DataRecordsSection.swift  Records: usual ranges (MetricRow, range only), best / hardest nights (open the night), streaks
    Views/ReportsView.swift   the old Sleep tab's cards, now inside Data: RecentNightsCharts, NightsListCard, WeeklyReviewCard, DisruptorsCard, TrendTiles (MetricTiles), NightRow
    Views/MonthlyReportView.swift  Data > Trends: the month in health (30-day trends, one focus, start its experiment)
    Views/DayCoachViews.swift Today tab: nap coach (one-tap 20-min bed nap), warm-shower window, work-room air
    Views/WorkRoomSettings.swift  Settings: pick the HomeKit work room
    Views/MovementViews.swift MovementTargetSection (Today: target, pace, meal walks, break switches) and FitnessTrendCard (Data > Trends)
    Views/SettingsView.swift  addresses, notification permission, Watch status, sign out
    Views/Components.swift    Card, labels, error banner, formatting helpers
  LiveShared/                 compiled into the app AND the widget extension (not the Watch)
    NightActivityAttributes.swift  the night Live Activity's data; keys = the box's liveactivity content-state
    ControlIntents.swift      intents for the controls: Going to sleep (opens app), Snooze, I'm awake, dial step
  Widgets/
    SleepCtlWidgets.swift     lock screen + home screen widget: dial, room, alarm (fetches /status itself); the bundle
    NightLiveActivity.swift   the night on the lock screen, Dynamic Island and StandBy
    Controls.swift            iOS 18 Control Center / Lock Screen / Action button controls
  Watch/
    SleepCtlWatchApp.swift    Watch UI: dial +/-, snooze / I'm awake, "Going to sleep", morning "How rested?" + mood (State of Mind); launch-from-phone delegate
    WatchModel.swift          Watch state; gets config from the phone; talks to the box directly
    HeartStreamer.swift       overnight workout session: heart rate + 50 Hz movement counts (+ `worn`, WristCheck) -> POST /watch/ingest every 30 s; 5 Hz wrist motion + 800 Hz heartbeat windows + continuous 5-min heartbeat runs every 30 min asleep (60-s parts, switch "5-min heart runs") -> POST /signals/ingest (docs/BIOSIGNALS.md), paused off the wrist; keeps going 3 min after "I'm up" for the stand test
    WatchContext.swift        the Watch changes with the day (morning/day/evening/bedtime/night) and place (home/away); caffeine + drink logs
    WatchBreathe.swift        wind-down breathing at 6/min (haptics, extended runtime), starts the bed's warmth, logs POST /breathing + Mindful Minutes; daytime form (2 min, no bed)
    WatchStressCoach.swift    daytime stress prompt: HR observer (background delivery) + refresh task -> StressCheck -> notification -> daytime breathing
    WatchDayCoach.swift       day screen card: nap coach (one tap), Breathe 2 min, stress prompt on/off
    WatchNightAlarm.swift     alarm screen (Snooze / Alarm off / I'm up) and the night quick-adjust (big -/+, Digital Crown, batched)
    WatchIntents.swift        "Going to sleep" / "I'm awake" App Intents on the Watch (Siri, Smart Stack, Ultra Action button)
    WatchDayPlan.swift        the day plan's call, training line, first action and focus window (morning + day screens)
    WatchMovement.swift       day-screen glance line: steps / today's target · pace (GET /day/movement)
    Assets.xcassets           Watch icon
  WatchWidgets/
    SleepCtlWatchWidgets.swift  Smart Stack / complication: the card for the time of day (relevance up at morning and bedtime)
  Tests/
    DialTests.swift           dial/level/°F agreement with the box; JSON decoding with missing fields
    ActigraphyTests.swift     Watch movement counts equal the box's (scripts/polar_pmd.py)
    DayContextTests.swift     the day's phases, bedtimes after midnight, the /watch/today payload
    StressCheckTests.swift    the daytime stress check's rules; the day endpoints' JSON
    DayPlanTests.swift        the day plan in /watch/today, energy chart times after midnight, clipped spans
    NightCoverageTests.swift  off-the-wrist verdict, when the phone stands in for the Watch
    MovementTests.swift       break / meal-walk timing (meetings, quiet hours), pace, the box's movement JSON
    DataCenterTests.swift     every Data tab contract decodes (full, missing fields, wrong types); hypnogram segments, range/effect bars, tones, formatting
    MetricGrammarTests.swift  the grammar: value + unit, range, tone only outside it, trend words, "not enough data", minutes as hours, usual ranges, sparkline thinning
    NightTimelineTests.swift  the timeline reply decodes; one shared axis; downsampling (<= 600, peaks, gaps); markers; the scrub readout; hour ticks; the samples fallback
    SystemModelsTests.swift   GET /datacenter/system decodes (whole, in part, wrong types); the rows of words for health, Pod, controller, learning, alerts
    SyncPlansTests.swift      Health backfill windows / batches / backoff; the Watch's heartbeat-run duty cycle and parts
```
