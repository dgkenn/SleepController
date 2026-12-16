# Biosignals from the Watch and the iPhone

Signals the Watch and the iPhone can measure, beyond heart rate and movement counts
(`NIGHT_SENSORS.md`), and where each one ends up. Code: `sleepctl/signals/` (numpy signal
processing, no new dependencies), `sleepctl/learning/biosignals.py` (store and fusion),
`POST /signals/ingest`. Tests: `tests/test_signals.py`, `tests/test_biosignals.py`,
`dashboard/api/tests/test_biosignals_api.py`, `dashboard/api/tests/test_signals_rr_runs.py`.

## What is measured

| Signal | Device and how | Chunk kind | Goes to |
|---|---|---|---|
| Breathing rate and regularity | Watch accelerometer averaged to 5 Hz: the wrist on the chest or mattress rocks with each breath | `wrist_acc_lf` | the frame's breathing rate when nothing else has one (onset, staging); airway report; morning card |
| Breathing pauses (10–120 s while still) | same | `wrist_acc_lf` | `breath_pause` night events (source `derived`) → an awakening after one is caused by "breathing", not the bed (no cold-limit ratchet, kept out of comfort learning); disruptors; airway (pauses/h) |
| Sleeping position and turns | wrist angle each minute, clustered over the night | `wrist_acc_lf` | `turn` events; airway: snoring by position ("positional snoring") |
| Beat-to-beat intervals from the wrist | the Watch's fast accelerometer (CMBatchedSensorManager, 800 Hz → 100 Hz), 30 s windows while still: each heartbeat jolts the wrist (ballistocardiography) | `wrist_bcg` | `rr_intervals` (source `watch_bcg`), so the autonomic rescorer, SleepECG and the consensus get beats without a strap |
| Continuous wrist beats (5 min) | the same fast accelerometer, one unbroken 5-min run every 30 min while asleep, started while you lie still; sent as 60-s parts sharing `meta.run_t0` (+ `part`, `parts`, `hr_bpm`, `pim_2s`) | `wrist_bcg_run` | stitched, the BCG detector run over 30-s windows overlapping 5 s → `rr_runs` (`watch_bcg_run`): a contiguous RR series for the beat-pattern biomarkers; `rr_intervals` (`watch_bcg`) once the last part is in |
| Apple's own beat series | HealthKit heartbeat series (the Watch's background HRV readings), incl. the history backfill (up to 3 years; this kind and `ecg` are accepted back 1200 days, others 14) | `beats` | `rr_intervals` (`apple_hrv`), `rr_runs` |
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

## Contiguous beat runs: `rr_runs`

The beat-pattern biomarkers (deceleration capacity, heart-rate fragmentation, DFA α1,
cardiopulmonary coupling) need unbroken beat-to-beat series of 5 minutes or more. Every
beat-producing chunk files its beats with their measured times in the `rr_runs` table
(`t0` first beat, `t1` last, `source`, beat offsets), split wherever an interval is not one
plausible beat (outside 250–2500 ms). Read them with

    from app.bridge import rr_runs          # = sleepctl.learning.biosignals.rr_runs
    rr_runs(conn, start_ts, end_ts) -> [[(t, rr_ms), ...], ...]

one list per run, oldest first, `t` = unix time of the beat that ENDS the interval, clipped to the
window. `rr_run_records(conn, start_ts, end_ts, sources=None)` gives the same runs as dicts with
`source`, `t0`, `t1`, `n` and `exact`. Sources: `watch_bcg_run` (the 5-min runs), `watch_bcg`
(30-s windows), `apple_hrv`, `apple_ecg`, `camera_ppg` (exact); for a source with no exact run in
the window (the Verity / H10 strap, history from before rr_runs) runs are rebuilt from
`rr_intervals`: a batch continues a run when its first beat lands within 2 s of where the run got
to, and the times then advance by the intervals themselves. Runs are raw: a missed or extra beat
inside 250–2500 ms is the reader's to edit. Runs of different sources can overlap (strap + Watch).

Uploads are idempotent: a chunk already stored (same `t0`, kind, source and length) is skipped
(`duplicates` in the reply) and its beats are not filed again; `rr_intervals` also refuses a batch
of beats it already has (same source and count, last beat within 10 ms). The runs' raw 100 Hz
samples are kept 60 days (`RUN_RAW_KEEP_D`), their beats for good.

### Duty cycle and battery

`capture.bcg_run_every_s` (`services.bcg_directive`): 1800 s while a session is past falling
asleep; 0 while falling asleep, outside a session, or while a chest strap streams beats (it is
continuous already). An older box that does not send it: every 30 min after the first 30 min.
The Watch starts a run only when still and worn, not during the 3 min after "I'm up", never
together with a 30-s window (the run counts as one). Switch: Watch → "5-min heart runs" (default
on; `watch.beatRuns`).

Cost: the 800 Hz accelerometer 1/6 of the time asleep (≈ 70 min a night) on top of the 30-s
windows' ≈ 5 %, about 2.5 MB uploaded a night in 18,000-value parts. Estimated 2–4 % of an Apple
Watch Ultra's battery a night on top of the overnight session; not yet measured: compare the
morning `battery_pct` the Watch sends with `/watch/ingest` on nights with the switch on and off.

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

## Apple Health history and the kinds read (ios/App/HealthSync.swift)

Anchored queries (new samples only) start 14 days back. Once per install / per backfill version,
`HealthSync.backfill` reads every kind back 3 years, newest week first, one week per HealthKit query,
1000 samples per `POST /apple/shortcut` (flag `backfill: true`: the box does not force the
morning-consensus rerun per batch) and Apple's beat series / ECGs through `/signals/ingest`. A
cursor per kind moves only after a week reached the box, so it resumes where it stopped; failures
(box away, Health locked) back off 1, 2, 4 … min up to 6 h. It runs detached at utility priority
after a full sync (launch, "Sync now", background refresh), at most 90 s per go, and only once
Health's permission sheet has been answered for every kind. The box upserts on (time, metric),
so a re-sent week is stored once.

Kinds added 2026-12-16 (stored metric = kind unless noted): `walking_speed` (m/s),
`walking_step_length` (m), `walking_asymmetry` (%), `walking_double_support` (%),
`walking_steadiness` (%), `walking_heart_rate_average` (bpm), `six_minute_walk_distance` (m),
`apple_exercise_time` (min), `apple_stand_time` (min), `headphone_audio_exposure` (dBA),
`physical_effort` (kcal/hr/kg ≈ METs), `heart_rate_recovery_one_minute` (bpm; stored as
`heart_rate_recovery`, as before), `sleeping_breathing_disturbances` (iOS 18; stored as
`breathing_disturbances`, as before).

## Limits

- Wrist breathing and beats need stillness; a moving window is skipped, never guessed.
- The sonar's echo depends on the phone's volume and distance (within about an arm's length).
- Sonar movement is tested on synthetic echoes only (2026-12-16). It also sees a bed partner, a
  pet or a fan, and its thresholds have not been checked against a recorded night; that is why
  it only ever argues about DEEP, and why the bed's own live movement outranks it.
  Turn it off in Settings if you or a pet can hear 19 kHz.
- Pauses here are screening signals, not a sleep-apnea test. The airway report says when a sleep
  study is worth asking about.
