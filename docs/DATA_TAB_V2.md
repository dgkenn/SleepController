# Data tab v2 (spec, 2026-12-17)

The owner opened the Data tab and saw "Not available yet" on every row, with no reason, while
Apple Health data was arriving fine. v2 makes the tab open on an answer, explain every empty
state, and show rhythms graphically. Everything below is the contract between the box and the
app; build to it exactly. Conventions are those of `docs/DATA_CENTER.md`.

## What changes for the owner

1. **Summary** is the first section and the default: last night in one sentence, the few things
   outside the usual range, "everything else is in your usual range", and what is still waiting
   (with the reason and when it will arrive).
2. **Empty states say why and when.** No bare "Not available yet" / "Collecting data".
3. **Biomarkers in three buckets:** outside your range (full rows), in your range (compact),
   still waiting (folded, each with its reason).
4. **Sections:** Summary · Last night · Rhythms · Trends · Biomarkers · What moves you.
   The old *Today* section is removed (the Today tab has it). *Records* moves to the bottom of
   Trends.
5. **Last night leads with a verdict sentence**; tiles show what differs from usual, with
   "Show all".
6. **A freshness line** under each section: "Updated 07:42 · Watch + bed".
7. **Rhythms** (new): for each signal, your usual level by hour of the day or night (median and
   the middle half) with last night's / today's line on top, and the hours that deviate marked.

## A. `GET /datacenter/summary`  (new)

One request for the Summary section, the freshness lines and every empty state. Never 404s once
deployed; every part is best-effort (a part that fails is `null`, never a 500).

```jsonc
{
  "generated": "2026-12-17T07:42",              // local, to the minute
  "night": "2026-12-16",                        // the night the summary is about, or null
  "verdict": {                                  // null when no night is recorded
    "text": "7 h 12 min asleep, a little more than your usual. Awake twice, once when the bed ran cold.",
    "tone": "good|usual|poor|unknown"           // against the owner's own usual, never a score
  },
  "notable": [                                  // at most 5, most unusual first; [] is normal
    {"kind": "biomarker|trend|night|driver",
     "key": "resp_rate_night",                  // biomarker key, trend metric key, night field, or factor
     "title": "Breathing rate",
     "text": "16.9 /min last night; your usual is 13.6 to 14.4.",
     "tone": "attention|good|info",             // attention: the less favourable side; good: the favourable side
     "open": "biomarker|trend|night|drivers"}   // which detail the app opens
  ],
  "in_range": {"count": 20, "of": 23},          // biomarkers with a usual range that sit inside it; null when none
  "waiting": [                                  // what has no value yet, grouped by cause; [] when nothing waits
    {"what": "12 biomarkers",
     "keys": ["vo2max", "six_minute_walk"],     // biomarker keys or section names; may be []
     "why": "They need 7 nights with the Watch; you have 3.",
     "when": "In about 4 nights."}              // null when unknown
  ],
  "sources": {                                  // freshness, for the line under each section
    "health":     {"last_received": "2026-12-17T02:42", "points_24h": 14012, "ok": true},
    "bed":        {"last_sample": "2026-12-17T07:40", "ok": true},
    "watch":      {"last_seen": "2026-12-17T07:10", "ok": true},
    "biomarkers": {"last_run": "2026-12-17T07:15", "state": "ready|running|pending|failed",
                   "error": null,               // an error TYPE only, e.g. "store: OperationalError"
                   "with_data": 23, "of": 35},
    "drivers":    {"state": "ready|pending", "nights": 41, "needed": 14}
  },
  "sections": {                                 // one entry per app section
    "lastNight":  {"state": "ready|pending|failed", "why": null, "when": null,
                   "updated": "2026-12-17T07:40", "from": "Watch + bed"},
    "rhythms":    {"state": "...", "why": "...", "when": "...", "updated": "...", "from": "..."},
    "trends":     {...}, "biomarkers": {...}, "drivers": {...}
  }
}
```

Rules:
- `state: pending` always carries a `why` in plain words that names the real cause, and a `when`
  where one can be said honestly ("After tomorrow morning's close-out.", "In about 4 nights.").
  Biomarkers that have never run but Health data is arriving: why = "Apple Health data is
  arriving (last at 21:42). Biomarkers are worked out each morning and when you open this tab.",
  when = "Within a few minutes." and the endpoint starts the background run
  (`engine.refresh_in_background`) exactly as `GET /biomarkers` does.
- `state: failed` carries the error type in `why` ("The biomarker job stopped: store:
  OperationalError. It retries by itself.").
- `verdict.text`: built from the night's own numbers against the owner's baselines
  (`sleepctl.learning.records` / biomarker baselines). At most two sentences. No score.
- Plain words, no jargon, no em dashes. Times as "HH:MM". Durations as "7 h 12 min".
- Counts and words only in the public health snapshot; this endpoint is login-gated like the
  rest of `/datacenter/*`.

`GET /datacenter/last-night` gains two fields (additive): `"verdict": {"text", "tone"}` (the same
object) and `"unusual": ["deep", "awake", "hr_dip", ...]`, the tile keys whose value is outside
the owner's usual range (tile keys: `asleep`, `deep`, `rem`, `light`, `awake`, `in_bed`,
`onset`, `hr_nadir`, `hr_dip`, `hrv`, `resp`, `spo2_min`, `bed_temp`, `room_temp`, `in_band`).

## B. `GET /datacenter/profiles?days=30`  (new: Rhythms)

`days` = 14, 30 or 90 (else 400). The owner's usual level per clock hour, and the latest night or
day on top.

```jsonc
{
  "days": 30, "generated": "2026-12-17T07:42",
  "night": "2026-12-16",                       // the night the "latest" night values come from
  "day": "2026-12-17",                         // the local date the "latest" day values come from
  "profiles": [
    {"key": "heart_rate", "title": "Heart rate", "unit": "bpm",
     "span": "night",                          // "night": hours 20..23,0..11 in that order; "day": hours 0..23
     "good_direction": "lower|higher|none",
     "source": "apple|ours|eightsleep|health",
     "nights": 27,                             // nights or days the usual rests on
     "bins": [                                 // one per hour of the span, in span order
       {"hour": 23, "median": 58.1, "low": 55.0, "high": 61.2, "n": 27,   // low/high: 25th/75th pct
        "latest": 63.4,                        // null when the latest night/day has nothing that hour
        "z": 2.4,                              // (latest - median) / robust sd; null without latest or n < 7
        "flag": "high|low|null"}               // |z| >= 2 and n >= 7
     ],
     "summary": "Higher than your usual from 23:00 to 02:00.",   // null when nothing is flagged
     "tone": "attention|good|info|usual"}      // from flag direction and good_direction
  ]
}
```

Signals, in this order (a signal with no data at all is left out):

| key | span | source |
|---|---|---|
| `heart_rate` | night | Apple heart rate, else the bed's (`raw_samples.heart_rate`) |
| `hrv` | night | the bed's `raw_samples.hrv`, else Apple `heart_rate_variability` |
| `respiratory_rate` | night | Apple, else the bed's |
| `spo2` | night | Apple `blood_oxygen_saturation` |
| `bed_temp_f` | night | `raw_samples.bed_temp_f` |
| `room_temp_f` | night | `raw_samples.room_temp_f` |
| `heart_rate_day` | day | Apple heart rate (title "Heart rate through the day") |
| `steps` | day | `steps_hourly` |
| `daylight` | day | `time_in_daylight` (minutes per hour) |

- An hour's value for one night = the mean of that night's readings in that clock hour (steps and
  daylight: the sum). The usual = median and quartiles of those per-night values over the last
  `days`, EXCLUDING the latest night/day itself.
- Robust sd = (high - low) / 1.349, floored at 2% of the median (and at 0.5 for temperatures).
- Night span uses the night window noon-to-noon of `night`; day span uses local date `day`
  (today so far; hours that have not happened yet have `latest: null`).
- Must answer in under 2 s on 90 days of data: one query per signal, binned in Python.

## C. The app

`ios/Shared` (Foundation only; it builds and its tests run on Linux:
`ios/scripts/linux_unit_tests.sh`, `ios/scripts/contract_check.sh`):

- `DataSummaryModels.swift`: `DataSummary` and its parts (all fields optional, `Codable`,
  `Sendable`, `Equatable`), `APIClient.dataSummary()`.
- `ProfileModels.swift`: `ProfilesReport`, `SignalProfile`, `ProfileBin`,
  `APIClient.profiles(days:)`, and `ProfileLayout`: the chart's geometry worked out off the main
  actor (y range padded 8%, band polygons split at gaps, median and latest polylines split at
  nulls, flagged points, x labels every 3 hours as "23", "02"), plus `spoken` for VoiceOver.
- `BiomarkerBuckets.swift`: `BiomarkerBuckets.split(_ markers: [Biomarker]) ->
  (outside: [Biomarker], inRange: [Biomarker], waiting: [Biomarker])`; outside sorted by how far
  out, less favourable side first; waiting sorted by name; and `waitingReason(_:)`.
- `DataFreshness.swift`: `DataFreshness.line(updated:from:now:) -> String?`
  ("Updated 07:42 · Watch + bed"; "Updated yesterday 22:10 · ..." when older; nil without data).
- Unit tests for each in `ios/Tests/` (XCTest only, run on Linux), and the two new reads added to
  `ios/ContractCheck/main.swift`.

`ios/App` (SwiftUI; only compiles on the Mac in CI, so keep views thin and follow the patterns
already in `ios/App/Views/Data*.swift`; rules in `ios/CLAUDE.md`):

- `DataSection`: `summary, lastNight, rhythms, trends, biomarkers, drivers` (raw values are the
  identifiers `data.tab.<raw>` / `data.section.<raw>`). Default `.summary`.
- `DataSummarySection.swift`, `DataRhythmsSection.swift` (new), Records content shown at the
  bottom of Trends, the Today section file deleted, biomarkers in buckets, the last-night
  verdict and "Show all" tiles, `DCFreshnessLine` under each section, `DCWaitingCard(why:when:)`
  replacing the bare collecting text wherever the summary has a reason.
- **Every chart is drawn with a SwiftUI `Canvas`, never Swift Charts** (no `import Charts`). The
  first draw of a Swift Charts type stalled the main thread 2.3 s on the Data tab (glitch lane,
  2026-12-17), so the night lanes, hypnogram and band chart were moved to `Canvas` with
  `ios/App/Views/LaneCanvas.swift` (`LaneDraw.grid/lines/band/stages/point/yPos`,
  `LaneHourLabels`) over unit coordinates from `ios/Shared/LanePlot.swift`. New chart geometry is
  worked out in `ios/Shared` (unit-tested on Linux) and the view only scales it to the canvas.
- Rhythms chart: a `Canvas`: the usual band as a filled area, the median as a thin line, the
  latest as a bold line, flagged hours as dots in the tone colour; hour labels under it. No drag
  or long-press gestures on it (they swallow the page's scrolling). A row
  of chips picks the signal; the summary sentence sits under the chart.
- Identifiers the UI tests use: `data.summary.verdict`, `data.summary.notable.<n>`,
  `data.summary.waiting`, `data.rhythm.<key>` (signal chips), `data.rhythms.days.<d>`,
  `data.rhythm.chart`, `data.biomarkers.waiting` (the folded group), `data.lastNight.showAll`,
  `data.freshness`, `error.banner`, `data.collecting` (kept: the waiting card).

## File ownership (agents: edit only your files; ask the lead for anything else)

| Agent | Owns |
|---|---|
| box | `dashboard/api/app/datacenter.py`, new `sleepctl/learning/data_summary.py`, new `sleepctl/learning/profiles.py`, `sleepctl/learning/night_detail.py` (verdict/unusual only), new tests `dashboard/api/tests/test_datacenter_summary.py`, `dashboard/api/tests/test_datacenter_profiles.py`, `tests/test_profiles.py`, `tests/test_data_summary.py`, `docs/DATA_CENTER.md` |
| shared | new `ios/Shared/DataSummaryModels.swift`, `ios/Shared/ProfileModels.swift`, `ios/Shared/BiomarkerBuckets.swift`, `ios/Shared/DataFreshness.swift`, new tests under `ios/Tests/`, `ios/ContractCheck/main.swift` |
| views | `ios/App/DataCenterStore.swift`, `ios/App/Views/Data*.swift`, `ios/UITests/Catalog.swift`, `ios/UITests/PhoneTests.swift` (Data tab tests only), `ios/CLAUDE.md` (file map lines) |

## D. More pictures (added 2026-12-17: "build all")

All login-gated, best-effort per part, plain words, injectable `now`, no 500 on an empty box,
under 2 s on 90 days. Conventions as above.

### D1. Deviation grid: `GET /datacenter/deviations?days=30`  (`days` 14, 30 or 60; else 400)

One row per measure, one cell per night: how far that night was from the owner's usual.

```jsonc
{"days": 30, "generated": "...", "dates": ["2026-11-18", ..., "2026-12-16"],   // oldest first
 "rows": [
   {"key": "resp_rate_night", "title": "Breathing rate", "kind": "biomarker|night",
    "good_direction": "lower|higher|none",
    "cells": [{"date": "2026-11-18", "value": 14.1, "z": 0.4,
               "tone": "usual|attention|good|none"}],   // none: no value that night; same order as dates
    "unusual": 3}                                       // cells with |z| >= 2
 ],
 "worst_dates": ["2026-12-09"]}                         // dates with the most |z| >= 2 cells (<= 3)
```
Rows: every biomarker with a usual range (z = (value - median) / robust sd as in section B),
then the night measures asleep, deep, rem, awake, onset, hr_dip from the night summaries.
`tone`: |z| < 2 usual; else good if on the favourable side (good_direction), else attention;
good_direction none -> attention. Rows sorted by `unusual` descending, then catalogue order.

### D2. Nights stacked: `GET /datacenter/nights-stacked?days=14`  (`days` 7, 14 or 30)

```jsonc
{"days": 14, "clock_start": "18:00",                 // x axis: minutes from 18:00 local, 0..1080 (to 12:00)
 "nights": [                                         // newest first
   {"date": "2026-12-16", "source": "apple|ours|eightsleep|consensus",
    "in_bed": [300, 780], "asleep": [312, 775],      // minutes from clock_start; null when unknown
    "segments": [[312, 340, "light"], [340, 400, "deep"]],   // [from_min, to_min, stage], merged runs
    "awakenings": [480, 530]}                        // minutes of awake runs >= 3 min inside sleep
 ],
 "usual": {"bedtime": 302, "wake": 778, "spread_bed_min": 24, "spread_wake_min": 18},
 "summary": "Bedtime varied by about 25 min; you woke around 03:00 on 4 of 14 nights."}
```
Stages from the same sources and order as `/datacenter/last-night`. Segments merged so a night
has at most ~150 of them.

### D3. Event marks on trends: additive field on `GET /datacenter/trends`

`"events": [{"date": "2026-12-09", "kind": "alcohol|late_meal|caffeine_late|workout|illness|travel|note",
"label": "2 drinks"}]` for the window, oldest first, at most one per kind per date. From the
check-in context, logged drinks / meals / caffeine, Apple workouts, the illness watch, travel /
shift plans. Missing sources are simply absent.

### D4. Factor against outcome: additive field on each `findings[]` of `GET /datacenter/drivers`

`"nights": [{"date": "...", "with": true, "value": 92.0}]`: the per-night outcome values the
finding was computed from, `with` = the factor present. At most 120 per finding, newest first.

### D5. This week against your last four: `GET /datacenter/weeks`

```jsonc
{"week": {"from": "2026-12-10", "to": "2026-12-16"},
 "measures": [
   {"key": "asleep", "title": "Time asleep", "unit": "min", "good_direction": "higher",
    "this_week": 431.0, "n": 6,
    "before": {"mean": 418.0, "low": 402.0, "high": 433.0, "weeks": 4},   // the 4 weeks before: mean of weekly means, min and max weekly mean
    "change": 13.0, "tone": "good|attention|usual",                       // usual when inside [low, high]
    "text": "13 min more than your last four weeks."}
 ]}
```
Measures: asleep, deep, rem, awake, efficiency, onset, resting HR, HRV, breathing rate,
bedtime (minutes from 18:00), wake time, steps, daylight. A measure with no data this week is
left out.

### D-app

Shared (`ios/Shared`, the shared agent): new `DeviationModels.swift` (report, rows, cells,
`DeviationLayout`: cell colours as tone enum, row/col counts, the dates to label), new
`StackedNightsModels.swift` (report, `StackedNightLayout`: per night rectangles in minutes,
x labels "20", "00", "04", "08", the usual bedtime/wake lines), new `WeekCompareModels.swift`
(report, the strip geometry: before range and this week's dot, normalised 0..1), the `events`
field added to the trends model and the `nights` field to the driver finding model (in
`DataCenterModels.swift`: those two additive fields only), APIClient reads, tests, and the
contract check reads.

Views (the views agent): Trends shows the event marks as small symbols under each chart (no
gestures); a "Patterns" area at the top of Trends with the deviation grid (rows tappable to the
measure's detail), the stacked nights, and the week strip; each "What moves you" finding opens a
dot plot (with vs without, each night a dot, the two medians as lines). Identifiers:
`data.patterns.grid`, `data.patterns.grid.row.<key>`, `data.patterns.nights`,
`data.patterns.weeks`, `data.driver.<n>` (opens the dot plot), `screen.driverDots`.

File ownership additions: box also owns `sleepctl/learning/drivers.py` (the additive `nights`
field only), new `sleepctl/learning/deviations.py`, `sleepctl/learning/stacked_nights.py`,
`sleepctl/learning/weeks.py`, `sleepctl/learning/trends.py` (the additive `events` only) and
their tests; shared also owns the two additive fields in `ios/Shared/DataCenterModels.swift`.
