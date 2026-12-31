# The wellness hub

The app is a home base for everything that affects tonight. Each entry is saved where it belongs: Apple Health for your record, and the box for the learners.

| What | Where in the app | Saved to | Used by |
|---|---|---|---|
| Caffeine (coffee 95 mg, espresso 63, tea 47, cola 34, energy drink 80) | Today | Health `dietaryCaffeine` → box `dietary_caffeine` | Disruptor analysis: caffeine after 2 pm counts as **late caffeine** |
| Drinks | Today | Health `numberOfAlcoholicBeverages` → box | Disruptor analysis: **alcohol** |
| Mood (5 faces on the phone, 3 on the Watch after the morning check-in) | Today, Watch | Health **State of Mind** (daily mood, valence −1…+1) → box `state_of_mind` | Disruptor analysis: **low mood that day** (average valence ≤ −0.3) |
| Workouts (any app that writes them to Health) | (automatic) | box `workout_minutes` (stamped at the start) | Disruptor analysis: **workout in the evening** (starts from 19:00, 10+ min) |
| Daylight, steps | (automatic) | box | Disruptor analysis: **little daylight**; and the light history of the **body-clock model** |
| Snoring, coughs, noise | nightstand phone | box `night_events` | Disruptors; learners ignore sound-explained wakes; **airway report** (snoring minutes when the Pod reports none, coughs a night) |
| How rested | Watch, morning | box check-in | Felt vs measured; disruptors; learners |

A tapped check-in chip still wins over a Health entry for the same night.

## Reports (native)

The Reports tab, in `ios/App/Views/ReportsView.swift`, shows:

- three weeks of nights as deep, REM and light bars
- wake-ups per night
- the headline findings of the disruptor analysis (`/outcomes/disruptors`)

The full doctor and airway reports stay in the Dashboard tab (`/report/doctor`).

## Body clock and travel

**Today → Body clock** shows when melatonin rises (DLMO), when your body temperature bottoms out, and your natural wake. These come from the Hannay model, explained in `OPEN_SOURCE_MODELS.md`.

**Plan a trip or a schedule change** builds a day-by-day plan with `/circadian/shift-plan` (code: `sleepctl/learning/shift_plan.py`). Each day has:

- sleep times on the home clock and the destination clock
- when to **seek** bright light and when to **avoid** it

The method is Eastman & Burgess's: move sleep 1 h a day earlier (1.5 h later), and put light on the side of the body-temperature low that pushes the clock the right way. A shift over 8 h east is done as a delay instead.

While the plan's days before departure run at home, **the bed's no-alarm wake follows the plan**, so the late-night warming moves with you. Melatonin is left to a clinician.

## Not done here (yet)

- **Medications**: iOS 26 HealthKit medication logs. Not read yet.
- **HomeKit thermostat and humidity**: needs the HomeKit capability. Room humidity would also enable the sleep thermal-comfort model in `OPEN_SOURCE_SURVEY.md` #4.
- **Naps**: the bed already runs naps (`/tonight/nap`, Home tab). They are not part of the Reports charts yet.

## Bedroom air, daylight and the weekly review (2026-12-13)

- **CO2.** A HomeKit air-quality sensor in the bedroom you picked (Settings) is read with the
  temperature and humidity: when the app opens, on background refresh, and every 10 minutes
  overnight while the nightstand phone listens. Stored in `room_climate.co2_ppm`. Nights averaging
  1000 ppm or more are a disruptor factor ("Stale bedroom air"); the morning card says when last
  night's air was stale; the day card shows the level.
- **Nudges** (`services.due_nudges`, checked every minute by the API; each can be turned off in
  Settings, `PUT /nudges/config`):
  - *Stale bedroom air*: 19:00-midnight, CO2 at 1200 ppm or more, at most every 3 hours, never
    during a night session.
  - *Get some daylight*: 10:45-13:00, under 10 minutes of Health's time in daylight today, only
    when Health data has synced in the last 4 hours (missing data is not "stayed inside").
  - *Your week of sleep*: Sunday 18:00-21:00, with at least 3 nights recorded.
- **Weekly review** (`sleepctl/learning/weekly_review.py`, `GET /review/weekly`, Reports tab): the
  last 7 nights vs the 4 weeks before, the disruptors linked to worse nights FOR YOU that showed up
  this week, and one suggestion -- a ready-made two-week experiment when one fits ("Try it").
  A running experiment is kept going rather than replaced.

Tests: `tests/test_weekly_review.py`, `dashboard/api/tests/test_nudges_api.py`.

## The day: stress breathing, nap coach, shower timing, work-room air, monthly report (2026-12-15)

Box logic lives in `sleepctl/learning/` (pure, unit-tested); `dashboard/api/app/day_coach.py`
gathers the inputs, serves the endpoints and sends the pushes (checked every minute next to the
nudges above; each switchable, `GET/PUT /day/nudges/config`; never during a sleep session).

- **Daytime stress breathing (Watch).** `ios/Shared/StressCheck.swift` (pure) +
  `ios/Watch/WatchStressCoach.swift`. Every heart-rate reading in the last 15 min at or above
  resting + max(15 bpm, 25 %), at least 2 readings over 4+ min, under 40 steps and no reading
  Apple tagged "active" -> a notification "2 minutes of slow breathing?" whose "Breathe 2 min"
  opens the breathing session in its daytime form (2 min, no bed warmth, logged to
  `POST /breathing` with `context: "daytime"` + Mindful Minutes). At most 3 a day, 2 h apart,
  08:00-21:00 only, not in a workout or the hour after one, not during a night, "Not now" = quiet
  for 2 h; a Work / Do Not Disturb Focus holds it back (the Watch cannot read the calendar
  without another permission). **Limits:** with no workout running the Watch samples heart rate
  only every few minutes, and both wake-ups (an `HKObserverQuery` with background delivery, and a
  `WKApplicationRefreshBackgroundTask` every ~20 min) are budgeted by watchOS -- a prompt can come
  10-20 min late, or not at all, especially without the complication on the watch face. Switch:
  "Offer when my heart rate is up" in the Watch's day screen.
- **Nap coach** (`learning/nap_coach.py`, `GET /day/nap-coach`, `POST /day/nap-coach/arm`).
  Suggested when the 14-night sleep debt (the plan's) is 3 h or more, or last night was under 6 h,
  between 11:00 and 15:00, once a day, and pushed 12:00-14:30. One tap (Today tab, or the Watch's
  day screen) enqueues the SAME `start_nap` command as the Nap button, 20 minutes: the existing
  power-nap program (warm opener, kept light so deep sleep does not set in, 20 min of sleep after
  onset, capped if you never fall asleep), woken by the Pod's vibration at the deadline plus the
  phone alarm when set up. If the Pod refuses alarm writes the card says the phone/Watch wake you.
  No new steering, nothing colder than the Nap button. After 15:00 arming is refused unless you
  confirm "Nap anyway" (`override: true`). Brooks & Lack 2006; Lovato & Lack 2010.
- **Evening shower timing** (`learning/shower_timing.py`, `GET /day/shower`). A warm shower or
  bath (40-42.5 °C / 104-108.5 °F, 10+ min) 1-2 h before tonight's planned bedtime
  (`/sleep/audit` `in_bed_by`; Haghayegh 2019 meta-analysis). Shown in Today; pushed once ~100 min
  before bed. The bedtime routine has no evening pre-warm (the bed's warm opener starts when you go
  to bed), so the bed is not started with it (`bed_warmup.supported: false`).
- **Evening drink estimate** (`learning/alcohol_impact.py` `evening_nudge`). On an evening a
  drink is logged (Apple Health `alcoholic_beverages`, stamped 17:00 or later), ONE push between
  17:00 and 23:00 with your own number: "a drink usually costs you about X min of deep sleep
  (from n of your nights)" -- the 2-drink line when the day's total is 2 or more. Silent until
  the fit has at least 5 nights with that many drinks and 5 without AND a clear cost; never
  during a sleep session; switch `alcohol` in `GET/PUT /day/nudges/config` (default on).
- **Air where you work** (`learning/work_air.py`, `GET /day/air`). Pick the work room in Settings
  ("Where you work"); `ios/App/WorkRoomAir.swift` reads it from HomeKit with the bedroom and sends
  `POST /room/climate` with `room: "work"` -- stored in `room_air`, never the bed's room reading.
  CO2 bands < 800 good, < 1000 ok, < 1400 stuffy, else high (Satish 2012; Allen 2016); comfort
  68-77 °F (best 70-73, Seppänen 2006); humidity 30-60 %. CO2 >= 1000 ppm, 08:00-20:00 -> an
  "Open a window?" notification on the phone, at most every 90 min and 4 a day (counted on the
  box, `room_air_prompts`).
- **Monthly health report** (`learning/monthly_report.py`, `GET /reports/monthly`, Reports tab).
  The last 30 days vs the 30 before: resting HR, HRV, VO2max, weight and blood pressure (only when
  they are in Health; the app now syncs them), time asleep, deep, REM, readiness
  (`recovery_score`) and the Sleep Regularity Index; ONE focus for next month with a one-tap
  experiment from the templates -- never a cooler-bed one. Pushed on the 1st, 09:00-20:00.

Tests: `tests/test_nap_coach.py`, `tests/test_shower_timing.py`, `tests/test_work_air.py`,
`tests/test_monthly_report.py`, `dashboard/api/tests/test_day_coach_api.py`,
`ios/Tests/StressCheckTests.swift`.

## The day, simpler (2026-12-31)

- **Right now** (`ios/Shared/RightNow.swift`): one card on top of Today and the Watch, chosen on the
  device from the last `/watch/today` and the clock: illness, a nap, last coffee, daylight, the focus
  window, a heavy training week, the day's call; in the evening the recap, then "Get the bed ready"
  (90 min before bed), then "Going to sleep". Away it never offers the bed. Everything else is one tap
  away ("More for today", the Watch's "More today").
- **Exercise, cleaned** (`sleepctl/learning/workouts.py`): every analysis reads workouts and exercise
  minutes here. Two recordings overlapping for half of the shorter count once; a workout left running
  ends where your heart rate came down; minutes asleep, or at a resting heart rate on a day with 90+,
  are ignored. Nothing stored is changed.
- **Training load** (`sleepctl/learning/training_load.py`, `day_plan.load`): the last 7 days' effort
  (minutes weighted by heart rate) over your average week of the 4 before, and the split into easy /
  moderate / hard. From 1.5x it rules out a Push day, and means Recover only when HRV is down too.
- **Evening recap** (`sleepctl/learning/evening_recap.py`, `/watch/today` `recap`): what today means for
  tonight and the bedtime to aim for. Pushed once, 2 to 3.5 h before bed, only when something matters
  (switch `recap`). What your own nights have refuted is left out.
- **Nearly home** (`ios/Shared/HeadingHome.swift`): a 3 km ring around the home you set. Coming back
  after 20+ min, from 90 min before bedtime to 3 h after: a notification with Warm +3 / Cool −3, once
  an evening. Never sets the bed by itself; no new permission.
