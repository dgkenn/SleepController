"""Snore -> silence -> gasp breathing-pause candidates from nightstand-phone audio.

**Screening proxy only -- not an apnea diagnosis.** It cannot tell obstructive from central
events, cannot measure oxygen desaturation or arousals, misses pauses without snoring, and can be
fooled by the sleeper turning away from the phone, a partner, or background noise. An AHI needs
polysomnography or a validated home sleep test. Use the count as a trend/prompt to seek
assessment, never as a diagnosis.

Pattern (the acoustic signature of obstructive events described in e.g. Ben-Israel et al. 2012,
"Obstructive apnea hypopnea index estimation by analysis of nocturnal snoring signals in adults",
Sleep 35(9); Nakano et al. 2014, "Monitoring sound to quantify snoring and sleep apnea severity
using a smartphone", J Clin Sleep Med 10(1)):

* the sleeper is **snoring**: a snore event within the previous 60 s;
* loudness **falls** at least ``quiet_drop_db`` below the recent snoring level (75th percentile
  of the preceding 30 s) and stays there for at least ``min_gap_s``;
* breathing **resumes with a loud onset** (a sample >= the snoring level within 5 s of the end of
  the quiet run) -- the recovery snort/gasp.

Input is a ~1 Hz loudness series in dBFS (``-inf`` silence is treated as -120 dBFS; NaN is
missing and breaks a run). Quiet runs longer than 120 s are ignored (more likely stopped snoring
/ turned over / left the room than a breathing pause).
"""

from __future__ import annotations

import math
from typing import List, Sequence

import numpy as np

from . import filters as F

SNORE_LOOKBACK_S = 60.0
LEVEL_WINDOW_S = 30.0
LEVEL_PERCENTILE = 75.0
RECOVERY_WINDOW_S = 5.0
MAX_PAUSE_S = 120.0
FLOOR_DBFS = -120.0

__all__ = ["pauses_from_audio"]


@F.safe(list)
def pauses_from_audio(t0: float, rate_hz: float, levels_dbfs: Sequence[float],
                      snore_times: Sequence[float], quiet_drop_db: float = 10.0,
                      min_gap_s: float = 10.0) -> List[dict]:
    """Candidate breathing pauses ``[{"t", "duration_s", "recovery_db"}]``.

    ``t`` -- start of the quiet run (unix s); ``duration_s`` -- its length; ``recovery_db`` --
    loudness of the recovery onset above the median level during the pause (dB; how abrupt the
    gasp/snort was).
    """
    fs = F.valid_rate(rate_hz)
    t0 = float(t0)
    if fs is None or not math.isfinite(t0):
        return []
    lv = F.to_array(levels_dbfs)
    if lv is None or lv.size < 3:
        return []
    lv = lv.copy()
    lv[np.isneginf(lv)] = FLOOR_DBFS
    lv[np.isposinf(lv)] = np.nan
    lv = np.where(np.isfinite(lv), np.maximum(lv, FLOOR_DBFS), np.nan)
    st = F.to_array(snore_times) if snore_times is not None else None
    if st is None or st.size == 0:
        return []
    st = np.sort(st[np.isfinite(st)])
    if st.size == 0:
        return []
    drop = float(quiet_drop_db)
    min_gap = float(min_gap_s)
    if not (math.isfinite(drop) and math.isfinite(min_gap)) or drop <= 0:
        return []
    n = lv.size
    t = t0 + np.arange(n) / fs
    lvl_win = max(2, int(round(LEVEL_WINDOW_S * fs)))
    rec_win = max(1, int(round(RECOVERY_WINDOW_S * fs)))
    max_len = int(round(MAX_PAUSE_S * fs))
    min_len = max(1, int(math.ceil(min_gap * fs - 1e-9)))

    out: List[dict] = []
    i = 1
    while i < n:
        if not np.isfinite(lv[i]):
            i += 1
            continue
        # snoring: a snore event in the 60 s before this sample
        k = int(np.searchsorted(st, t[i], side="right"))
        if k == 0 or t[i] - st[k - 1] > SNORE_LOOKBACK_S:
            i += 1
            continue
        prev = lv[max(0, i - lvl_win):i]
        prev = prev[np.isfinite(prev)]
        if prev.size < max(2, lvl_win // 3):
            i += 1
            continue
        level = float(np.percentile(prev, LEVEL_PERCENTILE))
        quiet_thr = level - drop
        if not lv[i] <= quiet_thr:
            i += 1
            continue
        j = i
        while j + 1 < n and np.isfinite(lv[j + 1]) and lv[j + 1] <= quiet_thr:
            j += 1
        run = j - i + 1
        if run < min_len or run > max_len:
            i = j + 1
            continue
        rec = lv[j + 1:j + 1 + rec_win]
        rec = rec[np.isfinite(rec)]
        if rec.size == 0 or float(rec.max()) < level:
            i = j + 1
            continue
        out.append({
            "t": float(t[i]),
            "duration_s": float(run / fs),
            "recovery_db": float(rec.max() - np.median(lv[i:j + 1])),
        })
        i = j + 1 + rec_win
    return out
