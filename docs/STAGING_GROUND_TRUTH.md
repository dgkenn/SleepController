# Which stager is "true": the ground-truth strategy (2026-12)

No source here is ground truth. That would take EEG (polysomnography or a validated headband).
Until EEG nights exist, every source is graded against the best *validated* one, and sources that
share an input are never counted as independent votes.

## The sources and what is known about them

| Source | Input | PSG validation | Role |
|---|---|---|---|
| Apple Watch stages | Watch accelerometer (+HR) | Independent: 4-class kappa 0.53-0.60; misses ~half of N3 (calls it core) | **Reference** (with its known deep under-call as a prior) |
| Eight Sleep | Bed sensor (BCG), and the Watch's heart rate through Health | Vendor claim only (78 % accuracy) | Earns a vote by agreeing with Apple, but not by copying it; fallback on nights without the Watch |
| OpenVitals | Watch HR | Author's: kappa 0.51 (Walch), 0.24 on DREAMT | **The live stager** (`ml/openvitals/live.py`) |
| Our learned stager | Watch HR | None on this user (0.24 vs Apple) | Fallback when OpenVitals has no answer |
| AutoSleep | Watch motion + HR | None | Sleep/wake + nightly totals only (its "Deep" is not N3) |

## Rules

1. **Apple is the reference.** `learning/ov_calibration.py` re-tunes the live stager against it,
   and `wearable_consensus.staging_trust` grades the live stager against it first.
2. **Correlated sources do not vote twice.** OpenVitals and our learned stager both read the Watch
   heart rate, and OpenVitals is now the live stager. So it is removed from the consensus
   `REFERENCES`: a stager may not vote on the label it is graded against. Any gated rater that
   agrees with Apple at kappa >= 0.85 is an **echo** (two independent consumer stagers cannot
   agree better than two human PSG scorers do): it does not vote where Apple staged, until it
   falls below 0.75. Where Apple is then the only voter, its stage stands at the lowest
   confidence that counts.
3. **Eight Sleep is tracked against Apple every night,** and is the route to a bed-only stager.
   On a night without the Watch its finished stages are a **fallback** label (marked
   `fallback`, confidence 0.70-0.75): never training or calibration truth, never a night towards
   the personal stager's 8, and half a night towards the trust gate.
   AutoSleep's nightly sleep total is only checked for plausibility (within an hour).
4. **The live stager is re-tuned each morning, conservatively.** Four per-class log offsets are
   fitted on a causal replay of each Apple night.
   - With fewer than 3 nights they are shrunk by n/(n+2).
   - From 3 nights they must beat the raw model on held-out nights (leave-one-night-out), or they
     are switched off.
   - Night one (2026-12-01): live OpenVitals 0.42 vs Apple, 0.58 with offsets fitted in-sample.
5. **The bed acts on labels only through the trust gate:** >= 3 of the last 7 nights at kappa
   >= 0.4 vs Apple.

## What would make it real: EEG calibration nights

- Wear a validated EEG headband for 7-10 nights alongside everything else, and drop the first
  night.
  - Muse S (the study used it, not the newer Athena): kappa 0.76 vs PSG, n=56. Check hypnogram export before buying.
  - ZMax: raw EEG plus an open-source scorer, 0.72.
- From those nights, estimate each source's personal confusion matrix. Fix the consensus model's
  matrices to them, and evaluate every stager against the EEG nights (never against a blend of
  its correlated peers).
  - `eval/hypnogram_import.py` already treats imported EEG nights as ground truth that outranks
    everything.
- Re-check with 2-3 EEG nights every few months: a new Watch, firmware or season moves the
  target.
- N3 varies a lot night to night, so stage-minute outcomes need many nights. Awakenings / WASO
  are the better n=1 outcomes.

Sources: Apple Watch Series 8 vs PSG (PMC11511193, PMC12038347); OpenVitals README; Eight Sleep's
2024 algorithm post; Dawid-Skene independence assumption (arXiv 2601.22336); Muse S Athena
(PMC12782022); ZMax/DreamentoScorer (bioRxiv 2023.08.18.553744).

## Wake truth and the wrist-motion override

- A tapped awakening (armband gesture, `POST /night/awake` from the Watch or the phone, a dial
  change) sets the live label awake at once, and is the awake label of the epochs around it when
  the personal stager trains and when the wake threshold is calibrated. It is scored against the
  label over the 3 minutes around it, not the single instant it arrived. Times given in the wake
  review count half; a bare "awake about N times" from the check-in counts a quarter.
- The wrist-motion "awake" override is replayed every morning with it off and at other
  thresholds (`learning/motion_wake_tuning.py`) and changes only on a held-out win over 5+
  nights that never catches fewer marked awakenings.

## What the stager learns from, and what it must earn (2026-12-31)

Refitted each morning when anything new has arrived. Everything below is decided on nights the
model did not see, and reported in the health snapshot (`staging_consensus.personal_stager`).

- **How it is fitted and read** (`personal_stager.tune`): tempered class weights, dropping what is
  constant over a night, and a causal filter over time. The choice itself is held out too.
- **The bed's own record** (`ml/bed_stager.py`): heart rate, HRV, breathing and tossing at the time
  they were *measured*, learned against Apple's stages on Watch nights, then carried forward by the
  delay that was really there. It joins the model only if it adds 0.02 and wins two nights in three.
  Eight Sleep's own stages are never a label: that would teach a copy of its opinion.
  With the Watch on, Eight Sleep may pass on the Watch's heart rate, so heart rate and HRV enter
  only as changes within the night.
- **No heart rate at all** (`personal_stager.quiet_model`): breathing, movement, the phone and the
  clock, used only if it beats the clock alone. It labels the night; the bed never acts on it.
- **What each app is good at** (`learning/rater_strengths.py`): scored on known awakenings (a tap, a
  hand on the dial) against how often the app says awake anyway. An app that reliably catches those
  Apple slept through adds its *awake* to the labels. Deep and REM cannot be settled without EEG.
- **Shared nights** (`learning/shared_nights.py`): a second person in the bed, by the switch on the
  night's page or the other side's own profile. Left out of training; never published.
