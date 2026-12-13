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

## Limits

- Apple gives third-party apps no live blood oxygen, wrist temperature or ECG: those arrive in
  Health the next morning and feed learning, not minute-by-minute control.
- The Watch's overnight session costs roughly 10-15% battery on an Ultra; the iPhone should be
  on its charger.
- The Watch's per-batch samples are timestamped on arrival at the box (within 30 s).
