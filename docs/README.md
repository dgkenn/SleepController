# Documentation index

`docs/` grew incrementally with no index, so this page is the entry point: every doc, grouped by
purpose, with a one-line description. Anything known to be **STALE** or superseded is marked
inline — read the note before trusting that document on its own.

Start with the top-level **[../README.md](../README.md)** (what the system is, how to run it) and
**[../DESIGN.md](../DESIGN.md)** (the original full architecture/design spec — still broadly
accurate, but DESIGN.md itself says its learning-algorithm section is "the v1 foundation" and
defers to the focused docs below for current detail).

## Control law & in-night algorithms

How the controller decides what temperature to run, reconciles competing goals, and learns.

| Doc | What it covers |
|---|---|
| [CONTROL_LAW.md](CONTROL_LAW.md) | The single source of truth for "is the learning grounded and are the conflicts reconciled": the evidence-based per-mode ideal architecture, how one `ThermalIntent` is chosen per tick, how each learner owns a distinct knob, and the deviation→°F law. Every claim pinned by `tests/test_control_law.py`. |
| [AUTOPILOT.md](AUTOPILOT.md) | **Current.** The research temperature curve that learns every night: three phases (early / middle / late) around your neutral, scored by phase each morning, one Poisson curve per phase, Thompson sampling on the least certain phase. The dose trial and the "Auto:" experiments stand down while it is on. |
| [THERMAL_SCHEDULE.md](THERMAL_SCHEDULE.md) | The night's temperature schedule (2026-12 review): offsets from the personal neutral per phase, the night floor, cold rescue, the pre-wake ramp, and why cooling as prevention is off for this user. |
| [THERMAL_STRATEGY.md](THERMAL_STRATEGY.md) | **New (2026-12-16).** Each temperature signal's job: last night's wrist → tonight's starting offset (warm-only until validated), the room's fall → warmth ahead of it, a cold room → earlier/stronger wake warm-up and onset pre-warm, fever → wider warm side and no comfort learning. Bounds, gates; the bed-surface closed loop LIVE as a steady hold around a level you chose (Manual, or your change held in Auto) and in SHADOW for Auto's own steering, with the criteria for switching that live. |
| [IDEAL_NIGHT.md](IDEAL_NIGHT.md) | The 2026-12 audit of what tonight *should* look like from onset to the alarm (literature on cycles, homeostatic deep sleep, back-loaded REM), how deviation is detected, the staging trust gate and what the steerer does about it. |
| [RESTORATIVE_SLEEP.md](RESTORATIVE_SLEEP.md) | What a night should be scored on: total sleep, then continuity, then regularity, with stages as floors in minutes against the alarm-truncated template. Applied to `sleepctl/benchmarks.py` on 2026-12-02. |
| [ARCHITECTURE_STEERING.md](ARCHITECTURE_STEERING.md) | Design brainstorm + shipped status for the in-night "keep you in the most favorable sleep state" controller (acquire deeper / defend the state you're in), plus the full ML feature taxonomy across onset/maintenance/wake/architecture. |
| [SELF_LEARNING.md](SELF_LEARNING.md) | The three-phase nightly learning loop (onset, maintenance, wake), the in-night favorable-state controller, the causal n-of-1 deepen/lighten A/B, the wake-causation audit, and the personalized awakening-precursor model. The "what's still open" list here is honest about gaps (CBT-I and nap onset-anchoring both cross-linked). |
| [AWAKENING_PREVENTION.md](AWAKENING_PREVENTION.md) | **Background:** cooling-based pre-emption is off for this user (see THERMAL_SCHEDULE.md). Design + evidence for predicting and pre-empting awakenings on ~60s cloud data — what's possible, what's fundamentally not, and the thermal direction reconciled for a hot sleeper. |
| [MAINTENANCE_STRATEGY.md](MAINTENANCE_STRATEGY.md) | **Background:** cooling-based pre-emption is off for this user (see THERMAL_SCHEDULE.md). Evidence rationale for predictive pre-emption + the older forensics/n-of-1 experiment engine (`sleepctl/experiments.py`). Cross-links the newer, narrower THERMAL_DOSE_RESPONSE.md trial. |
| [THERMAL_DOSE_RESPONSE.md](THERMAL_DOSE_RESPONSE.md) | **New.** The n-of-1 randomized trial (`sleepctl/ml/thermal_trial.py`) that tests a comfort-clamped maintenance-offset ladder — including *warming* arms, motivated by Raymann 2008 — to find this user's personal optimum. On since 2026-09-20; stands down while Autopilot is on (see AUTOPILOT.md); block-randomized by night type; refuses to name a winner on thin data. |
| [WAKE_SCIENCE.md](WAKE_SCIENCE.md) | The smart-wake subsystem: why *when* you wake matters more than *how*, the dawn-light dose, vibration rhythm, readiness/caffeine guidance — plus the ultradian-cycle-predictor trajectory fix (predictor is now fed all night, not just inside the wake window). |
| [NAPS_AND_INDUCTION.md](NAPS_AND_INDUCTION.md) | **New.** Nap strategy selection (POWER/CYCLE/TRAP) and the on-demand "help me fall asleep" warm→cool induction cascade. Documents what's shipped today (button-press-anchored nap duration) vs. the **planned** onset-anchored redesign — check the code before assuming the planned section has landed. |
| [SHORT_SLEEP.md](SHORT_SLEEP.md) | Optimizing for the user's dominant regime: chronically short sleep from a fixed early wake. The inverse bedtime calculator, chronic-shortfall tracking, catch-up naps. |
| [SLEEP_DEPRIVATION.md](SLEEP_DEPRIVATION.md) | The cross-shift planner for rotating/on-call schedules: proactive sleep banking, anchor sleep, post-call recovery safety. |
| [CBTI.md](CBTI.md) | **New.** Advisory-only CBT-I sleep-window guidance (`sleepctl/cbti.py`) — sleep restriction / stimulus control, computed and explained, never enforced. Shift-safety guards refuse to recommend restriction before on-call duty or when already sleep-deprived. |
| [DATA_CENTER.md](DATA_CENTER.md) | **New.** The app's night-and-day data center: the exact shapes of `GET /datacenter/last-night`, `/today`, `/trends`, `/drivers` (personal factor x outcome effects with CIs and small-n gating), `/records`, `/night-timeline` (one night on one 1-minute grid, with markers) and `/system` (health, Pod, learning in one read), and the paced, read-only Eight Sleep history backfill. The iOS app relies on these shapes. |
| [DATA_CENTER.md](DATA_CENTER.md) | **New.** The app's night-and-day data center: the exact shapes of `GET /datacenter/last-night`, `/today`, `/trends`, `/drivers` (personal factor x outcome effects with CIs and small-n gating) and `/records`, and the paced, read-only Eight Sleep history backfill. The iOS app relies on these shapes. |
| [INSIGHT_SPINE.md](INSIGHT_SPINE.md) | **New (2026-12-16).** The five shared pieces every feature reads the data center through: one baseline service, one definition of a good night (outcome vector, night score, coverage), the evidence gate on nudges, the ranked insight feed (`GET /insights/feed`, `/insights/now`) and the closed loop from a confirmed driver to an experiment and back. Contracts the iOS app relies on, the `GET /tonight/context` shape the controller wiring will read, tunables, and the one thing that changes for the bed (Autopilot's reward, with its safeguards). |

## Sensing & hardware

The physical devices, their data paths, and field-debugging notes.

| Doc | What it covers |
|---|---|
| [VERITY_RESEARCH.md](VERITY_RESEARCH.md) | Polar Verity Sense: accuracy research, the PMD BLE implementation (HR/PPI/ACC, never SDK mode), the Verity-specific data-quality guards (frozen-HR / not-worn), and raw RR-interval + actigraphy persistence (400-day retention) and why it's irreplaceable. |
| [POD3_UPGRADE.md](POD3_UPGRADE.md) | **Current hardware.** The Pod 2 → Pod 3 move (November 2026): what the controller already handles on the stock Pod 3 (two Pods on one account, the Pod's stages as a rater, presence-started nights, the vibration alarm), the setup steps, and the stock-vs-free-sleep signal comparison. |
| [APPLE_WATCH.md](APPLE_WATCH.md) | Getting Apple Watch data out without a HealthKit cloud API: live heart rate during the night over Wi-Fi (Health Data Server) or Bluetooth broadcast, the full night after waking (Shortcuts / Health Auto Export), the three-way comparison and AutoSleep. |
| [../deploy/VERITY_SENSOR.md](../deploy/VERITY_SENSOR.md) | *(Lives in `deploy/`, not `docs/` — linked here for discoverability.)* Setup/run instructions for the Verity forwarder. **Its quoted stager accuracy numbers (κ≈0.31/0.33) are stale** — superseded by the smoothed-HMM pipeline's numbers in [WHAT_THE_STAGER_IS_FOR.md](WHAT_THE_STAGER_IS_FOR.md) (κ 0.436/0.450). |
| [ALTERNATIVE_SENSORS.md](ALTERNATIVE_SENSORS.md) | **STALE recommendation ranking** (kept for background). Surveys non-Eight-Sleep sensors (Emfit, Withings, wearables) for when the Pod has no Autopilot membership. Its #1/#2 picks (Emfit, Withings) were never built; the project instead went deep on its #3 pick (Polar Verity Sense) — see VERITY_RESEARCH.md for what actually shipped. |
| [PASSIVE_CAPTURE.md](PASSIVE_CAPTURE.md) | **Obsolete (Pod 2 era).** The two zero-device-risk paths to faster-than-cloud data: passive network capture (unresolved, likely TLS-pinned) vs. wearable fusion (the path that was built out — see VERITY_RESEARCH.md). |
| [TIER1_RAW_CAPTURE.md](TIER1_RAW_CAPTURE.md) | **Obsolete (Pod 2 era); the `raw_capture` stub is removed.** Verdict: intercepting the Pod's own raw sensor upload is a no-go without rooting the device, and Pod 2 cannot be rooted. Explains why ~60s vitals is the floor everywhere for this hardware. |
| [THERMAL_LATENCY.md](THERMAL_LATENCY.md) | **Pod 2.1 numbers** (the Pod 3's are `POD3_MEASURED_CALIBRATION` in `sleepctl/controller/thermal_latency.py`). Empirical measurements of how long the bed actually takes to reach a commanded temperature (warming ≫ cooling, state-dependent) — required reading before tuning any lead-time/pre-compensation logic. |
| [THERMAL_WATER_LOOP_DEBUGGING.md](THERMAL_WATER_LOOP_DEBUGGING.md) | Field runbook for "heating/cooling feels weak": telemetry-vs-physical diagnosis tree, the air-bound water loop failure mode, and the "three controllers fighting over the setpoint" symptom. |
| [PRIMING_HANDOFF.md](PRIMING_HANDOFF.md) | **Obsolete (Pod 2 era).** Handoff brief for the Pod 2's perpetual-priming issue: why it is an actuator (water loop) problem, not a sensor one. Superseded by POD3_UPGRADE.md. |

## ML, data & the wearable stager

| Doc | What it covers |
|---|---|
| [BIDSLEEP_TRAINING.md](BIDSLEEP_TRAINING.md) | **New.** The shipped HR / HR+motion stager is now trained on PhysioNet BIDSleep (253 Apple Watch nights, ODC-By 1.0) plus sleep-accel: how to download, reduce and retrain (`scripts/bidsleep_reduce.py`, `scripts/train_bidsleep.py`), attribution, and the comparison with the old sleep-accel-only weights on held-out subjects (smoothed κ 0.361 → 0.454, deep recall 0.41 → 0.70), plus replays of the user's own nights. This supersedes the model metrics quoted in WHAT_THE_STAGER_IS_FOR.md. |
| [WHAT_THE_STAGER_IS_FOR.md](WHAT_THE_STAGER_IS_FOR.md) | Why the wearable stager should be optimized for wake-vs-sleep and deep-vs-not-deep, not 4-class kappa (with a concrete case where chasing 4-class kappa picked a worse model). Includes the current shipped model's metrics (4-class κ 0.436, wake κ 0.450, deep-minutes MAE 23.0 min, onset MAE 5.4 min, leave-subjects-out) and the `state_estimator` overlay that lets a stage-less wearable feed drive the controller. |
| [PERSONALIZATION_FINDINGS.md](PERSONALIZATION_FINDINGS.md) | A measured negative result: label-free per-person adaptation of the stager doesn't help (and some mechanisms actively hurt). Explains why raw RR/actigraphy persistence (see VERITY_RESEARCH.md) exists — it's what a real across-nights personalization test needs, and it can't be recovered retroactively. Includes the open-dataset survey (BOAS, DOD-H, BIDSleep, etc.). |
| [STAGING_GROUND_TRUTH.md](STAGING_GROUND_TRUTH.md) | Which stager is "true" until EEG nights exist: Apple as the reference rater (with its known deep under-call), Eight Sleep / OpenVitals / AutoSleep earning votes by agreeing with it, and correlated sources never voting twice. |
| [ALGORITHM_RESEARCH.md](ALGORITHM_RESEARCH.md) | November 2026 survey of ready-made algorithms for Apple Watch sleep data, graded by evidence (A/B/C), and what was adopted for staging, overnight recovery, the strain/illness flag and personal thermal tuning. |
| [LIVE_STAGING_EVAL.md](LIVE_STAGING_EVAL.md) | The live staging path scored against EEG: held-out BIDSleep nights replayed tick by tick through every post-processing step (wake override, rescorer, deep corroboration, hypnogram constraint, stage hold) by `scripts/eval_live_staging.py`. |
| [DREAMT_TRAINING.md](DREAMT_TRAINING.md) | Training the beat-interval (HRV) stager on DREAMT (PhysioNet, credentialed; 100 PSG nights with wrist IBI), including the box's automatic `scripts/dreamt_pipeline.py` route. Raw data never leaves the machine. |
| [MESA_TRAINING.md](MESA_TRAINING.md) | Training the beat-interval stager on MESA Sleep (NSRR, data use agreement; 2,056 home PSGs with a pulse-oximeter pleth): the access request, the token, and the pipeline. |
| [BIOMARKERS.md](BIOMARKERS.md) | **New.** Personal biomarkers from stored data (deceleration capacity, fragmentation, DFA alpha1, HRV stability, CPC, respiratory rate, SpO2, sleep regularity, rest-activity rhythm, HR cosinor, gait, daylight, noise): how each is computed, its verified evidence, limits, your own 30/90-day baselines, and `GET /biomarkers`. |

## Operations, deploy & diagnostics

| Doc | What it covers |
|---|---|
| [DASHBOARD.md](DASHBOARD.md) | **Original v1 design doc** — architecture, auth, and data model are still accurate, but the API surface has grown since it was written (see the note at the top of the doc for what's not covered: thermal dose-response, CBT-I, learning phases, shift planning, nap/induce sessions, the `/diag*` surface). Treat `dashboard/api/app/main.py` as the source of truth for the current route list. |
| [DIAGNOSTICS_CLI.md](DIAGNOSTICS_CLI.md) | `sleepctl doctor` — the offline, data-side health check (schema, data volume/completeness, learner maturity, calibration, setpoint/config sanity, outcome trend). Distinct from the live-runtime `/diag*` surface below. |
| [PREFLIGHT_AND_MONITORING.md](PREFLIGHT_AND_MONITORING.md) | **New.** `sleepctl preflight` (GO/NO-GO for tonight — the one surface that catches dry-run mode and a dead API port), the silent-failure ledger (`sleepctl/degradation.py`: subsystems that fail every tick while every indicator stays green), and the `calibration` / `prevention_timing` checks. Also documents the offsite-backup re-rooting and forwarder log throttling. |
| [CLAUDE_REMOTE_OPS.md](CLAUDE_REMOTE_OPS.md) | Runbook for a fresh Claude session operating a live deployment remotely over the token-gated `/diag*` HTTP surface: discovery, health, known-issue playbook matching, remote actions (restart/reconnect/backup/self-test), and the self-update-and-redeploy flow with its threat model. |
| [AUTOMATION.md](AUTOMATION.md) | Hands-free nights from the iPhone sleep schedule: iOS Shortcuts automations (Wind Down, Bedtime, Waking Up) posting to `/api/automation/sleep` to arm the wake, start the onset program and end the night. |

## Notes on how this index was built

Every doc above was read in full and cross-checked against the current code (not just skimmed) as
part of a July 2026 documentation pass. Sections marked STALE were left in place rather than deleted
— they're still useful historical context — but should not be treated as current behavior without
verifying against the code first. If something in this repo contradicts one of these docs and isn't
already flagged, treat the code as authoritative and consider the doc due for another pass.

2026-12-02: added the docs written since (Autopilot, the Pod 3, Apple Watch, the staging and
training docs, the restorative-sleep and schedule reviews); their one-liners were taken from each
doc's own opening. The Pod 2 era docs now carry a dated banner saying what superseded them.
