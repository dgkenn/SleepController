# No-Watch mode

A night with no Apple Watch (flat battery, not worn) should still run smoothly. The bed's own
live feed (piezo: movement, breathing, presence) is read for **sleep onset** and **awakenings**,
and feeds the existing learned curve (docs/NO_SIGNAL_CURVE.md) and warm rescue. There is no deep/REM
staging: only "asleep", "awake" and "unknown".

Code: `sleepctl/controller/no_watch.py` (pure detector), `SleepController.note_pod_live` /
`_no_watch_onset` / `_no_watch_awakening`, daemon feed `_no_watch_tick`, replay
`sleepctl/eval/no_watch_replay.py`.

## What it does
* **Onset**: still, steady breathing for `SUSTAIN_MIN` (10) minutes, never earlier than
  `MIN_AFTER_ENTRY_MIN` (5) after bed entry, never later than the assumed time (the curve's
  learned latency). Clearly awake at the assumed time: onset waits, at most `LATE_MARGIN_MIN` (10).
* **Awakenings**: a sustained movement burst, or presence lost for several minutes, after onset;
  feeds the same warm rescue as a picked-up Watch. Cause is recorded as `unexplained`, `via: bed_sensors`.
* **Quiet or stale feed**: exactly today's learned curve.
* **Shared bed** (`sides.separate` true): movement-based awakenings are ignored.
* Live heart rate, when it returns, takes over as always. A manually set temperature stays locked
  by `app_hold`; nothing here writes to the bed directly.

## Shadow until proven
`no_watch_mode` (tunable; override `settings_kv` `no_watch_mode`): `auto` (default), `on`, `off`.
`auto` only **logs** (`no_watch_shadow_onset`, `no_watch_shadow_awakening` curve events) until the replay
gate passes, then acts by itself, per part (onset / awakenings).

## The replay report
```
python -m sleepctl.eval.no_watch_replay --db <db> [--recordings <dir>] [--days 60] [--json] [--store]
```
Replays each recorded night (`<db dir>/pod_live/pod-live-DATE.ndjson.gz`) through the live code with
the Watch hidden, against Apple (else Eight Sleep) stages. Prints onset error in minutes (assumed
onset today vs the bed's sensors) and awakenings found / missed / false.

Gate, over at least 10 nights: onset passes when the median absolute error is >= 2 min better than
the assumed-onset baseline (leave-one-out median latency), the mean >= 15% better, and no night is
more than 10 min worse. Awakenings pass with >= 10 reference bouts, precision >= 0.6, recall >= 0.4.
The API watchdog re-runs it daily (never during a night) and stores `no_watch_gate` with the reason;
changes log `no_watch_promoted` / `no_watch_demoted`. It also takes acting back if a later report fails.

## Limits
Thresholds were set on synthetic nights; the gate is what validates them on the real feed.
Recordings are private (`pod_live/`, git-ignored) and never leave the box.
