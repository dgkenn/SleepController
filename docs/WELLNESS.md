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
