# A temperature you set goes on the bed and stays there (2026-12-23)

## The lock (`dashboard/daemon/app_hold.py`)

A change from the iPhone app, the Watch or the dashboard is locked for its window
(`user_override_hold_min`, 60 min; the night in Simple mode):

- the bed is read every 5 s until it shows your temperature, then every 20 s;
- anything else it shows is overwritten with yours: an outside change (the Eight Sleep app, its
  schedule or phases, Autopilot), the side switched off, a write that was lost, an error;
- it never gives up inside the window. After 5 tries the app and a notification say the bed is not
  taking it, and it goes on trying every 30 s;
- nothing in the controller writes another level: not the cold limit, the steady hold's
  corrections, "Going to sleep", a nap, a restart, or the night being judged over.

Ended early only by you, in our app: another change, Auto/Manual, power off, pause, away, stop or
ending the night. So during the window a change made in the EIGHT SLEEP app is put back too: the
Pod reports a person there and its own automation alike.

`extra.app_hold` (also in `/status` and the health snapshot): `state` sending / on /
not_following, `until`, `taken_s` (seconds until the bed showed it), `defended` (times put back).

## After the window: tonight's floor and ceiling

- **A cooler change** sets tonight's ceiling halfway between the temperature the first change of
  the chain fled and the coldest one chosen in it (at least 1 °F under what was fled, never
  under the maintenance floor, 69 °F). Changes are one chain while the bed stays where the last
  one left it, at most 2 h apart. Turning it down again later lowers it further. The comfort
  band's cool edge does not limit it.
- **A warmer change** raises the floor (halfway, at most the warm edge) and ends the chain.
- The latest change wins: cooler drops a floor above the new ceiling; warmer lifts a ceiling
  under the new floor to what you chose.
- The ceiling is the last word asleep and in the wake window before the warm ramp: the comfort
  band, the blind-night curve, holds, the thermal strategy's offset and the steady hold's
  correction cannot warm past it. After a cooler change there is no cold rescue warmth, and
  Manual's night cold limit eases back to the ceiling.
- Both are kept in `settings_kv` (`session_bounds`), restored after a restart into the same
  session, and cleared when it ends ("Going to sleep" also starts clean).

## Every other write is checked too (`sleepctl/controller/bed_delivery.py`)

The controller's own levels are confirmed on the bed, sent again after 45 s if lost, and reported
(`bed_not_following`) when three repeats fail. A bed still showing what it showed BEFORE our write
has not heard us; that is no longer read as a person's change.

## Which side

2026-12-21 the Eight Sleep account moved from both sides to the left one. Writes go to the
account's side; reads stayed on the right, which was off. The side is now read from every device
reply. While the account holds both sides, the side you sleep on (a setting) is the one read.

2026-12-26: until that setting was made, the readings were the empty right side's. Asked for 68°F,
it cooled 29 levels in 18 minutes; the side slept on moved 5 in 40 minutes and stayed about 5°F
warmer than asked. Heating and cooling speeds are now learned only from readings since the last
change of side (`thermal_latency.side_since`).

## Split sides (`/bed/sides`, `sleepctl/controller/split_sides.py`)

The other side gets its own temperature, on/off and nightly times; switched off again, it follows
yours. Eight Sleep sets temperatures per person, so the other person needs their own Eight Sleep
profile on that side (`needs_person` until then; `refused` if Eight Sleep does not let this
account set it). While the Eight Sleep account holds both sides, nothing can be sent to one of them:
the app's card then shows the steps in the Eight Sleep app instead of a temperature (2026-12-26: it
had shown "Right side 78°F" all night with nothing sent).

Something else on that side is set back once, because Eight Sleep's own schedule moves it a few times
a night. Changed again within 15 minutes, a person did it: it is left alone for 10 hours, or until
the setting changes or a nightly time comes, also after a restart.

## Nights that teach nothing (`sleepctl/learning/bed_faults.py`)

A night in which the side read off for a fifth of the session, or the bed would not take its
temperatures, is left out of every comfort and Autopilot learner. The scan runs before every
attach of the learned profiles (start-up, "Going to sleep", the nightly close-out).

A Manual temperature set in our app stays for the night, however cold: the night cold limit
(for the Pod's own automation and stray touches) does not ease it back, also after a restart.

## The levels stored on the Pod (`live_daemon._keep_phase_levels_current`)

The Pod applies its own stored phase levels with Autopilot off, so we keep them at our level.
They are re-written whenever ours has moved 3 levels or more (at most every 5 minutes, after the
tick's writes, and never ahead of a change you have waiting). If the Pod applies a value we
stored earlier, the log and the external-conflict check say so, and it is put back at once.

## When your temperature does not happen

`app_hold.py` watches each temperature you set and sends nothing extra: `not_taken` (the bed did
not accept it), `slow` (the water not within 2 levels after 1.5x the bed's usual time plus
3 min), `drift` (more than 8 levels, about 2F, away for 10 min:
the water's own overshoot is smaller). One push per temperature, under
"Trouble during the night".

## Morning bed report (`GET /bed/report?night=YYYY-MM-DD`, `app/bed_report.py`)

Every temperature asked of the bed on one night (noon to noon; without `night`, the latest):
yours, and the controller's settled changes of 5 levels or more, each with when the water got
there, how long it stayed, the largest drift, how it ended and `ok` / `slow` / `missed` /
`replaced` / `running`. Temperatures are water °F. Built from the minute-by-minute record,
which is kept for 7 days. The health snapshot carries counts, reach times and alert kinds only
(`controller.bed_report`).

`GET /status` also has `bed_surface` (`{"f", "at", "age_min"}`): Eight Sleep's measured bed
surface, or null when older than 3 hours, with nobody in bed, or the reading side unknown.

## Auto is never warmer than your limit (2026-12-25)

Settings key `auto_max_f` (water °F, `PUT /settings`): default **78**, `0` = off, otherwise 65-95.
Read by the daemon every 20 s; an unreadable value means 78, never off.

In Auto nothing is sent above it: bedtime wait, pre-warm, falling asleep (and its warm pulse),
the night, thermal strategy, steady-hold corrections, re-settling after a wake, the wake ramp,
naps, and the Pod's own stored phase levels. All of it goes through `_set_level` and
`_park_capped` (`dashboard/daemon/auto_limit.py`). The level is rounded down, never up.

What you set by hand is **not** limited: Manual, an app temperature for its whole window, and a
change on the Pod or in the Eight Sleep app while it is honoured. A steady-hold correction may
not go above the higher of your level and the limit. When the hold ends, the bed is brought back
on the next tick. The limit beats the night floor (being set warmer after waking cold); the log
says so once a night.

**Toward morning** (2026-12-31) a second, higher one applies: `auto_morning_max_f`, default **88**,
from 03:30 to noon with a night running; `0` = the night's all night, and it is never below the
night's. Switching `auto_max_f` off switches both off. It rises from the night's by a degree every 3
minutes, never in one step.

`/status` → `auto_limit`: `{"max_f", "on", "limiting", "morning_max_f", "in_force_f"}`;
"limiting" = Auto wants warmer right now and is held. Comfort calibration and the self-test are yours and are not limited.

## The bed goes off when nobody gets in (2026-12-25)

During the bedtime wait (`dashboard/daemon/bed_rest.py`), the side is switched off for the night
when the wait has run `empty_bed_off_hours` (3) past the planned bedtime (past its own start when
there is none), with no session, and the bed's **live** sensor has read empty for
`empty_bed_confirm_min` (30). If your phone says you are away, as soon as the live sensor reads
empty.

Only a live "empty" counts. No live reading, a person on either side of the bed, a heart rate
from the Pod or a temperature of yours in force leaves it on: the processed presence flags lag
and can read False under a sleeper. It starts again when anyone gets in, the side is switched on,
a session starts or you use the controls, and the wait is then counted from that moment.

## Off means off (2026-12-31, daemon off_owed.py)

Power off, Emergency stop and Away used to be sent once. With the internet down at that moment the
bed stayed on and nothing tried again. They are now sent every 10 s until the bed itself has read
off once, over a restart too. After that a side switched on in the Eight Sleep app is left alone.
`/status` `off_pending` while the bed still reads on; after a minute one push, "Your bed is still on".

## No night running: preheat, pre-cool and a temperature set by day (daemon bed_prep.py)

- **Preheat +3 / Pre-cool -3** (`POST /bed/prep {"dial": 3}`, `POST /bed/prep/stop`): held 90 min.
  Get in and it stays until the time is up; then Auto. Refused while a night runs.
- **A temperature set in the app** is held for its window, then Auto. It used to switch the bed to
  Manual, which has no end: on 2026-12-30 one set at 07:14, two minutes after the night ended, held
  an empty bed at 91 F all day and was still in force at bedtime. Manual now has to be chosen.
- **When the time is up** and the bed's live sensor says it is empty, the side is switched off (from
  20:00 the bedtime wait takes over instead). No sensor reading: Auto's limit applies, but the bed
  is not switched off.
- **After you get up** the bed goes off once its live sensor has read empty for 30 minutes in a row
  (Auto only; kept over a restart). Not while the Pod still has an alarm to ring, inside the window
  of a temperature you set, or in the bedtime hours (up in the night). It counts from the moment the
  bed is empty, whether or not the night was ended by hand, and a failed switch-off is retried.
  Back in bed within 3 hours: it comes on again where it was.

## Bedtime and morning are learned apart (2026-12-31, `learning/comfort_revealed.py`)

The owner cools the bed to 66-70 F around 22:00 and warms it to 85-94 F by 07:00. One learned number
for the whole night was wrong at both ends. From 4 nights within 14 days, bedtime (before 01:00) and
morning (after 04:30) follow your own choices separately, at most 4 F a night each; the neutral is
then the middle's. Autopilot's own offsets go on top. Time spent held at Auto's own limit is not
counted as your choice.

- Falling asleep: get-in dial as before, then to the learned bedtime temperature.
- Cooling the bed at bedtime still caps the night, but the cap ends when the warm-up toward morning
  starts, and not within two hours of the change. A cooler change after that holds.
- Big changes are spread out: about 1 F per 6 minutes, at least 20 minutes; the evening's cap lets go
  at that pace too. After holding still through deep sleep or REM the bed catches up at 1 F per 3
  minutes at most.
- Sleeping past your usual time keeps the morning's temperature.
- **Manual on an empty bed** ends after 3 h outside 20:00-05:00: off, and back to Auto.
