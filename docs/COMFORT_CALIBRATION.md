# Comfort calibration: why you were cold, and how the bed now finds your temperature

## What was wrong (2026-12-04)

- **The comfort band was a summer measurement.** It came from an August comfort sweep (done
  awake, a few minutes per step) plus one August night whose awakenings at 70-72 °F water were
  read as "too warm". Neutral 69 °F, warm edge 69.5 °F, plus a +1 °F re-anchor: the controller
  believed 70 °F was comfortable and was clamped near 73 °F at most.
- **It only learned from morning check-ins**, and none had been filed since September, so it
  never moved. Your hand on the dial only changed *that night's* floor (1 °F above where the
  bed had been), and was forgotten the next night.
- **You were choosing 76.5 °F** (dial −1.9) and holding it all night on 2026-12-03, then
  89-90.5 °F (dial +2.6/+3.1) towards morning, while the controller sat at 70-73 °F.
- **Two things made cold nights colder:** the fall-asleep settle went 2 °F *below* neutral
  (68 °F), and the new room adjustment cooled the bed for a room "warmer than usual" when
  "usual" was still the 70 °F default.

## The strategy: your choices are the calibration

1. **Revealed preference (automatic, no forms).** Every minute of a Manual setting during a
   night, and every change you make on the Pod or in the app, is a vote for that temperature,
   by phase of the night (early / middle / late). Nights are kept as summaries and weighted by
   recency (half-life 7 nights), so the season you are in wins over the one you were in.
   `sleepctl/learning/comfort_revealed.py`.
2. **Asymmetric on purpose.** If you have chosen warmer than the bed's neutral, the bed moves
   to your choice from the very next night. If you have chosen cooler, it moves only part of
   the way per night. Being cold all night is the failure being fixed.
3. **The band follows you.** Tonight's neutral is your revealed neutral; the comfort band is
   re-centred on it (cool edge −2 °F, warm edge +3 °F or more if you warm late), replacing the
   summer band's ceiling.
4. **Late-night warmth from you.** If you warm the bed towards morning, that extra warmth (up to
   +4 °F) becomes a floor under Autopilot's late phase.
5. **Within a night:** a warmer change holds for an hour and then the bed never drops below
   halfway between where it was and what you chose. In Manual, a change on the Pod becomes the
   Manual temperature.
6. **No cooling on guesses:** the room adjustment only warms the bed until it has learned your
   usual room (5 nights); the fall-asleep settle is at your neutral, not below it.
7. **Morning answers still count** (too cold / just right / too warm), on top.

## What you do

- **Use the dial whenever you're cold or warm** — in Auto. That is the calibration; there is
  nothing else to fill in. Each change is held for an hour and learned for the next nights.
- Optional: answer the morning check-in when it is offered.
- Expect the bed to match you within 1-3 nights; check-ins and changes after that are fine
  adjustments.

## Where to see it

`/diag/all` -> `runtime_state.extra.comfort_revealed` (neutral, per-phase extra, nights,
why) and the daemon log line `comfort: neutral X -> Y`.

## The room reading needs your thermometer

The Pod's "room" sensor is in the bed system, not the room. On 2026-12-03/04 it read a steady
73.6-74.3 °F all night (whether the bed was at −1.9 or +3.1) while a thermometer in the room said
69 °F. So:

- **Home > under the dial > "check with thermometer"**: type what your thermometer says. The
  box pairs it with the Pod's reading at that moment and corrects every Pod room reading by the
  median difference, past nights included (they are stored raw).
- Do it 3+ times at different room temperatures (a cold morning, a warm evening). If the Pod's
  reading barely moves while the thermometer does, the box concludes the Pod does not follow
  your room and switches the room adjustment off (the forecast-based adjustment stands).
- A Hue motion sensor in the bedroom, or a jailbroken Pod's ambient sensor, would replace this.

## A real room sensor, if you have one

If the Hue bridge has a **motion sensor** (every one has a thermometer), the box finds it on its
own and uses it as the bedroom temperature, ahead of the Pod's sensor and without the Pod's
correction. Nothing to set up beyond the Hue pairing that is already done.

## Which measurement explains your comfort? (analysis only)

`GET /comfort/correlates` (`sleepctl/learning/comfort_correlates.py`) asks whether something
other than the bed temperature explains what you find comfortable. It changes nothing on the bed.

- **Candidates, per night:** the bed setting (water °F), the Pod's bed-surface reading, the room
  (Pod, thermometer-corrected; HomeKit if stored), outside (`context.outdoor_temp_f`), your wrist
  temperature (Apple sleeping wrist temperature), and the gaps: wrist − bed, wrist − room,
  bed − room, bed − outside, and the bed corrected for the room (bed − 0.3 × (usual room − room)).
- **Question 1, the temperature you choose** (`comfort_revealed`, overall and per phase): does
  the room, the weather or your wrist explain why some nights you choose warmer? A one-variable
  model is compared with one fixed comfort temperature. Bed readings are left out here: the bed
  follows your choice, so they would explain it trivially.
- **Question 2, cold vs warm nights** (your hand on the dial + the morning "too cold / just
  right / too warm", via `room_comfort.comfort_errors`): does any measurement separate them
  better than the bed setting alone, on the same nights?
- **Honest with few nights:** every model is judged leave-one-night-out. A measurement is
  called better only if it cuts that error by 10% or more AND the bootstrap 95% interval of its
  rank correlation excludes zero. No statistics below 6 nights; two-variable models (e.g. bed +
  room) only from 12. What is missing is listed ("No wrist temperature on N of M nights").
- Runs at the nightly close-out and is cached in `settings_kv` (`comfort_correlates`, private).
  The public health snapshot (`learning_program.comfort_correlates`) carries only metric names,
  n, r/rho and verdicts: no nights, no temperatures.
