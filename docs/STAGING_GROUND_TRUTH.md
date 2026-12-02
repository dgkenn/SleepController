# Which stager is "true": the ground-truth strategy (2026-12)

No source here is ground truth. That would take EEG (polysomnography or a validated headband).
Until EEG nights exist, every source is graded against the best *validated* one, and sources that
share an input are never counted as independent votes.

## The sources and what is known about them

| Source | Input | PSG validation | Role |
|---|---|---|---|
| Apple Watch stages | Watch accelerometer (+HR) | Independent: 4-class kappa 0.53-0.60; misses ~half of N3 (calls it core) | **Reference** (with its known deep under-call as a prior) |
| Eight Sleep | Bed sensor (BCG) | Vendor claim only (78 % accuracy) | Independent modality; earns a vote by agreeing with Apple |
| OpenVitals | Watch HR | Author's: kappa 0.51 (Walch), 0.24 on DREAMT | **The live stager** (`ml/openvitals/live.py`) |
| Our learned stager | Watch HR | None on this user (0.24 vs Apple) | Fallback when OpenVitals has no answer |
| AutoSleep | Watch motion + HR | None | Sleep/wake + nightly totals only (its "Deep" is not N3) |

## Rules

1. **Apple is the reference.** `learning/ov_calibration.py` re-tunes the live stager against it,
   and `wearable_consensus.staging_trust` grades the live stager against it first.
2. **Correlated sources do not vote twice.** OpenVitals and our learned stager both read the Watch
   heart rate, and OpenVitals is now the live stager. So it is removed from the consensus
   `REFERENCES`: a stager may not vote on the label it is graded against. AutoSleep in "Apple
   Sleep" mode re-uses Apple's stages and is gated as an echo (kappa >= 0.95 vs Apple).
3. **Eight Sleep is tracked against Apple every night.** It is the only fully independent source,
   and it is the route to a bed-only stager.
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
  - Muse S Athena: kappa 0.76 vs PSG, n=56. Check hypnogram export before buying.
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
