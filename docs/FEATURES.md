# Feature catalogue

Every user-facing feature, where it lives, and how it is verified. Kept current with each
end-to-end test pass (the last one: 2026-12-04, see the bottom). Personal data never leaves the
box: everything marked **private** is login- or token-gated and absent from the public health
snapshot.

Legend for "in the app": Home, Tonight, Data, Learning, More (Report, Insights, Analytics,
Diagnostics, Admin, Settings, Import).

## 1. The night: temperature control

| Feature | What it does | Code | In the app |
|---|---|---|---|
| Sessions | A night starts on bed presence (19:00-05:00) or "help me fall asleep"; induction -> maintenance -> wake window -> idle; ends when you get up | `dashboard/daemon/live_daemon.py`, `sleepctl/loop/cycle.py`, `sleepctl/controller/controller.py` | Tonight (state), Home (bedtime view) |
| Falling-asleep warmth | Warm the bed to fall asleep, then cool once asleep (learned induction warmth) | `controller.py`, `learning/onset_tuning.py` | Tonight > Fall asleep & naps |
| Naps | Power / cycle / trap naps with a deadline | `controller/nap.py`, daemon `start_nap` | Tonight > Fall asleep & naps |
| Modes | Auto (the controller), Manual (your temperature), View | daemon `set_mode`; API `/tonight/mode` | Tonight |
| Temperature + / - | In Auto during a night: a held 60-min override, like the Eight Sleep dial, learned from; with no night running the same 60 min, then Auto (off if nobody is in bed; never Manual unless you choose Manual). Either way it is LOCKED for 60 min: checked every few seconds and put back whatever else moves the bed | daemon `_app_override`, `app_hold.py`; API `/tonight/temp`, `/tonight/temp/nudge` | Tonight, Home |
| Preheat +3 / Pre-cool -3 | Before you get in: the bed goes there at once, holds 90 min, then Auto; off if nobody came | daemon `bed_prep.py`; API `/bed/prep`, `/bed/prep/stop`; `/status` `bed_prep` | Watch, Bed |
| Bed off after you get up | Off once the bed has been empty for 30 min | daemon `bed_prep.py` | - |
| Bedtime and morning temperatures | Learned apart from the middle of the night, from what you set; Auto may go to 88 F toward morning (`auto_morning_max_f`) | `learning/comfort_revealed.py`, `controller/warm_limit.py` | Bed > Control |
| Autopilot | Research curve (early -0.5, middle 0, late +1.0 F around your neutral) that learns every night; changes start early by the bed's reach time + skin lag | `sleepctl/learning/autopilot.py`; daemon `_apply_autopilot` | Tonight > Autopilot card |
| No-signal curve | No live heart rate for 10 min (Watch off): onset assumed at your usual latency, then Autopilot's curve runs on the clock instead of holding; scored next morning from Apple or Eight Sleep stages against the onset it assumed | `SleepController._curve_tick`; `autopilot.score_night`; docs/NO_SIGNAL_CURVE.md | Home (line under the dial) |
| Bedtime curve | Cool to get in (dial −2, held from 20:00), rising to +3 over 12 min while you fall asleep, then the night curve; dials are settings | `SleepController._bedtime_curve_target`; daemon `_hold_pre_bed_level`; docs/BEDTIME_CURVE.md | Settings |
| Comfort neutral | Your measured neutral temperature (comfort calibration sweep) | `controller/thermal.py`, daemon comfort-cal | Settings / Admin |
| Cold-weather bias | Forecast-driven warmth; held through the night (never falls), survives a restart | daemon `_refresh_precomp`, `sleepctl/precompensation.py` | Tonight > How it's going |
| Room-aware comfort | The Pod's room sensor (up to 3 h old; else idle-water estimate, saved reading) sets the bias instead of the forecast: colder than your usual room -> warmer bed, by a slope learned from your dial changes and morning answers (prior 0.3 F/F, capped) | daemon `_refresh_room`, `sleepctl/learning/room_comfort.py` | Home (room line under the dial) |
| Snooze | One tap (Home bar while ringing; free-sleep double tap) stops the bed vibrating, turns the room lights, lamp and wake plug off and quiets the phone, then rings, lights and phones again after 9 min (1-30). A deadline inside the snooze is skipped; survives a restart; "I'm awake" ends it | daemon `_snooze` / `_tend_snooze`, `POST /tonight/snooze`, `SnoozeBar` | Home |
| Wake prevention | Sustained arousal signs warm the bed by a learned dose; heat signs hold; random withheld controls measure the effect | `controller.py` (pre-empt), `learning/prevention.py` | Tonight > How it's going, Learning |
| Pod guard | Keeps Eight Sleep's own schedule / Autopilot / Hot Flash off the bed; honours a person's change (held an hour); parks the Pod's phase levels at ours | daemon `_guard_pod`, `_park_phase_levels`; `adapters/eightsleep_direct.py` | Settings (toggle), Diagnostics |
| Power / away / prime | Eight Sleep app parity | daemon commands | Tonight > Bed controls |
| Emergency stop / safe default | Back to a safe temperature, controller paused | daemon `safe_default`, `stop` | Tonight |
| Safety guardrails | 55-110 F bounds, slew limits, data-quality gating | `controller/thermal.py`, `/safety/*` | Tonight > How it's going |

## 2. Waking up

| Feature | What it does | Code | In the app |
|---|---|---|---|
| Smart alarm | Pick a time; it wakes you in the window when you surface or are in light sleep (never from deep); the deadline always fires | `controller/wake_orchestrator.py`; daemon `set_wake` | Tonight > Smart wake |
| Eight Sleep alarm sync | An alarm set in the Eight Sleep app arms the smart wake; the Pod's alarm holds the deadline | `loop/cycle.py` `pending_alarm` | Tonight |
| Usual-wake arm | No alarm by 20:00: your usual wake time, warm-up only, never a buzz | daemon `_arm_usual_wake`, `learning/habitual_wake.py` | Tonight |
| Pod vibration | Gentle building vibration at the chosen moment (cloud: alarm moved to the next minute and restored; free-sleep: rung locally) | daemon `_ring_pod_now` / `_tend_pod_ring`; `eightsleep_direct.ring_now/restore_alarm`; `freesleep.py` | Tonight |
| Wake warm-up | The bed warms into the wake | `controller.py` wake ramp | - |
| Sunrise | Room lights fade from the dimmest warm to full daylight over 10 min at the wake | `adapters/hue.py` `sunrise`; daemon `_start_sunrise` | Tonight > Wake-up extras |
| Therapy lamp | Bright lamp (Hue plug or Wi-Fi plug) at the wake and the post-wake dose | `hue.py`, `adapters/smart_plug.py`; daemon `_drive_dawn` | Tonight > Wake-up extras |
| Phone alarm backstop | The phone rings at the deadline if the smart wake has not | daemon phone alarm; `/wake/phone-alarm/*` | Tonight > Wake-up extras |
| "I'm awake" / light on-off | Ends the night, light dose | daemon `woke_up`, `light_on/off` | Home, Tonight |
| Wake test | Run the wake sequence now (or the sunrise alone) | daemon `wake_test`; `/wake/test` | Tonight > Smart wake |
| Wake review | Morning review of how you were woken (teaches the wake tuner) | `/tonight/wake-review` | Home |

## 3. Evening and night light

| Feature | What it does | Code | In the app |
|---|---|---|---|
| Evening wind-down | An hour before your in-bed time, lights that are on fade warm and dim (once an evening) | daemon `_maybe_wind_down`, `hue.wind_down` | Hue card toggle |
| Night path light | Out of bed in the night: dimmest warm light on the room's dimmable bulbs (never the therapy lamp), off a minute after you are back | daemon `_tend_path_light`, `hue.path_on/path_off` | Hue card toggle |

## 4. Your sleep, measured (private)

| Feature | What it does | Code | In the app |
|---|---|---|---|
| Apple Watch ingest | Health Auto Export, Shortcut, export.zip, AutoSleep, HDS live heart rate | `dashboard/api/app/apple_health.py`, `apple_export.py`, `hds_port.py` | Import, Admin |
| Eight Sleep nights | Each night's stages, heart rate, breathing, snoring stored for comparison | `learning/wearable_consensus.py` | Data |
| Bed live feed | Movement, breathing rate, presence from the Pod | `adapters/eightsleep_direct.py` live; free-sleep raw stream | Data |
| Stage consensus + calibration | Our stager vs Apple vs Eight Sleep; personal calibration after 3 paired nights | `wearable_consensus.py`, `learning/eeg_calibration.py` | Learning |
| Recovery score | Apple-measured outcomes and a personal recovery score; strain/illness flag | `learning/recovery.py` | Data, Home |
| Doctor report | Breathing, blood oxygen, snoring, heart-rate jumps, awakenings, how rested; printable | `learning/airway.py`; `/report/doctor` | More > Report for my doctor |
| Bedtime + sleep debt + regularity | Tonight's in-bed time from the alarm, need, debt and time to fall asleep; Sleep Regularity Index; social jet lag | `learning/schedule_audit.py`; `/sleep/audit` | Tonight > Your bedtime |
| Morning check-in | A few taps: rested, groggy, wake-ups remembered, anything last night | `services.submit_checkin`; `CheckInCard` | Home |
| What matches how you feel | Which measurements track your rating | `learning/felt.py`; `/outcomes/felt` | Learning |
| What disrupts your sleep | Nights with vs without each factor, permutation-tested | `learning/disruptors.py`; `/outcomes/disruptors` | Learning |
| Night history, analytics | Per-night summaries, samples, hypnograms, trends | `/nights/*`, `/analytics/*` | Data, More > Analytics |

## 5. Learning (each improves a knob)

| Learner | Knob | Code |
|---|---|---|
| Autopilot | Per-phase temperature offsets | `learning/autopilot.py` |
| Prevention dose | Warm dose per pre-empt episode | `learning/prevention.py` |
| Prevention timing | Lead time before the awakening | `learning/prevention_timing.py`, `learning/lead_time.py` |
| Awakening precursors | Which signals predict an awakening | `learning/wake_causation.py` and maintenance profile |
| Onset tuning | Falling-asleep warmth | `learning/onset_tuning.py` |
| Wake tuning | Smart-wake window and lift bar (from grogginess) | `learning/wake_tuning.py` |
| Comfort / setpoints | Neutral, floors, ceilings | `learning/setpoints.py`, `comfort_feedback.py` |
| Stage calibration | Our stager against Apple | `learning/eeg_calibration.py` |
| Experiments / efficacy | n-of-1 trials (stand down while Autopilot is on) | `sleepctl/experiments.py`, `ml/thermal_trial.py` |

## 6. Operations

| Feature | What it does | Code |
|---|---|---|
| Watchdog + self-updater | Supervises API, web, daemon; deploys the branch, smoke-tests, rolls back; defers during a protected session | `scripts/windows-watchdog.ps1` |
| Public health snapshot | Counts and flags only, to the `health` branch every 3 min | `dashboard/api/app/health_snapshot.py` |
| Private diagnostics | Token-gated `/diag*`: checks, night audit, logs, history, inventory | `dashboard/api/app/main.py`, `diagnostics.py` |
| Alerts + push | Health alerts, web push | `health_monitor.py`, `/push/*` |
| Backups + archive restore | Daily DB backups; archived wearable rows merged back once | watchdog; `bridge.restore_archived_sensor_samples` |
| Free-sleep (local Pod) | Same interface as the cloud client, LAN control and raw sensors | `adapters/freesleep.py`, `scripts/pod_raw_forwarder.py`, `docs/POD3_UPGRADE.md` |

## Test pass 2026-12-04

Each area above was tested end to end on a local copy (throwaway database, simulated bed and a
mocked Hue/Eight Sleep layer; nothing touched the live bed), with deliberate attempts to break
it: odd command orders, restarts at every stage, midnight and DST, flapping presence, bridge
and network failures, duplicated and malformed data, fuzzed API inputs, every page at phone
width. Findings and fixes are listed in the commit that updates this section.

## Night audit 2026-12-03 -> fixes (2026-12-04)

- The fall-asleep settle went 2 °F below the sleeping neutral (68 °F, dial −5.8) and felt
  freezing: it now settles AT the neutral (`induction_cool_dip_f`, default 0).
- A restart mid-induction restarted the program from the warm opener: the restored session now
  keeps its original start.
- In Manual, the 30-min keepalive wrote the old temperature back over changes made on the Pod:
  a hand on the Pod in Manual now becomes the Manual temperature.
- The side switched off on the Pod (alarm dismissed) was learned as "wanted it cooler": it is
  now held but not learned (`pod_side_off` event, no ceiling).
- `frozen_telemetry` fired on a bed holding its own setpoint (54 false alarms): a level at the
  level the device accepted is steady, not frozen.
- The app and web dashboard show temperatures on the Eight Sleep dial (−10…+10, one decimal),
  °F water small; +/- move one dial step.

## Added 2026-12-13

| Feature | Where | Doc | Verified by |
|---|---|---|---|
| Watch heart rate + 50 Hz movement every night; nightstand iPhone (snore/cough/talk, noise, pickups), wired into steering and learning | Watch, iPhone, box | `NIGHT_SENSORS.md` | `tests/test_night_events.py`, `dashboard/api/tests/test_night_sensors_api.py`, `ios/Tests/ActigraphyTests.swift` |
| "Going to sleep" anywhere: Home, Watch, Siri, Ultra Action button, NFC, Back Tap, Control Center; lights fade off | iPhone, Watch, box | `ios/BEDTIME.md` | `test_evening_lights.py` |
| Alerts on the iPhone (Apple push): night failures, no heart-rate source, Pod schedule blocked, remote access down, report ready | box → iPhone | `ios/PUSH.md` | `dashboard/api/tests/test_apns_push.py` |
| The night on the lock screen / Dynamic Island / StandBy, updated by the box overnight | iPhone | `ios/LIVE_ACTIVITY.md` | `test_apns_push.py` (box side); CI build |
| Real alarms (iOS 26 AlarmKit); Control Center controls (iOS 18) | iPhone | `ios/LIVE_ACTIVITY.md` | CI build (Xcode 26) |
| SleepECG second live vote + morning rater; Hannay body-clock model → natural wake; DFA α1 | box | `OPEN_SOURCE_MODELS.md` | `tests/test_oss_models.py` (incl. the real worker) |
| Wellness hub: caffeine/drinks/mood to Health, workouts, Reports (Swift Charts), travel plan with light timing, phone snoring in the airway report | iPhone, Watch, box | `WELLNESS.md` | `tests/test_shift_plan.py`, `test_night_sensors_api.py`, `test_night_events.py` |
| Biosignals: wrist breathing, pauses, positions + snore fusion; wrist heartbeat windows (800 Hz), Apple beat series, passive ECG, camera pulse; phone sonar and snore→silence→gasp; automatic stand test; HR dip, fitness, meals, cycle | Watch, iPhone, box | `BIOSIGNALS.md` | `tests/test_signals.py`, `tests/test_biosignals.py`, `dashboard/api/tests/test_biosignals_api.py` |
| Bedroom CO2 (HomeKit) as a disruptor + morning note; nudges for stale air, no daylight by late morning, and a Sunday weekly review with a one-tap experiment | iPhone, box | `WELLNESS.md` | `tests/test_weekly_review.py`, `dashboard/api/tests/test_nudges_api.py` |
| Daytime stress breathing on the Watch (raised HR at rest -> 2 min of slow breathing, ≤ 3/day); nap coach (20-min bed nap in one tap when sleep debt is high, before 15:00); evening warm-shower window; work-room CO2/temperature/humidity with "open a window" prompts; monthly health report with one focus + experiment | Watch, iPhone, box | `WELLNESS.md` ("The day") | `tests/test_nap_coach.py`, `tests/test_shower_timing.py`, `tests/test_work_air.py`, `tests/test_monthly_report.py`, `dashboard/api/tests/test_day_coach_api.py`, `ios/Tests/StressCheckTests.swift` |

## Added 2026-12-15: the day

| Feature | Where | Doc | Verified by |
|---|---|---|---|
| Morning day plan: PUSH / MAINTAIN / RECOVER from HRV, resting HR, wrist temperature, sleep debt and last night; training intensity + volume for the workout app (Zone), caffeine cutoff (8-10 h before tonight's bed, half-life 5 h, never after 14:00), target bedtime + wind-down, the 1-2 actions that matter. `GET /day/plan`, folded into `/watch/today` (`day_plan`). Advisory: never moves the bed | box, Home (Day plan card, morning/day), Watch morning + day, Smart Stack | `sleepctl/learning/day_plan.py` | `tests/test_day_plan.py`, `dashboard/api/tests/test_day_plan_api.py`, `ios/Tests/DayPlanTests.swift` |
| Energy forecast: three-process alertness model (sleep pressure from last night + debt, body clock from the circadian model's CBTmin, sleep inertia) every 15 min, best focus window, afternoon dip, second wind; today's calendar events laid over it with a warning when a demanding one sits in a trough. `GET /day/energy` (headline in `/watch/today` `energy`) | box, Home (chart in the Day plan card), Watch | `sleepctl/learning/energy_forecast.py` | `tests/test_energy_forecast.py`, `test_day_plan_api.py` |
| Getting-sick early warning by day: the readiness illness watch (wrist temp, resting HR, breathing, HRV off your baseline together) re-checked after each vitals upload from the app's Health sync; one push per episode by day ("Ease off today, early night"), never at night or in a session; tonight 45 min earlier and the bed a step or two warmer (a suggestion; the controller is not steered). `GET /day/illness` | box → iPhone push, Day plan card | `sleepctl/learning/illness_watch.py` | `tests/test_illness_watch.py`, `test_day_plan_api.py` |

## Added 2026-12-15 (daytime wellness analytics)

| Feature | What it does | Where | Verified by |
|---|---|---|---|
| Caffeine on board (#11) | One-compartment PK model (absorption ~45 min, ~5 h half-life, personalisable from your own deep-sleep response) → live mg-on-board curve, projected mg at bedtime, a "last coffee by" time to stay under 50 mg, and a morning review of what late caffeine did to deep sleep / onset | box `sleepctl/learning/caffeine_model.py`, `GET /day/caffeine`; iOS `App/Views/CaffeineView.swift` (Today); Watch glance line | `tests/test_caffeine_model.py`, `dashboard/api/tests/test_day_wellness_api.py` |
| Daylight score (#12) | Morning outdoor-light target (≥25 min before 10:00), midday top-up, an evening dimming time tied to bedtime, and body-clock drift (model phase vs schedule) | box `sleepctl/learning/daylight_score.py`, `GET /day/light`; iOS `DaylightCard` (Today) | `tests/test_daylight_meal_alcohol_mood.py`, `test_day_wellness_api.py` |
| Meal timing (#13) | Eating window from meal logs, a "kitchen closes" time (bedtime − 3 h), and late-dinner nights vs onset / deep / HRV | box `sleepctl/learning/meal_timing.py`, `GET /day/meals`; iOS `MealTimingCard` (Today) | `tests/test_daylight_meal_alcohol_mood.py`, `test_day_wellness_api.py` |
| Alcohol impact (#14) | Personal dose-response (0 / 1 / 2+ drinks) vs HRV, resting HR, deep & REM, awakenings, next-morning readiness, with bootstrap CIs, effect sizes and n; evening pre-commitment estimate, pushed once on an evening a drink is logged (17:00-23:00, `day_coach`, switch `alcohol`) | box `sleepctl/learning/alcohol_impact.py`, `GET /insights/alcohol`; iOS `InsightsReportView` (Reports) | `tests/test_daylight_meal_alcohol_mood.py`, `tests/test_alcohol_nudge.py`, `test_day_wellness_api.py`, `test_day_coach_api.py` |
| Mood linked to the rest (#19) | State of Mind vs last night's sleep, exercise, daylight, alcohol and caffeine, ranked by rank-correlation with bootstrap CIs → a weekly "what lifts your mood" read-out | box `sleepctl/learning/mood_insights.py`, `GET /insights/mood`; iOS `InsightsReportView` (Reports) | `tests/test_daylight_meal_alcohol_mood.py`, `test_day_wellness_api.py` |

Small-n statistics shared by these (effect sizes with bootstrap CIs, rank correlation, minimum n
before any claim): `sleepctl/learning/smalln.py`. All private; nothing added to the public health
snapshot.

## Added 2026-12-15: movement and fitness (daytime)

| Feature | Where | Doc | Verified by |
|---|---|---|---|
| Fitness trend: per-workout heart-rate recovery (Apple's 1-min value, else computed from heart rate around the workout's end) + resting HR + VO2max, weekly → improving / steady / slipping with the evidence (`GET /fitness/trend`) | Reports tab, box | `MOVEMENT.md` | `tests/test_fitness_trend.py`, `dashboard/api/tests/test_movement_api.py` |
| Adaptive daily movement target: your usual day × readiness (push ×1.1 / maintain / recover ×0.8), pace by your own daily rhythm, from Health's deduplicated hourly steps (`GET /day/movement`) | Today tab, Watch day screen, box | `MOVEMENT.md` | `tests/test_movement_target.py`, `ios/Tests/MovementTests.swift` |
| Movement breaks after ~50 min still: notifications planned ahead and re-planned on new steps, skipped in meetings (`GET /day/busy`), quiet hours, asleep, away; reach the Watch as a tap (off by default) | iPhone, Watch, box | `MOVEMENT.md` | `tests/test_movement_target.py`, `ios/Tests/MovementTests.swift` |
| Walk after meals: "I just ate" → a reminder ~12 min later, cancelled by 600+ steps; meals shown walked / pending / missed | Today tab, box | `MOVEMENT.md` | `dashboard/api/tests/test_movement_api.py`, `ios/Tests/MovementTests.swift` |

## Added 2026-12-16: logging, check-ins, the notification centre, your data

| Feature | Where | Verified by |
|---|---|---|
| One-tap logging: Coffee · Drink · Meal · Mood at the top of Today; a tap logs now (caffeine / drinks / mood to Apple Health and on to the box with the Health sync, a meal to `POST /meal`), holding a button offers the other sizes (espresso, tea, cola, energy drink; two drinks; a snack). "Logged · Undo" for 6 s: Undo deletes the Health sample the app wrote and the box's copy (`POST /log/undo`, rows received in the last 15 min only), or the meal (`DELETE /meal/last`, same window) and its walk reminder. The same row on the Watch (Coffee · Drink · Meal, "Other sizes"). Reusable: `QuickLogBar()` | iPhone Today (`App/Views/QuickLogBar.swift`, `App/QuickLogger.swift`), Watch (`Watch/WatchQuickLog.swift`), box `app/quick_log.py` | `dashboard/api/tests/test_quick_log.py`, `ios/Tests/QuickLogTests.swift`, `ios/UITests/TodayAndSettingsTests.swift` |
| Ten-second check-ins from a notification, no app, no typing. Morning: "How did you sleep?" Poor / OK / Great (`POST /checkin`, rested 3 / 6 / 9 of 10), then "How was the bed?" Too cold / Just right / Too warm (`POST /checkin/comfort`: merged into the night's wake review, which `learning.comfort_feedback` already reads; a filed review keeps its other answers). Evening, about 2 h before the planned bedtime: drinks None / One / Two or more, finished eating, stress Low / Medium / High (`GET/POST /checkin/evening`, one answer at a time; drinks and stress go to tonight's context, drinks also to Health for what isn't logged yet). Planned by the phone as local notifications: the morning one 30 min after the alarm, silent while the night still runs, then with sound once the app sees the night ended; never while a night runs, moved out of quiet hours, once a morning / an evening. Optional "Had a coffee just now?" at the last-coffee-by time (Yes logs one). The Watch shows the same as cards (how the bed felt after "How rested?"; the evening's three rows on one screen) | iPhone notifications (`App/CheckinNotifications.swift`, `Shared/CheckinPlan.swift`), Watch (`Watch/WatchQuickLog.swift`), box `app/quick_log.py` | `test_quick_log.py`, `ios/Tests/CheckinPlanTests.swift` |
| Notification centre: every push the box sends and every notification the phone schedules, in four groups (Bed & alarm, Coaching, Health warnings, Check-ins & reports), each with a switch and a "why you get this" line; quiet hours; a daily cap on coaching; a digest that bundles coaching into a morning and an evening summary (a nudge whose moment has passed is left out). `GET/PUT /notifications/prefs`, enforced in `services._phone_push` for every push (alarms, trouble during the night and "tonight needs a fix" are never held; their switches still work) and by the phone for its own (`App/LocalNudges.swift`: quiet hours and the cap for movement breaks, the walk after a meal, the coffee check, work-room air). The seven existing switches (`/nudges/config`, `/day/nudges/config`) are the same switches, shown here. Defaults change nothing: no quiet hours, no cap, no digest | Settings > Notifications (`App/Views/NotificationCentreView.swift`), box `app/notification_prefs.py` | `dashboard/api/tests/test_notification_prefs.py`, `ios/Tests/NotificationPrefsTests.swift` |
| Your data: each source (Apple Health, the Watch's sleep tracking and wrist temperature, notifications, Eight Sleep sign-in, the nightstand microphone, the HomeKit bedroom sensor, home-or-away without location) with its state, what it unlocks, a button that asks at that moment and never before, what the box actually received from it this week, and a coverage meter: the share of data feeds and biomarkers that currently have data (`GET /coverage`: 20 feeds over 7 days + the biomarker engine's "still waiting" reasons). Replaces the Home setup checklist; `SetupSummaryRow` is the "Finish setup (n left)" row for the Bed tab | Settings > Your data (`App/Views/YourDataView.swift`, `App/DataSources.swift`), box `app/coverage.py` | `test_quick_log.py` (coverage), `ios/Tests/CoverageTests.swift` |
| Plain language first: Today, Settings and the day cards lead with one sentence ("Coffee is fine until 14:00", "You're on pace for today's steps", "Your body gets sleepy from about 22:40…"), numbers second, detail behind a tap; one wording throughout (Colder / Hotter, "bed", "your usual"); text wraps or scales instead of truncating at large type sizes | Today, Settings, day cards (`Shared/PlainWords.swift`) | `ios/Tests/CoverageTests.swift` (plain words) |

Private throughout: the new endpoints are login-gated like the rest, and nothing is added to the
public health snapshot. Permissions are asked only from a button (never automatically, never under
the UI tests).
## Added 2026-12-16: the insight spine

| Feature | Where | Doc | Verified by |
|---|---|---|---|
| One baseline service ("normal for you" for any metric or biomarker), used by the morning readiness, the readiness drivers, the illness support signals and the night outcomes | box | `INSIGHT_SPINE.md` (A) | `tests/test_insight_spine.py` |
| One definition of a good night: the outcome vector, the 0-100 night score, a per-night coverage score; experiments, records, weekly / monthly reports and Autopilot's reward use it (`GET /insights/outcomes`, `/insights/autopilot-reward`) | box | `INSIGHT_SPINE.md` (B) | `tests/test_insight_spine.py`, `dashboard/api/tests/test_insights_spine_api.py` |
| Evidence gate on nudges: the daylight and drink pushes (and the phone's caffeine / meal / movement reminders, via `nudge` in `/day/*`) go out with a confirmed personal effect, as a rate-limited gentle default while still unknown, never when your data says "no effect"; every nudge carries `why` | box, iPhone | `INSIGHT_SPINE.md` (C) | same |
| Insight feed: every module's findings ranked, de-duplicated, dismissible (`GET /insights/feed`, `POST /insights/feed/{id}/dismiss`), and the one thing for Home (`GET /insights/now`) | box, iPhone | `INSIGHT_SPINE.md` (D) | same |
| Closed loop: the strongest confirmed driver is offered as a 2-week experiment (generic `change_<factor>` template); its result is published and fed back as a confirmed / refuted effect | box, iPhone | `INSIGHT_SPINE.md` (E) | same |
| Readiness and day plan name the markers that moved the call (`drivers`); illness watch gains supporting signals; `/watch/today` gains `attention` and `tonight.suggested_bed` / `regularity_note`; the doctor report gains the breathing markers; `GET /tonight/context` (advisory: tonight's factors, confirmed effects, a controller-neutral adjustment) | box, Watch, iPhone | `INSIGHT_SPINE.md` (F) | same |

## Added 2026-12-31: a simpler day

| What | Where | Tests |
|---|---|---|
| "Right now" card, everything else one tap away; training load; evening recap; nearly-home preheat offer; exercise data cleaned (`WELLNESS.md`, "The day, simpler") | Today tab, Watch, box | `tests/test_workouts_clean.py`, `dashboard/api/tests/test_day_coach_api.py`, `ios/Tests/RightNowTests.swift` |
| Off means off: a switch-off is retried until the bed reads off (`BED_CONTROL.md`) | box, iPhone | `dashboard/api/tests/test_off_owed.py` |
