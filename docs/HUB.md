# The hub: automatic inputs, one daily brief, actions with verdicts (2026-12-18)

Goal: the app as the one place for wellness, with actionable insights that arrive by
themselves. Nothing here is a diagnosis; all of it is private (login-gated; the public health
snapshot carries counts only). It builds on the insight spine (`docs/INSIGHT_SPINE.md`), the
drivers analysis (`sleepctl/learning/drivers.py`), the wellness nudges
(`services.due_nudges`, `docs/WELLNESS.md`) and the weekly review
(`sleepctl/learning/weekly_review.py`). No controller file changes: the bed is still steered
by Autopilot alone.

Seven parts:

| # | Part | Where |
|---|---|---|
| 1 | Automatic inputs: passive factors, routines, nightly warm-up | `sleepctl/learning/passive_factors.py`, `sleepctl/learning/routines.py`, `dashboard/api/app/routines_api.py`, `dashboard/api/app/hub_jobs.py` |
| 2 | One daily brief | `sleepctl/hub/brief.py`, `dashboard/api/app/hub_api.py` |
| 3 | Every insight ends in one tap and a verdict | `sleepctl/hub/actions.py` |
| 4 | Daytime outcomes | `drivers.OUTCOMES` |
| 5 | Right-moment nudges, at most 2 a day | `services.due_nudges` (new kinds) |
| 6 | Visible trust: freshness, confidence, honest offline reasons | brief JSON + iOS |
| 7 | A weekly review that proposes one change | `weekly_review.build` + the actions endpoint |

## 1. Automatic inputs

**Passive factors** (no logging; added to `drivers.FACTORS`, derived in `drivers.frame`):

| key | kind | from |
|---|---|---|
| `late_exertion` | binary | `physical_effort` >= 6 (vigorous) or `apple_exercise_time`, 10+ min after 19:00 local |
| `steps` | dose | the day's step total (`step_count`) |
| `busy_day` | dose | minutes of calendar events that day, noted by `hub_jobs.tick` from the live calendar feed (ledger `hub_busy_days`; days before it ran stay unknown) |
| `away` | binary | the night was spent away from home: presence noted 22:00-04:00 by `hub_jobs.tick` (ledger `hub_away_nights`) |

A factor with no source data for a day is `None` (unknown), never 0.

**Routines**: a declared habit ("coffee 95 mg at 08:00 on weekdays") counts by itself each
day it applies, unless a real log of the same kind arrives within 3 h of its time (the real log
wins; the routine row is removed). Routine rows are written to `apple_health` with
`extra = {"source": "routine", "routine_id": ...}`, so every existing reader (disruptors,
drivers, caffeine curve) counts them with no further change. Kinds: `caffeine` (mg, metric
`dietary_caffeine`), `alcohol` (drinks, `alcoholic_beverages`, as the box stores it).

```
GET  /routines                    -> {"routines": [Routine], "kinds": ["caffeine", "alcohol"]}
PUT  /routines                    body {"routines": [Routine]} (the whole list) -> same as GET
Routine = {"id": "r1", "kind": "caffeine", "label": "Coffee", "amount": 95.0,
           "time": "08:00", "days": [0,1,2,3,4] (0 = Monday), "on": true}
```

**Nightly warm-up** (`hub_jobs.tick(repo, now)`, called each minute from the API's background
loop): materialises today's due routine rows; between 05:00 and 12:00, once the night has
closed, computes `drivers.analyse`, the feed and the brief once, so findings are ready before
the app asks. Cheap when nothing is due.

## 2. The daily brief

```
GET /brief  ->
{
  "generated": "2026-12-18T07:02:00",          local ISO
  "phase": "morning" | "day" | "evening",      morning 04-11, day 11-18, evening 18-04
  "headline": "A good night: 7 h 40 m, more deep sleep than usual",
  "night": {"date": "2026-12-17", "score": 78, "usual": 71, "sleep_min": 460,
            "coverage": 0.9} | null,
  "cause": Cause | null,          the most likely reason last night went as it did
  "today": [Cause],               evening: what today did to tonight (0-3)
  "tonight": "The bed starts pre-cooling at 22:15." | null,
  "action": Action | null,        the one thing to do
  "counted": [{"kind": "caffeine", "text": "Coffee at 08:00 (your routine)", "source": "routine"}],
  "verdicts": [Verdict],          results of things you tried (newest first, 0-2)
  "freshness": {"data_as_of": "2026-12-18T06:58:00" | null,
                "health_as_of": "2026-12-18T06:40:00" | null,
                "stale": false, "note": null | "Apple Health hasn't synced since 22:10."}
}
Cause = {"text": "...", "factor": "caffeine" | null,
         "status": "confirmed" | "likely" | "unknown", "n": 23}
```

`status`: confirmed = the evidence gate confirmed it; likely = a drivers finding or a large
deviation with no gate verdict yet; unknown = pattern noticed, too little data. The text says
which ("Confirmed in 23 nights", "Likely", "Too early to tell").

## 3. Actions and verdicts

```
Action = {"id": "caffeine-cutoff-14", "type": "experiment" | "reminder" | "log" | "open",
          "label": "Try a 2 pm caffeine cutoff for 2 weeks",
          "detail": "Late caffeine is linked to 18 min less deep sleep for you.",
          "params": {...}}                       type-specific, opaque to the app
POST /brief/actions/{id}/accept   -> {"ok": true, "tracked": Tracked}
POST /brief/actions/{id}/decline  body {"days": 14?} -> {"ok": true}
GET  /brief/actions               -> {"tracked": [Tracked]}
Tracked = {"id", "label", "type", "accepted": ISO, "check_on": "YYYY-MM-DD",
           "status": "running" | "done" | "stopped", "verdict": Verdict | null}
Verdict = {"id", "label", "result": "helped" | "no_change" | "worse" | "too_early",
           "text": "Deep sleep +14 min on average over 12 nights (not a controlled test).",
           "nights": 12}
```

What accepting does, by type:
- `experiment`: starts the template through the existing experiments code (its own A/B
  verdict is the verdict).
- `reminder`: turns on a timed nudge (part 5) by writing settings_kv `hub_reminders`
  (`{"caffeine_cutoff": "14:00" | null, "wind_down": "22:15" | null}`); verdict after 14
  nights: the linked outcome before vs after, labelled "not a controlled test".
- `log`: opens a quick log (the app handles it; accept just records).
- `open`: the app opens a screen (`params.target`, as the feed's `open` actions).

Declined actions are not offered again for `days` (default 14). A finished verdict also enters
the feed as a finding ("You tried ...: ...") and the evidence gate as a result
(`insight.loop`), where it applies.

## 4. Daytime outcomes

`drivers.OUTCOMES` gains: `next_rested` (the morning check-in, 1-5, higher better),
`next_rhr` (the next day's resting heart rate, lower better), `next_active_min`
(the next day's exercise minutes, higher better). `next_mood` and `readiness` were there.

## 5. Right-moment nudges

New `due_nudges` kinds, each with its own switch in `/nudges/config` (default on) and the
same once-per-window bookkeeping:
- `caffeine_cutoff`: 15 min before the cutoff time (from `hub_reminders`, or, when late
  caffeine is a confirmed/likely driver, 14:00), only on days with caffeine logged or a
  caffeine routine. "Last coffee by 14:00 today: late caffeine costs you ~18 min of deep sleep."
- `wind_down`: 60 min before the usual sleep onset (or `hub_reminders.wind_down`): "Wind
  down: dim the lights. The bed starts pre-cooling at 22:15." Never during a night session.
- `easy_day`: the morning after a night well below usual (readiness "Easy day"), from 07:30:
  "Short night: keep caffeine before 14:00 and skip a late hard workout."

At most 2 pushes a day from all wellness kinds together (`air`, `daylight`, `weekly`, and the
three above), ranked: `easy_day`, `caffeine_cutoff`, `wind_down`, `daylight`, `air`, `weekly`.
Bed alerts and alarms are not counted and never held back.

## 6. Trust

- The brief carries `freshness` and every cause its `status`; the app shows "Updated 3 min ago"
  and "Confirmed / Likely / Too early to tell".
- The app's "can't reach" says why: away from home with no remote address ("Open the app once
  on home Wi-Fi, or add the remote address in Settings"), home network not answering, or the
  remote address not answering.

## 7. Weekly review

`GET /review/weekly` gains:
```
"learned":  [{"text": "Late caffeine: confirmed (23 nights)", "factor": "caffeine",
              "status": "confirmed" | "refuted"}],
"bed_changed": ["Autopilot moved the first half of the night 0.5°F cooler"],
"unknowns": [{"factor": "late_exertion", "label": "Evening workout",
              "needs": "4 more nights with one"}],
"proposal": Action | null        accepted / declined with the /brief/actions endpoints
```

## Tests

Engine: `tests/test_passive_factors.py`, `tests/test_routines.py`, `tests/test_hub_brief.py`,
`tests/test_hub_actions.py`. API: `dashboard/api/tests/test_routines_api.py`,
`dashboard/api/tests/test_hub_api.py`, `dashboard/api/tests/test_hub_nudges.py`. App: decoding
and wording tests in `ios/Tests/HubTests.swift`; every new read in `ios/ContractCheck/main.swift`.

## Ready replies: the Data tab and the brief never wait for the analysis (2026-12-23)

Measured on a night: `/datacenter/summary` 39 s (the drivers analysis 21 s, `last_night` 9 s,
`trends` 6 s), `/brief` 47 s, `/status` 16 s (9.3 s queued). Causes and what changed:

* `drivers.analyse` keyed its cache on every raw sample, Health row and event, so the bed's
  ticks made it stale on every read; nothing stopped five callers computing it at once.
  Now: the cache follows the finished-night tables (`night_reference`, `nightly_summaries`,
  `eight_nights`, `wake_review`, check-ins) and the day; late Health rows are picked up by a
  background recompute at most every 45 min. Callers that ask at once share one computation
  (single flight). The result is stored in `settings_kv` (`drivers_analysis_v1`, with
  `computed_at`), so a restarted API serves it at once. `analyse(..., block=)`: inside an HTTP
  read (`drivers.READER`, set by the read middleware) it answers from what is stored and
  refreshes behind it; with nothing ever stored it waits at most 2.5 s, then answers
  `drivers.collecting()`. `use_cache=False` is unchanged (compute now, store nothing).
* `app/ready_reply.py` + `app/data_replies.py`: the same for `/datacenter/summary`,
  `/datacenter/last-night` (no `date`), `/datacenter/trends?days=30|90` and `/brief`: the stored
  JSON (`ready_reply:<name>:` in `settings_kv`) is returned at once; when what it is made from
  changed, the day rolled over or it is old, one background thread rebuilds it (one heavy job
  at a time, `learning/heavy.HEAVY`). Summary / last night / trends carry an additive
  `computed_at`; the brief keeps its shape (`generated` is its age). The brief is rebuilt on the
  request when something the owner did changed (actions, routines, reminders, check-ins,
  events, the phase or the day) and after accept / decline; a night rollover forces a rebuild.
  `hub_jobs.tick` keeps them ready each minute (5 min apart by day, 15 min while a night runs).
* `read_queue.py`: `/status`, `/health`, `/checkin/status`, `/watch/today`, `/tonight*` have
  their own lane and never wait behind the Data tab's reads.
* `night_metrics.shared()`: inside it the night table, a Health metric's days and the drivers'
  frame are read once, not two or three times (brief, last night, trends, summary).
* The app keeps the last good replies on disk (`ios/Shared/DataCache.swift`).
