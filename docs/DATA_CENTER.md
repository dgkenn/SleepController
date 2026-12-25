# The data center (night and day)

The app's data center tab reads nine endpoints on the box (the Summary, five sections, the
Rhythms, the aligned night timeline and the System screen). The iOS app relies on these shapes:
**every field is optional and may be `null`**, and a list may be empty. A part that fails to
build comes back `null` rather than failing the call. All five are login-gated like the rest of
the app (`AuthDep`), read-only, and private: the public health snapshot carries counts only.

Code: `dashboard/api/app/datacenter.py` (routes, composition) over the engine modules
`sleepctl/learning/night_detail.py`, `night_metrics.py`, `trends.py`, `drivers.py`,
`records.py` and `eight_backfill.py`. Through the web UI's proxy the paths are `/api/...`.

## Conventions

- **Night date** = the evening the night started (the controller's `night_date`), `YYYY-MM-DD`.
  Day metrics (steps, daylight, caffeine, drinks, mood) for date `D` are the day that led into
  night `D`.
- Local times are naive ISO strings to the minute (`"2026-12-15T23:04"`) or `"HH:MM"`; the
  hypnogram uses unix seconds (`int`).
- `src` / `source` values: `apple` (Apple Watch / Health, PSG-validated staging),
  `ours` (this controller's own sensors and stager), `eightsleep` (the Pod's own record),
  `consensus` (the morning staging consensus), `health` (Apple Health day data).
- Per-night values take the first source that has them in that order: Apple's reference, ours,
  Eight Sleep's.

## 1. `GET /datacenter/last-night?date=YYYY-MM-DD`

`date` defaults to the most recent night any source recorded. A malformed date is `400`.

```jsonc
{
  "date": "2026-12-15",
  "source": "timeline",            // "timeline" (minute-by-minute), "rollup" (only the night's
                                   //  summary numbers are on the box) or null (nothing)
  "in_bed": {"start": "2026-12-15T23:00", "end": "2026-12-16T07:00",
             "source": "nightly_summary|controller|eightsleep|apple"},
  "asleep_min": 452, "in_bed_min": 480, "efficiency": 94.2, "onset_latency_min": 12,
  "stages": {
    "awake": 28, "light": 230, "deep": 110, "rem": 112,          // minutes
    "hypnogram": [[1765857600, "awake"], [1765857660, "light"]],  // [unix_s, stage], one per minute
    "epoch_s": 60                                                 // an awake 30 s inside a minute wins
  },
  "stage_source_mix": {"consensus": 0.7, "ours": 0.3},   // share of epochs from each source
  "awakenings": [                                       // awake runs >= 1 min inside the sleep period
    {"t": "2026-12-16T02:00", "t_unix": 1765868400, "min": 3.0,
     "cause": "hot|cold|noise|bathroom|unknown",
     "evidence": ["the controller logged it as too cold", "bed 63°F, below your range"]}
  ],
  "hr":   {"nadir": 51, "nadir_time": "03:40", "nadir_frac": 0.46,   // 0 = onset, 1 = final wake
           "dip_pct": 18.5,                                         // day vs night mean, %
           "source": "ours|apple|eightsleep"},
  "hrv":  {"rmssd_night": 48.2, "rmssd_deep": 57.0, "source": "ours|eightsleep",
           "sdnn_apple": 41.0},                         // only when no RMSSD source exists
  "resp": {"rate": 14.1, "vs_baseline": 0.3, "baseline": 13.8, "source": "ours|eightsleep|apple"},
  "spo2": {"min": 92.0, "below90_min": 0, "readings": 31},  // Watch spot readings: approximate
  "temps": {"bed_mean_f": 80.4, "room_mean_f": 68.0, "in_band_frac": 0.86,
            "adjustments": 3,                            // interventions the controller made
            "band_f": [77.0, 84.0],                      // comfort band in force
            "in_band_basis": "commanded"},               // only when no sensed bed temperature
  "bed_actions": [{"kind": "warm", "count": 2, "text": "warm x2"},
                  {"kind": "note", "count": null, "text": "eased warmer after each unexplained wake"},
                  {"kind": "wake", "count": null, "text": "woke you from light sleep, 12 min before the deadline"}],
  "coverage": {"watch_min": 420, "phone_min": 480, "neither_min": 0, "total_min": 480,
               "watch_pct": 87.5, "watch_off_wrist_min": 0,
               "gaps": [{"from": "01:37", "to": "02:10", "min": 33, "phone_min": 33,
                         "covered_by": "phone|partly phone|nothing"}]},
  "comparisons": {
    "apple":      {"asleep_min": 440, "deep_min": 95, "rem_min": 105, "light_min": 240, "awake_min": 30},
    "eightsleep": {"...": "same keys"},
    "ours":       {"...": "same keys"},
    "agreement": {"ours_vs_apple": {"pct": 71.3, "kappa": 0.52, "minutes": 455},
                  "ours_vs_eightsleep": {"...": "..."}, "apple_vs_eightsleep": {"...": "..."}}
  },
  "notes": ["You slept 7 h 32 min (94% of your time in bed).",
            "2 awakenings of a minute or more (1 cold, 1 bathroom)."],
  "verdict": {"text": "7 h 32 min asleep, a little more than your usual. Awake twice, once when the bed ran cold.",
              "tone": "good|usual|poor|unknown"},   // null when no night is recorded
  "unusual": ["deep", "awake"]                       // tile keys outside your usual range
}
```

`verdict` is one or two plain sentences about the night against your own earlier nights (up to
90, never this one): time asleep against your usual, then how often you woke and why. The tone
is against your own usual too, never a score. `unusual` lists the tile keys whose value is
outside your usual range (the median plus or minus two robust spreads of your earlier nights,
needing at least 7 of them, from the same source where the stores say which). Tile keys:
`asleep`, `deep`, `rem`, `light`, `awake`, `in_bed`, `onset`, `hr_nadir`, `hr_dip`, `hrv`,
`resp`, `spo2_min`, `bed_temp`, `room_temp`, `in_band`. `in_bed`, `hr_dip`, `spo2_min` and
`in_band` have no earlier record to compare with and are never listed. Both fields are
additive and best effort (`null` / `[]` on failure).

Causes: the controller's logged cause (`too_warm` -> `hot`, `too_cold` -> `cold`, `noise`,
`bathroom`), a sound the nightstand phone heard in the 2 minutes before (`noise`), out of bed
or walking for 2+ minutes (`bathroom`), the bed below / above your comfort band (`cold` /
`hot`), else `unknown`. `evidence` always says what was seen.

A night that only Eight Sleep recorded (e.g. from the history backfill) still fills the stages
and the 5-minute heart rate / HRV / breathing / bed and room temperature.

## 2. `GET /datacenter/today`

Composed server side from the existing functions (`/day/plan`, `/day/energy`, `/day/movement`,
`/day/light`, `/day/caffeine`, `/day/meals`, `/morning` readiness, `/day/air`). Each sub-object
has exactly the shape of that endpoint (see `docs/WELLNESS.md`, `docs/FEATURES.md`).

```jsonc
{
  "date": "2026-12-16", "generated": "2026-12-16T09:12:00",
  "tonight": {"in_bed_by": "22:45", "wake": "06:30"},      // or null
  "readiness": {"score": 72, "call": "Ready|Normal day|Easy day", "advice": "...",
                "reasons": [], "values": {}, "z": {}, "illness_watch": false, "...": "..."},
  "day_plan": {"call": "PUSH|MAINTAIN|RECOVER", "...": "GET /day/plan"},
  "energy":   {"...": "GET /day/energy (curve, focus window, dip)"},
  "movement": {"...": "GET /day/movement (target, progress, meal_walks)"},
  "daylight": {"...": "GET /day/light"},
  "caffeine": {"...": "GET /day/caffeine (on board, curve, cutoff, review)"},
  "last_meal": {"time": "19:40", "meals_logged": 3, "first_meal": "07:30",
                "kitchen_closes": "19:45", "bedtime": "22:45", "last_meal_before_bed_h": 3.1,
                "late_dinner": false, "eating_window_h": 12.2, "prompt": "..."},
  "stress": {"level": "low|moderate|high", "mood_today": [{"t": "14:02", "valence": -0.4}],
             "mood_mean": -0.4, "hrv_check": {"...": "latest morning HRV / stand check"},
             "checkin_stress": 6, "text": "..."},              // null without any input
  "air": {"bedroom": {"temp_f": 68.2, "humidity": 44, "co2_ppm": 620, "source": "homekit",
                      "age_min": 3.0},
          "work": {"latest": {}, "prompt": null, "...": "GET /day/air"}}
}
```

Stress level: `high` when the day's mood averages -0.3 or lower, the latest HRV check is 80% of
your usual or less, or the check-in stress is 7+; `moderate` for a negative mood, a check under
95% of usual or a check-in stress of 5+; else `low`.

## 3. `GET /datacenter/trends?days=7|30|90`

Any other `days` is `400`. The baseline band is always over the last 90 days, so a 7-day view is
read against your normal range.

```jsonc
{
  "days": 30, "from": "2026-11-16", "to": "2026-12-16",
  "order": ["sleep_min", "efficiency", "deep_min", "rem_min", "awakenings_per_h", "hr_nadir",
            "hrv", "resp_rate", "bed_temp_f", "room_temp_f", "steps", "daylight_min",
            "caffeine_mg", "alcohol_drinks", "mood", "readiness", "bio_..."],
  "metrics": {
    "sleep_min": {
      "key": "sleep_min", "label": "Sleep duration", "unit": "min",
      "better": 1,                              // 1 higher is better, -1 lower, 0 neither
      "series": [{"date": "2026-11-16", "value": 452.0, "src": "apple"}],
      "n": 29, "latest": 440.0, "mean": 451.3,
      "baseline": {"median": 455.0, "low": 430.0, "high": 480.0, "spread": 25.0,
                   "n": 85, "days": 90},       // median ± 1.4826·MAD
      "slope_per_week": -3.2,                   // Theil-Sen
      "direction": "improving|worsening|steady|rising|falling"   // null below 4 points
    }
  },
  "biomarkers_available": false, "nights_with_data": 29, "metrics_with_data": 14
}
```

Units: `efficiency` %, `awakenings_per_h` per hour asleep, `hr_nadir` bpm, `hrv` ms (Apple's
reference is its HRV, otherwise RMSSD), `resp_rate` /min, temperatures °F, `steps` per day,
`daylight_min` min, `caffeine_mg` mg, `alcohol_drinks` standard drinks (the evening),
`mood` State of Mind valence (-1..1), `readiness` the morning recovery score (50 = your usual).

**Biomarkers.** When `sleepctl.biomarkers` is installed, its daily series join as
`bio_<key>` metrics (same shape). The module is called through a guarded import: the first of
`trend_series(conn, days=)`, `daily_series`, `series`, `history` that exists, returning
`{key: [{date, value}]}`, `{key: {date: value}}`, `{key: {"label", "unit", "better", "series"}}`
or `[{key, label, unit, series}]`. Anything else, or any error, means no biomarkers.

## 4. `GET /datacenter/drivers`

"What moves your numbers": every factor against every outcome, with personal effects, bootstrap
95% CIs and n.

- Factors (`kind`): `alcohol`, `late_meal`, `caffeine` (40+ mg from 14:00), `late_workout`
  (from 19:00), `irregular_bedtime` (45+ min off your median), `stress` (check-in 7+), `noisy`,
  `snoring`, `short_before` (binary), and `caffeine_mg`, `caffeine_last_h`, `workout_min`,
  `daylight_min`, `room_temp_f`, `bed_temp_f`, `mood`, `screen_min` (dose: split at your own
  median, given as `threshold`).
- Outcomes: `deep_min`, `rem_min`, `awakenings`, `waso_min` (time awake in the night),
  `hr_nadir`, `hrv`, `onset_latency_min`,
  `next_mood` (the next day's State of Mind), `readiness` (next-morning recovery score).
- Gating: a factor / cell is judged only with 5 nights on each side (else `not_enough` and
  "Not enough data yet (n=a vs b)"). Each judged cell: Mann-Whitney U, then Benjamini-Hochberg
  across all judged cells. A **finding** needs q < 0.05, a CI excluding 0, |d| >= 0.3 and the
  permutation test to agree. Pure noise finds nothing in about 95% of datasets.

```jsonc
{
  "nights": 120, "min_n": 5, "fdr_q": 0.05, "min_d": 0.3, "comparisons": 96,
  "method": "...", "summary": "1 clear effect across 96 comparisons on 120 nights.",
  "outcomes": [{"key": "deep_min", "label": "deep sleep", "unit": "min", "better": 1}],
  "findings": [{
    "factor": "alcohol", "factor_label": "Alcohol", "outcome": "deep_min",
    "label": "deep sleep", "unit": "min", "effect": -28.4, "ci": [-35.1, -21.9],
    "n_with": 31, "n_without": 89, "with_mean": 72.0, "without_mean": 100.4,
    "d": -1.6, "size": "large", "p": 0.0001, "q": 0.004, "worse": true,
    "sentence": "On nights you drank, your deep sleep was 28 min lower (95% CI -35.1 to -21.9 min; n=31 vs 89)."
  }],
  "matrix": [{
    "factor": "caffeine_mg", "label": "Caffeine dose", "kind": "binary|dose",
    "threshold": 150.0, "when": "On days with more than 150 mg caffeine",
    "n_with": 60, "n_without": 60, "status": "ok|not_enough",
    "sentence": "Not enough data yet (...)",           // only when not_enough
    "cells": [{"outcome": "deep_min", "label": "deep sleep", "unit": "min",
               "n_with": 58, "n_without": 59, "with_mean": 95.0, "without_mean": 97.1,
               "effect": -2.1, "ci": [-8.0, 3.9], "d": -0.1, "p": 0.6, "q": 0.9,
               "significant": false, "sentence": "No clear link yet (n=58 vs 59)."}]
  }],
  "not_enough": [{"factor": "late_meal", "label": "...", "n_with": 2, "n_without": 40}]
}
```

Cached 15 minutes (until any source table grows). Associations, not causes.

## 5. `GET /datacenter/records`

```jsonc
{
  "days": 90, "from": "2026-09-17", "to": "2026-12-16",
  "baselines": {                                     // every trends metric with data
    "sleep_min": {"label": "Sleep duration", "unit": "min", "better": 1, "n": 85,
                  "median": 455.0, "low": 430.0, "high": 480.0,  // median ± robust spread
                  "typical": [400.0, 495.0]}                    // 10th-90th percentile
  },
  "best_nights":  [{"date": "2026-11-02", "score": 1.4, "sleep_min": 480.0,
                    "reasons": ["deep sleep 32 min above your usual", "none of the usual disruptors logged"]}],
  "worst_nights": [{"date": "2026-11-20", "score": -1.8, "sleep_min": 350.0,
                    "reasons": ["HRV 14 ms below your usual", "likely alcohol", "a late meal"]}],
  "streaks": {
    "sleep_7h":        {"current": 3, "best": 9, "label": "Nights with 7 h+ asleep"},
    "regular_bedtime": {"current": 5, "best": 12, "label": "Nights asleep within 30 min of your usual time"},
    "alcohol_free":    {"current": 0, "best": 0, "label": "Alcohol-free nights"}   // 0/0 until drinks are ever logged
  },
  "monthly": {"path": "/reports/monthly", "month": "November 2026",
              "headline": "Last 30 days: ...", "focus": "More sleep"},
  "nights_scored": 85
}
```

Best / worst nights are ranked by the night-outcome score (`night_score`, 0-100;
`ranked_by: "night_score"`, docs/INSIGHT_SPINE.md) once 5 nights have a usable one; nights
below the coverage threshold are not judged. Until then, and always as `score`, the composite z
ranks: the mean of each measure's robust z against your 90-day baseline (sleep,
efficiency, deep, REM, awakenings/h, HRV, lowest HR at half weight, readiness), signed so higher
is better; a night needs 3 measures. "likely" marks a factor present that night that the drivers
analysis found to worsen your numbers.

## 6. Eight Sleep history backfill

`sleepctl/learning/eight_backfill.py` pulls the account's whole Eight Sleep history once, into
the same stores the live path fills (`eight_nights`: each night whole with its 5-min heart rate
/ HRV / breathing / bed and room temperature / toss-and-turn series; `pod_sleep`: the Pod's
hypnogram), then pages through the `intervals` feed into `eight_intervals` (plus any night the
trends feed lacked). The data center reads all of it (`night_metrics.table`).

- **Read-only.** Only two adapter calls, both GETs: `EightSleepDirectClient.fetch_trends_window`
  and `fetch_intervals_page`. Nothing in the job can reach the Pod's temperature, alarm, away or
  schedule endpoints.
- **Paced.** 14-day windows, newest first, one request per 2 min at most (10 min after a
  failure). It stops after 6 consecutive empty windows (~12 weeks before the account's first
  night) or 6 years back; the intervals feed until its `next` cursor runs out.
- **Quiet hours.** The daemon runs it from its control tick only between 10:00 and 18:00 local,
  and **never while a night, nap or comfort-calibration session is running** (an operator's
  request lifts the quiet hours for 12 h, never the session gate).
- **Resumable.** The cursor and counts live in `settings_kv` (`eight_backfill_state`) after
  every request; a failed request does not move it; a restart carries on.
- **Idempotent.** The stores compare before writing; a re-run stores nothing it already has.

Operator controls (`DIAG_TOKEN` as `?token=` or `X-Diag-Token`, 404 otherwise):

```
POST /diag/action/eight-backfill[?restart=true]   -> {"ok", "queued", "session_running", "note", "status"}
GET  /diag/eight-backfill                         -> status
```

`status`: `{phase: trends|intervals|done, cursor, started, updated, finished, windows,
nights_seen, nights_kept, segments_added, oldest_night, newest_night, interval_pages,
intervals_kept, errors, last_error, requested, quiet_hours, pace_s, window_days}`.
The daemon log says "Eight Sleep history backfill finished: ..." once it is done.

## 7. `GET /datacenter/night-timeline?date=YYYY-MM-DD`

One night on ONE 1-minute grid, for the app's aligned timeline (stages, heart rate, bed surface
and commanded temperature, room, movement, with markers). `date` defaults to the most recent
night; a malformed date is `400`. Composed in `app/datacenter.py: night_timeline` from the same
sources as section 1 (the hypnogram IS section 1's), so the two always agree.

```jsonc
{
  "date": "2026-12-15", "source": "timeline",      // as section 1; "rollup" / null: no grid
  "start_unix": 1765857600, "end_unix": 1765886460, "epoch_s": 60, "n": 481,
  "in_bed": {"start": "2026-12-15T23:00", "end": "2026-12-16T07:00", "source": "..."},
  "series": {                    // each list has exactly n entries; entry i is the minute at
                                 // start_unix + i * epoch_s; null where nothing measured it
    "stage":    ["awake", "light", null, "deep", "rem"],
    "hr":       [62.1, 61.8, null],        // bpm, the minute's mean
    "hrv":      [45.0, null],              // ms (RMSSD)
    "resp":     [14.1, null],              // breaths / min
    "bed_f":    [80.2, 80.3],              // the measured bed surface, °F
    "target_f": [79.0, 79.0],              // what the bed was commanded to (its level as °F)
    "room_f":   [68.0, null],
    "movement": [0.1, 0.6]                 // the minute's peak (0..1 ours; toss-and-turns, Pod)
  },
  "sources": {"stage": "consensus", "hr": "ours|apple|eightsleep", "target_f": "commanded"},
  "band_f": [77.0, 84.0],                  // the comfort band in force, or null
  "markers": [                             // in time order
    {"t_unix": 1765868400, "t": "2026-12-16T02:00", "kind": "awakening", "type": "cold",
     "min": 3.0, "label": "Awake 3 min (cold)", "detail": "the controller logged it as too cold",
     "before_bed_min": null},
    {"t_unix": 1765868580, "t": "2026-12-16T02:03", "kind": "bed", "type": "warmer", "count": 1,
     "label": "Warmer 1.0°F", "magnitude_f": 1.0, "detail": "cold wake", "before_bed_min": null},
    {"t_unix": 1765850400, "t": "2026-12-15T21:00", "kind": "event", "type": "meal",
     "label": "Late meal", "detail": "2.0 h before bed", "value": null, "before_bed_min": 120}
  ]
}
```

- A series nothing measured is absent from `series` (an Eight-Sleep-only night has no
  `target_f`); a night with no timeline has `n: 0`, `series: {}`, `markers: []`. Nights longer
  than 20 h are cut at 20 h.
- Fallbacks per series: ours (`raw_samples`), then Apple Health (heart rate), then the Pod's own
  5-minute series (`eight_nights`), named in `sources`.
- `kind: "bed"`: `interventions` (`type` = the action: `warmer`, `cooler`, `hold`, `revert`,
  `escalate`...) and the steady hold's corrections (`type` `hold_warmer` / `hold_cooler`, from
  `events` code `steady_hold_correction`, docs/THERMAL_STRATEGY.md). Runs of the same action
  within 10 minutes are one marker with `count`.
- `kind: "event"`: `meal` (`events` code `meal`, up to 6 h before bed; "Late" within 3 h),
  `caffeine` (Apple Health `dietary_caffeine`, 10 h), `alcohol` (`alcoholic_beverages`, 8 h),
  `lights` (any `events` row whose code names a light, 3 h; none is logged today) and `sound`
  (what the nightstand phone heard: one marker per kind per 5 minutes, at most 60).
  `before_bed_min` is set when it happened before `start_unix`.

The app thins each series to at most 600 points and reads "every value at this minute" from the
grid (`ios/Shared/NightTimeline.swift`). On a box without this endpoint it builds the same
timeline (stages, heart rate, HRV, bed, room) from `GET /nights/{date}/samples`.

## 8. `GET /datacenter/system`

The app's System screen in one read: the native replacement for the read-mostly parts of the
web dashboard's Diagnostics, Admin and Learning pages. Composed in `app/datacenter.py: system`
from the functions behind `/diagnostics`, `/status`, `/autopilot`, `/wearable/pipeline`,
`/staging/personal`, `/biomarkers`, `/thermal/strategy` and `/alerts`; a part that fails is
`null`. Login-gated, read-only.

```jsonc
{
  "generated": "2026-12-16T09:12:00",
  "health": {"verdict": "HEALTHY|DEGRADED|DOWN", "headline": "...", "primary_remedy": null,
             "counts": {"fail": 0, "warn": 1, "ok": 41, "info": 6},
             "checks": [{"id": "remote_access", "title": "Remote access", "status": "warn",
                         "detail": "...", "remedy": "..."}],     // fail, warn, ok, info
             "version": {"sha": "98f01aa", "branch": "..."}, "generated_at": "..."},
  "daemon": {"alive": true, "stale": false, "live": true, "updated": "...", "state": "IDLE",
             "mode": "auto", "in_session": false},
  "device": {"online": true, "has_water": true, "priming": false, "needs_priming": false,
             "sensor_connected": true, "firmware_version": "...", "simulated": null,
             "power_on": true, "away": false, "error": null, "bed_now_f": 80.2,
             "heading_f": 79.0, "room_f": 68.0,
             "reported": true,                    // false: the daemon has not read the Pod yet
             "hold": {"live": true, "status": "holding", "reference_f": 85.2,
                      "measured_f": 84.9, "error_f": -0.3, "correcting": false}},   // or null
  "wearable": {"verdict": "streaming_full|...", "headline": "...", "remedy": null,
               "battery_pct": 80.0, "watch_live": false},
  "learning": {
    "autopilot": {"enabled": true, "nights": 12, "best": {"early": -0.5, "middle": 0, "late": 1},
                  "tonight": {"early": -0.5, "middle": 0, "late": 1}, "why": "...",
                  "explore_phase": "late"},
    "comfort_band": {"cool_edge_f": 76.0, "neutral_f": 80.0, "warm_edge_f": 84.0,
                     "source": "revealed", "user_chosen": true, "recorded": true,
                     "computed_at": "..."},                       // null: no band yet
    "staging_trust": {"trusted": false, "reason": "...", "nights": 0, "passing": 0,
                      "mean_kappa": null},
    "personal_stager": {"enabled": false, "nights": 0, "trained_at": null, "reason": "...",
                        "logged_nights": 3, "min_nights": 8},
    "model": {"confidence": 0.74, "clean_nights": 18, "min_nights": 14},
    "biomarkers": {"total": 37, "with_value": 12, "with_range": 9, "outside_range": 2,
                   "backfill_complete": false, "last_run": null},
    "thermal_strategy": {"nights_recorded": 4, "wrist_validated": false,
                         "nights_excluded_from_learning": 0,
                         "tonight": {"status": "...", "terms": {}, "extra_f": 0.4},   // or null
                         "surface_loop": {"nights_active": 2, "mean_abs_div_f": 0.6,
                                          "actuates": false},
                         "steady_hold": {"nights": 3, "held_min": 600.0, "pct_within_05": 91.2,
                                         "pct_within_1": 99.0, "corrections": 14}}
  },
  "alerts": [{"id": 1, "ts": "...", "type": "short_sleep", "severity": "info", "message": "..."}],
  "nights": {"last_30_days": 21, "with_stages": 21}
}
```

The Pod block carries flags, levels and the firmware version only (no serials, no account).

## 9. `GET /datacenter/summary`

The Data tab's first section, the freshness line under every section and every empty state, in
one read. Composed in `sleepctl/learning/data_summary.py` (`app/datacenter.py: summary`). It
also starts the biomarker background run (`engine.refresh_in_background`, as `GET /biomarkers`
does) when the biomarkers have never run or are 3 hours old. Every part is best effort: a part
that fails is `null`, never a `500`. Plain words: short sentences, times `"HH:MM"`, durations
`"7 h 12 min"`, no jargon, no em dashes.

```jsonc
{
  "generated": "2026-12-17T07:42",              // local, to the minute
  "night": "2026-12-16",                        // the night it is about, or null
  "verdict": {"text": "...", "tone": "good|usual|poor|unknown"},   // as in last-night; null without a night
  "notable": [                                  // at most 5, most unusual first; [] is normal
    {"kind": "biomarker|trend|night|driver",
     "key": "resp_rate_night",                  // biomarker key, trend metric key, tile key or factor
     "title": "Breathing rate",
     "text": "16.9 breaths/min last night; your usual is 13.6 to 14.4.",
     "tone": "attention|good|info",             // attention: the less favourable side
     "open": "biomarker|trend|night|drivers"}
  ],
  "in_range": {"count": 20, "of": 23},          // biomarkers with a usual range that sit inside it; null when none
  "waiting": [                                  // what has no value yet, grouped by cause; [] when nothing waits
    {"what": "12 biomarkers", "keys": ["vo2max", "six_minute_walk"],
     "why": "They need 7 earlier readings from the same source to learn your usual; you have 3.",
     "when": "In about 4 days."}                // null when unknown
  ],
  "sources": {
    "health":     {"last_received": "2026-12-17T02:42", "points_24h": 14012, "ok": true},
    "bed":        {"last_sample": "2026-12-17T07:40", "ok": true},
    "watch":      {"last_seen": "2026-12-17T07:10", "ok": true},
    "biomarkers": {"last_run": "2026-12-17T07:15", "state": "ready|running|pending|failed",
                   "error": null, "with_data": 23, "of": 35},
    "drivers":    {"state": "ready|pending", "nights": 41, "needed": 10}
  },
  "sections": {                                 // one entry per app section
    "lastNight":  {"state": "ready|pending|failed", "why": null, "when": null,
                   "updated": "2026-12-17T07:40", "from": "Watch + bed"},
    "rhythms": {"...": "same keys"}, "trends": {"...": "..."}, "biomarkers": {"...": "..."},
    "drivers": {"...": "..."}
  }
}
```

- **Notable** mixes four kinds, each scored by how far outside your usual it sits (1 is the edge
  of the range): biomarkers outside their usual range (`engine.summary`), last night's tiles
  outside it (the same ones as `unusual`; a tile a biomarker already reports is left out), up to
  two trends of the last 30 days that are getting better or worse, and the strongest
  what-moves-you finding. Trends and drivers rank below anything outside a range.
- **Waiting** groups the biomarkers with no value or no usual range by the engine's own reason
  (needs 7 earlier readings, needs beat-by-beat data from a night with the Watch on, Apple
  Health has not sent it, needs a workout, ...) and adds a section that is not ready (last night,
  rhythms, trends, what moves you) with its reason. `when` is only given when it can be said
  honestly: "In about 4 days." (7 minus the most advanced count), "After tomorrow morning's
  close-out.".
- **`state: pending`** always has a `why` that names the real cause. Biomarkers that have never
  run while Health data is arriving: why = "Apple Health data is arriving (last at 21:42).
  Biomarkers are worked out each morning and when you open this tab.", when = "Within a few
  minutes." (`last on 14 Dec at 21:42` when the last upload was not today). **`state: failed`**:
  "The biomarker job stopped: store: OperationalError. It retries by itself." (the error type
  only). A run in progress is `sources.biomarkers.state: "running"`, its section `pending`.
- **Sources**: `health.last_received` is when the newest Apple Health upload arrived (when the
  stored stamp is not a time, the newest reading's time); `points_24h` the readings of the last
  24 h; `bed.last_sample` the newest controller sample; `watch.last_seen` the newest of the live
  Watch feed and Apple Health heart rate. `ok` is true when it delivered within 30 h (the bed
  and the Watch only record at night). `drivers.needed` is twice the smallest group
  (`smalln.MIN_N`).
- `sections.*.updated` / `from` feed the line "Updated 07:42 · Watch + bed".

## 10. `GET /datacenter/profiles?days=14|30|90`

The Rhythms: for each signal, your usual level by clock hour of the night or day, with the
latest night or day on top and the hours that deviate marked. `days` other than 14, 30 or 90 is
`400` (default 30). Built in `sleepctl/learning/profiles.py`: one query per signal, binned in
Python (about 0.1 s on 90 days). Empty when nothing has been recorded: `{"profiles": []}`.

```jsonc
{
  "days": 30, "generated": "2026-12-17T07:42",
  "night": "2026-12-16",                       // the night the "latest" night values come from
  "day": "2026-12-17",                         // the local date the "latest" day values come from
  "profiles": [
    {"key": "heart_rate", "title": "Heart rate", "unit": "bpm",
     "span": "night",                          // night: hours 20..23,0..11 in that order; day: 0..23
     "good_direction": "lower|higher|none",
     "source": "apple|ours",
     "nights": 27,                             // nights (or days) the usual rests on
     "bins": [
       {"hour": 23, "median": 58.1, "low": 55.0, "high": 61.2, "n": 27,   // low / high: 25th / 75th percentile
        "latest": 63.4,                        // null when the latest night / day has nothing that hour
        "z": 2.4,                              // (latest - median) / robust sd; null without latest or n < 7
        "flag": "high|low|null"}               // |z| >= 2 and n >= 7
     ],
     "summary": "Higher than your usual from 23:00 to 02:00.",   // null when nothing is flagged
     "tone": "attention|good|info|usual"}
  ]
}
```

Signals, in this order; one with no readings at all is left out:

| key | span | source |
|---|---|---|
| `heart_rate` | night | Apple heart rate, else the bed's (`raw_samples.heart_rate`, `source: "ours"`) |
| `hrv` | night | the bed's `raw_samples.hrv`, else Apple SDNN |
| `respiratory_rate` | night | Apple, else the bed's |
| `spo2` | night | Apple blood oxygen |
| `bed_temp_f`, `room_temp_f` | night | `raw_samples` |
| `heart_rate_day` ("Heart rate through the day") | day | Apple heart rate |
| `steps` | day | `steps_hourly` (a sum per hour) |
| `daylight` | day | `time_in_daylight` (minutes per hour) |

- An hour's value for one night is the mean of its readings (steps and daylight: the sum; an
  hour with no reading on a day that has readings counts as 0). The usual is the median and
  quartiles of those values over the `days` nights or days before the latest one: the latest
  never counts toward its own usual. `nights` is how many that is. A night is local noon to noon
  (the night's date is the evening's); the day is today so far, and an hour that has not
  happened yet has `latest: null` (so does the hour in progress for sums, which would read low).
- Robust sd = (high - low) / 1.349, never below 2% of the median, nor below a small absolute
  amount per signal (1 bpm, 1 ms, 0.3 breaths/min, 0.5 % or degree, 50 steps, 1 daylight
  minute), so a median of 0 cannot divide by 0. `z` is rounded to 2 decimals; `flag` is
  `"high"` / `"low"` when `|z| >= 2` and `n >= 7`, else `null`.
- `summary` names each direction's runs in span order, a run ending at the end of its last hour:
  "Higher than your usual from 23:00 to 03:00 and from 05:00 to 06:00. Lower than your usual
  from 08:00 to 09:00." `tone`: `usual` when nothing is flagged; with a favourable direction
  (`good_direction`), `good` when every flag is on the favourable side, else `attention`; `info`
  for signals with no favourable direction.
- Readings outside a plausible range (heart rate 25 to 230, HRV 3 to 250, breathing 4 to 40,
  blood oxygen 50 to 100, ...) are ignored.

## 11. `GET /datacenter/deviations?days=14|30|60`

The deviation grid: one row per measure, one cell per night, showing how far that night was from
your own usual. `days` other than 14, 30 or 60 is `400` (default 30). Built in
`sleepctl/learning/deviations.py`; login-gated, read-only, a row that fails is left out.

```jsonc
{"days": 30, "generated": "2026-12-17T07:42",
 "dates": ["2026-11-18", "...", "2026-12-16"],        // oldest first; the last is the latest night
 "rows": [{"key": "resp_rate_night", "title": "Breathing rate", "kind": "biomarker|night",
           "good_direction": "lower|higher|none",
           "cells": [{"date": "2026-11-18", "value": 14.1, "z": 0.4,
                      "tone": "usual|attention|good|none"}],   // none: no value that night
           "unusual": 3}],                                     // cells with |z| >= 2
 "worst_dates": ["2026-12-09"]}                                // most unusual cells, at most 3
```

- Rows: every biomarker with a usual range (7 or more values of the same source in the last 90
  days), then the night measures `asleep`, `deep`, `rem`, `awake`, `onset`, `hr_dip` (from the
  night summaries; `hr_dip` as `morning.hr_dip_pct` defines it, worked out from one read of
  Apple heart rate). Sorted by `unusual`, most first, then catalogue order.
- `z` = (value - median) / robust sd over the last 90 nights up to the latest one (the biomarker's
  own spread floor; night measures: never below 3% of the median or a small floor). `tone`:
  `|z| < 2` usual; otherwise `good` on the favourable side, else `attention` (no favourable
  direction: `attention`).
- On a box with nothing recorded: `rows: []`, `worst_dates: []`.

## 12. `GET /datacenter/nights-stacked?days=7|14|30`

Recent nights as bars on one clock (`sleepctl/learning/stacked_nights.py`). Every number is
minutes from 18:00 local, 0 to 1080 (12:00 the next day). `days` other than 7, 14 or 30 is `400`
(default 14). Newest night first; a night with no minute-by-minute record is left out.

```jsonc
{"days": 14, "clock_start": "18:00",
 "nights": [{"date": "2026-12-16", "source": "apple|ours|eightsleep|consensus",   // the biggest share
             "in_bed": [300, 780], "asleep": [312, 775],                           // asleep: null when unknown
             "segments": [[312, 340, "light"], [340, 400, "deep"]],               // merged runs, at most 150
             "awakenings": [480, 530]}],       // start of each awake run of 3 min or more inside sleep
 "usual": {"bedtime": 302, "wake": 778, "spread_bed_min": 24, "spread_wake_min": 18},   // medians and robust spreads; nulls under 3 nights
 "summary": "Bedtime varied by about 25 min; you woke around 03:00 on 4 of 14 nights."}
```

Stages come from `night_detail.build` (the same sources, in the same order, as last night).
When a night has more than 150 runs, the shortest are absorbed by the run before. The summary
rounds the spread to 5 minutes and names the clock hour you woke in on the most nights when that
is 2 nights or more; under 3 nights it says there are not enough nights yet.

## 13. `GET /datacenter/weeks`

This week (the 7 nights up to the latest) against the four weeks before it
(`sleepctl/learning/weeks.py`).

```jsonc
{"week": {"from": "2026-12-10", "to": "2026-12-16"},
 "measures": [{"key": "asleep", "title": "Time asleep", "unit": "min", "good_direction": "higher",
               "this_week": 431.0, "n": 6,
               "before": {"mean": 418.0, "low": 402.0, "high": 433.0, "weeks": 4},   // or null
               "change": 13.0, "tone": "good|attention|usual",
               "text": "13 min more than your last four weeks."}]}
```

Measures (left out when this week has no data): `asleep`, `deep`, `rem`, `awake`, `efficiency`,
`onset`, `resting_hr` (the biomarker series), `hrv`, `resp`, `bedtime` and `wake` (minutes from
18:00), `steps`, `daylight`. `before` is the mean, lowest and highest of the weekly means and
needs at least 2 earlier weeks with data (else `null`, `change` `null`, tone `usual`). `tone` is
`usual` inside `[low, high]`, else `good` / `attention` by `good_direction` (none: `attention`).
A change that rounds to nothing reads "About the same as your last four weeks."; bedtime and
wake time read "18 min later / earlier than ...".

## Additive fields (2026-12-17)

- `GET /datacenter/trends` gains `"events": [{"date", "kind", "label"}]` for the last 90 days,
  oldest first, at most one per kind per date. Kinds produced: `alcohol` ("2 drinks" from logged
  drinks, else "Alcohol" from the check-in), `late_meal`, `caffeine_late`, `workout` (10 min or
  more), `illness`, `travel`. `note` is reserved: no free-text source exists on the box.
- Each `findings[]` of `GET /datacenter/drivers` gains `"nights": [{"date", "with", "value"}]`:
  the per-night outcome values the finding was computed from (`with` = the factor was present),
  newest first, at most 120.

## Stored replies (2026-12-25)

The reads the app makes on opening Home, Watch and Data are answered from a stored copy once one
takes more than 0.12 s to compute (`app/stored_reads.py`, `app/ready_reply.py`); a stored copy
carries `computed_at`.

- **Now** reads (`/watch/today`, `/insights/*`, `/day/*`, `/datacenter/today`, the night
  timeline): rebuilt on the request when the owner did something (any write from the app, what the
  phone logged to Health, what the bed is doing), otherwise served stored and refreshed behind.
- **History** reads (records, deviations, nights compared, rhythms, weeks, the reports): served
  stored, rebuilt when a night or a check-in lands, or hourly. A check-in shows there on the read
  after next.
- Rebuilds, the drivers analysis and the model refit run in one low-priority child process
  (`app/read_worker.py`) that ends with the API, so they never hold its interpreter lock.
  `SLEEPCTL_READ_WORKER=0` puts them back on threads; `SLEEPCTL_LIVE_UNDER_S` moves the 0.12 s.
- Stored reads take no turn in the read queue (`app/read_queue.py`).

## Health snapshot

`data_center` in `latest.json` (public): `{"nights": {"ours", "apple_reference",
"eightsleep", "eight_intervals"}, "eight_backfill": {phase, windows, nights_kept,
segments_added, interval_pages, intervals_kept, errors, finished}, "drivers": {computed,
nights, comparisons, findings}}`. Counts only: no values, dates of physiology or directions.

## What the iPhone reads (2026-12-16)

The app's Data tab (`ios/Shared/DataCenterModels.swift`) reads lists; the engine keeps keyed
tables. Each reply carries both:

| Endpoint | The app's list | The engine's table |
|---|---|---|
| `/datacenter/trends` | `metrics: [{key, name, unit, series, baseline, trend{slope_per_week, p, direction}, latest, n, better}]` | `metrics_by_key` |
| `/datacenter/drivers` | `findings[]` (+ `n`, `strength`), `waiting: [{factor, outcome, n, needed}]` | `matrix`, `not_enough` |
| `/datacenter/records` | `baselines: [{key, name, unit, median, low, high, n, better}]`, `best` / `worst: [{date, why}]`, `streaks: [...]` | `baselines_by_key`, `best_nights`, `worst_nights`, `streaks_by_key` |
| `/datacenter/summary` (new, section 9) | read as documented: `verdict`, `notable[]`, `in_range`, `waiting[]`, `sources`, `sections` | none |
| `/datacenter/profiles?days=` (new, section 10) | read as documented: `profiles[].bins[]` | none |
| `/datacenter/deviations`, `/nights-stacked`, `/weeks` (new, sections 11 to 13) | read as documented | none |
| `/datacenter/last-night` | gains `verdict {text, tone}` and `unusual [tile key]` (section 1) | none |

`/datacenter/night-timeline` and `/datacenter/system` (sections 7 and 8) are read as documented
there (`ios/Shared/NightTimeline.swift`, `ios/Shared/SystemModels.swift`).

Trends takes `days` = 7, 30, 90 or 365. Biomarker series join Trends as `bio_<key>` through
`sleepctl.biomarkers.trend_series`. `ios/Tests/BoxDataFlowTests.swift` decodes every one of
these against the running API in CI, so a shape change on either side fails there.
