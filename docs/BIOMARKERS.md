# Personal biomarkers

`sleepctl/biomarkers/` turns what the box already stores into ~35 physiological markers, each
judged against **your own** history (never a population norm). Wellness information, not a
diagnosis.

| Piece | File |
|---|---|
| Pure estimators (beat runs, PRSA, fragmentation, DFA, CPC, SRI, RA/IS/IV, cosinor, trend p) | `sleepctl/biomarkers/estimators.py` |
| Fail-soft readers of the stored data | `sleepctl/biomarkers/sources.py` |
| Definitions, units, good direction, minimum data | `sleepctl/biomarkers/catalog.py` |
| Verified references | `sleepctl/biomarkers/evidence.py` |
| Baselines, status, trend | `sleepctl/biomarkers/baseline.py` |
| Compute + store + API views + public snapshot | `sleepctl/biomarkers/engine.py` |
| HTTP | `dashboard/api/app/biomarkers_api.py` |
| Synthetic test nights (no real data) | `sleepctl/biomarkers/synthetic.py` |
| Tests | `tests/test_biomarker_estimators.py`, `tests/test_biomarker_engine.py`, `dashboard/api/tests/test_biomarkers_api.py` |

Explicitly **not** included: LF/HF as a "stress balance" (the sympathetic reading of LF is not
supported) and any proprietary composite score.

## When it runs

* **Morning close-out** (`live_daemon`, after comfort correlates, own `try`): a background run on
  its own thread and DB connection, one log line with counts only
  (`biomarkers: 11 dates, 186 values in 0.7 s`).
* **On demand**: `GET /biomarkers` starts a background recompute when the last run is more than
  3 h old (Apple's stages and readings arrive after the close-out); `?recompute=true` runs it now
  (bounded to 60 s).
* **First run backfills** all available history (up to 400 days), newest first; a run cut short
  by its time budget resumes where it stopped. Later runs recompute the last 10 days (late
  uploads) and finish any open backfill. A date whose inputs disappeared has its row removed.

## Storage

`biomarkers (date, key, value, quality, n, meta JSON, computed)`, primary key `(date, key)`,
created with `CREATE TABLE IF NOT EXISTS` (plus `biomarker_runs`, one row of run state: backfill
progress and the latest "why insufficient" per marker). `date` is the **night date** (the noon
rule: the evening the night started) for night markers and the local calendar date for day
markers. `meta.src` names the input source; `quality` is `good | fair | low | approximate`.

## Baselines and status

* Baseline: median and robust spread (1.4826 x MAD) of the marker's values in the 30 days before
  the latest one (the 90-day window when 30 days hold fewer than 7 values; both are returned).
  Usual range = median +/- 2 robust SD, with a per-marker minimum spread so a flat history is
  not "abnormal" by a rounding step.
* Only values from the **same source** as the latest one count (beats vs live HRV vs Apple SDNN;
  Apple dBA vs the phone's uncalibrated dBFS; Apple's wrist deviation vs an absolute reading).
* Status: `normal` / `high` / `low`; `insufficient` with a reason when there is no value, it is
  older than 30 days, or the baseline has fewer than 7 values. When the newest date tried had no
  value, `latest_attempt` says why (e.g. "beats too sparse ...").
* Trend: OLS slope over the last 30 days (per week) with its two-sided t-test p; needs 6 values.

## API

`GET /biomarkers` -> `{generated, last_run, backfill_complete, refreshing, markers: [{key, name,
group (heart|cardioresp|rhythm|daytime), unit, latest: {date, value, quality, n, src},
baseline: {median, low, high, n, window_days}, baseline_90d, status, good_direction
(higher|lower|in_range), trend_30d: {slope_per_week, p, n}, evidence: {summary, refs: [{id,
citation, pmid, doi, finding, verified}]}, min_data, limits, explain, insufficient_reason?,
latest_attempt?, details?, deviation? (respiratory rate)}]}`

`GET /biomarkers/{key}?days=90` (7-400) -> `{key, name, unit, series: [{date, value, quality,
src}], baseline, status, trend_30d, evidence, explain}`. Both login-gated.

## Privacy (the repo and the `health` branch are public)

The health snapshot's `biomarkers` block carries marker **keys, status counts and coverage
counts only** -- never a value, a date of a value, or a baseline (`test_biomarkers_api.py`,
`test_biomarker_engine.py` assert it). The daemon log line carries counts only. All tests use
synthetic signals.

## Data sources and what is computable today

Read store-agnostically (any new path that files data in these tables is picked up):

* **Beat intervals**: `rr_intervals`, any source (band PPI/RR, the Watch's BCG beats `watch_bcg`,
  Apple's beat-to-beat series `apple_hrv`, ECG/camera checks), one source per night (the one with
  the most beats), each beat walked back from its row's stamp. Artefact filter: intervals outside
  300-2000 ms, or > 20 % from the previous accepted beat, are dropped and end the run; a time gap
  > 3 s ends the run; only runs >= 5 min are used.
* **Sleep episode / stages**: Apple's stages (main episode), else the consensus hypnogram, else
  the Pod's hypnogram, else the live stager. Stage-specific HRV prefers the consensus.
* **Heart rate**: the live feed (`sensor_samples`) when dense, else Apple Health, else
  `raw_samples`. Breathing waveform: `signal_chunks` (wrist motion, else phone sonar).
* **Apple Health** (`apple_health`) by metric name with aliases, including the kinds arriving
  from the Health-ingest work (walking speed/step length/asymmetry/double support/steadiness,
  walking HR, 1-minute HR recovery, six-minute walk, sleeping breathing disturbances); absent
  kinds simply read as no data.

As of the 2026-12-16 public health snapshot (counts only): dense Apple heart rate, hourly steps,
SpO2, respiratory rate, resting HR, daylight, environmental audio, Apple HRV and sleep stages
arrive daily, while the live wearable reported `rr_history_n = 0` (no continuous beat runs).
So:

* **Computable now**: nocturnal HR dip, nadir HR + timing, resting HR, VO2max (when Apple writes
  it), overnight respiratory rate, SpO2 minimum / share < 90 % (approximate), breathing
  disturbances (when present), sleep regularity, RA/IS/IV, 24-h HR cosinor amplitude/acrophase,
  wrist temperature deviation (sparse), social jet lag, daylight, night noise, night HRV
  (approximate, from the live feed or Apple SDNN) and HRV stability from it; HR recovery from
  workouts with a measured or computable 1-minute recovery.
* **Need new data**: deceleration capacity, fragmentation, DFA alpha1, beat-based night/deep/
  NREM-vs-REM HRV and cardiopulmonary coupling need >= 5-min continuous clean beat runs (the
  overnight continuous Watch captures being added elsewhere); CPC additionally needs a breathing
  waveform (Watch wrist motion or phone sonar) at the same time. The gait markers need the new
  Apple mobility kinds. Until then they report `insufficient` with the reason.

## The markers

### Heart

#### `deceleration_capacity` -- Deceleration capacity

- **What / how computed here:** Average size of the heart's beat-to-beat slowing (phase-rectified signal averaging), a marker of vagal modulation.
- **Unit:** ms. **Good direction:** higher. **Minimum data:** clean continuous beat-interval runs of >= 5 min during the main sleep episode (intervals 300-2000 ms, no > 20 % jump between beats); >= 50 deceleration anchors.
- **Evidence:** Low deceleration capacity predicted death after myocardial infarction better than ejection fraction or SDNN.
  - Bauer A, et al. Deceleration capacity of heart rate as a predictor of mortality after myocardial infarction: cohort study. Lancet. 2006;367:1674-81. PMID 16714188, doi:10.1016/S0140-6736(06)68735-7. -- Phase-rectified deceleration capacity from 24-h Holter predicted mortality after MI better than LVEF and SDNN (AUC 0.80 vs 0.67/0.69 in London; 0.74 vs 0.60/0.64 in Oulu).
- **Limits:** Validated on 24-h ECG Holter in heart-attack survivors; here it is a sleep-only value from optical/ballistocardiographic beats, so track it against yourself.

#### `hr_fragmentation` -- Heart-rate fragmentation (PIP)

- **What / how computed here:** Percentage of inflection points in the beat-interval series: how often the heart rate flips between speeding up and slowing down. IALS, PSS and PAS ride along in the details.
- **Unit:** %. **Good direction:** lower. **Minimum data:** clean continuous beat-interval runs of >= 5 min during the main sleep episode (intervals 300-2000 ms, no > 20 % jump between beats); >= 50 intervals.
- **Evidence:** Fragmentation rises with age and coronary disease and predicted cardiovascular events in MESA where classic HRV did not.
  - Costa MD, Davis RB, Goldberger AL. Heart rate fragmentation: a new approach to the analysis of cardiac interbeat interval dynamics. Front Physiol. 2017;8:255. PMID 28536533, doi:10.3389/fphys.2017.00255. -- Introduced PIP, IALS, PSS and PAS; fragmentation rose with age in healthy people, was higher in coronary artery disease, and separated the groups better than short-term HRV, sample entropy and DFA alpha1.
  - Costa MD, et al. Heart rate fragmentation as a novel biomarker of adverse cardiovascular events: the Multi-Ethnic Study of Atherosclerosis. Front Physiol. 2018;9:1117. PMID 30233384, doi:10.3389/fphys.2018.01117. -- In 1963 MESA participants (sleep-study ECG), higher fragmentation predicted incident cardiovascular events (HR 1.43) and CV death (HR 1.65) after adjustment; traditional HRV and DFA indices did not.
- **Limits:** Very sensitive to missed or extra beats: a wrist sensor's detection errors look like fragmentation, which is why the artefact filter is strict.

#### `dfa_alpha1` -- DFA alpha1 (short-term scaling)

- **What / how computed here:** Short-term fractal scaling exponent of the beat-interval series (box sizes 4-16 beats): ~1.0 is the healthy 1/f-like structure, ~0.5 is random, ~1.5 is overly smooth.
- **Unit:** unitless. **Good direction:** in_range. **Minimum data:** clean continuous beat-interval runs of >= 5 min during the main sleep episode (intervals 300-2000 ms, no > 20 % jump between beats); >= 100 beats per run.
- **Evidence:** A reduced alpha1 (< 0.75) was the strongest HRV predictor of death after myocardial infarction; DFA was introduced by Peng et al.
  - Peng CK, Havlin S, Stanley HE, Goldberger AL. Quantification of scaling exponents and crossover phenomena in nonstationary heartbeat time series. Chaos. 1995;5:82-7. PMID 11538314, doi:10.1063/1.166141. -- Described detrended fluctuation analysis and the crossover between short- and long-range scaling exponents of heartbeat series.
  - Huikuri HV, et al. Fractal correlation properties of R-R interval dynamics and mortality in patients with depressed left ventricular function after an acute myocardial infarction. Circulation. 2000;101:47-53. PMID 10618303, doi:10.1161/01.cir.101.1.47. -- In 446 post-MI patients with EF <= 35 %, reduced short-term exponent alpha1 (< 0.75) was the strongest HRV predictor of all-cause mortality (RR 3.0).
- **Limits:** alpha1 falls in deep sleep and rises in REM and waking, so the nightly value moves with sleep architecture as well as with the heart.

#### `hrv_night_rmssd` -- Night HRV (RMSSD)

- **What / how computed here:** Median RMSSD of 5-min windows of clean beats during sleep (falls back to the live feed's HRV, then Apple's overnight SDNN, flagged by source).
- **Unit:** ms. **Good direction:** higher. **Minimum data:** one 5-min clean beat window, or live/Apple HRV readings during the sleep episode.
- **Evidence:** Vagally mediated HRV; the input to HRV stability below.
  - Plews DJ, Laursen PB, Stanley J, Kilding AE, Buchheit M. Training adaptation and heart rate variability in elite endurance athletes: opening the door to effective monitoring. Sports Med. 2013;43:773-81. PMID 23852425, doi:10.1007/s40279-013-0071-8. -- Review: use rolling averages and the CV of Ln rMSSD rather than single-day values; interpretation is individual.
- **Limits:** Different sources (beats, live feed, Apple SDNN) are not interchangeable; the baseline only compares values from the same source.

#### `hrv_stability` -- HRV stability (7-day CV of ln RMSSD)

- **What / how computed here:** Coefficient of variation of the nightly ln RMSSD over the last 7 nights (same source only).
- **Unit:** %. **Good direction:** in_range. **Minimum data:** >= 5 of the last 7 nights with night HRV from one source.
- **Evidence:** Day-to-day variation of ln RMSSD tracked adaptation and over-reaching in athletes; a change from your usual variability is the signal, not its absolute size.
  - Plews DJ, et al. Heart rate variability in elite triathletes, is variation in variability the key to effective training? A case comparison. Eur J Appl Physiol. 2012;112:3729-41. PMID 22367011, doi:10.1007/s00421-012-2354-4. -- In a two-athlete case comparison the coefficient of variation of daily Ln rMSSD shifted as one athlete progressed to non-functional over-reaching while staying stable in the control; day-to-day variation as a monitoring signal.
  - Plews DJ, Laursen PB, Stanley J, Kilding AE, Buchheit M. Training adaptation and heart rate variability in elite endurance athletes: opening the door to effective monitoring. Sports Med. 2013;43:773-81. PMID 23852425, doi:10.1007/s40279-013-0071-8. -- Review: use rolling averages and the CV of Ln rMSSD rather than single-day values; interpretation is individual.
- **Limits:** Evidence is from athletes' morning readings; overnight values are steadier.

#### `hrv_deep_rmssd` -- HRV in deep sleep

- **What / how computed here:** Median RMSSD of 5-min beat windows scored deep sleep (stages: the morning consensus, else Apple's, else the Pod's, else the live stager).
- **Unit:** ms. **Good direction:** higher. **Minimum data:** two 5-min clean beat windows in deep sleep (or live HRV readings while staged deep).
- **Evidence:** NREM, deepest in slow-wave sleep, is the night's most parasympathetic state.
  - Trinder J, et al. Autonomic activity during human sleep as a function of time and sleep stage. J Sleep Res. 2001;10:253-64. PMID 11903855, doi:10.1046/j.1365-2869.2001.00263.x. -- During NREM sleep autonomic balance shifts to parasympathetic dominance; during REM it is similar to wakefulness.
- **Limits:** Only as good as the stage labels; wearable deep-sleep scoring is approximate.

#### `hrv_nrem_rem_ratio` -- NREM / REM HRV ratio

- **What / how computed here:** RMSSD in NREM (light + deep) divided by RMSSD in REM.
- **Unit:** x. **Good direction:** higher. **Minimum data:** two 5-min clean beat windows in NREM and two in REM.
- **Evidence:** Autonomic balance shifts to parasympathetic in NREM and back toward waking levels in REM.
  - Trinder J, et al. Autonomic activity during human sleep as a function of time and sleep stage. J Sleep Res. 2001;10:253-64. PMID 11903855, doi:10.1046/j.1365-2869.2001.00263.x. -- During NREM sleep autonomic balance shifts to parasympathetic dominance; during REM it is similar to wakefulness.
- **Limits:** Depends on stage labels; RMSSD can rise in REM through irregular breathing.

#### `nocturnal_hr_dip` -- Nocturnal heart-rate dip

- **What / how computed here:** How far mean sleeping heart rate falls below your daytime (10:00-20:00) heart rate: (day - night) / day x 100.
- **Unit:** %. **Good direction:** higher. **Minimum data:** heart rate covering half the sleep episode, and Apple daytime heart rate in >= 6 hours of the day before.
- **Evidence:** A blunted sleep heart-rate dip (< 10 %) was independently associated with all-cause mortality.
  - Ben-Dov IZ, et al. Blunted heart rate dip during sleep and all-cause mortality. Arch Intern Med. 2007;167:2116-21. PMID 17954807, doi:10.1001/archinte.167.19.2116. -- In 3957 ambulatory-monitoring patients, a blunted sleep heart-rate dip (< 10 % non-dipping) was independently associated with all-cause mortality (HR 2.67 lowest vs highest decile).
- **Limits:** Daytime mean includes exercise and stress; sparse daytime readings bias it.

#### `nadir_hr` -- Night heart-rate nadir

- **What / how computed here:** Lowest 5-minute rolling mean of the sleeping heart rate.
- **Unit:** bpm. **Good direction:** lower. **Minimum data:** heart rate covering half the sleep episode.
- **Evidence:** Lower resting heart rates go with lower mortality at population level.
  - Zhang D, Shen X, Qi X. Resting heart rate and all-cause and cardiovascular mortality in the general population: a meta-analysis. CMAJ. 2016;188:E53-63. PMID 26598376, doi:10.1503/cmaj.150535. -- 46 studies, 1.2 M people: each 10 bpm higher resting heart rate carried a relative risk of 1.09 for all-cause mortality.

#### `nadir_timing` -- Heart-rate nadir timing

- **What / how computed here:** When the nadir happened, as a fraction of the sleep episode (0 = sleep onset, 1 = final wake).
- **Unit:** fraction of night. **Good direction:** in_range. **Minimum data:** heart rate covering half the sleep episode.
- **Evidence:** Descriptive: a late nadir is commonly attributed to late meals, alcohol or a late workout; no outcome study is cited.
  - (no outcome reference; descriptive only)

#### `resting_hr` -- Resting heart rate

- **What / how computed here:** Apple Watch's daily resting heart rate.
- **Unit:** bpm. **Good direction:** lower. **Minimum data:** one Apple resting heart-rate value that day.
- **Evidence:** Each 10 bpm higher resting heart rate: RR 1.09 for all-cause mortality (meta-analysis).
  - Zhang D, Shen X, Qi X. Resting heart rate and all-cause and cardiovascular mortality in the general population: a meta-analysis. CMAJ. 2016;188:E53-63. PMID 26598376, doi:10.1503/cmaj.150535. -- 46 studies, 1.2 M people: each 10 bpm higher resting heart rate carried a relative risk of 1.09 for all-cause mortality.

#### `hr_recovery` -- Heart-rate recovery (1 min)

- **What / how computed here:** Heart-rate drop in the first minute after a workout ends (Apple's value, else computed from the Watch's heart rate around the workout's end).
- **Unit:** bpm. **Good direction:** higher. **Minimum data:** one workout of >= 10 min reaching >= 100 bpm.
- **Evidence:** Slow 1-minute recovery after exercise strongly predicted mortality.
  - Cole CR, et al. Heart-rate recovery immediately after exercise as a predictor of mortality. N Engl J Med. 1999;341:1351-7. PMID 10536127, doi:10.1056/NEJM199910283411804. -- An abnormal (slow) 1-minute heart-rate recovery after exercise testing strongly predicted death (RR 4.0 unadjusted), independent of workload and perfusion defects.
- **Limits:** Depends on how hard the workout ended; a cool-down shrinks it.

#### `vo2max` -- VO2max (cardio fitness)

- **What / how computed here:** Apple's Cardio Fitness estimate.
- **Unit:** ml/kg/min. **Good direction:** higher. **Minimum data:** one Apple VO2max value.
- **Evidence:** Higher cardiorespiratory fitness: lower mortality with no upper limit of benefit.
  - Mandsager K, et al. Association of cardiorespiratory fitness with long-term mortality among adults undergoing exercise treadmill testing. JAMA Netw Open. 2018;1:e183605. PMID 30646252, doi:10.1001/jamanetworkopen.2018.3605. -- In 122 007 patients, risk-adjusted all-cause mortality fell with every higher fitness level, with no upper limit of benefit (elite vs low HR 0.20).
  - Kodama S, et al. Cardiorespiratory fitness as a quantitative predictor of all-cause mortality and cardiovascular events in healthy men and women: a meta-analysis. JAMA. 2009;301:2024-35. PMID 19454641, doi:10.1001/jama.2009.681. -- Each 1-MET higher maximal aerobic capacity: RR 0.87 for all-cause mortality and 0.85 for CHD/CVD events.
- **Limits:** A model estimate from outdoor walks/runs, not a lab test.


### Heart + breathing

#### `cpc_hfc_fraction` -- Stable sleep (CPC high-frequency coupling)

- **What / how computed here:** Fraction of 256-s windows in which heart-rate and breathing oscillations are coupled mainly at the breathing frequency (0.1-0.4 Hz), Thomas's marker of stable NREM sleep.
- **Unit:** fraction. **Good direction:** higher. **Minimum data:** clean continuous beat-interval runs of >= 5 min during the main sleep episode (intervals 300-2000 ms, no > 20 % jump between beats) overlapping a breathing waveform (Watch wrist motion or phone sonar).
- **Evidence:** High-frequency cardiopulmonary coupling tracks stable (non-CAP) NREM sleep.
  - Thomas RJ, Mietus JE, Peng CK, Goldberger AL. An electrocardiogram-based technique to assess cardiopulmonary coupling during sleep. Sleep. 2005;28:1151-61. PMID 16268385, doi:10.1093/sleep/28.9.1151. -- Coherence x cross-power of the NN series and ECG-derived respiration shows NREM sleep switching between high- and low-frequency coupling regimes, which track the cyclic alternating pattern (non-CAP = stable sleep) better than standard stages.
- **Limits:** Simplified: a window is classed by its dominant coupling band instead of the original fixed thresholds, with 256-s windows and a motion/sonar breathing signal instead of ECG-derived respiration.

#### `resp_rate_night` -- Overnight respiratory rate

- **What / how computed here:** Median breathing rate during the sleep episode (Apple Watch, else the live feed, else the wrist/sonar breathing waveform). The deviation from your baseline is shown with it.
- **Unit:** breaths/min. **Good direction:** in_range. **Minimum data:** 3 Apple readings or 10 live readings during the sleep episode.
- **Evidence:** A mean nocturnal rate >= 16/min predicted cardiovascular and all-cause mortality in older adults; a rise above your own baseline often comes with illness.
  - Baumert M, et al. Mean nocturnal respiratory rate predicts cardiovascular and all-cause mortality in community-dwelling older men and women. Eur Respir J. 2019;54:1802175. PMID 31151958, doi:10.1183/13993003.02175-2018. -- In MrOS and SOF, a PSG mean nocturnal respiratory rate >= 16 /min independently predicted cardiovascular and all-cause mortality.

#### `breathing_disturbances` -- Breathing disturbances

- **What / how computed here:** Apple Watch's nightly breathing-disturbance rate.
- **Unit:** per hour. **Good direction:** lower. **Minimum data:** one Apple value for the night.
- **Evidence:** Vendor metric (accelerometer-detected breathing interruptions); evidence is Apple's own validation.
  - Apple Inc. Estimating breathing disturbances and sleep apnea risk from Apple Watch (validation white paper, 2024). *(not independently verified: not in PubMed)* -- Vendor validation of the Watch's accelerometer-based breathing-disturbance metric; not a peer-reviewed PubMed record, so not independently verified here.
- **Limits:** Not a diagnosis of sleep apnoea; not validated against PSG by independent studies cited here.

#### `spo2_min` -- Night SpO2 minimum

- **What / how computed here:** Lowest blood-oxygen reading during the sleep episode.
- **Unit:** %. **Good direction:** higher. **Minimum data:** >= 3 SpO2 readings during the sleep episode.
- **Evidence:** Desaturation depth and duration (hypoxic burden) predicted cardiovascular death; this is a crude, sparse stand-in.
  - Azarbarzin A, et al. The hypoxic burden of sleep apnoea predicts cardiovascular disease-related mortality: the Osteoporotic Fractures in Men Study and the Sleep Heart Health Study. Eur Heart J. 2019;40:1149-57. PMID 30376054, doi:10.1093/eurheartj/ehy624. -- The depth and duration of event-related desaturation (hypoxic burden), unlike the AHI, predicted CVD mortality in two cohorts.
- **Limits:** APPROXIMATE: the Watch samples SpO2 only every so often, so the true minimum is usually missed.

#### `spo2_below90` -- Night time SpO2 < 90 %

- **What / how computed here:** Share of the night's SpO2 readings below 90 % (stands in for time below 90 %).
- **Unit:** % of readings. **Good direction:** lower. **Minimum data:** >= 3 SpO2 readings during the sleep episode.
- **Evidence:** Time spent desaturated is part of the hypoxic burden.
  - Azarbarzin A, et al. The hypoxic burden of sleep apnoea predicts cardiovascular disease-related mortality: the Osteoporotic Fractures in Men Study and the Sleep Heart Health Study. Eur Heart J. 2019;40:1149-57. PMID 30376054, doi:10.1093/eurheartj/ehy624. -- The depth and duration of event-related desaturation (hypoxic burden), unlike the AHI, predicted CVD mortality in two cohorts.
- **Limits:** APPROXIMATE: share of sparse spot readings, not a continuous oximetry trace.


### Rhythm

#### `sleep_regularity` -- Sleep Regularity Index

- **What / how computed here:** Chance of being in the same state (asleep/awake) at the same clock time on consecutive days, over the last 7 days, scaled -100..100 (100 = identical days).
- **Unit:** unitless. **Good direction:** higher. **Minimum data:** >= 4 pairs of consecutive recorded nights in the last 7.
- **Evidence:** More regular sleepers had 20-48 % lower mortality in UK Biobank; regularity out-predicted duration.
  - Phillips AJK, et al. Irregular sleep/wake patterns are associated with poorer academic performance and delayed circadian and sleep/wake timing. Sci Rep. 2017;7:3216. PMID 28607474, doi:10.1038/s41598-017-03171-4. -- Introduced the Sleep Regularity Index; irregular sleepers had delayed circadian timing and lower academic performance (r = 0.37 with SRI).
  - Windred DP, et al. Sleep regularity is a stronger predictor of mortality risk than sleep duration: a prospective cohort study. Sleep. 2024;47:zsad253. PMID 37738616, doi:10.1093/sleep/zsad253. -- In 60 977 UK Biobank participants, the more regular SRI quintiles had 20-48 % lower all-cause mortality; regularity out-predicted duration.
- **Limits:** Main sleep episode per night only; naps are not counted.

#### `rest_activity_ra` -- Rest-activity relative amplitude

- **What / how computed here:** (M10 - L5) / (M10 + L5) of hourly step counts over the last 7 days: how much more active your active hours are than your quietest. L5/M10 start times in details.
- **Unit:** unitless. **Good direction:** higher. **Minimum data:** >= 5 days of hourly step data in the last 7.
- **Evidence:** Lower relative amplitude was associated with mood disorders, lower wellbeing and slower cognition.
  - Van Someren EJ, et al. Bright light therapy: improved sensitivity to its effects on rest-activity rhythms in Alzheimer patients by application of nonparametric methods. Chronobiol Int. 1999;16:505-18. PMID 10442243, doi:10.3109/07420529908998724. -- The non-parametric indices (IS, IV, L5/M10, RA) detect changes in rest-activity rhythm that cosinor-type fits miss.
  - Lyall LM, et al. Association of disrupted circadian rhythmicity with mood disorders, subjective wellbeing, and cognitive function: a cross-sectional study of 91 105 participants from the UK Biobank. Lancet Psychiatry. 2018;5:507-14. PMID 29776774, doi:10.1016/S2215-0366(18)30139-1. -- Lower relative amplitude of the rest-activity rhythm was associated with depression, bipolar disorder, mood instability, loneliness, lower wellbeing and slower reaction times.
- **Limits:** Steps are a coarse activity measure compared with raw accelerometry.

#### `rest_activity_is` -- Interdaily stability

- **What / how computed here:** How alike your 24-h activity profiles are across the last 7 days (0..1).
- **Unit:** unitless. **Good direction:** higher. **Minimum data:** >= 5 days of hourly step data in the last 7.
- **Evidence:** Non-parametric rhythm index (Van Someren).
  - Van Someren EJ, et al. Bright light therapy: improved sensitivity to its effects on rest-activity rhythms in Alzheimer patients by application of nonparametric methods. Chronobiol Int. 1999;16:505-18. PMID 10442243, doi:10.3109/07420529908998724. -- The non-parametric indices (IS, IV, L5/M10, RA) detect changes in rest-activity rhythm that cosinor-type fits miss.

#### `rest_activity_iv` -- Intradaily variability

- **What / how computed here:** Hour-to-hour fragmentation of activity over the last 7 days (0 = smooth, ~2 = noise).
- **Unit:** unitless. **Good direction:** lower. **Minimum data:** >= 5 days of hourly step data in the last 7.
- **Evidence:** Non-parametric rhythm index (Van Someren).
  - Van Someren EJ, et al. Bright light therapy: improved sensitivity to its effects on rest-activity rhythms in Alzheimer patients by application of nonparametric methods. Chronobiol Int. 1999;16:505-18. PMID 10442243, doi:10.3109/07420529908998724. -- The non-parametric indices (IS, IV, L5/M10, RA) detect changes in rest-activity rhythm that cosinor-type fits miss.

#### `hr_cosinor_amplitude` -- 24-h heart-rate rhythm amplitude

- **What / how computed here:** Amplitude of a 24-h cosine fitted to hourly heart rate (MESOR in details).
- **Unit:** bpm. **Good direction:** higher. **Minimum data:** heart rate in >= 18 of the day's 24 hours.
- **Evidence:** Cosinor rhythmometry; circadian amplitude (modelled from light) predicted mortality in UK Biobank.
  - Cornelissen G. Cosinor-based rhythmometry. Theor Biol Med Model. 2014;11:16. PMID 24725531, doi:10.1186/1742-4682-11-16. -- Methods review: least-squares cosinor estimates MESOR, amplitude and acrophase from non-equidistant data, with confidence intervals.
  - Windred DP, et al. Brighter nights and darker days predict higher mortality risk: a prospective analysis of personal light exposure in >88,000 individuals. Proc Natl Acad Sci U S A. 2024;121:e2405924121. PMID 39405349, doi:10.1073/pnas.2405924121. -- Brighter day light was associated with incrementally lower, and brighter night light with higher, all-cause mortality (UK Biobank light sensors).
- **Limits:** Activity drives heart rate as much as the clock: a masked, not a pure, circadian rhythm.

#### `hr_acrophase` -- 24-h heart-rate rhythm peak time

- **What / how computed here:** Clock time of the fitted 24-h heart-rate peak.
- **Unit:** clock hour. **Good direction:** in_range. **Minimum data:** heart rate in >= 18 of the day's 24 hours.
- **Evidence:** Cosinor acrophase; earlier and later circadian phase were both associated with higher mortality in UK Biobank (light-modelled).
  - Cornelissen G. Cosinor-based rhythmometry. Theor Biol Med Model. 2014;11:16. PMID 24725531, doi:10.1186/1742-4682-11-16. -- Methods review: least-squares cosinor estimates MESOR, amplitude and acrophase from non-equidistant data, with confidence intervals.
  - Windred DP, et al. Brighter nights and darker days predict higher mortality risk: a prospective analysis of personal light exposure in >88,000 individuals. Proc Natl Acad Sci U S A. 2024;121:e2405924121. PMID 39405349, doi:10.1073/pnas.2405924121. -- Brighter day light was associated with incrementally lower, and brighter night light with higher, all-cause mortality (UK Biobank light sensors).

#### `wrist_temp_deviation` -- Wrist temperature deviation

- **What / how computed here:** Night's sleeping wrist temperature minus your previous 30-night median (or Apple's own deviation when that is what arrived).
- **Unit:** degC. **Good direction:** in_range. **Minimum data:** one wrist-temperature value for the night (+ 5 earlier nights for an absolute one).
- **Evidence:** Rises in wearable peripheral temperature against one's own baseline tracked illness and fever.
  - Smarr BL, et al. Feasibility of continuous fever monitoring using wearable devices. Sci Rep. 2020;10:21640. PMID 33318528, doi:10.1038/s41598-020-78355-6. -- Illness-associated rises in wearable peripheral (finger) temperature were visible against each person's own baseline and tracked self-reported fever.
- **Limits:** Room and bedding temperature move skin temperature too.

#### `social_jet_lag` -- Social jet lag

- **What / how computed here:** Difference between the median sleep midpoint on free nights (Fri, Sat) and work nights (Sun-Thu) over the last 28 days.
- **Unit:** h. **Good direction:** lower. **Minimum data:** >= 2 free and >= 4 work nights in the last 28 days.
- **Evidence:** Work/free-day timing misalignment, linked to poorer wellbeing and higher BMI.
  - Wittmann M, Dinich J, Merrow M, Roenneberg T. Social jetlag: misalignment of biological and social time. Chronobiol Int. 2006;23:497-509. PMID 16687322, doi:10.1080/07420520500545979. -- Defined social jet lag (work-day vs free-day sleep timing); it was linked to poorer wellbeing and more stimulant use.
  - Roenneberg T, Allebrandt KV, Merrow M, Vetter C. Social jetlag and obesity. Curr Biol. 2012;22:939-43. PMID 22578422, doi:10.1016/j.cub.2012.03.038. -- Beyond sleep duration, more social jet lag was associated with higher BMI.
- **Limits:** Calendar weekend, not your actual work schedule (shift work breaks it).


### Daytime (passive)

#### `walking_speed` -- Walking speed

- **What / how computed here:** Daily mean of the iPhone's walking speed.
- **Unit:** m/s. **Good direction:** higher. **Minimum data:** one value that day.
- **Evidence:** Each 0.1 m/s faster gait: HR 0.88 for death in older adults.
  - Studenski S, et al. Gait speed and survival in older adults. JAMA. 2011;305:50-8. PMID 21205966, doi:10.1001/jama.2010.1923. -- Pooled 9 cohorts: each 0.1 m/s faster gait speed, HR 0.88 for death.
  - Apple Inc. Measuring walking quality through iPhone mobility metrics / Walking Steadiness (white papers, 2021-2022). *(not independently verified: not in PubMed)* -- Vendor validation of the iPhone's walking speed, step length, asymmetry, double support and steadiness classification; not a PubMed record, not independently verified here.

#### `walking_step_length` -- Step length

- **What / how computed here:** Daily mean of the iPhone's walking step length.
- **Unit:** cm. **Good direction:** higher. **Minimum data:** one value that day.
- **Evidence:** Stride length is a quantitative gait marker of fall risk.
  - Verghese J, Holtzer R, Lipton RB, Wang C. Quantitative gait markers and incident fall risk in older adults. J Gerontol A Biol Sci Med Sci. 2009;64:896-901. PMID 19349593, doi:10.1093/gerona/glp033. -- Slower gait, longer double-support phase and more stride variability independently predicted falls in adults aged 70+.
  - Apple Inc. Measuring walking quality through iPhone mobility metrics / Walking Steadiness (white papers, 2021-2022). *(not independently verified: not in PubMed)* -- Vendor validation of the iPhone's walking speed, step length, asymmetry, double support and steadiness classification; not a PubMed record, not independently verified here.

#### `walking_steadiness` -- Walking steadiness

- **What / how computed here:** Apple's Walking Steadiness score.
- **Unit:** %. **Good direction:** higher. **Minimum data:** one value.
- **Evidence:** Vendor fall-risk classification from gait.
  - Apple Inc. Measuring walking quality through iPhone mobility metrics / Walking Steadiness (white papers, 2021-2022). *(not independently verified: not in PubMed)* -- Vendor validation of the iPhone's walking speed, step length, asymmetry, double support and steadiness classification; not a PubMed record, not independently verified here.

#### `walking_asymmetry` -- Walking asymmetry

- **What / how computed here:** Share of steps with asymmetric timing between the two legs.
- **Unit:** %. **Good direction:** lower. **Minimum data:** one value that day.
- **Evidence:** Vendor gait metric.
  - Apple Inc. Measuring walking quality through iPhone mobility metrics / Walking Steadiness (white papers, 2021-2022). *(not independently verified: not in PubMed)* -- Vendor validation of the iPhone's walking speed, step length, asymmetry, double support and steadiness classification; not a PubMed record, not independently verified here.

#### `walking_double_support` -- Double-support time

- **What / how computed here:** Share of the gait cycle with both feet on the ground.
- **Unit:** %. **Good direction:** lower. **Minimum data:** one value that day.
- **Evidence:** Longer double support predicted falls in adults 70+.
  - Verghese J, Holtzer R, Lipton RB, Wang C. Quantitative gait markers and incident fall risk in older adults. J Gerontol A Biol Sci Med Sci. 2009;64:896-901. PMID 19349593, doi:10.1093/gerona/glp033. -- Slower gait, longer double-support phase and more stride variability independently predicted falls in adults aged 70+.
  - Apple Inc. Measuring walking quality through iPhone mobility metrics / Walking Steadiness (white papers, 2021-2022). *(not independently verified: not in PubMed)* -- Vendor validation of the iPhone's walking speed, step length, asymmetry, double support and steadiness classification; not a PubMed record, not independently verified here.

#### `walking_hr` -- Walking heart rate

- **What / how computed here:** Apple's daily walking heart-rate average.
- **Unit:** bpm. **Good direction:** lower. **Minimum data:** one value that day.
- **Evidence:** A lower heart rate for the same everyday effort goes with fitness.
  - Kodama S, et al. Cardiorespiratory fitness as a quantitative predictor of all-cause mortality and cardiovascular events in healthy men and women: a meta-analysis. JAMA. 2009;301:2024-35. PMID 19454641, doi:10.1001/jama.2009.681. -- Each 1-MET higher maximal aerobic capacity: RR 0.87 for all-cause mortality and 0.85 for CHD/CVD events.

#### `six_minute_walk` -- Six-minute walk distance (estimate)

- **What / how computed here:** Apple's estimated six-minute walk distance.
- **Unit:** m. **Good direction:** higher. **Minimum data:** one value.
- **Evidence:** Functional capacity estimate.
  - Apple Inc. Measuring walking quality through iPhone mobility metrics / Walking Steadiness (white papers, 2021-2022). *(not independently verified: not in PubMed)* -- Vendor validation of the iPhone's walking speed, step length, asymmetry, double support and steadiness classification; not a PubMed record, not independently verified here.

#### `daylight_minutes` -- Daylight

- **What / how computed here:** Minutes in daylight that day (Apple Watch ambient light).
- **Unit:** min. **Good direction:** higher. **Minimum data:** daylight readings that day.
- **Evidence:** Brighter days were associated with lower mortality in UK Biobank.
  - Windred DP, et al. Brighter nights and darker days predict higher mortality risk: a prospective analysis of personal light exposure in >88,000 individuals. Proc Natl Acad Sci U S A. 2024;121:e2405924121. PMID 39405349, doi:10.1073/pnas.2405924121. -- Brighter day light was associated with incrementally lower, and brighter night light with higher, all-cause mortality (UK Biobank light sensors).

#### `night_noise` -- Night noise dose

- **What / how computed here:** Energy-average sound level during the sleep episode: Apple environmental audio (dBA), else the nightstand phone's uncalibrated level (dBFS, flagged).
- **Unit:** dB. **Good direction:** lower. **Minimum data:** 3 Apple or 10 phone readings during the sleep episode.
- **Evidence:** Night noise disturbs sleep and is linked to cardiovascular disease.
  - Basner M, et al. Auditory and non-auditory effects of noise on health. Lancet. 2014;383:1325-32. PMID 24183105, doi:10.1016/S0140-6736(13)61613-X. -- Review: environmental noise disturbs sleep and is linked to hypertension and cardiovascular disease.
- **Limits:** The phone's level is uncalibrated: compare it only with itself.

## Method notes and simplifications

* **Deceleration capacity**: Bauer's PRSA with the 5 % anchor filter; windows never span two
  runs; a sleep-only value, not the 24-h Holter one the outcome data come from.
* **Fragmentation**: zero differences count as their own sign; segments are maximal runs of
  equal sign; PAS counts intervals in >= 4 consecutive length-1 segments.
* **DFA alpha1**: box sizes 4-16 beats, boxes from both ends, per run; the night value is the
  beat-weighted median across runs.
* **CPC**: 2 Hz resampling, 256 s windows (three 128 s Hann sub-windows), coherence^2 x
  |cross-spectrum| per band, and a dominant-band rule instead of Thomas's fixed thresholds and
  8.5-min windows; the respiration signal is wrist motion / sonar, not ECG-derived respiration.
* **SRI**: Phillips' -100..100 scale (100 = identical days), minute epochs on noon-to-noon
  days, main sleep episode only.
* **RA/IS/IV**: Van Someren's formulas on hourly step counts (the phone's deduplicated
  `steps_hourly`, else summed `step_count`).
* **Cosinor**: single 24-h component on hourly median heart rate (Apple + live feed) for days
  with >= 18 covered hours.
* **SpO2**: share of sparse spot readings, flagged `approximate`; not oximetry.
