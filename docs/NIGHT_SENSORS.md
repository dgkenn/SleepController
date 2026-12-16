# Night sensors: the Watch and the iPhone feed the bed (2026-12-13)

The bed used to learn about a night late (Eight Sleep's vitals arrive 15-60 min behind), and on
nights without the Verity it had no heart rate at all. The Watch and the iPhone close both gaps.

## What is collected

| Signal | From | When | Code |
|---|---|---|---|
| Heart rate (latest per 2 s window) | Watch, overnight workout session | live, sent every 30 s | `ios/Watch/HeartStreamer.swift` → `POST /watch/ingest` |
| Movement: actigraphy counts per 2 s at 50 Hz (pim, zcm, mad, std, pmax, n), in g | Watch accelerometer | live | `ios/Shared/Actigraphy.swift` (= `scripts/polar_pmd.actigraphy_counts`) |
| Snoring, coughing, talking (labels) | iPhone, Apple's on-device sound classifier | live, sent every 60 s | `ios/App/NightstandMonitor.swift` → `POST /nightstand/ingest` |
| Sudden loud sounds; each minute's sound level (dBFS, uncalibrated) | iPhone microphone | live | same |
| Phone picked up (tilted ≥ 25° from how it lay; vibration alone does not count) | iPhone motion | live | same |
| Blood oxygen, breathing rate, wrist temperature, breathing disturbances | Watch via Health | next morning | `ios/App/HealthSync.swift` → `POST /apple/shortcut` |
| Daylight, caffeine, alcohol, steps, noise exposure | Health | daily | same |
| "How rested?" 1-5 | Watch, mornings 5-14 h | daily | `WatchCheckin` → `POST /checkin` (×2, the 0-10 scale) |

No audio is recorded or sent: only labels and levels. Everything stays on the box.

## Where it goes in the controller (steering)

- **Watch heart rate + movement** go through `services.ingest_hr` with source `apple_watch`,
  exactly like the Verity: data-quality guards, actigraphy for the movement wake detector
  (`state_estimator._actigraphy_wake`, PIM ≥ 5 within a minute), the stager, the sleep-onset
  signals, pre-emption precursors (HR creep, restlessness). With it, there are no "no live
  heart rate" nights while the Watch is worn (docs/NO_SIGNAL_CURVE.md becomes the fallback).
- **A phone pickup is an awakening at once** (`SleepController` → WAKE_RECOVERY, cause
  "phone"), whether or not a wearable is streaming; on a night with no heart rate, the
  no-signal curve gives the same warm rescue (`_curve_tick`).
- **Each awakening gets a cause**: `noise` when a snore, cough, talking or sudden sound came in
  the 3 minutes before; `phone`; or `unexplained`. Status: `extra.wake_causes`.
- **A noise awakening still gets the warm rescue but does not raise tonight's floor** (the
  cold-awakening rule assumes the bed was too cold).

## Where it goes in the learning

- **Autopilot** (per-phase curve, `autopilot.score_night`), the **pre-cool ledger**
  (`resolve_precool_events`) and the **steering ledger** (`resolve_steer_events`) all drop
  awakenings a sound explains (`night_events.drop_explained`): a car alarm is not evidence
  against the temperature that was running.
- **Disruptor analysis** (`disruptors._sensed`): snoring nights (≥ 20 snores), noisy nights
  (≥ 3 sudden sounds), little daylight (under half your median), and late caffeine (≥ 40 mg
  from 14 h) / alcohol from Health when the morning chips were left blank.
- **Morning check-in** from the Watch feeds "felt vs measured" and the disruptor outcomes.

## Starting a night

One routine (`ios/App/Bedtime.swift`): the Home button **Going to sleep**, Siri ("SleepCtl
bedtime"), a Shortcuts automation (an NFC tag on the nightstand, a Sleep Focus), or the Watch
Ultra's Action button running that shortcut. It starts the nightstand sensors, launches the Watch
app into its overnight session (`HKHealthStore.startWatchApp`), and starts the bed's bedtime curve.
"I'm awake" stops them; the nightstand monitor also stops by itself after 14 h.

## Covering the whole night (2026-12-15)

The Watch streamed only 01:37-06:28 of a 23:00-07:21 night. Three things now close and show gaps:

- **Off the wrist.** watchOS gives apps no wrist detection, so the Watch decides from its own
  session (`ios/Shared/NightCoverage.swift` `WristCheck`): no heart rate for 10 min AND no real
  movement in those 10 min is "off the wrist"; only a heart rate puts it back on. Every window
  carries `worn`. Off the wrist, `/watch/ingest` stores the windows as not worn (no actigraphy, no
  live heart rate), so a Watch on the nightstand is never read as a sleeper lying deeply still;
  `/status.watch_stream` says `worn: false, live: false`. This lives in the Watch's own link
  record (`wearable_link:apple_watch`), not the shared one the daemon ends a session on.
- **The phone stands in.** The nightstand phone's sonar runs whenever the Watch isn't covering
  the night (no worn window for 5 min, off the wrist, or no wrist motion for 10 min:
  `services.sonar_directive`) and stops once it is back. The bedtime routine always starts the
  phone's sensors; on a night started elsewhere, opening the app starts them (iOS allows the
  microphone to start only in the foreground). The sonar's breathing reaches the live stage even
  when a flat wrist trace is also arriving (`biosignals.recent_breathing` falls back to it).
  Its echo is also a MOVEMENT input for the stager while no worn wrist band sends counts
  (`bridge.wrist_movement_live` false: no actigraphy for 3 min, or the band says it is off the
  arm): `daemon._sonar_movement_tick` -> `controller.note_sonar_movement`, labelled
  `phone_sonar`, confidence 0.5. Staging only (it can doubt or allow DEEP); it is never written
  to `frame.movement` or the actigraphy history, so wake detection, bed-exit and the session's
  end read what they read before. `sonar_movement` in the tick's log says when it is in play.
- **Gaps are visible.** `app/night_coverage.py`: minutes with the Watch, with the phone, with
  neither, off the wrist, and the longest gaps -- in the night export (`signal_coverage`), the
  morning card (`coverage`, and a sentence when the Watch missed 15 min or more) and the morning
  report.

## Limits

- Apple gives third-party apps no live blood oxygen, wrist temperature or ECG: those arrive in
  Health the next morning and feed learning, not minute-by-minute control.
- The Watch's overnight session costs roughly 10-15% battery on an Ultra; the iPhone should be
  on its charger.
- The Watch's per-batch samples are timestamped on arrival at the box (within 30 s).
