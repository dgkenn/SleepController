# What the live sleep stage is built from

The stage the controller uses each 30-s tick (`controller.decide` → `estimate_sleep_stage`):

1. **The Pod's own stage** (Eight Sleep), when its heart-rate sample is fresh. It agrees with
   Apple's staging far better than ours (κ ≈ 0.85), so it wins when it is there.
2. Otherwise **OpenVitals** on the night's heart rate (`frame.hr_night`, every source in
   `sensor_samples`: the Watch, a strap, the phone), blended with **SleepECG** on beat
   intervals when the beats cover the night (a strap; the Watch's wrist windows are too sparse).
3. Fallbacks: the learned stager (heart rate, wrist counts, beat intervals, the autonomic
   rescorer), then a heart-rate + movement rule.
4. **Phone and Watch evidence** on top (`sleepctl/controller/stage_evidence.py`): a phone pickup
   or talking is awake; snoring is asleep; regular wrist / sonar breathing is NREM, irregular is
   not deep. Logged in the stage source ("openvitals+snore") for the nightly cross-check.
   On a night without wrist counts, a body movement in the phone's sonar echo doubts an
   unsure DEEP ("+sonar_movement") and decides stillness for the deep signature where the bed's
   own movement does not (`signals/sonar_motion.py`; never awake, never the frame's movement).
5. Structural rules (`hypnogram.constrain`) and hysteresis.

Every night the box compares its stage with Apple, AutoSleep, Eight Sleep and OpenVitals
(`learning.wearable_consensus`), refits the live stager's tuning, and keeps it only when it
helps on held-out nights.

## Fixed 2026-12-15 (the Watch was being dropped)

| Problem | Fix |
|---|---|
| A 10-60 min old Pod heart rate read as "out of bed", switching off the Watch's fusion and the stage | unknown, not out of bed (`eightsleep_direct._presence`) |
| "No beats + still" marked a sleeping Watch wearer "not worn" and blanked the heart rate | never for the Watch (`services._ppi_expected`) |
| A Verity on its charger marked the Watch off the arm and could end the night | off-arm counts only for its own band |
| Watch samples older than 30 s were dropped (it uploads every 30 s) → data-quality hold, no stage | 75 s (`wearable.WEARABLE_MAX_AGE_S`) |
| The frame's clock froze on a failed Pod fetch → the stage label froze | follows the freshest physiology |
| Capped HR history dropped the newest rows | keeps the newest |
| Beat source = whichever wrote last | the source with the most beats |
| Watch windows stamped at upload time | stamped when measured |
| A night begun on the box / Pod / web never started the Watch's stream | the phone and the Watch start it (`/status` `watch_stream`) |

Not used live, on purpose: Apple Health samples (they arrive hours late), the derived breathing
pauses / turns (minutes late; used for causes and learning), bed temperature.
