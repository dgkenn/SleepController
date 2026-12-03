# Autopilot: a research curve that learns every night (2026-12)

Code: `sleepctl/learning/autopilot.py`. Wiring: `controller._phase_offset_f`, `live_daemon._apply_autopilot`,
the night close-out and the Apple ingest (`apple_health.kick_consensus`). App: Tonight → Autopilot.

## What it does

The night has three phases, counted from sleep onset and back from the wake time:

| Phase | When | Research preset (°F of water vs your neutral N) | Why |
|---|---|---|---|
| Early | first 3 h after onset (two cycles, most deep sleep) | −0.5 | A cooler first half deepens N3 in men (Moyen 2024; Herberger 2024). Kept to half a degree: you wake ~3× as often one degree colder, and the floor and cold rescue still stand under it |
| Middle | between | 0 | Neutral |
| Late | last 3 h before the wake | +1.0 | Skin warming suppresses early-morning waking (Raymann 2008, doi:10.1093/brain/awm315). Clearly warm late adds awakenings (Moyen 2024), so it stays within N…N+2 |

The first three nights run the preset exactly. After that, every morning:

1. **Score the night by phase.**
   - Awakenings come from Apple's awake segments when Apple has staged the night, otherwise from our detector, and must be at least 2 min long.
   - Each awakening is charged to the phase that was running ~26 min earlier, because the water takes that long to act (see below).
   - Each awakening is weighted by how long it kept you up: 1 for a brief one (up to 5 min awake), +1 for every further 15 min, at most 3. An hour lying awake costs more than a turn-over you never remember, since time awake is what leaves you unrefreshed.
   - A manual change to the dial counts as two awakenings. It also counts as **direction**: turning it warmer rules against every colder offset for that phase, and cooler the opposite.
   - The hour after a manual change is left out, because the bed was running your temperature, not the plan's.
2. **Fit one curve per phase.**
   - log(events per hour) = a + b·x + c·x², where x is the offset. The sweet spot is −b/2c.
   - Priors put each sweet spot on the preset (sd ≈ 1 °F). The curvature c is shared by all phases.
   - It is a Poisson log-linear model, so it has one optimum. The first version had a non-convex form that could walk the wrong way; the simulation caught it.
   - Pooling all nights into a curve matters. With about one awakening per phase-night, judging each offset separately would take ~150 nights per offset.
3. **Choose tonight.**
   - Every phase runs its best offset, except one: the least certain phase draws its sweet spot from the posterior (Thompson sampling).
   - That draw may go up to 1 °F warmer, or 0.5 °F colder, than the best (your cold side is the steep one).
   - There is no exploring on a short work night or a sham night of the efficacy trial.
   - Room temperature (cool / mild / warm) is the context: nights in the same band count fully, other bands at 30 %.

The whole-night dose trial and the "Auto:" experiment program stand down while Autopilot is on. They would
change the same temperatures. The dose trial's recorded nights seed Autopilot at half weight.

## The bed's measured heating and cooling rates

Every phase change is timed so you **feel** the new phase when it starts.

- The commanded change finishes `lead` minutes before the boundary, after a 20 min ramp.
- `lead` = the bed's reach time for that step plus the water-to-skin lag:
  - **Reach time:** `ThermalLatencyModel`. These are the Pod 3 rates measured on 2026-11-30, then refined from the bed's own nights: heating ~3.5 levels/min after ~1 min, cooling ~2 levels/min after ~2 min. About 4 levels = 1 °F near 69 °F.
  - **Skin lag:** `thermal_response_lag_min`, 12 min.
- With the preset this is ~14 min for both changes.
- Warming is faster than cooling, so a colder step gets a longer lead.

## Simulated before it went live

Setup: 40 nights × 6 simulated sleepers per scenario.

- **Bed:** the water moves at the measured per-direction rates and lags, and the skin follows the water with a 12 min time constant.
- **Sleeper:** awakenings depend on the temperature the sleeper feels. A cold sleeper sometimes turns the bed up by hand.
- **Scoring:** each night goes through the real scoring code, with Apple-style awake segments.
- **Cost:** awakenings + 2 × manual changes per night.

| True sweet spots (early / middle / late) | Fixed research curve | Autopilot, nights 1–10 | Autopilot, nights 31–40 |
|---|---|---|---|
| Near the preset (0 / +0.5 / +1.5) | 3.35 | 3.85 | 3.58 |
| Cold-sensitive (+0.5 / +1 / +2) | 8.43 | 5.08 | **3.57** (found exactly by half the sleepers) |
| Far (+1 / +1.5 / +2) | 11.6 | 8.07 | **4.10** |

Exploring costs a little when the preset is already right. It pays off strongly when the preset is
wrong, as it was for the cold nights this sleeper rescued by hand. Changing at the boundary instead of
early made little difference here (~0.1 events a night), because a 14 min shift is small against 3 h
phases. It is kept because it is correct and free.

## Limits and what would improve it

- There is no published study of per-night thermal learning for sleep. This design is ours, built on the evidence above.
- Phase outcomes are noisy, so expect weeks, not days. The fitted curve and the hours behind each offset are on `/api/autopilot`.
- Bed or skin temperature is not reported on this account. A skin thermistor for a few nights would replace the assumed 12 min skin lag with a measured one.
