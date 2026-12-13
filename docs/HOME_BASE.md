# Home base: the app and the Watch follow your day

## The same day everywhere

`ios/Shared/DayContext.swift` decides which part of the day it is. The Watch, the phone's Home card and the Watch's Smart Stack widget all use it.

| Phase | When | First thing shown |
|---|---|---|
| Morning | wake − 1.5 h to wake + 3 h | **Readiness** ("Ready", "Normal day", "Easy day"), last night's **why**, how rested, mood |
| Day | | Caffeine until *cutoff*, daylight against a 30-min goal |
| Evening | 4 h to 1 h before bed | In bed by, lights down, an early meeting tomorrow, Breathe |
| Bedtime | the last hour | Going to sleep, Breathe |
| Night | a session running | The dial (big −/+ and the Crown) and I'm awake; the alarm screen while it rings |

The box sends the day in one payload: `GET /watch/today`.

**Smart Stack widget** (`ios/WatchWidgets/`): its relevance rises in the morning and at bedtime (and to the top while the alarm rings), so the Watch puts it forward by itself.

## Morning: why, and readiness (`sleepctl/learning/morning.py`, `GET /morning`)

- **Why.** Each awakening is logged when the bed sees it: the cause (a sound the nightstand phone heard, picking up the phone, or nothing obvious) and the bed's temperature. The morning sentence gives:
  - how many times you woke, and why
  - what the bed did: warmed after a wake, blocked a Pod cold change, eased a cold setting back, woke you in light sleep, snoozed, alarm off
  - what changes tonight
- **Readiness.** Last night's HRV and resting heart rate against your own 28-day baseline (median and spread), plus sleep debt and last night's sleep.
  - "Easy day" means train light and go to bed 30–45 min earlier.
- **Illness watch.** Two or more of these off your baseline at once:
  - wrist temperature +0.5 °C
  - breathing +1.5 per minute
  - resting heart rate +5 bpm
  - HRV well down

  One morning push when it trips. This is wellness information, not a diagnosis.

## Calendar-aware nights

Tomorrow's first timed event before noon comes from the ICS feed (Settings → Calendar). If it falls earlier than your usual wake, the plan moves to wake 75 minutes before it:

- bedtime
- the evening wind-down
- the caffeine cutoff (8 h before bed, never after 14:00)

Home and the Watch offer "Alarm HH:MM". It is never armed by itself.

## Your experiments (the existing n-of-1 engine, `sleepctl/experiments.py`)

**Today → Your experiments.** Each experiment runs about two weeks: two cycles of 3 nights per arm, with a one-night washout.

| Experiment | Arms | Who runs it |
|---|---|---|
| Caffeine cutoff | noon vs 2 pm | You. The Watch and Home show tonight's cutoff. |
| Cooler middle of the night | −1.5 °F vs your curve | The bed, through tonight's autopilot plan |
| Warmer toward morning | +1.5 °F for the last 3 h vs your curve | The bed |
| In bed 30 min earlier | earlier vs your planned bedtime | You. The bedtime shown moves. |

Results use the engine's analysis: cycle-paired differences with a 95% interval. Nights flagged as illness or strain are left out.

## Home and away (`POST /presence`)

**Settings → This is home** puts a 150 m geofence around home, so iOS tells the app on arrival or departure even when it's closed. If the phone reaches the box on your home Wi-Fi, that counts as home too. Only "home" or "away" is ever sent, never your location.

- **Arriving home.** The evening wind-down (dim, warm lights at lights-down time) waits while you're out. Once you're back, it fires a few minutes after you arrive, on the lights you switch on.
- **A night away.** If you're not home for 2+ hours between 21:00 and 03:00, away mode turns on. It also turns on when you leave on the departure day of a saved travel plan.
- **Back home.** Away mode turns off when you're back, or as soon as someone is in the bed.

## Bedroom climate (`POST /room/climate`)

**Settings → Bedroom sensor** picks a HomeKit room with a temperature or humidity sensor (a thermostat, Eve, Aqara, HomePod).

- Its temperature becomes the room reading the bed steers on, ahead of the Pod's sensor.
- Humidity adds "humid bedroom" and "dry bedroom" to the disruptor analysis.
- `GET /room/climate` shows how a sleeper under a duvet would feel in that room. This uses the published two-node sleep model of Yan et al. 2022 (pythermalcomfort). It describes the room, not the heated bed, so it is reported and compared, not used to set the water temperature.

HomeKit needs the TestFlight build.

## Wind-down breathing (Watch)

**Evening or Bedtime → Breathe.** 6 breaths a minute (4 s in, 6 s out) with a wrist tap at each turn, for 2–15 minutes.

- "Warm the bed" starts the bed's fall-asleep warmth at the same time.
- Each session is logged (`POST /breathing`) and saved to Health as Mindful Minutes.
- The disruptor analysis compares nights with and without it, so it tells you whether it helps you.
