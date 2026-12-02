# What makes sleep restorative, and what the controller should optimize (2026-12)

This doc asks what a night should be scored on. It builds on `IDEAL_NIGHT.md` (architecture by time
since onset, deviation rules), `SHORT_SLEEP.md` and `SLEEP_DEPRIVATION.md` (bedtime lever, banking,
naps), `CONTROL_LAW.md` §1/§4 (per-mode targets, learner priority), `WAKE_SCIENCE.md` (inertia),
`STAGING_GROUND_TRUTH.md` (stager accuracy) and `THERMAL_SCHEDULE.md`. It does not repeat them.
Effect sizes come from the cited abstracts. Anything not checked against a source is marked
[unverified].

> **Applied 2026-12-02** (`sleepctl/benchmarks.py`):
> - the §4 weights;
> - stage floors in minutes against the alarm-truncated template (`_stage_minutes_targets`);
> - a `regularity` component (bed/wake deviation from the prior nights' median);
> - HRV scored against the personal baseline (`hrv_component`).
>
> `STAGE_WEIGHT_TRUST` stays 0.5 until EEG calibration.

## TL;DR for the controller

1. **Rank by evidence:** total sleep, then continuity, then regularity. Slow-wave sleep (SWS) comes
   next. REM and the other stage percentages come last.
2. **No "optimal architecture" exists.** Raising N3 or REM above normal has no shown benefit.
   Score stages as **floors only**, in **minutes against tonight's template**, not as a % of total
   sleep.
3. **Add a regularity term.** It is the best-supported predictor the score lacks.
4. **CONSTRAINED nights:** onset latency and continuity are almost all you can win. Do not penalise
   the REM loss that a fixed early wake causes.
5. **RECOVERY nights:** duration first. SWS rebounds on night 1 and REM on nights 2–3; the
   autonomic system needs 3 or more nights. Weight REM less than now.
6. **n=1 outcomes:** awakenings/WASO, morning KSS plus a short PVT, and HRV against your own
   baseline. Not consumer-stage minutes.

## 1. What makes sleep restorative

### Evidence by candidate

| Candidate | Next-day function | Long-term health | Strength |
|---|---|---|---|
| **Total sleep time (TST)** | Causal and dose-dependent. 14 nights of 6 h or less caused deficits equal to up to 2 nights of total deprivation. People did not notice them: sleepiness ratings plateaued (Van Dongen 2003). | Short sleep, all-cause mortality RR 1.12. Long sleep RR 1.30, likely confounded (Cappuccio 2010). About 7 h was optimal for cognition in UK Biobank (Li 2022). | **Strong** (RCTs plus large cohorts) |
| **Continuity** (WASO, arousals, fragmentation) | Fragmented sleep is less restorative at equal duration (Stepanski 2002). Forced awakenings lowered positive mood more than the same TST loss from a later bedtime, mediated by lost SWS (Finan 2015). Sleep efficiency is the strongest PSG correlate of rated quality (Kaplan 2017). | Arousal burden predicts mortality: women HR 1.21–1.58, men less clearly (Shahrbabaki 2021). | **Strong** (experimental plus cohort) |
| **Regularity** (Sleep Regularity Index, SRI) | Irregular sleepers had melatonin onset about 2.5 h later. SRI correlated with grades (r = 0.37; Phillips 2017). | Top four SRI quintiles had 20–48% lower all-cause mortality than the least regular. SRI predicted mortality better than duration (Windred 2024). HR 1.53 at the 5th SRI percentile vs the median (Cribb 2023). | **Moderate–strong** (large objective cohorts; no RCT) |
| **Slow-wave sleep / SWA** | Spontaneous SWS supports declarative memory consolidation (Plihal & Born 1997). | Suppressing SWS without changing TST reduced insulin sensitivity, in proportion to the SWS lost (Tasali 2008). Disrupting SWA raised CSF amyloid-β40 (r = 0.61; Ju 2017). Low SWA tracks tau (Lucey 2019). Each 1%/yr of SWS lost raised dementia risk (HR 1.27; Himali 2023). GH secretion tracks SWS (Van Cauter 2000). Glymphatic clearance is unsettled. In mice, sleep widened interstitial space by 60% (Xie 2013), but a later study found clearance *reduced* in sleep (Miao 2024). In humans, slow waves are coupled to CSF flow (Fultz 2019). | **Moderate** for deficits; **none** for surpluses |
| **Timing / circadian alignment** | REM and spindles are gated by the circadian clock (Dijk & Czeisler 1995). | Definite evening types: mortality HR 1.10 (Knutson 2018). Social jetlag is associated with BMI (Roenneberg 2012). | **Moderate** (observational) |
| **REM** | REM physiology dampens next-day amygdala reactivity (van der Helm 2011). Late, REM-rich sleep favoured procedural memory (Plihal & Born 1997). But drug suppression of REM did *not* impair skill memory (Rasch 2009). | Each 5% less REM: mortality HR 1.13 (MrOS) and 1.17 (WSC). Risk rose below about 15% REM (Leary 2020). Observational, older cohorts. | **Weak–moderate**, deficit-only |
| **Sleep spindles** | Boosting spindles with closed-loop tACS improved motor memory (Lustenberger 2016). | Indirect, via ageing and neurodegeneration (Mander 2017). | **Moderate mechanism**; needs EEG, not measurable here |
| **Nocturnal HR / HRV** | HF-HRV rebounds after restriction. Autonomic recovery takes at least 3 nights (Yang 2019). | Weakest heart-rate dip in sleep: mortality HR 2.67 vs the strongest decile (Ben-Dov 2007). | **Moderate as a marker**; it is not a lever |
| **Subjective quality** | It is an outcome in its own right. PSG explains only 11–17% of it (Kaplan 2017). | Cohort links exist but are confounded [unverified]. | Outcome, not a target |
| **CAP** | CAP is the EEG marker of unstable sleep (Parrino 2012). | Little outcome data. | **Weak**; needs EEG |

### Rank by strength of evidence

1. TST
2. Continuity
3. Regularity
4. SWS
5. Timing
6. REM
7. HRV (marker)
8. Spindles and CAP (cannot be measured here)

Subjective quality is something to measure, not something to target.

### Is more N3 or REM better?

**No evidence says so.**
- Tiagabine raised SWS and SWA. It did not improve memory, and finger-tapping got worse (Feld 2013).
- Acoustic slow-wave enhancement had a pooled effect of g = 0.25, p = 0.07. The authors judged it
  insufficient to recommend devices (Wunderlin 2021).
- REM suppression did not harm skill memory (Rasch 2009).
- The REM–mortality signal is a deficit threshold (below about 15%), not a dose–response above
  normal (Leary 2020).

### Is there an optimal architecture percentage?

**No.**
- The NSF panel reached consensus on continuity measures and no consensus on architecture
  (Ohayon 2017).
- Normative percentages describe populations (Ohayon 2004). They move with age and sex: women had
  106% more SWS than men in the Sleep Heart Health Study (Redline 2004).
- Percentages of TST are also distorted by night length. A short night keeps its SWS, so its N3%
  goes *up* while REM% falls (`IDEAL_NIGHT.md`).

## 2. Architecture when total sleep is constrained (5–6.5 h, fixed early wake)

### What is kept and what is lost

**What is kept:** SWS. It depends on time awake, so it is kept or even raised.
- During 5 nights of 4 h sleep with a delayed bedtime, SWS in the first half of the night *rose*
  across days (Åkerstedt 2009).
- 7 nights at 6 h in bed mainly reduced REM; SWA barely changed (Skorucak 2018).

**What is lost:** REM and late N2.

**What that costs:** the measurable next-day cost follows *total sleep lost*. Lapses rise almost
linearly with cumulative wakefulness beyond 15.84 h (Van Dongen 2003).
- No study isolates "REM-loss cost" from "N2-loss cost" in healthy adults [unverified].
- REM loss plausibly costs emotional regulation (van der Helm 2011).
- Late N2 carries spindles tied to motor learning (Lustenberger 2016).
- Neither cost is shown to be larger than the duration effect itself.

### Cut the start or the end?

**What physiology predicts.**
- Cutting the start (a later bedtime) keeps SWS and cuts REM, and REM moves earlier
  (`IDEAL_NIGHT.md`).
- Cutting the end (an earlier wake) removes the REM crest. REM peaks just after the
  core-temperature minimum and is highest when sleep ends at the habitual wake time
  (Dijk & Czeisler 1995).
- An earlier wake also lands nearer the temperature trough, where sleep inertia is worst
  (`WAKE_SCIENCE.md`).

**What was measured.** One study compared 4 h windows of 23:00–03:00 and 03:00–07:00
(Dang 2023).

| Window | Result |
|---|---|
| Early sleep (23:00–03:00) | More sleepiness and fatigue, worse mood |
| Late sleep (03:00–07:00) | Better mood, but worse PVT than controls |

Direct early-vs-late PVT differences were not significant.

**For a fixed early wake.** The question becomes how early to go to bed (`SHORT_SLEEP.md`). An
earlier bedtime adds cycles in front of the REM-rich window. The limit is the evening
"wake-maintenance zone", roughly 2–3 h before habitual sleep [unverified]. In that zone, sleep
onset is hard.

### Strategies with evidence

| Strategy | Evidence | Use |
|---|---|---|
| Consistent timing / anchor sleep | SRI effects above. Anchor sleep (`SLEEP_DEPRIVATION.md`). | Hold wake time fixed on free days too. Repay debt with an earlier bedtime, not a lie-in. |
| Sleep banking | 10 h in bed for a week: fewer lapses during later restriction and faster recovery (Rupp 2009) | Before a known short block (`SLEEP_DEPRIVATION.md`) |
| Naps | 10 min was the best afternoon nap after 5 h of sleep. 30 min caused inertia first (Brooks & Lack 2006). A 1 h nap reduced that night's slow-wave energy and TST (Ong 2017). | 10–20 min, before about 16:00 (`SHORT_SLEEP.md`) |
| Split sleep | 5 h at night plus a 1.5 h nap gave fewer lapses than 6.5 h continuous, but worse glucose tolerance (Lo 2019) | Acceptable for performance; not a default |
| Wake from light sleep / smart alarm | Inertia is worst out of N3 (Hilditch & McHill 2019). A multimodal smart alarm had little overall effect (Campanella 2024). | Avoid N3 wakes. Never trade more than a few minutes of sleep for it. |
| Caffeine | −45 min TST, −7% efficiency, +12 min WASO and −11 min N3. Coffee should be at least 8.8 h before bed (Gardiner 2023). | Hard cutoff about 9 h before bedtime |
| Alcohol | It consolidates the first half and disrupts the second. It delays REM and cuts REM at moderate doses (Ebrahim 2013). | Worst on short nights, where the second half is the REM you have left |
| Temperature | See `THERMAL_SCHEDULE.md`. A 40–42.5 °C bath or shower 1–2 h before bed, even 10 min, shortens onset (Haghayegh 2019). | Warm-bath cue in the wind-down |
| Wind-down | Light-emitting e-readers delayed sleep onset and the clock and reduced morning alertness (Chang 2015). Single sleep-hygiene items are supported; hygiene education alone is weak (Irish 2015). | Dim, screen-free last hour |

### The "wake at the end of a 90-minute cycle" claim

No trial shows that timing the alarm to multiples of 90 min improves function.
- Cycle length varies by about 20 min SD within a night, over a range of 70–150 min
  (`IDEAL_NIGHT.md`). Counting cycles from bedtime is therefore unreliable after cycle 2.
- The supported part is narrower: avoid waking from N3.
- Late in the night there is little N3, so the gain is small on a normal morning. It is larger
  after a very short night or a nap.

### Recovery after restriction

| What | Recovers when |
|---|---|
| SWS | Up on recovery night 1, back to baseline on night 2 (Åkerstedt 2009) |
| REM | Rebounds on recovery nights 2 and 3 (Yang 2019) |
| HRV / autonomic | Needs at least 3 nights (Yang 2019) |
| Alertness (PVT) | One night of up to 10 h in bed was not enough after 5 × 4 h (Banks 2010). PVT lapses had not fully recovered after four 12 h nights (Yamazaki 2021). |
| Habitual debt of 1 h | About 4 days to repay (Kitamura 2016) |
| Sleep architecture | Not restored after 2 nights of 9 h (Ong 2017) |

## 3. Individual differences

**Sleep need.**
- With extended opportunity, sleep settled at 8.9 h in young adults and 7.4 h in older adults
  (Klerman & Dijk 2008).
- Optimal duration varies between people. The first-night TST rebound indexes hidden debt
  (Kitamura 2016).
- Vulnerability to sleep loss is a stable trait (Van Dongen 2004).

**True short sleepers.**
- DEC2 P385R: about 6 h of sleep (He 2009).
- BHLHE41 Y362H: shorter sleep and fewer lapses under deprivation (Pellegrino 2014).
- ADRB1 (Shi 2019).
- These are very rare, well under 1% [unverified]. Feeling fine on 6 h is not evidence of one: in
  restricted sleepers, sleepiness ratings plateau while deficits grow (Van Dongen 2003).

**Chronotype.** A fixed early wake costs a late chronotype more: misalignment and inertia.

**Age.**
- In men, SWS fell from 18.9% at ages 16–25 to 3.4% at 36–50 (Van Cauter 2000).
- In adults, SWS% and REM% fall with age (Ohayon 2004).
- SWS loss accelerates with APOE ε4 (Himali 2023).
- Boulos 2019 found no adult trend in N3% (`IDEAL_NIGHT.md`). Screening and scoring differences
  likely explain the disagreement.

**Sex.** Women have markedly more SWS (Redline 2004). A fixed population N3 floor therefore
mis-scores individuals.

### Estimating personal need from n=1 data

1. **Extension probe.** Take one free week with a fixed wake time and no alarm pressure, or
   10–12 h in bed. Discard the rebound nights. The asymptotic TST estimates need (Kitamura 2016;
   Klerman & Dijk 2008).
2. **Dose–response.** Over about 30 or more ordinary nights, regress next-morning KSS/PVT on the
   prior night's TST and the 3-night TST. The TST beyond which the outcome stops improving is the
   working need.
3. **Personal stage floors.** Set them from the person's own median minutes on nights rated well
   (the `ideal_architecture` learner already does a bounded version). Do not use population %.

## 4. What the controller should optimize

### Principles

**Continuity dominates within a night.** It is the strongest causal lever the bed has. Stager wake
detection (kappa about 0.68) is far more reliable than N3 or REM (`benchmarks.py`,
`STAGING_GROUND_TRUTH.md`). The learner reward already uses wake events at −3.0
(`CONTROL_LAW.md` §4). Keep the score consistent with it.

**Regularity dominates across nights.** Add a `regularity` component: 1 minus the scaled
deviation of tonight's onset and wake from the 7–14-night median, or a rolling SRI. Thermal control
cannot change it much. It belongs in the score so that the learner does not reward a long lie-in.
It also feeds bedtime guidance.

**Stage targets are floors only, in minutes.**
- `_ramp` already caps at 1.0, so surpluses are never rewarded. Keep that.
- Change the basis from % of TST to **minutes against the alarm-truncated `NightTemplate`**.
  Percentages reward short nights for "high N3%" and punish them for physiological REM loss.
- On CONSTRAINED nights, compare REM only to the REM the template could reach before the alarm.

**HRV against a personal baseline.** Replace the absolute `hrv / 70 ms` anchor with a z-score
against a 30-night rolling median. Between-person HRV differences dwarf night effects
[unverified].

**Leave the debt adjustment as is.** Raising the deep and total weights with debt is supported
(Banks 2010; Åkerstedt 2009). Apply it to deep *minutes* once the change above lands.

### Suggested weights

These are full-trust weights. Keep `STAGE_WEIGHT_TRUST` = 0.5 on deep/REM until EEG calibration.
Do not edit code from this doc; these are proposals.

| Component | NORMAL now → proposed | CONSTRAINED now → proposed | RECOVERY now → proposed |
|---|---|---|---|
| total | 0.18 → **0.20** | 0.03 → **0.04** | 0.30 → 0.30 |
| waso | 0.18 → **0.20** | 0.28 → **0.26** | 0.10 → **0.14** |
| awakenings | 0.10 → **0.14** | 0.18 → **0.20** | 0.04 → **0.08** |
| efficiency | 0.16 → **0.12** | 0.18 → **0.12** | 0.06 → 0.06 |
| sol | 0.06 → 0.06 | 0.12 → **0.14** | — → **0.04** |
| regularity (new) | — → **0.12** | — → **0.10** | — → **0.08** |
| deep (floor, minutes) | 0.16 → **0.08** | 0.16 → **0.10** | 0.16 → **0.10** |
| rem (floor, minutes) | 0.16 → **0.08** | 0.05 → **0.04** | 0.20 → **0.10** |
| hrv (personal z) | — | — | 0.14 → **0.10** |

**Why each mode changes.**
- **NORMAL.** Architecture was a third of the score, but its evidence is the weakest. Efficiency
  overlaps with WASO and onset latency, so it gives weight to regularity.
- **CONSTRAINED.** In a fixed window, onset latency is pure lost sleep, and regularity protects the
  next night's onset. Deep stays as a floor because it is defended, and losing it signals a
  disrupted night.
- **RECOVERY.** REM rebound is a night-2–3 phenomenon (Yang 2019). A 0.20 REM weight penalises a
  normal first recovery night. Continuity matters more when sleeping long.
- **CONSTRAINED target tweaks.** Drop `deep_pct_ideal` 0.22 and `rem_pct_min` 0.16 in favour of
  template minutes. Keep `sol_max_min` = 12 and `waso_max_min` = 15.

### Outcomes for the n=1 experiments

**Primary outcomes.**
- **Awakenings over 5 min and WASO**, from the Watch and bed consensus.
- **Morning KSS.** It tracks PVT lapses at r = 0.56 (Kaida 2006; Åkerstedt & Gillberg 1990).
- **A 3–5 min PVT within 30–60 min of waking**, scored on lapses and 1/RT, not mean RT (Basner 2011).
  PVT catches the deficits that KSS misses (Van Dongen 2003).

**Secondary outcomes.**
- Nocturnal RMSSD and minimum HR against the personal baseline.
- Sleep onset latency.
- Felt rest from the morning survey.

**Avoid as primary outcomes.**
- Consumer-wearable N3/REM minutes: kappa about 0.2–0.6, large night-to-night N3 variance
  (`STAGING_GROUND_TRUTH.md`).
- Vendor composite "recovery" scores, which are opaque.
- Stage percentages of any kind.

**Design.** Randomise by night. Account for the 2–3-night carry-over of debt (Section 2). Use
roughly 10–14 nights per arm before judging [unverified heuristic].

## References

- Åkerstedt T et al. 2009. Sleep homeostasis during repeated sleep restriction and recovery. *Sleep*. https://doi.org/10.1093/sleep/32.2.217
- Åkerstedt T, Gillberg M 1990. Subjective and objective sleepiness in the active individual. *Int J Neurosci*. https://doi.org/10.3109/00207459008994241
- Banks S et al. 2010. Dose-response effects of one night for recovery. *Sleep*. https://doi.org/10.1093/sleep/33.8.1013
- Basner M, Dinges DF 2011. Maximizing sensitivity of the PVT. *Sleep*. https://doi.org/10.1093/sleep/34.5.581
- Ben-Dov IZ et al. 2007. Blunted heart rate dip during sleep and mortality. *Arch Intern Med*. https://doi.org/10.1001/archinte.167.19.2116
- Brooks A, Lack L 2006. Which nap duration is most recuperative? *Sleep*. https://doi.org/10.1093/sleep/29.6.831
- Campanella C et al. 2024. Multimodal smart alarm and sleep inertia. *Clocks Sleep*. https://doi.org/10.3390/clockssleep6010013
- Cappuccio FP et al. 2010. Sleep duration and all-cause mortality. *Sleep*. https://doi.org/10.1093/sleep/33.5.585
- Chang AM et al. 2015. Evening light-emitting eReaders. *PNAS*. https://doi.org/10.1073/pnas.1418490112
- Cribb L et al. 2023. Sleep regularity and mortality, UK Biobank. *eLife*. https://doi.org/10.7554/eLife.88359
- Dang R et al. 2023. Timing of restricted sleep: mood and neurobehavioral outcomes. *Sleep Adv*. https://doi.org/10.1093/sleepadvances/zpad018
- Dijk DJ, Czeisler CA 1995. Circadian pacemaker and sleep homeostat. *J Neurosci*. https://doi.org/10.1523/JNEUROSCI.15-05-03526.1995
- Ebrahim IO et al. 2013. Alcohol and sleep I. *Alcohol Clin Exp Res*. https://doi.org/10.1111/acer.12006
- Feld GB et al. 2013. Tiagabine-induced SWS fails to benefit memory. *Sleep*. https://doi.org/10.5665/sleep.2954
- Finan PH et al. 2015. Sleep continuity disruption and positive mood. *Sleep*. https://doi.org/10.5665/sleep.5154
- Fultz NE et al. 2019. Coupled electrophysiological, hemodynamic and CSF oscillations. *Science*. https://doi.org/10.1126/science.aax5440
- Gardiner C et al. 2023. Caffeine and subsequent sleep: meta-analysis. *Sleep Med Rev*. https://doi.org/10.1016/j.smrv.2023.101764
- Haghayegh S et al. 2019. Before-bedtime passive body heating. *Sleep Med Rev*. https://doi.org/10.1016/j.smrv.2019.04.008
- He Y et al. 2009. DEC2 regulates sleep length. *Science*. https://doi.org/10.1126/science.1174443
- Hilditch CJ, McHill AW 2019. Sleep inertia: current insights. *Nat Sci Sleep*. https://doi.org/10.2147/NSS.S188911
- Himali JJ et al. 2023. Slow-wave sleep loss and incident dementia. *JAMA Neurol*. https://doi.org/10.1001/jamaneurol.2023.3889
- Irish LA et al. 2015. Sleep hygiene in public health. *Sleep Med Rev*. https://doi.org/10.1016/j.smrv.2014.10.001
- Ju YS et al. 2017. SWS disruption increases CSF amyloid-β. *Brain*. https://doi.org/10.1093/brain/awx148
- Kaida K et al. 2006. Validation of the KSS. *Clin Neurophysiol*. https://doi.org/10.1016/j.clinph.2006.03.011
- Kaplan KA et al. 2017. Subjective sleep quality vs polysomnography. *Biol Psychol*. https://doi.org/10.1016/j.biopsycho.2016.11.010
- Kitamura S et al. 2016. Individual optimal sleep duration and potential sleep debt. *Sci Rep*. https://doi.org/10.1038/srep35812
- Klerman EB, Dijk DJ 2008. Age-related reduction in the maximal capacity for sleep. *Curr Biol*. https://doi.org/10.1016/j.cub.2008.06.047
- Knutson KL, von Schantz M 2018. Chronotype and mortality, UK Biobank. *Chronobiol Int*. https://doi.org/10.1080/07420528.2018.1454458
- Leary EB et al. 2020. REM sleep and mortality. *JAMA Neurol*. https://doi.org/10.1001/jamaneurol.2020.2108
- Li Y et al. 2022. Sleep duration, cognition and mental health. *Nat Aging*. https://doi.org/10.1038/s43587-022-00210-2
- Lo JC et al. 2019. Split vs continuous sleep in restricted adolescents. *Sleep*. https://doi.org/10.1093/sleep/zsz037
- Lucey BP et al. 2019. Reduced NREM sleep and tau. *Sci Transl Med*. https://doi.org/10.1126/scitranslmed.aau6550
- Lustenberger C et al. 2016. Spindle tACS and motor memory. *Curr Biol*. https://doi.org/10.1016/j.cub.2016.06.044
- Mander BA et al. 2017. Sleep and human aging. *Neuron*. https://doi.org/10.1016/j.neuron.2017.02.004
- Miao A et al. 2024. Brain clearance is reduced during sleep. *Nat Neurosci*. https://doi.org/10.1038/s41593-024-01638-y
- Ohayon MM et al. 2004. Normative sleep values across the lifespan. *Sleep*. https://doi.org/10.1093/sleep/27.7.1255
- Ohayon M et al. 2017. NSF sleep quality recommendations. *Sleep Health*. https://doi.org/10.1016/j.sleh.2016.11.006
- Ong JL et al. 2017. Sleep restriction with and without naps. *Sleep*. https://doi.org/10.1093/sleep/zsx030
- Parrino L et al. 2012. Cyclic alternating pattern. *Sleep Med Rev*. https://doi.org/10.1016/j.smrv.2011.02.003
- Pellegrino R et al. 2014. BHLHE41 variant and short sleep. *Sleep*. https://doi.org/10.5665/sleep.3924
- Phillips AJK et al. 2017. Irregular sleep, performance and circadian timing. *Sci Rep*. https://doi.org/10.1038/s41598-017-03171-4
- Plihal W, Born J 1997. Early and late sleep and memory. *J Cogn Neurosci*. https://doi.org/10.1162/jocn.1997.9.4.534
- Rasch B et al. 2009. REM suppression and skill memory. *Nat Neurosci*. https://doi.org/10.1038/nn.2206
- Redline S et al. 2004. Age, sex, ethnicity and sleep architecture. *Arch Intern Med*. https://doi.org/10.1001/archinte.164.4.406
- Roenneberg T et al. 2012. Social jetlag and obesity. *Curr Biol*. https://doi.org/10.1016/j.cub.2012.03.038
- Rupp TL et al. 2009. Banking sleep. *Sleep*. https://doi.org/10.1093/sleep/32.3.311
- Shahrbabaki SS et al. 2021. Arousal burden and mortality. *Eur Heart J*. https://doi.org/10.1093/eurheartj/ehab151
- Shi G et al. 2019. ADRB1 mutation and short sleep. *Neuron*. https://doi.org/10.1016/j.neuron.2019.07.026
- Skorucak J et al. 2018. Chronic restriction and extension: sleep homeostasis. *Sleep*. https://doi.org/10.1093/sleep/zsy078
- Stepanski EJ 2002. Sleep fragmentation and daytime function. *Sleep*. https://doi.org/10.1093/sleep/25.3.268
- Tasali E et al. 2008. Slow-wave sleep and type 2 diabetes risk. *PNAS*. https://doi.org/10.1073/pnas.0706446105
- van der Helm E et al. 2011. REM sleep depotentiates amygdala activity. *Curr Biol*. https://doi.org/10.1016/j.cub.2011.10.052
- Van Cauter E et al. 2000. SWS, REM, growth hormone and cortisol with age. *JAMA*. https://doi.org/10.1001/jama.284.7.861
- Van Dongen HPA et al. 2003. Cumulative cost of additional wakefulness. *Sleep*. https://doi.org/10.1093/sleep/26.2.117
- Van Dongen HPA et al. 2004. Trait-like vulnerability to sleep loss. *Sleep*. https://doi.org/10.1093/sleep/27.3.423
- Windred DP et al. 2024. Regularity vs duration as mortality predictors. *Sleep*. https://doi.org/10.1093/sleep/zsad253
- Wunderlin M et al. 2021. Acoustic SWS stimulation and memory: meta-analysis. *Sleep*. https://doi.org/10.1093/sleep/zsaa296
- Xie L et al. 2013. Sleep drives metabolite clearance. *Science*. https://doi.org/10.1126/science.1241224
- Yamazaki EM et al. 2021. Residual deficits after multiple recovery nights. *Sleep*. https://doi.org/10.1093/sleep/zsaa224
- Yang H et al. 2019. HRV rebound after repetitive sleep restriction. *Sleep*. https://doi.org/10.1093/sleep/zsy226
