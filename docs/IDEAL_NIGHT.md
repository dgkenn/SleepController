# The ideal night: from sleep onset to the alarm, deviation, and thermal steering

This is the 2026-12 audit of how the controller decides what tonight *should* look like, how it
notices that the night is off course, and what it does to the bed about it. Code:
`sleepctl/controller/ideal_night.py` (the template), `controller/architecture.py` (the steerer),
`controller/controller.py` (`available_sleep_min`, persistence, trust gate),
`learning/wearable_consensus.py` (`staging_trust`), `learning/auto_experiments.py`.

## 1. What the literature says

**Architecture of a healthy adult night.**
- Total sleep is about 6.5–7 h in the lab. N3 is 15–20% and REM 20–25%.
- WASO is 20–40 min, and REM latency is 70–100 min.
- Sources: Ohayon 2004, 65 studies; Boulos 2019, 169 studies. Boulos found no age trend in N3% or REM% in adults.

**Cycles.** The median cycle is about 96 min, and the first cycle is shorter (Cajochen 2024, 6,064 cycles). The interval between REM onsets is about 91 min, with a within-night SD of about 20 min and a range of 70–150 min (Kishi & Van Dongen 2023).

**Deep sleep is homeostatic.**
- Slow-wave sleep is paid out fastest in cycle 1 and decays across the night (Process S: Daan, Beersma & Borbély 1984; Achermann 1993).
- Roughly 45–55% of a night's N3 falls in cycle 1 and about 80% by the end of cycle 2.
- How much N3 there is depends on time awake before sleep, not on when the alarm will ring.

**REM is back-loaded and circadian.**
- REM episodes lengthen across the night, and REM crests just after the core-temperature minimum (Dijk & Czeisler 1995).
- A 4-h night with a late bedtime kept its slow-wave sleep and lost REM and N2. A late bedtime also pulls REM *earlier* (Åkerstedt 2009).
- Five nights at 5 h kept slow-wave sleep and cut REM (Ong 2016).

**What to optimise.**
- The NSF consensus agreed on **continuity**: latency, awakenings, WASO of 20 min or less, efficiency of 85% or more. It found no consensus on stage percentages (Ohayon 2017).
- Fragmentation is what makes sleep unrestorative (Stepanski 2002).
- There is no evidence that pushing N3 above normal helps (closed-loop acoustic meta-analysis: g = 0.25, n.s.).
- So deficits count and surpluses never do.

**Temperature.**
- Mild proximal skin warming shortens sleep onset (Raymann 2005), and warm hands and feet predict fast onset (Kräuchi 1999).
- Mild skin warming reduced early-morning wake, mostly in older adults (Raymann 2008). Heat load reduces slow-wave sleep and REM (Okamoto-Mizuno).
- Conductive cooling mattresses raised N3 by 7–16 min and lowered HR by about 2 bpm (Kräuchi 2018; Herberger 2020/2024). In the 2024 study, people who cooled more lost second-half REM.
- A 2025 meta-analysis of cooling bedding found no significant stage effect (low certainty).
- Eight Sleep's own study found men cooler in the first half gained about 14 min deep, and warmer in the second half gained light sleep (Moyen 2024, unblinded, company authors).
- The only stage-timed PSG study **cooled in REM** (Kim 2025). Nothing supports a warm REM bias.
- The skin responds in 5–15 min, the core in 30–90 min.

**Detecting a deviation.**
- Consumer staging agrees with PSG at kappa about 0.2–0.5 (Chinoy 2021).
- Single epochs are noise. Act on a smoothed, cumulative deficit that is larger than night-to-night variation (about 15 min of N3) and persists, with hysteresis and a dwell time.

## 2. What the code did, and what was wrong

| Piece | Before | Problem | Now |
|---|---|---|---|
| Night length | The plan's estimate, made when the alarm was set | An alarm adopted from the Eight Sleep app at ~18:00 made the night about 13 h. The "ideal" deep curve then asked for about 22 min of deep 30 min after onset. | `available_sleep_min` = alarm − **detected onset**, as soon as onset is known |
| Ideal curve | Totals = % × night length, power curves over the fraction of the night | Deep scaled with the alarm, though physiologically it doesn't. There was no N3 or REM latency, and short nights looked like they "should" have less deep. | `NightTemplate`: curves in **minutes since onset** on a full night's schedule (your need). The alarm only truncates them, so a short night keeps ~95% of its deep and loses ~40% of its REM. |
| Steering window | First 60% of the night | On a long night this reached cycle 4, where there is little N3 to gain | Also within **2 cycles of onset** |
| Deficit band | 8 min, acted on at once | Inside night-to-night noise. A single-epoch flicker toggled it. | **12 min**, and it must **persist 10 min**. A running maneuver continues down to half the band (**hysteresis**) and does not drop on a stage flicker. |
| Acting on labels | `stage_label_actuation` off since 2026-09-25 (labels were unreliable): every verdict was shadow-only, permanently | No path to ever turn it back on | **Trust gate**: the deepen maneuver acts once our stager agrees with the Apple/Eight Sleep consensus at kappa ≥ 0.4 on ≥ 3 of the last 7 compared nights (`staging_trust`). Until then it is judged and logged, not acted on. When it acts, it cools at most 1 °F below neutral (`steer_deepen_max_drop_f`), because this user's awakenings are cold ones. |
| Experiment program | Cooler baseline, cooler-in-deep, warmer-in-REM | With label actuation off, the two stage-timed knobs are **never applied**. Each would have run 6–16 nights and "concluded" no difference. | Stage-timed arms run only once labels reach the bed. A running one is stopped, not concluded. |

## 3. The control law tonight

1. **Ideal.** At detected onset, the template is fixed from onset, the alarm and tonight's personalised deep/REM targets. The dashboard's steering panel shows `ideal_night`: cycles, the ideal deep and REM minutes reachable before the alarm, and how much of a full night's deep and REM tonight can hold.
2. **Comparison.** Each tick: deficit = ideal-by-now − accrued (deep, REM). This is cumulative, never per epoch. An implausible accrual (for example, REM above 60% of sleep) makes the steerer stand down.
3. **Steering, in priority order:**
   1. **Continuity first.** A predicted or detected awakening gets the settle or warm rescue (unchanged), and steering holds.
   2. **Wake handoff.** Within the wake window plus 45 min of the alarm, there is no deepening. The smart-wake ramp owns the bed.
   3. **Deepen** when all of the following hold:
      - LIGHT
      - within cycles 1–2
      - more than 12 min behind for at least 10 min
      - risk low
      - labels trusted
      - an "act" night
   4. **Schedule otherwise:**
      - learned neutral
      - late-phase warmth of +0.5 °F over the last 3 h (Raymann 2008; this user's late cold awakenings)
      - the pre-wake warm ramp
4. **n = 1.**
   - The deepen maneuver is randomised act/observe by night, so the learner compares cooling with the natural rate.
   - Apple's hypnogram re-grades every maneuver.
   - The standing program runs cooler-baseline crossovers on the recovery score now, and the stage-timed arms once the trust gate opens.
   - Adopted winners become the learned setpoints.

## 4. Next personalisation (needs a few weeks of dense-HR nights with Apple stages)

- Fit the cycle length, the deep decay constant and the REM latency to your own Apple nights. They are parameters of `NightTemplate`.
- Shift REM earlier when onset is later than habitual (the circadian REM gate; Åkerstedt 2009).
- Scale the night's deep budget by time awake before sleep (Process S at onset).
