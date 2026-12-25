# Wake prevention (2026-12)

Warm the bed slightly when an awakening is likely, timed so the warmth reaches the skin in time,
and measure whether it works.

Code: `sleepctl/controller/controller.py` (the pre-empt block in `decide`, `_episode_dose`,
`_prevention_lead_min`), `controller/thermal.py` (additive settle), `learning/prevention.py`
(dose policy and verdict), `analysis/wake_patterns.py` (recurring windows). App: Tonight → Wake
prevention.

## What the evidence allows

- **The warning signs come seconds before an arousal, not minutes.**
  - Heart rate rises ~10 beats, about 10 s, before an EEG arousal (Bonnet & Arand 1997, n=12, doi:10.1016/s0921-884x(96)96070-1).
  - It rises before micro-arousals too (Sforza 2000, n=27).
  - The best heart-rate result is *detection* after onset (Basner 2007: AUC 0.91), not prediction.
  - We found no study that predicts awakenings minutes ahead from HR, HRV or movement.
- **The bed is slow.** The water moves in minutes: measured on the Pod 3, warming ~3.5 levels/min after ~1 min, cooling ~2 levels/min after ~2 min. The skin follows ~12 min behind.
- **Warming the skin does suppress wakefulness**, by 0.4 °C of skin temperature (Raymann 2008, doi:10.1093/brain/awm315). Torso warming works best (Fronczek 2008), which is where the Pod warms. Cold is more disruptive than heat (Haskell 1981).
- **A reactive change triggered by awakening risk has never been tested.**

So the maneuver acts on **slow** states and measures itself.

## What it does

1. **Triggers that last.**
   - Sustained restlessness: the risk, precursor and micro-arousal votes held on at least 3 of the last 5 maintenance ticks (`preempt_sustain_ticks` / `preempt_sustain_window`). A one-minute blip no longer moves the bed.
   - Predicted windows start at once: the anticipatory windows, and this sleeper's **recurring wake times** (`wake_patterns`). Those were computed for the dashboard but never handed to the controller; they are now.
2. **Timing from the bed's measured rates.** A predicted window is warmed ahead by the bed's reach time for the dose (`ThermalLatencyModel`, measured per direction) plus the skin lag plus 3 min. That is about 17 min, where a fixed 20 min was used before.
3. **A dose that counts.**
   - The warmth now **adds** to the phase schedule (Autopilot's offset), up to N + 2.5 °F (`preempt_max_total_f`).
   - Before, it was `max(phase, dose)`, so in the last 3 hours the +0.5 °F pre-empt was swallowed by the +1 °F late warmth and did nothing.
   - A rescue after an awakening still takes the larger of the two and does not stack (docs/THERMAL_SCHEDULE.md).
4. **A learned dose.** Each episode draws its dose from {0.5, 1.0, 1.5} °F (`preempt_dose_ladder_f`) by Thompson sampling. The input is a Beta posterior of "no awakening within 45 min" over acted episodes at that dose. A dose that prevents more is used more.
5. **A verdict.**
   - 30 % of episodes are still withheld at random as the control (`preempt_withhold_frac`).
   - The outcome window is now **45 min**, not 15. A 15 min horizon scored the dose before it could reach the skin.
   - Once each arm has 15 episodes, the app shows the awakening rate after warmed vs left-alone episodes, and whether the difference is clear.
   - Withheld episodes also give the trigger's precision. Recall is the share of awakenings that had an episode start in the 45 min before them.

The arrival diagnostic (`prevention_timing`) now measures arrival in the maneuver's direction. It is a
rise for this user, whose pre-empts warm. It used to look only for a drop, so it could never see a
warming pre-empt arrive.

## What would make it better

- A skin thermistor for a few nights, to replace the assumed 12 min skin lag with a measured one.
- Beat-to-beat intervals (the Polar strap) rather than once-a-minute heart rate: the published lead is under a minute.
- Patience: about 15 episodes per arm before a verdict.

## A sleeper running hot is not warmed

If the latest change by hand tonight was cooler, or (with none yet tonight) 2 of the last 5
nights had a cooler one (`learning/hand_changes.py`), a pre-empt episode **cools** by its dose,
once, from where the bed was when it started. The direction is stored with the episode
(`steer_events.direction`); warm and cool episodes have separate verdicts and only warm ones
teach the dose. Withholding and dose sampling each happen only on their own experiment night;
episodes from other nights are stored (`randomised = 0`) and left out of the verdict.
