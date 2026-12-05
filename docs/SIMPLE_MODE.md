# Simple mode (on by default on the live bed, 2026-12-05)

"The temperature mechanism feels completely random." An audit of every input that could move
the commanded temperature found about 35, including 8+ learners that change night to night, a
random 30% withholding of wake-prevention episodes and a randomly drawn dose, three experiment
or trial systems, two inputs that both responded to the (inaccurate) room sensor, and floors
that stacked (a 96.8 °F floor from accidental taps drove the wake window to 97 °F).

## What moves the bed in simple mode

| | Water temperature |
|---|---|
| Bedtime (first ~10 min of "falling asleep") | your temperature + 2.5 °F (`simple_bedtime_warm_f`) |
| Asleep, all night | **your temperature**, flat |
| The 30 min before the alarm | rising linearly to your temperature + 2 °F (`simple_wake_warm_f`) |
| A change you make (app, Pod, Eight Sleep app) | held until you change it again or the night ends, and learned |

**Your temperature** is learned from what you choose and what you sleep on untouched
(`sleepctl/learning/comfort_revealed.py`, docs/COMFORT_CALIBRATION.md). Today: 81 °F, dial +0.1.

Always on: at most 2 °F of change per minute; 60-95 °F; app changes capped a few degrees
above your comfort range and limited to ~7 °F per 30 s (phantom touches); the Pod guard (Eight
Sleep's own schedule is put back); holding the last target when data is stale.

## What no longer moves the bed (still recorded, so nothing learned is lost)

- Autopilot's early/middle/late curve and its exploration; the late-night warmth.
- Wake pre-emption (and its random withholding/dose), deep-sleep steering, settle cooling,
  release-to-neutral, cold rescue after an awakening, the cold-awakening floor, cold-dwell
  relief, the stabilizer.
- Weather pre-compensation, the room adjustment, the composite room inversion.
- The thermal dose trial, the efficacy micro-trial, the experiment program and its arms.
- The bedtime warm-start and wake-ramp explorers (fixed values instead), the hot-sleeper prior.

In simple mode these are not logged as "acted" or "control" episodes either.

## Switching it

Settings key `simple_control` (`PUT /settings {"values": {"simple_control": false}}`), read by
the daemon each minute. The library default is off (`sleepctl/config.py`); the live daemon
turns it on (`dashboard/daemon/run_daemon.py`) unless the setting says false.
