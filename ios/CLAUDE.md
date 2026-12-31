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
- **Never ask iOS for a permission automatically** (on launch, on a screen opening, in a
  `.task`): only from a button, and never when `Store.testBox != nil` (`PermissionAsk.canAsk`).
  Health goes through `HKHealthStore.ask(toShare:read:)`. Settings > Your data is where the
  asking lives.
- Pinned: **iOS 17.0**, **watchOS 10.0**, Swift 5 language mode, iPhone only (no iPad).
  Owner's Watch: Apple Watch Ultra (1st gen), watchOS 26.

## Build / verify (there is no Mac)

- Push to the deploy branch with changes under `ios/` → GitHub Actions `iOS app` workflow
  (`.github/workflows/ios.yml`) runs `ios/scripts/ci_build.sh build` and `... test` on
  `macos-15`.
- Read the result without a Mac: `curl -s https://api.github.com/repos/dgkenn/SleepController/commits/<sha>/check-runs`
  then `.../check-runs/<id>/annotations` — compile errors arrive as annotations (12 per
  annotation, `%0A`-separated). Fix until the `build` job (app build + unit tests, one Mac) is green.
- **API contract check (Linux, minutes, no Mac):** `bash ios/scripts/contract_check.sh`
  (CI: `api-contract.yml`, on any change to `ios/Shared`, `dashboard/api` or `sleepctl`). It builds
  `ios/Shared` with a Linux Swift toolchain plus `ios/ContractCheck/main.swift`, starts the real
  API on 60 synthetic nights (`fake_box.py up --history 60`, `scripts/seed_history.py`) and has
  the app's own `APIClient` read and decode every screen's endpoint. Run it before any Mac when
  a model or an endpoint changes. Keep `ios/Shared` Foundation-only: `Security` and
  `FoundationNetworking` sit behind `#if canImport`. A new read in `ios/Shared` goes into
  `ContractCheck/main.swift` too.
- The iPhone UI lane's box is seeded with the same 60 nights (`FAKEBOX_HISTORY`), and
  `PhoneFlowTests/testDataTabEverySectionLoads` fails on any section showing an error banner
  (`error.banner`) or "Collecting data" (`data.collecting`), or a rows section without rows.
- Before any Mac, the `names` job (Linux, seconds) runs `python3 ios/scripts/dup_types.py`: one
  top-level type name declared in two files of a target fails it (a merge broke the build this
  way). Run it locally before pushing a merge; rename a private helper rather than share a name.
- A dropped Mac job is re-run by `ci-retry.yml`; `build` moves to the Intel Macs on attempt 2.
  UI lanes stay on arm (on Intel the simulator lost the runner): never re-run them by hand
  during the retry's back-off.
- **Release gate (2026-12-17): `build` (app + unit tests) and the `glitch` + `watch` UI lanes
  green → merge to the deploy branch (no night in session) → TestFlight.** The full iPhone
  crawl (~55 min) runs alongside and does not block a release; its failures are fixed next.
- **Iterate fast, never on the full lane:** a manual run of `iOS app` with input `only`
  (`Class/test,Class/test`) runs just those iPhone tests (~15 min, all lanes' builds too):
  `gh api -X POST repos/dgkenn/SleepController/actions/workflows/ios.yml/dispatches -f ref=BRANCH -f 'inputs[only]=PhoneScreensTests/testBedControl'`.
  Every UI lane uploads `uitest-<shard>-<attempt>` (the full `uitest.log`: each tap and what
  XCTest found): download it via `gh api .../actions/artifacts/<id>/zip` before guessing.
- UI test harness rules learned the hard way: scroll with `scrollUp()` (margin drag), never
  `app.swipeUp()` (mid-screen lands on the dial / a timeline, whose drag gestures eat it); tap
  a found button only after `settled()`; a longer `executionTimeAllowance` goes in
  `CrawlTestCase.longTests` (XCTest reads it before the test body); tests share one simulated
  bed, so a test must not assume the state the previous one left (dial ends, holds).
- Known open issue: `PhoneFlowTests/testDialTaps` "the line ends on Bed applied ✓" fails in the
  full iPhone lane (line stays "Sent", dial -0.8) but passes alone: state left by an earlier
  flow test. Investigate with `only` + the uploaded log.
- Merge parallel branches only after each had a build and a targeted UI run; run
  `python3 ios/scripts/dup_types.py` locally on the merge before pushing.
- Free Mac capacity beyond GitHub's (not set up): Xcode Cloud (25 h/month with the paid
  program) or paid M4 runners (WarpBuild / Depot, ~$0.08/min, a `runs-on` label change).
- The artifact `SleepCtl-ipa` is what the owner installs with Sideloadly.
- "The job was not acquired by Runner" = GitHub's macOS runners were out of capacity:
  `ci-retry.yml` re-runs it by itself (see above); don't push a commit to retry.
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

## The Bed tab: one thing now, and nothing jumps

Tabs: **Bed, Data, Today, Settings** (`BedTab`; Home and Tonight were merged into Bed). Rules
for anything added to Bed (`App/Views/BedView.swift`):

- **The temperature control never moves.** Above it is exactly one card of a fixed size (the
  hero: `lineLimit(_, reservesSpace: true)`, a button row with a `minHeight`). Async content
  holds its space with a placeholder (`.redacted`) and is cached for the next launch
  (`AppModel.cachedNow/Feed/Today`). A line that can be empty is still drawn (`" "`). Anything
  that comes and goes sits BELOW the control. UI check: `testTemperatureControlNeverMoves`.
- **A change you make is held, and the app says the truth about it (2026-12-23).** The box locks
  a temperature you set for its window and reports it as `/status` `app_hold`. While `app_hold`
  holds (about) your level the dial STAYS on it ("Setting 84°F…"; only `not_following` says
  "The bed isn't taking it yet. Still trying."); the old "didn't take that after 12 s" applies
  only to an older box. A nudge that fails is sent again with the same body (it is relative to an
  absolute `from_f`), newer taps wait for the request in flight and start from its target.
  Split sides: `/bed/sides`; the simulated box (`fake_box.py`: the real daemon on a one-sided
  simulated Pod) stores the other side's settings but its state stays needs_person / waiting.
- **Every tap is confirmed.** Send through `model.run(name, confirm:)` (or the dial's batch) and
  show `SendStateLine(phase: model.phase(name), retry:)`: "Sending…" → "Sent" → "Bed applied ✓"
  (the status passed `confirm`), or "Didn't reach the bed · Retry" inline. No error banners on
  Bed, no spinners (an endless animation stalls the UI tests), and a failed poll never disables
  a control. Never cancel a request that is already on its way (cancel only the debounce).
- **New things are a row in "More"** (`BedMore.rows`, a `BedScreen`, a `BedDetail` case), not
  another card. Alarm and Control are sheets (`BedSheet`).
- **The box decides the hero and the feed** (`GET /insights/now`, `/insights/feed`); a 404 hides
  them (`APIError.endpointMissing`) and the hero falls back to the day's own card
  (`Hero.fallback`). Where a button leads is `InsightRouter` (pure, tested): add targets there.
- **Night mode** (`NightHomeView`): pure black, no bars, targets of 88 pt or more, "I'm awake"
  behind its confirmation; "I was awake" (one tap, the night goes on) sits beside "Can't
  sleep?". It returns by itself (`NightMode`); keep it free of new chrome.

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
    Scorecard.swift, EveningCheck.swift, UsageCounts.swift   "Your week", tonight's check, screen-open counts (GET /scorecard, GET /evening-check, POST /usage)
    Dial.swift                Eight Sleep dial (-10..+10) <-> device level <-> water °F; mirrors sleepctl/controller/calibration.py
    Models.swift              Codable mirrors of the box's JSON (/status), all fields optional; JSON coders (snake_case); HoldInfo (/status `hold`: your level held steady on the measured surface, never fails the status)
    InsightFeed.swift         the Bed tab's box contract: GET /insights/now, GET /insights/feed, POST /insights/feed/{id}/dismiss; read field by field through JSONValue; APIError.endpointMissing (404 = hide)
    BedLogic.swift            Bed tab logic (pure, tested): BedTab / BedScreen, InsightRouter (where a button leads), Hero (the one card: box "now" over the day's own), BedTop, BedReadout ("Bed now … → heading to … · ~12 min", who is in control), SendPhase / SendLine (every tap confirmed), ConnectionStatus (the pill), NightMode, BedMore (the "More" rows)
    HeldTemp.swift            a temperature you set is held (pure, tested): /status `app_hold` + `bed_delivery` decoded (never throwing), the dial stays on a change the box has (verdict: applied / setting / not following / old 12 s rule on an older box), "Setting 84°F…" / "Holding 84°F until 11:40 pm" / "On its way to 84°F · held until 11:40 pm", NudgeRetry (a send that may not have arrived is repeated with the SAME body: 2 s, 5 s), SettlePoll (look every 3 s for up to 60 s, foreground only)
    SplitSides.swift          GET / PUT /bed/sides (pure, tested): the reply decoded field by field, SidesPatch (partial body, latest wins), SidesShown (reply + unconfirmed changes), the other side's temperature on the main dial's scale, every state in plain words
    Store.swift               box addresses, token (Keychain + App Group copy), last status cache
    APIClient.swift           every box endpoint the app uses; tries last-good / home / away address in turn
    Actigraphy.swift          movement counts (pim/zcm/mad/std/pmax/n), identical to scripts/polar_pmd.py
    HubAPI.swift              presence, room climate, breathing, experiments endpoints
    Wellness.swift            nights, disruptors, body clock, travel plan: models + endpoints
    DayModels.swift           daytime wellness models + endpoints: caffeine on board, daylight score, meal timing, alcohol & mood insights (/day/caffeine, /day/light, /day/meals, /insights/alcohol, /insights/mood)
    AlarmLine.swift           tonight's alarm in words from /status `wake_alert.bed` (pure, tested): the state line, what can be turned off, what counts as done
    AlarmDelivery.swift       "alarm off" delivery (pure, tested): retried at 1, 3, 6, 12, 20, 30 s, confirmed from the status, dropped once wanted again; the Watch -> phone message
    DayContext.swift          which part of the day it is (pure, tested), GET /watch/today, home-vs-away probe
    DayCoach.swift            the day's endpoints + models: nap coach (+ arm), shower window, work-room air (POST /room/climate with room), monthly report
    StressCheck.swift         daytime stress check (pure, tested): HR raised at rest, quiet hours, <= 3 prompts a day
    DayPlan.swift             the morning's day plan + energy headline (in /watch/today), GET /day/energy, EnergyMath (chart times, pure)
    NightCoverage.swift       whole-night coverage (pure, tested): WristCheck (Watch on the wrist?) and PhoneFallback (when the nightstand phone stands in for the Watch)
    SyncPlans.swift           pure rules (tested): HealthBackfillPlan (history windows, batches, backoff) and BeatRunPlan (the Watch's 5-min heartbeat runs: when, parts, the Settings switch)
    Movement.swift            fitness trend, movement target, busy blocks: models + endpoints; MovementPlanner (pure, tested): break/meal-walk times, pace
    DataCenterModels.swift    Data tab models + endpoints (/biomarkers, /biomarkers/{key}?days=, /datacenter/last-night|today|trends|drivers|records); every field decoded on its own (a wrong type drops that field, a bad list entry drops that entry); JSONValue for loosely typed parts
    DataCenterMath.swift      Data tab logic (pure, tested): hypnogram [[t, stage]] -> segments, range bar / effect bar layout, status tone (colour only outside your range), trend line, biomarker groups, DCFormat
    QuickLog.swift            one-tap logging (pure, tested): what each tap logs, the Undo window, today's journal on the device; endpoints: DELETE /meal/last, POST /log/undo, POST /checkin/comfort, GET/POST /checkin/evening
    CheckinPlan.swift         the ten-second check-ins (pure, tested): QuietHours, when the morning / evening notification goes (CheckinPlan), each question's buttons (CheckinQuestion) and what a pressed button means (CheckinAction)
    NotificationPrefs.swift   the notification centre: the box's settings + catalog (GET/PUT /notifications/prefs), the phone's own notifications and their switches (LocalNotify), the cap's ledger (NudgeLedger) and rules (NotifyRules), all tested
    Coverage.swift            Your data: GET /coverage models, DataSource rows, CoverageMath (meter, "Finish setup (n left)", what arrived from a source), tested
    BedReport.swift           GET /bed/report (decoded field by field, 404 = hidden), the words for each asked temperature, /status `bed_surface` ("surface 85°F, 50 min ago"), the night's "I was awake" button (POST /night/awake)
    AutoLimit.swift           "Never warmer than": /status `auto_limit`, PUT /settings `auto_max_f` (0 = off), the Bed tab's "Auto is at your 78°F limit"
    PlainWords.swift          the one sentence a card leads with (movement, caffeine, body clock, last meal); the shared words (Colder / Hotter), tested
    MetricGrammar.swift       the ONE grammar every number is shown in (pure, tested): MetricDisplay from plain values (value + unit, your range, tone only outside it, trend arrow + words, "not enough data"), SparkLayout, your usual ranges by measure key
    NightTimeline.swift       a night on one time axis (pure, tested): GET /datacenter/night-timeline, each 1-minute series thinned to <= 600 chart points (runs break at gaps), stage segments, markers, "every value at this minute" readout, hour ticks; the same from /nights/{date}/samples for an older box
    SystemModels.swift        the System screen's read (pure, tested): GET /datacenter/system; SystemMath turns health / Pod / controller / learning / alerts into rows of words
  App/                        the iPhone app
    UsageTracker.swift        counts which screens are opened (names and totals only)
    Views/ScorecardCard.swift, Views/EveningCheckCard.swift
    SleepCtlApp.swift         @main, app delegate: notifications, background refresh, Watch link, Health background delivery
    AppModel.swift            observable app state; 5 s polling while open; all user actions (`run(name, confirm:)` marks each one sending / sent / applied / failed); the dial's batch and its state line; the selected tab; the hero + insight feed (cached for the next launch, 404 = hidden); night-mode return
    SidesModel.swift          the Bed tab's Split sides card state: shown at once, sent 0.7 s after the last tap (latest wins), retried with the same values, put back on failure (`AppModel.sides`); Views/SplitSidesCard.swift is the row + card under Alarm / Control
    DataCenterStore.swift     the Data tab's replies cached in memory (5 min) AND on disk (Shared/DataCache.swift: summary, last night, trends, biomarkers, drivers; restored off the main actor at launch, shown with "Saved copy · Updated 3 h ago", refreshed behind; a failed refresh keeps them with the reason; the box's `computing: true` placeholder never replaces them); each section loads when first shown; 404 = "collecting data"; pull-to-refresh; also a night's report + timeline by date (last 6 opened), your usual ranges, trend sparklines, the System read, the nights history; also the summary, the rhythm profiles with their chart geometry, and the biomarker buckets (all worked out off the main actor)
    AlarmNotifications.swift  local wake/snooze notifications with Snooze / I'm awake buttons (no APNs on a free account); registers every notification category (the check-ins' too) and routes their buttons
    CrashReporter.swift       MetricKit crash reports on next launch -> Settings > About + POST /app/crash (docs/ios/CRASHES.md)
    RemotePush.swift          Apple push: registers, sends the device token to POST /push/apns/register (TestFlight build only)
    HealthSync.swift          HealthKit -> POST /apple/shortcut (anchored queries, background delivery); workouts + State of Mind too; heartbeat series + ECG voltage -> POST /signals/ingest; VO2max, HR recovery, cycle; walking/mobility, exercise + stand time, headphone levels, effort; one-time 3-year history backfill (resumable, backs off; docs/BIOSIGNALS.md)
    HealthLog.swift           the app's own Health entries: caffeine, drinks, mood (State of Mind, iOS 18)
    QuickLogger.swift         one-tap logging on the phone: logs (Health + box), "Logged · Undo" for 6 s, undo, the evening check-in's drinks
    CheckinNotifications.swift  the check-in notifications: one category per question (buttons = answers), planned on app open / background refresh / new steps, answers -> the box, the next question follows
    LocalNudges.swift         the notification centre's rules for the phone's own notifications: switches, cached quiet hours + cap, today's ledger
    DataSources.swift         Your data's state on this phone (Health, Watch, notifications, microphone, HomeKit, home, Eight Sleep) + GET /coverage; asks only from a button
    MovementCoach.swift       movement breaks + walk after meals: local notifications planned ahead, re-planned on new steps (docs/MOVEMENT.md); hourly steps/active energy -> POST /apple/shortcut
    BackgroundRefresh.swift   BGAppRefreshTask: status, alarm notification, Health sync, widget reload
    WatchBridge.swift         phone -> Watch: addresses, token, latest status (WatchConnectivity)
    NightstandMonitor.swift   overnight: on-device sound classifier (snore/cough/talk), noise level/spikes, pickups -> POST /nightstand/ingest (labels only); 1 Hz loudness + 19 kHz sonar (whenever the box says the Watch isn't covering the night) -> POST /signals/ingest; also auto-started by AppModel (foreground only) on a night without the Watch
    Bedtime.swift             one bedtime routine (Home button, Siri, Shortcuts/NFC, Action button): nightstand + Watch + bed; App Intents
    LiveNight.swift           starts/updates/ends the night Live Activity; uploads its push token (the box updates it overnight)
    WakeAlarm.swift           iOS 26 AlarmKit alarm (I'm awake / Snooze to the box); #if canImport(AlarmKit), else notifications
    Assets.xcassets           app icon (PNG generated in CI from dashboard/web/public/icon-512.png)
    Views/RootView.swift      sign-in gate + tab bar (Bed, Data, Today, Settings; the selection is `model.tab`); LoginView
    Views/BedView.swift       the Bed tab (was Home + Tonight): BedView (night screen or BedContent; sheets + pushed screens), BedTopSlot (alarm / offline / hero), HeroCard (fixed size), QuickRows (Alarm, Control), MoreList, BedDetail (the screens behind the rows), TroubleRow
    Views/TempControl.swift   the one temperature control: dial number, ThermalBar, big Colder / Hotter (.rapidTap), the tap's state line, "Bed now … → heading to …", who is in control, power chip; nothing in it changes height
    Views/InsightFeedView.swift  the insight feed on Bed (top 3): row with "Why?", action button, ✕ menu (tomorrow / a week / for good), row-sized placeholders
    Views/BedCards.swift      OfflineCard (direct Eight Sleep control), SnoozeCard (the alarm takes the top), MorningLightRow, SessionCard (Going to sleep / I'm awake / End), NightstandLine, MiniStat
    Views/BedReportView.swift Bed > More > Last night's bed: alerts, then each temperature asked for (who, target, reached, held, what ended it, slow / missed)
    Views/BedControlSheet.swift  Control sheet (was the Tonight tab): Auto / Manual / View, Manual temperature, power, each with its state line
    Views/BedParts.swift      SendStateLine ("Sending…" → "Sent" → "Bed applied ✓" / Retry), BedRow, RowGroup, DetailScreen
    Views/NightViews.swift    NightHomeView (true night mode: black, no bars, 132 pt Colder / Hotter, optional red light, "I'm awake" confirmed), CantSleepView, BreatheView
    Views/CoachViews.swift    ConnectionPill (Home · Away · Offline + freshness), SetupProgress + SetupChecklist, CheckinCard, WindDownCard, AlarmEditor (sheet)
    Views/DashboardView.swift the web dashboard in a WKWebView, signed in with the app's token: "Advanced (web)", for what has no native screen yet (see SystemView.swift's header)
    Views/HealthView.swift    Health permission, sync now, last result (reached from Today)
    Views/TodayView.swift     Today tab: the one-tap logging bar on top, caffeine in one sentence (CaffeineTodayRow -> CaffeineView), movement, DaylightCard + MealTimingCard, the day coach, body clock in plain words (details behind a tap), TravelView (jet-lag plan), links to experiments, the pulse check and Health
    Views/CaffeineView.swift  caffeine on board: the day's mg curve with threshold + "last coffee by" cutoff lines, late-caffeine review (#11); DaylightCard (#12) and MealTimingCard (#13) for Today
    Views/MoodReport.swift    InsightsReportView: "what lifts your mood" (#19) and your personal alcohol dose-response (#14), with CIs and n; linked from Data > What moves you
    Views/DayCard.swift       Bed > More > Today's plan: the day's own card like the Watch's (readiness + why, caffeine/daylight, bedtime, early-meeting alarm); its headline is the hero's fallback
    Views/DayPlanCard.swift   Bed > More > Today's plan, morning + day: Push / Maintain / Recover, training (for Zone), caffeine cutoff, bed + wind-down, 1-2 actions
    Views/EnergyChart.swift   Swift Charts energy forecast (GET /day/energy): focus window, afternoon dip, calendar events (inside DayPlanCard)
    Views/ExperimentsView.swift  your n-of-1 experiments (start from a template, results, stop)
    Views/HomeSettings.swift  Settings > Home and rooms: "This is home" (geofence) and the HomeKit bedroom sensor
    HomePresence.swift        geofence around home -> POST /presence (home/away only)
    RoomSensors.swift         HomeKit bedroom temperature/humidity -> POST /room/climate (TestFlight build)
    WorkRoomAir.swift         HomeKit work room -> POST /room/climate with room "work"; "open a window" notification from the box's reply
    Views/DataCenterView.swift  Data tab (was Sleep): section chips Summary · Last night · Rhythms · Trends · Biomarkers · What moves you (opens on Summary); top left System, top right Advanced (web dashboard)
    Views/MetricViews.swift   ONE VISUAL GRAMMAR, for every tab: MetricRow, MetricTile (+ MetricTileGrid), Sparkline; initialisers take plain values; colour only outside your range; wraps at large text; one VoiceOver element each
    Views/NightTimelineView.swift  the aligned night timeline: stages / heart rate / bed + set-to + comfort band / room / movement on one axis, marker strip, scrub (drag, tap or slider) with a readout of every value at that minute, marker list; lanes are Equatable (scrubbing redraws no chart)
    Views/SystemView.swift    Data > System: health verdict + checks, the Pod, controller + sensors, what has been learned, alerts, Nights (history -> a night's timeline), Advanced (web); `SystemView()` works in any NavigationStack
    Views/DataCenterComponents.swift  Data tab pieces: range bar, banded chart (your range shaded), status tag, effect bar, DCLoadNote (loading / error / the summary's reason), DCWaitingCard(why:when:) and "collecting data" (both `data.collecting`), DCFreshnessLine (`data.freshness`), loose cards
    Views/DataLastNightSection.swift  Last night: the verdict sentence + "Show all" (`data.lastNight.showAll`; only tiles that differ from your usual until pressed), NightReportContent (shared with NightDetailView): summary tiles against your ranges, the aligned timeline, awakenings + causes, heart/HRV/breathing/SpO2, bed + room, coverage, notes; sleep window + recent nights
    Views/NightDetailView.swift  any night (nights list, Records, System > Nights, Home): the same content as Last night, by date; SleepWindowCard (CBT-I sleep window coach)
    Views/DataSummarySection.swift  Summary (GET /datacenter/summary; the default section): verdict, notable items (`data.summary.notable.<n>`, each opens its section), "everything else is in range", what is waiting and why (`data.summary.waiting`), source freshness
    Views/DataPatternsSection.swift  Trends > Patterns (each card loads on its own, drawn with a Canvas): the deviation grid (`data.patterns.grid`, rows `data.patterns.grid.row.<key>` open the measure), nights stacked on one clock (`data.patterns.nights`), this week against the last four (`data.patterns.weeks`); event marks under trend charts; the finding dot plot (`screen.driverDots`, opened by `data.driver.<n>`)
    Views/DataRhythmsSection.swift  Rhythms (GET /datacenter/profiles?days=): signal chips (`data.rhythm.<key>`), 14/30/90 days (`data.rhythms.days.<d>`), the usual band + median + latest line + flagged hours drawn with a Canvas (`data.rhythm.chart`), the summary sentence
    Views/DataTrendsSection.swift  Trends (30 d / 90 d / 1 y): each measure as a MetricRow with its sparkline -> MetricDetailView; week over week, weekly review, month, fitness, nightly charts; Records at the bottom
    Views/DataBiomarkersSection.swift  Biomarkers in buckets (outside your range: MetricRows; in range: compact rows; still waiting: folded, `data.biomarkers.waiting`, each with its reason); MetricDetailView: 90 days, what it is, why it matters (citations, unverified marked), baseline, what moves it
    Views/DataDriversSection.swift  What moves you: findings with effect + 95% CI + n, still-collecting progress; disruptors + mood & alcohol
    Views/DataRecordsSection.swift  Records (the bottom of Trends): usual ranges (MetricRow, range only), best / hardest nights (open the night), streaks
    Views/ReportsView.swift   the old Sleep tab's cards, now inside Data: RecentNightsCharts, NightsListCard, WeeklyReviewCard, DisruptorsCard, TrendTiles (MetricTiles), NightRow
    Views/MonthlyReportView.swift  Data > Trends: the month in health (30-day trends, one focus, start its experiment)
    Views/DayCoachViews.swift Today tab: nap coach (one-tap 20-min bed nap), warm-shower window, work-room air
    Views/WorkRoomSettings.swift  Settings: pick the HomeKit work room
    Views/MovementViews.swift MovementTargetSection (Today: target, pace, meal walks, break switches) and FitnessTrendCard (Data > Trends)
    Views/SettingsView.swift  Your data, Notifications, Home and rooms first; then the connection (addresses behind a tap), Eight Sleep, Watch, nightstand, dashboard, About, sign out
    Views/QuickLogBar.swift   the one-tap bar (Coffee · Drink · Meal · Mood; hold for sizes; Logged · Undo): `QuickLogBar()` works in a Form row or a Card
    Views/NotificationCentreView.swift  Settings > Notifications: permission, quiet hours, daily cap, digest, every notification with its switch and why; PermissionAsk (never under the UI tests)
    Views/YourDataView.swift  Settings > Your data: coverage meter, each source with what it unlocks and its ask button; SetupSummaryRow ("Finish setup (n left)", for the Bed tab), EightSleepScreen, HomeAndRoomsView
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
    WatchContext.swift        the Watch changes with the day (morning/day/evening/bedtime/night) and place (home/away); WatchLog (Health entries from the wrist)
    WatchBreathe.swift        wind-down breathing at 6/min (haptics, extended runtime), starts the bed's warmth, logs POST /breathing + Mindful Minutes; daytime form (2 min, no bed)
    WatchStressCoach.swift    daytime stress prompt: HR observer (background delivery) + refresh task -> StressCheck -> notification -> daytime breathing
    WatchDayCoach.swift       day screen card: nap coach (one tap), Breathe 2 min, stress prompt on/off
    WatchNightAlarm.swift     alarm screen (Snooze / Alarm off / I'm up) and the night quick-adjust (big -/+, Digital Crown, batched)
    WatchAlarmSheet.swift     the alarm row (dial, night screen) and its sheet: turn off tonight's, turn back on, stop the bed buzzing
    WatchPhoneLink.swift      tells the phone an alarm was turned off / on here, so its backup alarm follows
    WatchIntents.swift        "Going to sleep" / "I'm awake" App Intents on the Watch (Siri, Smart Stack, Ultra Action button)
    WatchDayPlan.swift        the day plan's call, training line, first action and focus window (morning + day screens)
    WatchMovement.swift       day-screen glance line: steps / today's target · pace (GET /day/movement)
    WatchQuickLog.swift       one-tap logging row (Coffee · Drink · Meal, other sizes, Undo), how the bed felt (morning), the evening check-in card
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
    BedLogicTests.swift       the insight contract decodes (full, wrong types, bad entries); /status hold; routes, the hero, the temperature read-out, tap state lines, the connection pill, night mode, the More rows
    QuickLogTests.swift       what a tap logs, the Undo window, today's totals, the evening's drinks, the box's replies
    CheckinPlanTests.swift    quiet hours, when the morning / evening check-in goes, every button's identifier round trip, answers on the box's scales
    NotificationPrefsTests.swift  the box's settings JSON, the phone's switches and defaults, quiet hours + cap on the phone's coaching, the ledger
    AutoLimitTests.swift      `auto_limit` decodes, off / on, the clamp, the Bed tab's line
    BedReportTests.swift      /bed/report decodes (whole, wrong types), its words and row, the surface line, "I was awake"
    CoverageTests.swift       GET /coverage JSON, the meter and its sentence, what arrived from a source, "Finish setup (n left)", the plain-language sentences
  UITests/                    the UI lane (`[ui]`), against scripts/fake_box.py (the real API + daemon, a simulated Pod)
    Catalog.swift             what every button is for (request, command, screen); keys = accessibility identifiers
    Crawler.swift             presses every button of a screen and checks it; `tab("Bed")` (no tab bar on the night screen), `tapChip`, `backTo` (returns to the test's tab)
    PhoneTests.swift          every screen crawled (Bed through the day, its sheets and More screens, Data, Today, Settings); flows: dial taps, alarm from ringing to up, mode and power, insight feed, check-in
    GlitchTests.swift         "is it glitchy?": launch time, quick taps land and stay, the temperature control never moves, the night screen is big and bare, tabs switch fast
    FakeBox.swift             the tests' handle on the simulated box
  scripts/fake_box.py         the simulated box; stands in for /insights/now + /insights/feed only while the API answers 404
```
