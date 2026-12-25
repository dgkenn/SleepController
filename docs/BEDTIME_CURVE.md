# Your bedtime curve (2026-12-07)

"I want a bed that's like -2 cold when I get into it. But then approaches 3+ when trying to get
me to sleep."

| When | Dial | Water |
|---|---|---|
| Evening, from 20:00 until you get in | −2 | ~76 °F |
| Getting in: the first 3 min | −2 | ~76 °F |
| The next 12 min | rising −2 → +3 | ~76 → 90 °F |
| Until you are asleep | +3 | ~90 °F |
| Asleep | the night curve | your learned temperature (85 °F now) + Autopilot's phase offsets |

"Asleep" is detected from a live heart rate, or assumed at your usual time to fall asleep when
there is none (docs/NO_SIGNAL_CURVE.md). The curve needs no data: it runs on the clock from
getting into bed (or from pressing "help me fall asleep").

It replaces the warm-opener/settle cascade and the onset explorer's nightly warm-start
variation (those nights are not recorded as samples of it). Off in Simple mode and for naps.

The evening hold: from `bedtime_ready_from_hour` (20:00) until 05:00, in Auto with the bed on
and no session running, the daemon holds the get-in level so the bed is already cool when you
get in. A change made on the Pod in the evening is honoured as by day.

Settings (`PUT /settings`, read by the daemon each minute):
`bedtime_curve_enabled` (on), `bedtime_get_in_dial` (−2), `bedtime_sleep_dial` (+3),
`bedtime_cool_hold_min` (3), `bedtime_ramp_min` (12), `bedtime_ready_from_hour` (20).

Code: `SleepController._bedtime_curve_target`; daemon `_pre_bed_window`,
`_hold_pre_bed_level`, `_bedtime_settings`.

Limits: the 2 °F-per-minute slew applies. The variability cap (3 °F in any 8 minutes) does not:
it would stretch −2 → +3 to about 37 minutes, so you would be asleep before feeling it, and
the curve is your explicit choice while you are awake. Once you are asleep both apply again.
The library default is off (`sleepctl/config.py`); the live daemon turns it on.

## How warm it may get

The sleep dial is limited to 2 °F above your learned temperature, and to no more than it after a
recent cooler change (docs/SELF_LEARNING.md). A warmer change by your hand tonight wins.
