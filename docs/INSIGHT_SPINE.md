# The insight spine

Five shared pieces that make every feature read the data center the same way
(`sleepctl/insight/`, HTTP in `dashboard/api/app/insights_api.py`). Wellness information from
your own data, not a diagnosis. Private: login-gated, and the public health snapshot carries
counts only.

| Piece | What it is | File |
|---|---|---|
| A. Baselines | ONE definition of "normal for you" | `sleepctl/insight/baselines.py` |
| B. Outcomes | ONE definition of a good night: outcome vector, night score, coverage | `sleepctl/insight/outcomes.py` |
| C. Evidence gate | confirmed / refuted / still unknown, per factor; the gate on nudges | `sleepctl/insight/evidence.py` |
| D. Feed | every module's findings, ranked, de-duplicated, dismissible | `sleepctl/insight/feed.py` |
| E. Closed loop | confirmed driver -> a 2-week experiment -> its verdict back into C | `sleepctl/insight/loop.py` |
| Wiring | what the modules read from the spine | `sleepctl/insight/wiring.py` |
| Autopilot's reward | the night score in the bed learner's own unit | `sleepctl/insight/reward.py` |
| Tunables | the switches | `sleepctl/insight/tunables.py` |
| Synthetic nights (tests) | no real data | `sleepctl/insight/synthetic.py` |

Tests: `tests/test_insight_spine.py`, `dashboard/api/tests/test_insights_spine_api.py`.

## What changes for the bed

**One thing: the reward Autopilot learns from.** Everything else here is advisory JSON and
text. No controller file is touched; `GET /tonight/context` is computed and applied by nothing
yet.

Autopilot (`learning.autopilot`) scores each phase of a night in "awakenings per hour". By
default it now takes that number from the night-outcome score (piece B, `THERMAL_WEIGHTS`)
instead of awakenings alone (`insight.reward`, called from `autopilot.update`):

```
cost      = (100 - thermal night score) / 100
reference = median cost of your earlier usable nights (needs 5; tunable)
ratio     = clamp(cost / reference, 0.5, 2.0)
night's events = ratio x your usual awakening rate x hours scored
per phase      = shared out by where the awakenings were, plus a small hours-proportional floor
```

"Your usual awakening rate" is pooled from the OLD reward of the logged nights, so the scale
cannot drift. The safeguards:

1. The old reward (awakenings weighted by time awake) is computed and logged beside the new one
   for every night: table `insight_autopilot_reward`, `GET /insights/autopilot-reward`
   (per night: which reward was used and why, old and new events per hour, the night score, the
   coverage; plus the rank agreement between the two once 5 nights used the new one).
2. A night below the coverage threshold (`coverage_min`, 0.5) is **not learned from**: its
   sleep-outcome rows are removed. One deliberate exception: a phase in which the bed was turned
   by hand keeps that manual change as evidence, with a neutral outcome. "I turned it warmer"
   does not depend on sensor coverage, and dropping it would hide a cold complaint.
3. The learner's bounds are untouched. Only the `awakenings` number of the rows
   `score_night` wrote can change. The ladder (-1.0 ... +2.0 °F), one exploring phase a night,
   the half-degree colder / one-degree warmer step, three scored nights before any exploring,
   the comfort clamp and the cool edge all live in `autopilot.plan` and the controller, exactly
   as before (`test_reward_runs_inside_autopilot_update_and_leaves_its_bounds_alone`).
4. When the score is unavailable for a night (no outcome data, fewer than 5 reference nights,
   the switch off, or any error in the reward code) the old reward stands for that night.
5. One log line per night says which reward was used, e.g.
   `autopilot reward 2026-12-15: night-outcome score used (night score 71 (cost 0.29 vs your
   usual 0.24)); 0.61/h written, awakenings alone would be 0.50/h`. It is printed once per
   decision (a re-score that changes nothing is silent) to the log of whichever process scored
   the night (the daemon's morning close-out, or the API when Apple's stages arrive).

Off switch: `PUT /insights/config {"outcomes_for_autopilot": false}` or
`SLEEPCTL_INSIGHT_OUTCOMES_FOR_AUTOPILOT=0`.

The standing experiment programme (`learning.auto_experiments`) still stands down while
Autopilot is on. When it does run, a NEW programme experiment is judged on the night score
once 7 recent nights have a usable one (`outcomes_for_experiments`; otherwise the recovery
score, as before); its arms, bounds and adoption rule are unchanged.

## A. One baseline service

`baselines.baseline(conn, key, on=None)` returns a `Baseline` (a dict: `median`, `low`, `high`,
`spread`, `n`, `window_days`, `key`, `kind`) with `status_of(value)` ->
`normal | high | low | insufficient`, `z_of(value)` and `delta_of(value)`.

| Key | Rule | Delegates to |
|---|---|---|
| a biomarker (`resp_rate_night`, `bio_resp_rate_night`, ...) | values from the same source in the 30 days before `on` (90 when 30 hold fewer than 7), the marker's minimum spread | `biomarkers.baseline.robust_baseline` (the marker view's own rule) |
| a night / day metric (`sleep_min`, `hrv`, `steps`, `waso_min`, ...) | the 90 nights before `on` | `night_metrics.robust_band` (the Trends band) |

`low` / `high` are the usual range, median ± 2 robust SD, for every key; a metric also carries
the narrower Trends band (`band_low`, `band_high`, ± 1 SD). The day being judged is never in
its own baseline; 7 values are needed before anything is called high or low.
`of_values(values)` is the same arithmetic for a module that holds its own history list.
`judge(conn, key)` adds the verdict for the stored (or a given) value.

Who uses it:

| Module | Before | Now |
|---|---|---|
| Morning readiness (`learning.morning`) | its own median / MAD / minimum-n for HRV, resting HR, breathing, wrist temperature | `baselines.of_values` (identical numbers; `test_a_values_baseline_is_the_old_morning_rule`) |
| Readiness drivers, illness support, attention, airway markers | - | `baselines.judge` / `biomarkers.engine.summary` |
| Night outcomes (HR nadir, HRV components) | - | `baselines.of_values` over the 90 nights before |
| Illness watch, day plan | read the readiness' output | unchanged (they never had a baseline of their own) |
| Weekly review | last 7 nights vs the 28 before (a comparison of means, not a "normal range") | unchanged, plus the night score block |
| Monthly report | last 30 days vs the 30 before, from Apple Health / Apple-staged nights | unchanged, plus `night_score` and Trends directions. Kept as is on purpose: read from the data-center table those figures would also count nights only the controller or Eight Sleep recorded, which shifts the numbers |

## B. One definition of a good night

`outcomes.night_outcomes(conn, date)` (`date` = the night date) ->
`{date, vector, components, score, coverage, usable, sources, weights}`.

| Component | Weight | Thermal weight | Scored 1 at | Scored 0 at |
|---|---|---|---|---|
| `awakenings_per_h` awakenings of a minute or more per hour asleep | 0.20 | 0.30 | 0 | 2 /h |
| `waso_min` minutes awake after sleep onset | 0.15 | 0.22 | 10 | 90 |
| `efficiency` asleep / in bed, % | 0.12 | 0.15 | 95 | 70 |
| `stable_sleep_frac` stable NREM share (cardiopulmonary coupling, when available) | 0.08 | 0.08 | 0.6 | 0.1 |
| `hr_nadir` lowest sleeping heart rate, against your baseline | 0.07 | 0.06 | z = -2 | z = +2 |
| `hr_nadir_timing` when the nadir came (0 onset, 1 final wake) | 0.03 | - | 0.5 | 0.9 |
| `hrv` night HRV, against your baseline | 0.08 | 0.06 | z = +2 | z = -2 |
| `comfort_band_frac` share of the night the bed sat inside your comfort band | 0.07 | 0.08 | 0.95 | 0.5 |
| `onset_latency_min` minutes to fall asleep | 0.05 | - | 10 | 60 |
| `rating` the next morning's "rested" (0-10), when given | 0.07 | 0.05 | 10 | 0 |
| `sleep_min` minutes asleep | 0.04 | - | 450 | 300 |
| `deep_min`, `rem_min` stage minutes (LOW weight: wearable stage labels are weak) | 0.02 each | - | 70 / 100 | 20 / 40 |

Linear between the anchors, clipped to 0-1. **Night score** = weighted mean of the components
the night has (weights renormalised) x 100; it needs two of the three continuity components
(awakenings, time awake, efficiency), else it is `null`. The thermal weights are the same
vector restricted to what the bed's overnight temperature can move.

**Coverage** (`coverage.score`, 0-1) = share of the core components present (the three
continuity ones, HR nadir, HRV; by weight) x how far the source is trusted over the whole
night: Apple's staging 1.0, Eight Sleep's record 0.9, our own live stager the share of the
session's minutes the Watch or the nightstand phone covered (`app/night_coverage.py`; 0.7 when
unknown). `quality`: `good` (>= 0.8), `partial`, `low` (< `coverage_min`). `usable` is false
below the threshold: records, experiments, the evidence contrast and Autopilot skip the night.

Limits: the comfort band used is the one in force today (applied to past nights);
`comfort_band_frac` needs the bed's sensed temperature in `raw_samples`.

Who uses it (each behind a tunable):

| Learner | Default | What changed |
|---|---|---|
| Experiments (`sleepctl.experiments`) | on | `night_score` is a metric; every analysis also carries the same cycle-paired contrast on the night score (`analysis.night_score`); generic "change <factor>" experiments and new "Auto:" programme experiments are judged on it |
| Records (`learning.records`) | on | best / worst nights ranked by the night score once 5 nights have a usable one (`ranked_by`); each row gains `night_score`; `score` stays the composite z |
| Weekly / monthly reports | on | `night_score: {now, before, change, nights, best_night, worst_night}` |
| Perfect Sleep Index (`/perfect-weights`) | on | the night score beside the index (`night_score`); `learn_perfect_weights(..., outcome_scores=)` can fit unrated nights against it (opt-in argument, not the default: the weights still follow felt ratings) |
| Autopilot | **on** | its reward (see "What changes for the bed") |

## C. The evidence gate

`evidence.confirmed(conn, factor, outcome=None)` ->
`{confirmed, status, effect, ci, n, reason, factor, outcome, unit, worse, source}`.

- **confirmed**: a finding of the drivers analysis (q < 0.05 across every comparison, bootstrap
  CI excluding zero, |d| >= 0.3, permutation test agreeing), or an experiment that concluded
  with an interval clear of zero. `reason` is the finding sentence.
- **refuted** ("no effect for you"): judged with 10+ nights on each side, every outcome with a
  CI spanning zero and |d| < 0.3, AND the night score agreeing (nights with vs without differ
  by a CI spanning zero); or an experiment that ran its two cycles and found no difference.
- **unknown** ("still learning"): anything else.

An experiment's verdict outranks an association. The drivers analysis gained **time awake in
the night** (`waso_min`) as an outcome, since staying asleep is the point.

`evidence.gate(conn, kind, now)` is what a nudge asks:

| Decision | Sent? | When |
|---|---|---|
| `confirmed` | yes | the factor has a confirmed personal effect; `why` = the finding sentence |
| `gentle` | yes, at most once in 3 days | still unknown; `why` = "Still learning ..." |
| `rate_limited` | no | still unknown and a gentle default went out within 3 days |
| `refuted` | **no** | your data says it makes no difference |
| `exempt` | yes | safety / logistics |

**Nudges that can now be suppressed** (they could not before):

| Nudge | Where | Factor(s) |
|---|---|---|
| "Get some daylight" (late morning push) | `services.due_nudges` | `daylight_min` |
| "Tonight's drink and your sleep" (evening push) | `day_coach._alcohol_nudge` | `alcohol` |
| The phone's own caffeine, meal, movement and daylight reminders | iOS, told by `nudge` in `/day/caffeine`, `/day/meals`, `/day/movement`, `/day/light` and by `GET /insights/gates` | `caffeine` + `caffeine_mg` + `caffeine_last_h`, `late_meal`, `workout_min`, `daylight_min` |

While a factor is still unknown those two pushes go from "every eligible day" to at most one in
three days. **Exempt, never gated**: stale bedroom air (CO2), the illness watch, alarms, bed
alerts, the nap suggestion (sleep debt), the shower window (a schedule reminder), the weekly
and monthly reports. The weekly review's suggestion is not gated by the drivers analysis: it
already names only disruptors its own permutation test links to worse nights; it now carries
that as `why`.

Every nudge dict carries `why`. Decisions are counted once per kind per day.

## D. The insight feed

### `GET /insights/feed?limit=3`

```jsonc
{
  "generated": "2026-12-16T09:12:00",
  "items": [{
    "id": "loop.propose.alcohol",                 // [a-z0-9_.-], safe in a URL path
    "kind": "action",                             // "action" | "finding" | "alert" | "info"
    "title": "Test it: Change: alcohol",
    "body": "A 14-day experiment: \"no alcohol within 3 hours of bed\" against your usual, judged on your night score.",
    "why": "On nights you drank, your deep sleep was 35 min lower (95% CI -38.6 to -30.7 min; n=23 vs 47).",
    "priority": 0.65,                             // 0-1
    "confidence": "high",                         // "high" | "medium" | "low"
    "source": "experiments",
    "metric_key": "resp_rate_night",              // optional
    "action": {"type": "start_experiment",        // optional; "open" | "start_experiment" | "log" | "none"
               "label": "Start the 2-week test", "target": "change_alcohol"},
    "evidence": {"n": 70, "sentence": "..."}      // optional
  }],
  "more": 4                                       // items beyond `limit`
}
```

Optional keys are absent, not null. `limit` 0-50.

`action.target`: for `start_experiment` the template key to POST as
`{"key": target}` to `/experiments/from-template`; for `open` a screen name (`today`,
`day_plan`, `illness`, `drivers`, `last_night`, `records`, `experiments`, `weekly`,
`bedtime`, `setup:watch`), an API path (`/reports/monthly`) or `biomarker:<key>`; for `log`
what to log (`checkin`, `caffeine`, `drinks`, `meal`).

Sources: `readiness`, `day_plan`, `illness`, `drivers`, `biomarkers`, `thermal`, `coverage`,
`experiments`, `records`, `reports`, `setup`. The readiness and day-plan items are published
between 04:00 and 22:00.

Ranking: `priority = importance x novelty x actionability x confidence`. Novelty is 1 the day
the content first appears and fades 0.12 a day to a floor of 0.35 (a changed finding is new
again); confidence is high 1.0 / medium 0.75 / low 0.5. Then: what an alert already says is not
listed again; one item per subject (the strongest); at most 2 per source for biomarkers,
drivers and experiments and 1 for setup, records, reports, coverage and thermal; the top
`feed_cap` (12) kept.

### `POST /insights/feed/{id}/dismiss`  body `{"snooze_days"?: int}` -> `{"ok": true}`

Without `snooze_days` the item (and its subject, whichever module tells it) stays hidden until
its content changes. With `snooze_days` (1-365) it is hidden that long, then returns. The body
is optional. State: table `insight_feed_state`.

### `GET /insights/now`

```jsonc
{"phase": "morning",                    // "morning" 05-11 | "day" 11-18 | "evening" 18-23 | "night"
 "headline": "Easy day · readiness 48", "detail": "Recover: go easy today and get to bed early.",
 "primary_action": {"type": "open", "label": "Today", "target": "today"}}   // or null
```

Morning: the readiness call. Day: the next best action (the feed's top alert or action, else
the day plan's first action). Evening: "In bed by HH:MM" with the wind-down. Night (23:00-05:00
or a session running): every field but `phase` is null. An illness alert takes the headline in
any daytime phase.

## E. The closed loop

1. **Propose**: the strongest confirmed driver (largest standardised effect) that can be tested
   and has not been tested in 120 days, while no experiment is running, becomes the feed item
   `loop.propose.<factor>`. Template: `caffeine_cutoff` for the caffeine factors,
   `anchor_bedtime` for irregular bedtimes, `earlier_bedtime` for short nights, otherwise the
   generic **`change_<factor>`** (`experiment_templates.generic_template`: your usual habit vs
   the change, judged on the night score). Bed and room temperature are never proposed.
2. **Run**: two cycles of 3 nights per arm with a 1-night washout (16 nights). Habit arms are
   followed by you; `/watch/today` shows tonight's arm as before.
3. **Conclude** (`loop.tick`, from the API's background loop and on a feed build): a bound
   experiment that has run its nights is completed; every finished experiment is published to
   the feed once (`experiment.result.<id>`), scored with the night score. For a bound one the
   verdict goes into C: an interval clear of zero and at least 2 points -> **confirmed**; two
   full cycles without that -> **refuted** (which silences that factor's nudges).

## F. Module wiring

| Module | What it reads now | New fields |
|---|---|---|
| Readiness (`/morning`, `/watch/today`) | biomarker statuses through A: night HRV, resting HR, HRV stability, nadir timing, breathing rate, wrist temperature | `drivers` (every marker: status, value, range, points, moved; `/watch/today` lists the ones that moved the call) |
| Day plan (`/day/plan`) | the readiness above | `drivers` (moved), `markers` (all six) |
| Illness watch | breathing disturbances, deceleration capacity, HRV stability as supporting signals | `illness_supporting`, `supporting` |
| Tonight's plan (`/watch/today`, `/sleep/audit`) | sleep regularity + body-clock phase | `tonight.suggested_bed`, `tonight.suggested_wake_window`, `tonight.regularity_note`, `tonight_advice` |
| Bed adjustments | tonight's factors x C | `GET /tonight/context` |
| Experiments | outcomes from B, proposals from E | `analysis.night_score`, `change_<factor>` |
| Airway report (`/report/doctor`) | breathing biomarkers through A | `markers`, `resp_rate_trend`, `summary.snore_min_total`, `summary.spo2_min_night_mean` |
| Weekly / monthly | B, Trends | `night_score`, `trends`, `suggestion.why` |
| Watch / widgets (`/watch/today`) | the one marker out of range | `attention: {key, title, value, status, unit, text} | null` |
| Coverage | `night_coverage` -> B | `coverage` in every outcome; `usable` |

Readiness: the score's HRV and resting-HR terms keep the Apple Health 28-day path (the
biomarker's z fills in only where that baseline is missing; `drivers[].via` says which). HRV
stability out of range costs 4 points; a late heart-rate nadir, a raised breathing rate and a
raised wrist temperature 3 each. With no biomarker values the score is exactly the old one.
Illness: still two primary signals; two supporting signals beside ONE primary signal count as
the second; supporting signals alone never trigger anything.

Tonight's advice: the plan's in-bed time is pulled to within 45 min of the body clock's own
bedtime (melatonin onset + 1.5 h from the circadian model; else the 24-h heart-rate rhythm's
trough taken as mid-sleep) and, when regularity is under 75, held within 30 min of your usual
time. `in_bed_by` and `wake` (what the daemon uses) are untouched.

### `GET /tonight/context` (the shape the controller wiring will read)

```jsonc
{
  "generated": "2026-12-16T21:30:00",
  "night": "2026-12-16",                 // evening date; 00:30 still belongs to the night before
  "advisory": true,
  "factors": [                           // always these six, in this order
    {"factor": "alcohol",                // alcohol | late_caffeine | late_meal |
                                         // hard_evening_workout | short_sleep | illness_watch
     "label": "Alcohol tonight",
     "active_tonight": true,
     "detail": "2 drinks logged",        // why it is active, or null
     "confirmed_effect": {"effect": -34.7, "ci": [-38.6, -30.7], "n": 70,
                          "outcome": "deep_min", "unit": "min",
                          "sentence": "On nights you drank, ...", "source": "drivers"},  // or null
     "evidence_status": "confirmed",     // confirmed | refuted | unknown
     "suggestion": {"protect_second_half": true, "no_explore": true}}   // null unless confirmed
  ],
  "adjustments": {"protect_second_half": true, "no_explore": true}
}
```

`adjustments` is the one object to apply: the merge over factors that are **both active tonight
and confirmed** (largest number, any flag). `{}` means do nothing. Vocabulary and hard limits:

| Key | Type | Range | Meaning |
|---|---|---|---|
| `warmer_start_f` | number | 0 - 1.0 | °F warmer than planned while falling asleep |
| `warmer_night_f` | number | 0 - 1.0 | °F warmer than planned all night |
| `longer_wind_down_min` | integer | 0 - 20 | minutes added to the wind-down / induction |
| `protect_second_half` | boolean | | hold the second half steady: no cooling moves, no changes of plan |
| `no_explore` | boolean | | run the best known offsets; no exploring phase tonight |

There is no key that cools the bed, and there never will be one here (the owner sleeps
cold-sensitive). Per factor: alcohol `protect_second_half`, `no_explore`; late caffeine
`warmer_start_f` 0.5, `longer_wind_down_min` 10; late meal `longer_wind_down_min` 10; hard
evening workout `longer_wind_down_min` 10, `no_explore`; short sleep / debt
`protect_second_half`, `no_explore`; illness watch `warmer_night_f` 0.5, `no_explore`
(defined for the day it has an estimate; never offered today, see below).

When each is active: alcohol = a drink logged since noon; late caffeine = 40+ mg from 14:00;
late meal = a meal logged from 21:00; hard evening workout = 20+ workout minutes from 19:00;
short sleep = under 6.5 h last night or 2+ h of debt; illness watch = level `likely`.
Confirmed by the drivers factors `alcohol`, `caffeine`, `late_meal`, `late_workout`,
`short_before`. The illness watch has no drivers factor, so it never carries a confirmed
effect or a suggestion here; its "a step warmer" stays the human-facing advice of
`/day/illness`.

## Other endpoints

| Endpoint | Returns |
|---|---|
| `GET /insights/outcomes?date=` | `{night: <night_outcomes>, definition: [...]}` (default: the latest night) |
| `GET /insights/evidence[?factor=]` | one verdict, or `{factors: [...]}` |
| `GET /insights/gates` | `{gates: {kind: decision}, exempt: [...]}` for the phone's own nudges |
| `GET` / `PUT /insights/config` | the tunables |
| `GET /insights/autopilot-reward?nights=14` | old and new reward side by side |

## Tunables

`PUT /insights/config` (stored in `settings_kv` `insight_tunables`), or
`SLEEPCTL_INSIGHT_<NAME>` in the environment.

| Name | Default | What |
|---|---|---|
| `outcomes_for_experiments` | on | experiments report / are judged on the night score |
| `outcomes_for_records` | on | records ranked by the night score |
| `outcomes_for_reports` | on | weekly / monthly carry the night score |
| `outcomes_for_perfect_weights` | on | the night score beside the Perfect Sleep Index |
| `outcomes_for_autopilot` | on | Autopilot's reward is the night score (off = awakenings only) |
| `coverage_min` | 0.5 | below this a night is not judged |
| `autopilot_reference_nights` | 5 | scored nights before the outcome reward is used |
| `evidence_gate` | on | nudges consult the gate |
| `gentle_default_every_days` | 3 | rate limit of a still-unknown factor's nudge |
| `evidence_min_nights` | 10 | nights on each side before "no effect for you" |
| `evidence_null_d` | 0.3 | effect size under which a spanning interval is "no effect" |
| `feed_cap` | 12 | most items the feed keeps |
| `loop_propose` | on | the feed proposes experiments |
| `loop_experiment_days` | 14 | the length quoted for a proposed experiment |

## Health snapshot (public)

`insight` in `latest.json`, counts only:

```jsonc
{"feed": {"built": true, "items": 5, "by_kind": {"action": 2, "finding": 2, "info": 1}, "dismissed": 1},
 "gate": {"decisions": 12, "by_decision": {"gentle": 4, "confirmed": 6, "refuted": 2}, "experiment_verdicts": 1},
 "autopilot_reward": {"nights_logged": 9, "by_reward": {"outcome": 6, "awakenings": 2, "none": 1}},
 "loop": {"results": 1, "by_verdict": {"confirmed": 1}, "bound": 1, "proposal_open": false}}
```

Never a value, a factor, a direction or a date
(`test_health_snapshot_insight_block_is_counts_only`).

## Storage

| Where | What |
|---|---|
| `insight_feed_state` | per item: first seen, content signature, dismissal, snooze |
| `insight_autopilot_reward` | per night: reward used, old and new events, score, coverage |
| `settings_kv` `insight_tunables` | the tunables |
| `settings_kv` `insight_gate_state` | gentle-default rate limits, decisions by kind and day (60 days) |
| `settings_kv` `insight_evidence_overrides` | experiment verdicts per factor |
| `settings_kv` `insight_loop` | the open proposal, bound experiments, published results |
| `settings_kv` `insight_feed_last` | the last feed's counts (for the snapshot) |

All created on first use (`CREATE TABLE IF NOT EXISTS`); nothing to migrate.
