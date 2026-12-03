# Outcomes, reports and evening light (December 2026)

Built for one question: why wake up unrefreshed after what looks like enough sleep? Everything
here is private to the box (never in the public `health` snapshot).

## Report for a sleep doctor (`/report`, `GET /api/report/doctor?nights=14`)

`sleepctl/learning/airway.py`. Per night, from Apple's sleep stages:

| measure | source | note |
|---|---|---|
| blood oxygen: lowest, readings < 90 %, share < 92 % | Watch background SpO2 | about one reading an hour; one low wrist reading can be an artefact |
| breathing rate (mean, max) | Watch | |
| breathing disturbances / h | Apple (watchOS 11+), metric `breathing_disturbances` | Health Auto Export, the Shortcut (`kind: breathing_disturbances`) and the export.zip importer all accept it |
| heart-rate jumps / h of sleep | controller heart rate (else Apple's) | a rise of 10+ bpm over the previous 10 min median, counted once per surge: a rough arousal proxy |
| snoring minutes | Eight Sleep's nightly record | the Pod 3 reports 0 every night: shown as "not measured" |
| awakenings, WASO, deep, REM | Apple stages | |
| how rested you felt | morning check-in | |

The summary says what stands out, what is not measured yet, and the limits: consumer devices,
no AHI, not a sleep study. Print it from the page ("Print / save PDF").

## What matches how you feel (`GET /api/outcomes/felt`, Learning page)

`sleepctl/learning/felt.py`. The morning check-in is now three taps (rested, wake-ups
remembered, anything last night). From 8 rated nights, each measured outcome is ranked by
Spearman correlation with the rating, so the controller's targets can follow what you actually
feel. Remembered vs measured wake-ups are compared too (most short wakes are not remembered).

Autopilot now weights each awakening by its length (see `docs/AUTOPILOT.md`).

## What disrupts your sleep (`GET /api/outcomes/disruptors`, Learning page)

`sleepctl/learning/disruptors.py`. Nights with vs without each factor: the check-in chips
(caffeine, alcohol, late work, stress, illness, travel) and measured ones (asleep an hour later
than usual, short night before, warmer room, weekend, work night). Outcomes: time awake,
awakenings, lowest heart rate, HRV, felt rest. A permutation test keeps small samples honest;
3+ nights each side before judging. Associations, not causes.

## Your bedtime (`GET /api/sleep/audit`, Tonight page)

`sleepctl/learning/schedule_audit.py`, from the Watch's measured sleep over 14 nights: sleep
debt against an 8 h need, the Sleep Regularity Index (Phillips 2017), onset/wake spread, social
jet lag, and tonight's in-bed time = alarm - need - your usual time to fall asleep - a share of
the debt (repaid over a week, at most an hour a night).

## Evening and night light (Hue)

`live_daemon._hue_evening`, toggles in the Hue card (both default on):

- **Wind-down**: at "lights down" (an hour before tonight's in-bed time), lights that are on fade
  to warm and dim over 15 min. Lights that are off stay off. Once an evening; not once asleep.
- **Path light**: after falling asleep, two absent bed readings in a row light the room's
  dimmable bulbs at the dimmest warm setting, only if they are all off. Never the therapy lamp
  or an on/off plug (a room's members are lit one by one, not the group). Off a minute after you
  are back in bed or after 20 min, and then not again until you have been back in bed. A bulb
  you turned up since is left on. Which bulbs it lit is kept in `settings_kv[path_light_state]`,
  so a restart, a Hue change or switching the feature off still turns them off. At the wake the
  sunrise takes the bulbs over. Its log lines are kept out of the public health snapshot.
