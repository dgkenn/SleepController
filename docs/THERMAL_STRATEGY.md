# Thermal strategy: each temperature signal does the job it is suited to

**Status: shipped 2026-12-16.** Code: `sleepctl/learning/thermal_strategy.py` (the terms),
`sleepctl/controller/surface_loop.py` (the bed-surface loop for Auto's steering, shadow only),
`sleepctl/controller/steady_hold.py` (the bed-surface loop around YOUR level, live), the
daemon's `_apply_thermal_strategy` / `_strategy_actuate` / `_surface_shadow_tick` /
`_steady_hold_tick` (`dashboard/daemon/live_daemon.py`). Tests: `tests/test_thermal_strategy.py`,
`tests/test_steady_hold.py`, `dashboard/api/tests/test_thermal_strategy_daemon.py`,
`dashboard/api/tests/test_steady_hold_daemon.py`, `dashboard/api/tests/test_thermal_strategy_api.py`.

**Live vs shadow, in one line:** the strategy's warm terms are live (Auto); the surface loop is
LIVE when the bed holds a level you chose (Manual, or your change held in Auto: section 4b) and
SHADOW for Auto's own steering (section 4).

The sleeper is cold-sensitive (comfort band about 80-85 F, chooses about 82 F). Three
temperature signals are available, and each is physically good at a different job:

| Signal | Where it comes from | Lag | Its job |
|---|---|---|---|
| Wrist (skin) temperature | Apple `apple_sleeping_wrist_temperature`, one value a night | arrives next morning | night-to-night: tonight's starting offset; fever detection |
| Room temperature | HomeKit `room_climate` (live), Hue sensor, else Pod `tempRoomC` | Pod: 35-70 min | feed-forward: the room's level (existing `room_comfort`) and its **trend** |
| Bed surface temperature | Pod trends `tempBedC` (see below); free-sleep `bedTemp`; external sensor | Pod: 35-70 min | closed loop on what the sleeper actually feels (**shadow only**) |

Staging never reads any of these terms.

## The one rule: never colder than today

The controller decides exactly as it did before this change. The strategy's offset is added to
the command the controller decided, on its way to the bed (`_strategy_actuate` ->
`thermal_strategy.offset_target`), and the controller keeps its own decision. This matters:
injecting warmth inside the controller (through its feed-forward bias) was tried first and made
some hours colder, because holds and reliefs inside the controller are path-dependent (a warmer
hold stayed above the cold-dwell relief's threshold, so the relief that warmed "today's" bed
never fired). With the offset applied outside, the controller's trajectory is today's by
construction and the bed gets `max(today, today + offset)` for every warm term.

* Every term is 0 when its signal is missing; with all signals missing the written levels are
  identical to before (tested over a whole simulated night).
* Any exception in the strategy leaves the controller's command untouched.
* Off switch: `thermal_strategy_enabled` (tunable, default True). Simple mode (`simple_control`)
  turns every term off: the bed is your temperature.
* The offset eases in at 0.5 F per control tick; the bedtime curve's version is slew-limited at
  `max_step_f` from what the bed was last given and never below the controller's own curve.
* Warm offsets are capped at the comfort band's warm side (warm edge + margin, or the measured
  neutral + `comfort_clamp_warm_allowance_f`, + the fever widening), but never below the
  controller's own command (a wake ramp already above the band keeps its value).
* Naps get no strategy terms.

Explicitly gated exceptions that can cool: a **validated** wrist term above baseline (below), the
steady hold around a level you chose (section 4b: half authority, never aimed below what that
level felt like - 0.5 F), and `surface_loop_live = True` (off by default).

## 1. Wrist temperature -> tonight's starting offset

`thermal_strategy.wrist_deviation`, `wrist_offset`, `wrist_validation`.

* Deviation = last night's value minus the median of the previous 28 nights (from two nights
  back; at least 7 baseline nights) -- the morning readiness' baseline rule, from
  `morning._nightly`.
* Below baseline (vasoconstriction: this sleeper was cold): warmer by
  `3.0 F per C` past a `0.15 C` deadband, at most **+1.5 F**.
* Until the wrist term is validated: warmer direction only, at **half strength** (at most
  +0.75 F).
* Above baseline: **no cooling by default.** With resting HR or breathing rate also up it is the
  fever path (section 5). Once validated, a mild cooling term is allowed at half strength (at most
  -0.75 F) and never below the comfort band's cool edge or the session floor.
* The offset applies to the whole night session (it is tonight's offset), to the bedtime curve
  (the whole curve lifted) and to the pre-bed get-in hold (warm side only).
* **Validation gate**: `comfort_correlates`' personal model has a validated `wrist` term with a
  negative coefficient (colder wrist -> warmer chosen temperature), or the `wrist_dev` metric is
  "explains your choices" / "better than bed temp alone" / "tracks your comfort" with the same
  sign. Both are leave-one-night-out validated (see section 6).

## 2. Room -> feed-forward (level, trend, wake ramp)

* **Level** (unchanged): `room_comfort` -- `bias = slope * (usual_room - room)`, slope learned
  from your comfort errors, applied inside the controller as before.
* **Source preference** (unchanged, `_room_now`): HomeKit live, then a Hue sensor, then the
  frame's measured room, then the Pod's `tempRoomC` (up to 180 min old), then the saved reading.
* **Trend** (new, `room_trend`, `trend_bias`): least-squares slope over the last 150 min (3+
  points spanning 45+ min; Pod readings at their own sample time). A falling room is projected
  `1 h + the reading's age` ahead and the bed is raised by the learned room slope times the
  projected drop, at most **+1.0 F**. Steady or rising rooms add 0; rates beyond 4 F/h are clipped
  (a window, not the night).
* **Wake ramp by room** (`room_cold_scale`, `wake_pre_ramp`): scale = (usual - room - 0.5 F) / 6 F,
  0..1. The warm-up starts up to **30 min** before the smart-wake window opens and runs up to
  **+1.0 F** stronger, linearly over the lead, holding through the window. The wake window itself
  (and so when the smart alarm may fire) is unchanged.

## 3. Onset pre-warm

* **Earlier in a cold room**: the pre-bed get-in hold (`_pre_bed_window`) starts up to **60 min**
  before `bedtime_ready_from_hour`, scaled by the cold-room scale -- and only when holding would
  warm the bed (the Pod's own target is not warmer than the hold; an app schedule running warmer
  is left alone). Before bed the Pod reports no room temperature, so this needs a live room sensor
  (HomeKit / Hue); otherwise it stays at the usual hour.
* **Sooner in-bed warm-up**: the bedtime curve's cool hold and ramp shrink by up to **50 %** in a
  cold room. The curve rises, so this is warmer at every minute (tested pointwise); never applied
  to a curve set to fall.
* **Confirmation**: during the hold the daemon tracks whether the water (device level within 5
  of the hold level) reached the get-in temperature, and the latest bed-surface reading; at bed
  entry it records `prewarm_reached` / `prewarm_min_ahead` on tonight's record and logs it.

## 4. Closed loop on the bed surface for Auto's steering -- SHADOW mode

`sleepctl/controller/surface_loop.py`, daemon `_surface_shadow_tick`. **It writes nothing to the
bed.** `surface_loop_live` (tunable) defaults False. While the bed is holding a level you chose,
the shadow stands aside (status "your setting: steady hold is live") and section 4b acts.

**The bed-surface data source.** `raw_samples.bed_temp_f` is NULL on this deployment because the
frame's `bed_temp_f` is gated on physiology freshness (20 min) while Eight Sleep's trends feed
delivers `tempBedC` 35-70 min late. The value IS populated in the trends session timeseries
(the health snapshot lists `tempBedC` in `eight_sensors.trends_keys`), cached by the direct
client in `_physiology["bed_temp_c"]`. The new `EightSleepDirectClient.bed_surface_reading()`
returns `(F, sample time)` of the newest `tempBedC` sample whatever its age, like
`room_reading()` does for `tempRoomC`. It feeds only the shadow loop and the pre-warm check;
the control law's feedback (`frame.bed_temp_f`) is unchanged. Free-sleep Pods (`pod_raw`
`bedTemp`) and an external sensor (`bridge.read_bed_temp_sample`) arrive on the frame and are
used when the trends reading is absent.

**The loop.**

* Setpoint in surface degrees: `water command + occupied offset`, where the offset
  (`surface - water command` with a body on the bed) is the median over the last 14 nights'
  medians (`surface_loop_calibration`), or tonight's own after 6 occupied samples. Empty-bed
  samples learn their own offset and never drive a correction (occupancy-aware calibration).
* Each late sample is paired with the water command at its own time (4 h history).
* Bounded PI: `KP 0.5`, `KI 0.5 /h`, error clipped to 4 F, integrator anti-windup, correction at
  most **2 F**; the integrator moves only on a new sample; a reading older than 120 min holds no
  correction.
* Bounds: within the comfort band (never below the cool edge or the session floor, never above
  the warm edge) and never further out than the open-loop command already is.
* **Uncommanded rise** (a sleeper heating up under the duvet): occupied samples rising 1 F or more
  within 45 min while the water command did not rise. The loop would ease toward the cool edge
  by up to 1 F (half the rise), within the band, never below the floor. Logged as an event
  (`surface_rise_uncommanded`, `actuated: false`) and counted per night.

**What is recorded.** Every tick: `decisions.log_payload.surface_shadow` (status, shadow_f,
divergence_f, correction_f, error_f, surface age, uncommanded rise, live flag) beside the real
command. Per night (`settings_kv` `surface_loop_shadow`, private): active ticks, mean/max
|divergence|, % of ticks it would have been warmer / cooler, % at the correction bound, rise
episodes, samples occupied/empty, occupied surface mean, offsets.

**Report.** `GET /thermal/strategy` (login): per-night shadow summaries, the aggregate, the
calibration, tonight's terms. `GET /diag/thermal-strategy?token=` and the health snapshot
(`learning_program.thermal_strategy.surface_loop`): aggregates only.

**Criteria to switch `surface_loop_live` on** (all of them):

1. At least 7 nights with 60+ active (occupied, calibrated, fresh) shadow ticks each.
2. Occupied calibration from 3+ nights with a stable offset (MAD under 1.5 F).
3. On nights you rated cold or turned the bed up, the shadow loop would have been warmer more
   often than cooler; on nights rated warm or turned down, the reverse.
4. Mean |shadow - actual| under 1.5 F, and never pinned at the 2 F bound for a whole hour.
5. No night where the shadow would have gone below the cool edge (checks the design held).

When live, its correction joins the strategy offset (so it, too, rides on the controller's
command, eased in, cooling capped at 0.75 F and never below the cool edge or floor).

## 4b. Steady hold -- the surface loop LIVE around a level YOU chose

`sleepctl/controller/steady_hold.py`, daemon `_steady_hold_tick`. Tunable `surface_hold_live`,
**default True**. The owner (2026-12-16): "when a bed is set to a certain temperature level it
doesn't sense deviations from that temperature and correct them. It should hold a steady
temperature when set to one level." On 12-14 the level sat at 0-2 for hours while the measured
surface drifted between about 84.5 and 87.7 F.

| Who is setting the bed | Surface loop |
|---|---|
| **Manual** mode (your temperature) | **LIVE** (steady hold) |
| **Auto**, a change of yours being held (`_user_override`: app / Watch / Pod) | **LIVE** (steady hold) |
| **Auto**, the controller's own steering | **SHADOW** (section 4, `surface_loop_live` False) |
| A side switched off, a nap, power off / paused / away | nothing |

* **Reference = what you felt and accepted.** After every owner change the loop waits for the
  surface to settle AT your level: samples dated 10+ min after the change, the last 3 within
  0.4 F over 5+ min (their mean), or -- as a timeout -- the newest sample once one is dated 20 min
  after the change. For an explicit F (`set_temp`) the reference is the surface that level
  settles to, not a re-reading of your number. Re-captured on every new owner change. Nothing is
  corrected before it.
* **Correction.** Outside +/-0.5 F of the reference, a new correction target of 4 levels per F
  (warmer) or 2 levels per F (cooler: half gain), walked **one level per 3 min** at most. Total
  authority **+15 / -7 levels** around your level (warmer full, cooler half; anti-windup: the
  target is clamped to it). Inside the band the correction stays where it is (integral action).
  Cooling only when the surface is above reference + 0.5 F and never aimed below reference - 0.5 F.
* **Lag.** The Pod's surface arrives 35-70 min late, so only samples dated 10+ min after the last
  step decide a new target (no correction stacked on a measurement that cannot show the last).
* **Occupancy.** Presence False or unknown: your level exactly. With no presence reading at all,
  a night session the controller believes you are asleep in (maintenance / wake states) counts
  as occupied. When a body gets back in, the reference is re-captured after 15 min.
* **Sensor sanity.** No reading, one older than 100 min, or outside 50-115 F: your level exactly.
* **Your tap wins.** A new owner setting resets the loop at once (correction 0, your level
  written, re-settle). The hold's writes go through `_set_level`, so the pod guard knows them as
  ours (`_ours_recently`); only the latest two hold levels are kept in that memory, so a tap of
  yours on a level the hold passed through earlier is still read as your tap. One-level steps
  stay under the guard's 3-level threshold. Your manual target (what the comfort learners read)
  is never changed by the hold.
* **Telemetry.** Each correction: event `steady_hold_correction` (reason "steady hold",
  reference, measured, error, level delta, your level, total correction) and a log line. Per
  night (`settings_kv` `steady_hold_nights`): minutes held, minutes within +/-0.5 F and +/-1 F,
  max deviation, steps warmer/cooler. `GET /status` -> `hold: {live, status, owner_level,
  reference_f, measured_f, error_f, correcting, level, correction_levels, surface_age_min}`
  (the app's "holding 85.2 F"). Aggregates in the health snapshot
  (`learning_program.thermal_strategy.steady_hold`) and `GET /thermal/strategy`.
* `surface_hold_live = False`: every owner level is written exactly as before (tested).

## 5. Illness / fever

`thermal_strategy.fever_tonight` (from `morning.readiness`' illness signals, its thresholds:
wrist +0.5 C, resting HR +5 bpm / z 2, breathing +1.5/min / z 2.5 against the previous 28 days).

* Fever = wrist up **and** resting heart rate or breathing rate up.
* That night: the comfort clamp's warm side is widened by **+2 F**
  (`SleepController.comfort_warm_widen_f`, both clamps), the strategy's warm cap follows it, and
  the wrist term is 0 (never a cooler bed for a raised wrist).
* Tonight and last night (the night the vitals were measured) are stored in `settings_kv`
  `thermal_fever_nights` and **excluded from comfort learning**: `comfort_revealed.revealed`
  (the learned neutral), `room_comfort.fit` (the room slope) and `comfort_correlates.gather`
  (every analysis, the personal model included).

## 6. Learning: one personal model

`comfort_correlates` now also reads, per night:

* `wrist_dev`: wrist minus its own rolling 28-night baseline (F);
* `room_trend`: the night's mean room trend (F/h), from the strategy's night record;
* `bed_surface`: `raw_samples` when present, else the occupied surface mean the shadow loop saw.

`personal_model` fits the chosen temperature as **neutral + room + wrist + season** (season =
cos of the day of year: +1 mid-winter), ridge-shrunk toward 0 (each term as if 5 nights sat at
its typical size with no effect), and keeps a term in use only when it cuts the leave-one-night-
out error by 10 % against the same model without it (and has 6+ nights). Unvalidated terms are
reported with their shrunk coefficient and `in_use_coef = 0`. The fitted terms are in
`GET /comfort/correlates` (`personal_model`), `GET /thermal/strategy` and, as names / n /
coefficient / validated, in the health snapshot. Only the wrist term's verdict is read by the
bed (the gate in section 1).

## Where it is visible

* Decisions: `log_payload.thermal_strategy` (status, terms, extra_f, applied_f) and, when the
  offset changed the command, `controller_target_f` / `controller_target_level` (what the
  controller alone would have sent); the reason ends with `thermal strategy +x.xF`.
* Runtime state `extra.thermal_strategy` / `extra.surface_shadow` (dashboard, `/diag`).
* Per-night private record: `settings_kv` `thermal_strategy_nights` (room trend, surface mean,
  wrist deviation/offset, fever, cold-room scale, pre-warm reached).
* Health snapshot (public): `learning_program.thermal_strategy` -- counts of nights with each
  term, nights excluded from learning, whether the wrist term is validated, the personal model's
  term flags, the shadow aggregate and the bounds. No dates, temperatures or vitals.

## What changes for the bed

* No wrist value, no room reading, no surface reading: exactly as before.
* A cold wrist last night: up to +0.75 F all night (half strength until validated), the bedtime
  curve and get-in hold lifted by the same.
* A falling room in the small hours: up to +1 F ahead of it.
* A room colder than usual: the wake warm-up starts up to 30 min earlier and up to 1 F stronger;
  with a live room sensor the get-in hold starts up to 60 min earlier; the in-bed warm-up runs
  sooner.
* A fever night: the warm side of the band opens 2 F; the night teaches nothing.
* A level you chose (Manual, or your change held in Auto): held steady on the measured surface --
  slow one-level steps, at most +15 / -7 levels, toward what that level felt like once settled.
* Never colder than the controller alone would command, except a validated wrist cool (bounded,
  never below the cool edge), the steady hold easing a surface that has run warm (half
  authority, never below your settled reference - 0.5 F) or a live Auto surface loop (off).
