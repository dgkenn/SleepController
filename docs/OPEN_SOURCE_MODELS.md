# Open-source models feeding staging and steering

Each published model below adds an input the system didn't have before. They are listed with what they read, where they plug in, and how the system behaves when they are missing.

| Model | Licence | Reads | Adds | Where |
|---|---|---|---|---|
| **OpenVitals** (vendored ONNX) | MIT | heart rate | live 4-class stage; morning rater | `sleepctl/ml/openvitals/` |
| **SleepECG 1.0** (Brunner & Billinger) | BSD-3 | heartbeat **times** (Verity PPI) | a second live vote from heart-rate *variability* (wake/REM/NREM); morning rater | `sleepctl/ml/oss_sidecar.py`, `controller/state_estimator.py`, `learning/wearable_consensus.py` |
| **circadian 1.0** (Arcascope; Hannay 2019 two-population model) | Apache-2.0 | light history: Health daylight, steps, our sleep | body-clock phase: CBTmin, DLMO; the **natural wake** for nights with no alarm | `sleepctl/learning/circadian_model.py`, `dashboard/daemon/live_daemon.py`, `/circadian` |
| **DFA α1** (Peng 1995; NeuroKit2's definition, ported) | – (algorithm) | beat intervals | fractal scaling: ~0.6–0.8 in deep NREM, 1.0–1.2 in REM and wake (Penzel 2003) | `ml/sleep_staging/hrv_features.py` (`ibi_dfa_a1`), `controller/autonomic_rescoring.py` |
| Cole-Kripke, Sadeh, Oakley | published algorithms | movement counts | morning actigraphy raters | `sleepctl/eval/reference_stagers.py` |
| Apple SoundAnalysis (`.version1`) | Apple OS | iPhone microphone, on device | snore / cough / speech labels | `ios/App/NightstandMonitor.swift` |

The survey that chose these, and what was left out and why: `docs/OPEN_SOURCE_SURVEY.md`.

## How they run

SleepECG and `circadian` pin numpy, scipy and pandas versions that the daemon's own environment must not be forced onto. So they live in a separate environment, `.run\venv-oss`:

1. The watchdog (`Ensure-OssSidecar`) builds it once with `pip install sleepecg circadian`, about 350 MB. A failed build is retried every 12 h.
2. The daemon calls them as a subprocess: `sleepctl/ml/oss_worker.py`, with JSON in and JSON out, under a timeout.
3. If the environment is missing, broken or slow, every caller falls back to what it did before.

Set `SLEEPCTL_OSS_PYTHON` to use a different interpreter.

Weights are never vendored into this public repository: pip installs them. SleepECG's MESA classifier is derived from NSRR data and is distributed by its authors.

## SleepECG, live

- **When it runs.** Only when the Verity's beat intervals are flowing; the Watch's workout stream gives heart rate, not beats.
- **How often.** At most every 5 minutes, it stages the night so far on its own thread with its own database connection, so the control tick never waits.
- **How its answer is used.**
  - It is blended into OpenVitals' posterior with weight `sleepecg_weight` (0.4). Its NREM mass is split between light and deep in OpenVitals' own proportion, because SleepECG cannot tell them apart.
  - On its own (OpenVitals silent), its NREM reads as *light*, so it never claims deep.
- **Source label.** `openvitals+sleepecg`, or `sleepecg` alone.
- **Settings.**
  - `sleepecg_live_enabled`
  - `sleepecg_weight`
  - `user_age` and `user_sex` (0 = female, 1 = male), which feed SleepECG's classifier. Unknown is allowed.
- **Published accuracy.** κ 0.70 (wake/REM/NREM) on SHHS ECG. On armband PPI it will be lower. The morning comparison measures it on your own nights: it is a gated rater and votes only after agreeing with the reference raters (κ ≥ 0.4 on 3+ nights).

## The body clock

Once a day the daemon runs Hannay19TP on 14 days of 10-minute light bins. The light estimate is built like this:

- **Asleep:** 0 lux. Sleep comes from our nights, else Apple Health sleep.
- **Indoors:** 250 lux by day, 60 in the evening.
- **Outdoors:** Apple Health daylight minutes count at about 10,000 lux.
- **No daylight reading:** on such days, a small step-count term stands in.

The model takes three days to settle (burn-in). After that it returns a CBTmin and a DLMO for every day.

The **natural wake** is the next CBTmin plus your own gap between CBTmin and when you actually woke, taken as the median over the window. When fresh, it replaces the sleep-history median as `habitual_wake_min_of_day`, which places the late-night warming phase on nights with no alarm. Two consequences:

- On a steady schedule the two agree.
- After a shift (travel, a late week), the model moves with your clock instead of a 14-day median that lags behind.

A gap outside 0.5–5 h, fewer than 3 usable wakes, or a run more than 30 h old means the median is kept.

`GET /circadian` shows `model: {dlmo_clock, cbtmin_clock, natural_wake_clock, gap_h, …}`.

## DFA α1

DFA α1 is computed for every 5-minute beat window. The beat-interval rescorer now calls *deep* only when DFA α1 is ≤ 0.9, in addition to its existing conditions:

- a sustained vagal state (LF/HF),
- low heart rate,
- stillness,
- the 20 % cap.

LF/HF is spectral and α1 is fractal scaling, so the two are independent readings of the same beats. Where α1 can't be computed, it does not block the call.

This implementation matches NeuroKit2's `fractal_dfa(scale=4..16, overlap=False)` to four decimals; see `tests/test_oss_models.py`. It is also in the staging feature set (`ibi_dfa_a1`) for the next retrain.
