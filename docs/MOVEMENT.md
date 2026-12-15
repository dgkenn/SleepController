# Movement and fitness (daytime)

Four daytime features built on what the app already sends from Apple Health. Workouts, training
programmes and zone coaching stay in the user's training app; nothing here plans a workout.

## Fitness trend from heart-rate recovery (`GET /fitness/trend`, Reports tab)

`sleepctl/learning/fitness_trend.py`. Per workout of 10+ min:

- Apple's own `heartRateRecoveryOneMinute` (synced as `heart_rate_recovery`) when one is stamped
  near that workout's end;
- otherwise computed from the Watch's heart-rate samples around the end (the workout's start +
  duration): peak = highest rate in its last minute, HRR1/HRR2 = peak minus the rate 1 and 2 min
  later. Workouts that peak under 100 bpm are skipped (little to recover from).

The last 3 weeks are compared with the 6 before: HRR up 2+ bpm, resting heart rate down 1.5+ bpm,
VO2max up 0.7+ each vote "improving" (the reverse "slipping"); the net is the verdict, shown with
each marker's then-vs-now and an 8-week table (chart: weekly HRR and resting HR). A marker without
enough data in both windows doesn't vote; with none, the answer is "not enough data yet".

## Adaptive daily movement target (`GET /day/movement`, Today tab + Watch day screen)

`sleepctl/learning/movement_target.py`. Target = the median of your last 28 real days (a day under
1,000 steps is a day the phone and Watch stayed in a drawer) times this morning's readiness call:
Ready → push ×1.1, Normal day → maintain ×1.0, Easy day → recover ×0.8. Fewer than 7 real days: a
7,000-step starter target, labelled as such. Pace through the day uses your own rhythm (the median
share of a day's steps you usually have by this hour): early / on pace / ahead / behind / done.

Steps come from the phone's **deduplicated hourly totals** (`steps_hourly`, Health's statistics
query, so a walk the iPhone and the Watch both counted counts once), sent by
`ios/App/MovementCoach.swift` through `POST /apple/shortcut`. Until those exist the raw step
samples are used, with a note that they can double count. Active energy gets the same treatment
(`active_energy_hourly`) when Health allows it. The Today card shows Health's live count; the
Watch line shows the box's (as fresh as the last hourly upload).

## Movement breaks (phone notifications, mirrored to the Watch)

iOS gives an app no timers while it is closed, and a Watch app can't count steps in the
background without a workout session (battery all day), so the phone **plans ahead**:

1. Whenever new steps reach Health (HealthKit background delivery for step count: at most about
   hourly while the app is closed, sooner while it is open), on each background refresh, and on
   opening the app, `MovementCoach.refresh()` finds when you last walked (a step sample of 25+ in
   the last 3 h) and schedules up to four local notifications: 50 min after that, then every
   50 min, never sooner than 10 min from now ("Time to move ... walk for 2 minutes").
2. `GET /day/busy` (`sleepctl/learning/movement_breaks.py`) says when not to: today's calendar
   meetings (the configured ICS feed, merged; all-day events are not meetings) push a prompt to
   2 min after the meeting; none in the quiet hours (21:30-08:00); none while a night or nap
   session runs or the box knows you're away. Box unreachable: the last answer from today, else
   no meetings.
3. The next step delivery after you move cancels and re-plans. Delivery can lag up to an hour, so
   a prompt can still arrive shortly after a walk: the trade for not running all day.
4. iOS forwards the phone's notifications to the Watch (a haptic tap) when the phone is locked
   and the Watch is on the wrist.

Off by default: the "Movement breaks" switch on the Today tab turns it on (and asks for Health
steps/active energy and notifications).

## Walk after meals (`POST /meal`)

"I just ate" (Today tab) now also schedules one notification ~12 min later: "a 10-minute walk now
blunts the sugar spike" (Buffey 2022; Reynolds 2016). None if it would land in quiet hours or a
meeting, or while asleep. 600+ steps since the meal (Health's deduplicated count) cancel it. The
`/meal` reply carries `walk_prompt`; `GET /day/movement` lists today's meals as walked / pending /
missed (800+ steps 5-60 min after, from the raw samples of the highest-counting source). On by
default ("Walk after meals" switch).

Tests: `tests/test_fitness_trend.py`, `tests/test_movement_target.py`,
`dashboard/api/tests/test_movement_api.py`, `ios/Tests/MovementTests.swift`.
