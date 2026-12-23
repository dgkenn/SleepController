# No live heart rate: the learned curve (2026-12-06)

Live heart rate (the Watch, a Verity, or the Pod's own vitals when they arrive in time) is what
steers the night: onset detection, wake pre-emption, deep-sleep steering, cold rescue after an
awakening. On 2026-12-05 the Watch was off and the Pod's vitals arrived 1 h 43 min after bed
entry. Until then every tick held the last command ("data stale" / "data quality low"), and
onset waited for data. None of the curve ran: the warm start never ended and the night's
phases never began.

## What the bed does now

After `curve_blind_after_min` (10) with no live heart rate since bed entry, the night follows
the learned time-of-night curve:

| When | Water |
|---|---|
| Bed entry → your usual sleep time | your temperature + the learned onset warmth (the warm start) |
| Your usual sleep time | sleep **assumed**: bed entry + your median measured time to fall asleep (5–45 min, from the mornings' data; 20 min until there is any) |
| Asleep: early / middle / late | your temperature + Autopilot's learned offset for that part of the night (or the fixed late warmth with Autopilot off) |
| Wake window | as on any night: the warm-up to the alarm (it already ran without data) |

Still applied: tonight's floor and ceiling, the comfort band, the 2 °F-per-minute slew, the
variability cap, and your own changes (held as usual). Steering that needs live data
(pre-emption, deepening, cold rescue) stands down. When a live heart rate comes back, the
controller takes over again on the next tick; an onset it assumed stays, so the phases do not
jump.

Switch: `curve_when_blind` (on). Code: `SleepController._curve_tick`.

## How it learns from the next morning

The curve is Autopilot's curve. Every morning each phase of the night is scored by its
awakenings and your manual changes (`sleepctl/learning/autopilot.py`), and the offsets move
toward what wakes you least. For a night without a live signal:

- **The morning's data.** Apple Watch stages when there are any; otherwise the Eight Sleep
  app's stages (it writes them to Apple Health). Our own detector is not used for a night that
  ran mostly blind: it had no heart rate to see with. Such a night waits for the morning data.
- **The phases that actually ran.** The assumed onset is stored with the night's plan
  (`assumed_onset`), and the phases are scored from it, so every awakening counts against the
  offset that was running then, not the one a later-measured onset would imply.
- **Curve minutes** are counted with the plan (`curve_ticks`), so a night's record says how
  much of it ran on the curve alone.
- Your usual time to fall asleep is re-learned from the measured nights before every night.

A night mostly in Manual (under 70% of the night on the plan) is not scored, as before. Your
changes still teach the comfort learner either way.

## Also fixed (same night)

Six cooler changes from a 97 °F bed walked tonight's ceiling down to 58 °F, and the bed sat at
56 °F for two hours after the hour each change is honoured for. Like the floor (capped at the
comfort range's warm edge on 2026-12-05), the ceiling now stops at the comfort range's cool
edge. Each change is still honoured as set for its hold (an hour; 45 min for a cold extreme,
below).

## Night cold limit (Manual too)

That ceiling only governs Auto. At 02:36 the night had been switched to Manual from our app,
and Manual adopts a change made on the Pod or in the Eight Sleep app as the new manual
temperature and holds it. So the max cold set at 03:34-03:46 was held for two hours, until the
user woke cold at 05:47.

Now, during a night, any setting more than `night_cold_margin_f` (4 °F) below the comfort
range's cool edge, from any source and in Auto or Manual, is honoured for
`night_cold_hold_min` (45 min) and then eased back to the cool edge (79 °F today). A cool
choice inside that margin is left alone. Off by day. Switch: `night_cold_limit_enabled`.
Code: daemon `_limit_night_cold_manual`, `_adopt_user_override`.

2026-12-23: after a cooler change tonight, it eases back to tonight's ceiling instead of the cool
edge, never above it and never downwards (`docs/BED_CONTROL.md`).

## Outside cold changes at night; rescues are not your temperature (2026-12-06 evening)

The user did not make the 03:34-03:46 cold steps (they woke cold and turned it warmer). The Pod
reports a person in the Eight Sleep app, the Pod's own controls and its own automation alike,
so the source cannot be told apart. Now, during a night, a change made outside our app to a
cold extreme (more than 4 °F below the comfort range's cool edge) is refused: our level is
written straight back and the event `external_cold_refused` is logged with what the Pod
reported. Changes from our app, milder outside changes and anything by day are honoured as
before. Every adopted outside change now records what the Pod reported (`pod` in the event),
and the watchdog keeps the previous run's log as `daemon.prev.log` (diag file `daemon-prev`),
so a deploy no longer erases the night's record.

The comfort learner then took the user's 92 °F rescue (held 05:47-noon after the freeze) as
their comfortable temperature: 81 → 92 °F, band 90-95 °F, for the next night. A warmer night
now raises the learned temperature by at most `MAX_RISE_PER_NIGHT_F` (4 °F) above the earlier
nights' (`comfort_revealed.blend`): 85 °F, not 92 °F. A consistently warmer choice still gets
there, over nights.

## A night with no heart rate is not "abandoned" (2026-12-10)

The abandon rule (end a session after `session_abandon_min`, 60, with no physiology) predates
this curve. 2026-12-09 the user got in at 23:25 with no heart-rate source; at 00:20 the rule
ended the session, and the evening get-in hold (docs/BEDTIME_CURVE.md) put them on dial -2
(~76 °F) until 04:20, asleep. The controller then counted ~3 h of a longer night.

Now a session that STARTED in the night window (`bedtime_ready_from_hour` 20:00 to
`abandon_night_end_hour` 10:00) is kept without physiology while it is still night, for up to
`curve_session_max_h` (10 h) after bed entry. A session started by a stray reading in the
afternoon or early evening, or with an unknown start, ends as before. And once a session has
run tonight, the evening hold waits at the night temperature, not the cool get-in level.
