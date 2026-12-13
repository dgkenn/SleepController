# Open-source survey: what else could feed staging and steering (2026-12-13)

Versions and licences were checked against PyPI and the wheel metadata. Integration status is as of this commit; how the integrated ones run is in `OPEN_SOURCE_MODELS.md`.

| # | Project | Licence | Adds | Status |
|---|---|---|---|---|
| 1 | **SleepECG 1.0.0** (cbrnr/sleepecg) | BSD-3 | wake/REM/NREM from beat intervals (GRU, MESA-trained; κ 0.70 on SHHS ECG). Numpy-only inference, about 150 KB per model. | **Integrated**: live vote + gated morning rater |
| 2 | **Arcascope `circadian` 1.0.3** | Apache-2.0 on PyPI, MIT on GitHub | Hannay19/19TP, Forger99 and Jewett99 models: CBTmin and DLMO from light or steps. With Apple Watch activity, DLMO MAE was 2.1 h in shift workers. | **Integrated**: daily body-clock run → natural wake |
| 3 | **NeuroKit2 0.3.0** | MIT | DFA, multifractal DFA, RQA, signal quality | **DFA α1 ported** (matches NeuroKit2). The package itself is too heavy for the daemon; it remains an option for training. |
| 4 | **pythermalcomfort 4.8.1** | MIT | `two_nodes_gagge_sleep`: skin temperature and sleep comfort from room, humidity and bedding | Not yet. It has no input for a heated or cooled mattress, and we have no humidity source. |
| 5 | **agcounts 0.2.6** | GPL-3.0+ | true ActiGraph counts from raw acceleration | Not integrated. GPL; it would need a clean-room reimplementation from the paper. |
| 6 | **GGIR HDCZA** (or wristpy, LGPL) | Apache-2.0 / LGPL | sleep-period window and posture changes from arm angle | Not yet. It needs raw tri-axial acceleration, which only the Verity supplies. A numpy port is about 60 lines. |
| 7 | **Cardiopulmonary coupling** | no open code; base patent expired 2026 | stable vs unstable NREM | Not yet. It needs a respiration signal that isn't derived from the same beats. |
| 8 | **YAMNet** | Apache-2.0 | breathing-sound classes | Not yet. Apple's on-device classifier already covers snoring and coughing. |

## Not recommended

- **OxWearables `asleep`**: Academic Use Licence (non-commercial), and it needs torch and Java.
- **hrv-analysis** (GPL-3), **pyHRV** (depends on biosppy), **pyActigraphy** (GPL-3, last release 2024): NeuroKit2 or code we already have does the same.
- **pobm** (ODI): conflicting licence metadata, and no continuous oximeter to feed it.
- **wav2sleep**: needs raw ECG/PPG waveforms, which conflicts with the Verity's PPI mode.
- **Topalidis 2023** (κ 0.75 on the Verity): no public code or weights.
- **Smart-alarm models**: none validated. A 2024 PSG/PVT study of a light, sound and temperature alarm found no benefit.

Credentialed datasets: nothing integrated here needs one. Model weights derived from NSRR data are installed by pip from their authors, never vendored into this public repository.
