# Known issues: what broke, why, and how to know it again

Newest first. Run `python3 scripts/claude/triage.py` first; search here for what it says.
When you fix something, add an entry (date, symptom, cause, fix commit, guard, recognise).
Commits: `git show <sha>`.

## Open (as of 2026-12-31)

| Symptom | What is known | Where to look |
|---|---|---|
| `biomarkers.last_error` = "store: OperationalError" in the health report | A database error while storing markers; the run stops cleanly and resumes (c8925939). Only the error type is published. A locked database is the usual cause; not confirmed here. | `sleepctl/biomarkers/engine.py`, `tests/test_biomarker_engine.py` |
| Watch stream silent for about 8 days, until 12-31 | `wearable.hr_stage.age_s` about 700,000; night 2026-12-30 has a heart rate on 7% of in-night ticks. Verify on the next night that heart rate is back. | triage "Watch stream" / "heart-rate coverage"; `ios/Shared/AutoOpen.swift`, `ios/Watch/HeartStreamer.swift` |
| iPhone app crashes, signal 6, builds 680, 690, 800 (12-21, 12-24, 12-30) | Same frame offsets each time (an uncaught ObjC/C++ exception reaching abort, from UIKit/Foundation). Not symbolicated. | `app_crashes.recent` in the health report; `dashboard/api/app/app_crashes.py` |
| Two shortened workouts in the random-day tests (`fuzz_day` seeds 7 and 8): a 71-minute workout credited 46 and 55 minutes | Reported from that run; the `fuzz_day` harness is not in this repository, so reproduce it before fixing. | `sleepctl/learning/workouts.py`, `tests/test_workouts_clean.py` |
| DREAMT training blocked: PhysioNet answers 403 | Credentialing and the data use agreement must both be approved. Owner's step, not a code bug. | `dreamt` block; `docs/DREAMT_TRAINING.md` |
| Playbook `calendar_ics_unreachable` matches | The calendar check says no calendar is configured. The match is a keyword search for "ics" (also found inside "diagnostics") or "calendar", plus any fetch/timeout/404 text: likely a false match. | `sleepctl/diagnostics_playbook.py`, `tests/test_diagnostics_playbook.py` |
| Live sleep stages not trusted to steer (0 of 7 nights at kappa 0.4) | Expected behaviour of the trust gate until the stager improves. | `controller.staging_trust`; `docs/LIVE_STAGING_EVAL.md` |
| Armed pre-emption never engaged on 2026-12-30 (967 ticks); one 15.3 h session on 12-26 | Health checks `preemption_ran`, `preemption_dead_zone`, `session_span` warn. Cause not established. | `sleepctl/controller/wake_risk.py`, `sleepctl/controller/bed_exit.py` |

## Fixed

### 2026-12-31 · Off was sent once: with the internet down the bed stayed on
- Cause: Power off, Emergency stop and Away had one attempt.
- Fix 82242fa3: sent until the bed reads off; one push if it doesn't. Guard: `dashboard/api/tests/test_off_owed.py`.
- Recognise: bed warm or cold hours after "off"; an off-owed push.

### 2026-12-31 · Toward morning the bed jumped
- Cause: the evening cap, the 03:30 limit and the after-deep-sleep catch-up applied in one step.
- Fix 82242fa3 (with 24712904: bedtime and morning temperatures learned apart). Guard: `tests/test_bedtime_to_morning.py`.
- Recognise: a sudden temperature step in the night's `raw_samples.commanded_level`.

### 2026-12-31 · "You're home" on someone else's Wi-Fi
- Cause: any web server at the box's LAN address (a router) counted as the bed's computer.
- Fix 1f79a99f. Guard: `ios/Tests/AutoOpenTests.swift`.
- Recognise: home-only behaviour (Watch opening, Live Activity) while away.

### 2026-12-31 · An impossible workout duration skewed insights
- Cause: duplicates and a workout left running were believed.
- Fix 1caca59f, 18c78991. Guard: `tests/test_workouts_clean.py`.
- Recognise: a day's training load far above usual.

### 2026-12-31 · A temperature set by day became endless Manual (91 F on an empty bed all day)
- Cause: an app temperature with no night running had no end.
- Fix 9f6d4a22: held for its window, then Auto; Manual on an empty bed ends after 3 h outside bedtime. Guard: `dashboard/api/tests/test_bed_prep.py`.
- Recognise: `app_hold` or Manual still in force at bedtime.

### 2026-12-31 · The Watch app kept opening by itself
- Cause: a workout session left running (failed start, update, crash), and opening without a night.
- Fix 854ee13c, merged in 0addd827. Guard: `ios/Tests/AutoOpenTests.swift`.
- Recognise: Watch app on screen by day; `watch_problem` note.

### 2026-12-27 · The bed buzzed at 07:36 with no Stop button
- Cause: an alarm set in the Eight Sleep app was cleared here but left on the Pod as "not ours".
- Fix c1f8bc17 (and cf49e7fb: "off" is retried and confirmed). Guard: `dashboard/api/tests/test_alarm_off_everywhere.py`, `tests/test_pod_ring.py`.
- Recognise: `controller.bed_alarm.state` = `still_on`.

### 2026-12-26 · Learned heating and cooling speeds thrown away after each restart
- Cause: every start read the empty configured side once, then "moved" sides.
- Fix 31691a32. Guard: `dashboard/api/tests/test_bed_delivery_daemon.py`, `test_pod_epoch.py`.
- Recognise: speeds reset right after a deploy.

### 2026-12-26 · Split sides claimed a temperature it could not send
- Cause: one Eight Sleep account on both sides; Eight Sleep's schedule also took the other side.
- Fix 566e4483. Guard: `tests/test_split_sides.py`.
- Recognise: `controller.split_sides` = `refused` or `not_following`.

### 2026-12-25 · The first update with the replay check went ahead unchecked
- Cause: the copy of the database restarted on every write and never finished.
- Fix d41e676f, 4f5499fb (slow computer). Guard: `dashboard/api/tests/test_update_gate.py`, `tests/test_watchdog_replay_gate.py`.
- Recognise: `replay_gate` missing or WARN `out_of_time`.

### 2026-12-25 · Auto warmed past what you would accept; an empty bed stayed on
- Fix dd56b65e: `auto_max_f` limit; side off when nobody gets in. Guard: `dashboard/api/tests/test_auto_limit.py`, `test_bed_rest.py`.
- Recognise: commanded level above `/status auto_limit`.

### 2026-12-25 · False bed warnings and stored levels fighting ours
- Cause: the Pod applied its own stored phase levels; warnings judged the wrong value.
- Fix 6fdaf3b6, 70246fa1, 72fd5d75. Guard: `dashboard/api/tests/test_bed_false_alarms.py`, `test_bed_report.py`.
- Recognise: `pod_guard.reasserts_24h` above 0.

### 2026-12-23 · After turning it cooler, the bed warmed past it again
- Cause: the cooler ceiling stopped at the comfort band; offsets and clamps applied after it.
- Fix f1a95199, 73803362 (cold Manual kept). Guard: `tests/test_cool_after_hold.py`, `dashboard/api/tests/test_cool_after_hold_daemon.py`.
- Recognise: two cooler changes in one night.

### 2026-12-23 · Held temperature missing when the phone was in another time zone
- Fix 222d694f (the box sends the UTC offset). Guard: `ios/Tests/HeldTempTests.swift`.

### 2026-12-17 · Dial +/- landed somewhere else; the app stayed on "Sent"
- Cause: the box counted the taps from its own base, not the level the dial showed.
- Fix cf1148ee (`from_f`). Guard: `dashboard/api/tests/test_command_spec.py`, `test_control_contract.py`.

### 2026-12-17 · Data tab showed only its loading bar
- Cause: no (metric, ts) index on Apple Health rows; biomarker backfill ran inside the API.
- Fix 489bf445, 675fd8c3, later d2564e4f (stored replies). Guard: `dashboard/api/tests/test_read_indexes.py`, `test_read_queue.py`.
- Recognise: `api_reads` slow entries in the health report.

### 2026-12-17 · Biomarkers all "Not available yet"
- Cause: progress saved only at the end; a restart or "database is locked" lost the run.
- Fix c8925939. Guard: `tests/test_biomarker_engine.py`.
- Recognise: `biomarkers.last_error`, `coverage.days_stored` not growing.

### 2026-12-17 · A late Eight Sleep stage label locked steering out
- Cause: the Pod's hypnogram runs 30-40 min behind and was read as "now".
- Fix 63767d69. Guard: `tests/test_live_sources.py`, `tests/test_steer_delivery.py`.
- Recognise: `staging_consensus.live_sources` note; trust gate failing every night.

### 2026-12-16 · macOS CI jobs never picked up; half the runs "failed"
- Cause: GitHub's Mac pool. Fix 47f830dd, cd65b2f0: one Mac per push, `ci-retry.yml`, other images on retries.
- Recognise: annotation "not acquired by Runner" or "lost communication"; `scripts/claude/watch_run.sh` tells it apart.

### 2026-12-16 · iOS build broke after merging parallel branches
- Cause: two top-level Swift types with one name. Fix 5c9b4437, guard 078aeb9b (`ios/scripts/dup_types.py`, job `names`).

### 2026-12-16 · Simulator taps hit nothing ("screen didn't open")
- Cause: tapping before the screen settled, permission sheets over it, rows under the status bar.
- Fix 86c1749e, 2b1a76a0, 7f56beef. Read `ios/CLAUDE.md` before changing UI tests.
