# Biosignals from the Watch and the iPhone

Signals the Watch and the iPhone can measure, beyond heart rate and movement counts
(`NIGHT_SENSORS.md`), and where each one ends up. Code: `sleepctl/signals/` (numpy signal
processing, no new dependencies), `sleepctl/learning/biosignals.py` (store and fusion),
`POST /signals/ingest`. Tests: `tests/test_signals.py`, `tests/test_biosignals.py`,
`dashboard/api/tests/test_biosignals_api.py`.

## What is measured

| Signal | Device and how | Chunk kind | Goes to |
|---|---|---|---|
| Breathing rate and regularity | Watch accelerometer averaged to 5 Hz: the wrist on the chest or mattress rocks with each breath | `wrist_acc_lf` | the frame's breathing rate when nothing else has one (onset, staging); airway report; morning card |
| Breathing pauses (10–120 s while still) | same | `wrist_acc_lf` | `breath_pause` night events (source `derived`) → an awakening after one is caused by "breathing", not the bed (no cold-limit ratchet, kept out of comfort learning); disruptors; airway (pauses/h) |
| Sleeping position and turns | wrist angle each minute, clustered over the night | `wrist_acc_lf` | `turn` events; airway: snoring by position ("positional snoring") |
| Beat-to-beat intervals from the wrist | the Watch's fast accelerometer (CMBatchedSensorManager, 800 Hz → 100 Hz), 30 s windows while still: each heartbeat jolts the wrist (ballistocardiography) | `wrist_bcg` | `rr_intervals` (source `watch_bcg`), so the autonomic rescorer, SleepECG and the consensus get beats without a strap |
| Apple's own beat series | HealthKit heartbeat series (the Watch's background HRV readings) | `beats` | `rr_intervals` (`apple_hrv`) |
| ECG | any ECG you take on the Watch, read from Health (512 Hz voltage); never prompted | `ecg` | beats + a morning check (RMSSD) |
| Fingertip pulse | optional 60 s check: finger over the iPhone camera, light on | `camera_ppg` | beats + morning check |
| Breathing with no Watch | iPhone sonar: an inaudible 19 kHz tone from the speaker; the echo's phase moves with the chest (I/Q at 10 Hz). Only when the box says no Watch data came in 10 min | `sonar` | same as wrist breathing (rate, pauses) |
| Body movement with no Watch | the same sonar echo: energy ABOVE the breathing band (> 1.5 Hz, 5 s blocks) against the last half hour's own still level; a turn spins the echo through whole wavelengths. A LOW-confidence stand-in for wrist counts (`sleepctl/signals/sonar_motion.py`, `biosignals.recent_sonar_movement`) | `sonar` | staging only, and only while no worn wrist band sends counts: a movement in the last minutes doubts an unsure DEEP / blocks the deep signature; 5 still minutes with breathing in the echo can stand in for stillness. Never `frame.movement`: it cannot call you awake, end a night or feed bed-exit. Logged for the personal stager (`sonar_move*`) |
| Snore → silence → gasp | iPhone loudness once a second (below 4 kHz, so the sonar tone never counts) | `audio_level` | `breath_pause` events; airway report |
| Automatic stand test | when you get out of bed: the Watch keeps streaming 3 min after "I'm up"; the box finds the first walking after a still spell and reads the heart rate's jump | (actigraphy + HR) | morning check → readiness (a rise ≥ 8 bpm over your usual costs points) |
| Overnight heart-rate dip | sleep HR vs. the day's | – | readiness (< 10 % dip) |
| Fitness | VO2max, 1-min heart-rate recovery, workouts → acute/chronic training load | Health | readiness (load ≥ 1.3 → advice for more sleep) |
| Last meal | "I just ate" / "Snack" on Today | `POST /meal` | disruptors: "Ate after 21:00" |
| Cycle phase | Health menstrual flow | Health | disruptors: "second half of your cycle" (steering not changed) |

## When the Watch samples beats more often

`/watch/ingest` replies with `capture.bcg_every_s` (`services.bcg_directive`): 3 min before the
alarm (finding light sleep), for 20 min after an awakening, and while falling asleep; 5 min on
nights with no live heart rate; 10 min otherwise; 30 min when a chest strap already streams beats;
none outside a session.

## Better beat-to-beat data

The Watch never shares its raw optical signal. For a continuous beat stream, a Polar H10 chest
strap works with the existing forwarder (`scripts/verity_forwarder.py`) through the standard heart
rate service: set `SLEEPCTL_VERITY_ADDRESS` in `deploy\.env` to the strap's address. The box then
asks the Watch for heartbeat windows only every 30 minutes.

## Limits

- Wrist breathing and beats need stillness; a moving window is skipped, never guessed.
- The sonar's echo depends on the phone's volume and distance (within about an arm's length).
- Sonar movement is tested on synthetic echoes only (2026-12-16). It also sees a bed partner, a
  pet or a fan, and its thresholds have not been checked against a recorded night; that is why
  it only ever argues about DEEP, and why the bed's own live movement outranks it.
  Turn it off in Settings if you or a pet can hear 19 kHz.
- Pauses here are screening signals, not a sleep-apnea test. The airway report says when a sleep
  study is worth asking about.
