"""The personal stager: every signal the box receives, one vector per 30-s epoch, one small model
fitted to THIS sleeper's reference nights -- and the log that makes offline evaluation measure
exactly what runs live.

Why it exists
-------------
The live chain (OpenVitals on the Watch's heart rate, SleepECG on beat intervals, the bundled
PhysioNet stager, a heuristic, then phone/breathing evidence) is population-trained and reads a
fraction of what arrives here: no Pod vitals, no wrist posture, no room, no Apple Health spot
readings, no clock of the sleeper's own body. Its agreement with Apple is kappa ~0.3 while Eight
Sleep's own stages agree with Apple at ~0.85. This module learns, per sleeper, how ALL of those
signals map to the reference label (the consensus of the independent raters), and switches
itself on only when it demonstrably beats the live chain on nights it was not fitted on.

Train/serve parity
------------------
:func:`compute_epoch` is the ONE function that turns a tick into features. The live call in
``controller.state_estimator.estimate_sleep_stage`` runs it, stamps the vector on the frame, and
the daemon (:class:`EpochLogger`) writes that same vector to ``stage_features`` together with
what every live source said and the stage the controller finally used. Values are rounded
BEFORE use, so the JSON in the table is bit-identical to what the model saw: re-scoring a logged
row reproduces the live answer exactly, and the nightly gate evaluates candidates on precisely
the inputs they would get live (``wearable_consensus.make_logged_replay``).

Leakage guard
-------------
Nothing here reads a label source for the same epoch. Apple's stages (``health_sleep``) are
labels only and never a feature. Eight Sleep's stage enters only as the LAGGED value the Pod
client holds at the tick (its last trends fetch, 30-40 min behind, with its age) -- never the
backfilled ``pod_sleep`` / ``eight_nights`` hypnogram. Apple Health spot readings (SpO2,
respiratory rate, HRV, wrist temperature) enter only as what had landed by the tick.

The gate (same spirit as ``learning.eeg_calibration``'s): leave-one-night-out kappa against the
reference, compared with the live chain's own logged stage on the same epochs. Live only with
>= :data:`GATE_MIN_NIGHTS` nights, a mean held-out gain >= :data:`GATE_MIN_GAIN` and a win on at
least half the nights. Otherwise it stays in shadow: it still predicts, is logged and reported.

Private data stays in the box's database; :func:`status` returns aggregates only.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple

CLASSES = ("awake", "light", "deep", "rem")
EPOCH_S = 30.0
FEATURE_VERSION = 1
MODEL_VERSION = 1
KV_KEY = "personal_stager"
#: nights of logged epochs kept (pruned nightly)
KEEP_NIGHTS = 120
#: gate: nights, mean held-out kappa gain over the live chain, share of nights won
GATE_MIN_NIGHTS = 8
GATE_MIN_GAIN = 0.05
GATE_MIN_WIN_FRAC = 0.5
#: a night counts once it has this many labelled epochs with logged features (an hour)
MIN_NIGHT_EPOCHS = 120
#: most recent nights used to fit / validate
MAX_TRAIN_NIGHTS = 45
#: the reference posterior an epoch needs to become a label (wearable_consensus.CONF_MIN)
LABEL_CONF_MIN = 0.7
#: how the model is fitted and read, chosen each morning on held-out nights (:func:`tune`).
#: ``power`` tempers the class weights (1 = every stage counts equally, which over-calls the
#: rare ones; 0 = as they come); ``lean`` drops what is constant over a night, which a handful
#: of nights cannot teach; ``smooth`` is how much one epoch may move the filtered answer.
BASE_CONFIG = {"power": 1.0, "lean": False, "smooth": None}
TUNE_POWERS, TUNE_SMOOTH = (1.0, 0.5), (None, 0.3, 0.7)
TUNE_MIN_GAIN, TUNE_MAX_WAKE_LOSS, TUNE_MAX_NIGHTS = 0.02, 0.02, 20
NIGHT_CONSTANT_GROUPS = ("context", "history", "apple_health", "room")
#: the smoothing forgets across a gap longer than this many epochs (10 min)
SMOOTH_MAX_GAP = 20
#: the model for ticks with NO heart rate (Watch off, Eight Sleep's session closed): only what
#: still arrives then. Not the bed's own level (the controller sets it from the stage).
QUIET_GROUPS = ("clock", "circadian", "breathing", "movement", "sonar_movement", "phone", "evidence")
QUIET_MIN_GAIN, QUIET_MIN_KAPPA = 0.05, 0.10
#: held-out gain the bed's own record (ml.bed_stager) must bring to become part of the model
BED_MIN_GAIN, BED_MIN_WINS, BED_MIN_KAPPA = 0.02, 2 / 3, 0.10
#: confidence the live label carries at most (below a real Pod stage, like every estimate)
DEFAULT_CONF_CAP = 0.7

# ------------------------------------------------------------------------------ the features
#: (name, group). The ORDER is the storage order of feature version 1 -- append only; any
#: change of meaning gets a new FEATURE_VERSION with its own list in _FEATURE_SETS.
FEATURES: List[Tuple[str, str]] = [
    # clock / body clock / history
    ("mins_since_start", "clock"), ("mins_since_onset", "clock"), ("planned_night_min", "clock"),
    ("frac_of_night", "clock"), ("hour_sin", "clock"), ("hour_cos", "clock"),
    ("circ_h_from_cbtmin", "circadian"), ("circ_h_from_dlmo", "circadian"),
    ("hours_awake_before_bed", "history"), ("sleep_debt_min", "history"),
    # heart rate (Watch / band / Pod, whichever steers)
    ("hr_now", "hr"), ("hr_age_s", "hr"), ("hr_n_2m", "hr"),
    ("hr_mean_2m", "hr"), ("hr_mean_5m", "hr"), ("hr_mean_10m", "hr"), ("hr_mean_30m", "hr"),
    ("hr_std_2m", "hr"), ("hr_std_5m", "hr"), ("hr_std_10m", "hr"), ("hr_std_30m", "hr"),
    ("hr_slope_10m", "hr"), ("hr_min_10m", "hr"), ("hr_max_10m", "hr"),
    ("hr_rel_base", "hr"), ("hr_night_pct", "hr"), ("hr_night_z", "hr"), ("hr_above_p05", "hr"),
    ("hr_src_watch", "hr"), ("hr_src_band", "hr"), ("hr_src_pod", "hr"),
    # beat intervals (Watch BCG / Apple beats / band PPI / ECG) -> HRV
    ("hrv_sensor_rmssd", "hrv"), ("ibi_n_5m", "hrv"), ("ibi_mean_5m", "hrv"),
    ("rmssd_2m", "hrv"), ("rmssd_5m", "hrv"), ("sdnn_5m", "hrv"), ("pnn50_5m", "hrv"),
    ("lf_hf_log_5m", "hrv"), ("hf_peak_bpm_5m", "hrv"),
    # wrist actigraphy (50 Hz counts per 2-s window)
    ("pim_sum_1m", "actigraphy"), ("pim_sum_5m", "actigraphy"), ("pim_sum_30m", "actigraphy"),
    ("pim_max_5m", "actigraphy"), ("zcm_sum_5m", "actigraphy"), ("mad_mean_5m", "actigraphy"),
    ("std_mean_5m", "actigraphy"), ("pmax_max_5m", "actigraphy"), ("acti_n_5m", "actigraphy"),
    ("still_min", "actigraphy"), ("gait_5m", "actigraphy"), ("marker_5m", "actigraphy"),
    ("movement_index", "movement"), ("movement_is_bed", "movement"),
    ("wearable_off_arm", "worn"),
    # breathing / posture (Watch 5 Hz wrist motion, phone sonar, the bed's live feed)
    ("br_rate", "breathing"), ("br_cv", "breathing"), ("br_quality", "breathing"),
    ("br_age_s", "breathing"), ("br_src_wrist", "breathing"), ("br_src_sonar", "breathing"),
    ("resp_rate_frame", "breathing"), ("resp_src_bed_live", "breathing"),
    ("bed_breath_regularity", "breathing"),
    ("wrist_pitch", "posture"), ("wrist_roll", "posture"), ("wrist_turn_deg_5m", "posture"),
    # nightstand phone
    ("snore_2m", "phone"), ("snore_10m", "phone"), ("cough_10m", "phone"),
    ("speech_2m", "phone"), ("speech_10m", "phone"), ("noise_spike_10m", "phone"),
    ("pickup_2m", "phone"), ("pickup_10m", "phone"), ("breath_pause_10m", "phone"),
    ("turn_10m", "phone"), ("noise_db_last", "phone"), ("noise_db_mean_10m", "phone"),
    ("loud_mean_1m", "phone"), ("loud_max_1m", "phone"), ("loud_std_1m", "phone"),
    # stage_evidence's own verdict inputs
    ("ev_awake", "evidence"), ("ev_snore", "evidence"), ("ev_breath_regular", "evidence"),
    ("ev_breath_irregular", "evidence"),
    # the Pod (Eight Sleep trends as they arrive + the device)
    ("pod_hr", "pod"), ("pod_hrv", "pod"), ("pod_rr", "pod"), ("pod_phys_age_min", "pod"),
    ("pod_tnt_1h", "pod"), ("pod_short_awakes_1h", "pod"), ("pod_snore_s", "pod"),
    ("pod_heavy_snore_s", "pod"), ("pod_presence", "pod"), ("pod_session_gap_min", "pod"),
    ("pod_stage_awake", "pod_stage_lagged"), ("pod_stage_light", "pod_stage_lagged"),
    ("pod_stage_deep", "pod_stage_lagged"), ("pod_stage_rem", "pod_stage_lagged"),
    ("pod_stage_age_min", "pod_stage_lagged"),
    ("bed_temp_f", "bed"), ("room_temp_pod_f", "bed"), ("device_level", "bed"),
    ("target_level", "bed"), ("level_gap", "bed"), ("room_temp_est_f", "bed"),
    # Apple Health spot readings, as landed by the tick
    ("ah_spo2", "apple_health"), ("ah_spo2_age_h", "apple_health"),
    ("ah_rr", "apple_health"), ("ah_rr_age_h", "apple_health"),
    ("ah_hrv", "apple_health"), ("ah_hrv_age_h", "apple_health"),
    ("ah_hr", "apple_health"), ("ah_hr_age_h", "apple_health"),
    ("ah_wrist_temp_dev", "apple_health"),
    # the day before / the room
    ("caffeine", "context"), ("alcohol", "context"), ("workout_intensity", "context"),
    ("hours_since_workout", "context"), ("steps", "context"), ("stress", "context"),
    ("illness", "context"), ("outdoor_temp_f", "context"), ("sleep_opportunity_min", "context"),
    ("room_climate_f", "room"), ("room_humidity", "room"), ("room_co2", "room"),
    # every live source's own answer (stacking)
    ("ov_p_awake", "stack_openvitals"), ("ov_p_light", "stack_openvitals"),
    ("ov_p_deep", "stack_openvitals"), ("ov_p_rem", "stack_openvitals"),
    ("ecg_p_wake", "stack_sleepecg"), ("ecg_p_rem", "stack_sleepecg"),
    ("ecg_p_nrem", "stack_sleepecg"),
    ("st_p_wake", "stack_bundled"), ("st_p_light", "stack_bundled"),
    ("st_p_deep", "stack_bundled"), ("st_p_rem", "stack_bundled"), ("st_hrv_variant", "stack_bundled"),
    ("heur_awake", "stack_heuristic"), ("heur_light", "stack_heuristic"),
    ("heur_deep", "stack_heuristic"), ("heur_conf", "stack_heuristic"),
    # APPENDED 2026-12-16 (still version 1: rows logged before simply end sooner and read as
    # absent). Body movement from the phone's sonar echo, present only on ticks without live
    # wrist counts (signals.sonar_motion); ``sonar_move_missing`` is 1 when there is none.
    ("sonar_move", "sonar_movement"), ("sonar_moving_frac", "sonar_movement"),
    ("sonar_still_min", "sonar_movement"), ("sonar_move_missing", "sonar_movement"),
    # APPENDED 2026-12-31: the bed's record staged at its own time and carried to now
    # (ml.bed_stager). In the model only once it has earned it (use_bed).
    ("bed_p_awake", "stack_bed"), ("bed_p_light", "stack_bed"),
    ("bed_p_deep", "stack_bed"), ("bed_p_rem", "stack_bed"),
]
FEATURE_NAMES: List[str] = [n for n, _ in FEATURES]
FEATURE_GROUP: Dict[str, str] = dict(FEATURES)
_FEATURE_SETS: Dict[int, List[str]] = {1: FEATURE_NAMES}

#: Every signal the box receives: where it lands, and which feature groups carry it. Labels
#: (never features) are listed too, so the report says why they are not used.
SIGNAL_INVENTORY: List[dict] = [
    {"signal": "Watch / band heart rate", "lands": "sensor_samples -> frame.hr_history, heart_rate", "groups": ["hr"]},
    {"signal": "Night heart rate so far (30-s bins)", "lands": "frame.hr_night", "groups": ["hr", "stack_openvitals"]},
    {"signal": "Beat intervals (Watch BCG, Apple beats, band PPI, ECG)", "lands": "rr_intervals -> frame.rr_history", "groups": ["hrv", "stack_sleepecg", "stack_bundled"]},
    {"signal": "Sensor RMSSD", "lands": "frame.hrv", "groups": ["hrv"]},
    {"signal": "Wrist actigraphy pim/zcm/mad/std/pmax, gait, marker", "lands": "actigraphy", "groups": ["actigraphy"]},
    {"signal": "Fused movement index (bed live feed / phone)", "lands": "frame.movement", "groups": ["movement"]},
    {"signal": "Worn / off-arm", "lands": "frame.wearable_off_arm", "groups": ["worn"]},
    {"signal": "Wrist breathing rate + cv (5 Hz motion), sonar fallback", "lands": "signal_chunks -> recent_breathing", "groups": ["breathing", "evidence"]},
    {"signal": "Wrist posture (pitch/roll, turns)", "lands": "signal_chunks wrist_acc_lf", "groups": ["posture"]},
    {"signal": "Bed live breathing rate / regularity", "lands": "client.bed_breathing, frame.respiratory_rate", "groups": ["breathing"]},
    {"signal": "Phone sounds (snore, cough, speech), noise spikes/level, pickups, breath pauses, turns", "lands": "night_events", "groups": ["phone", "evidence"]},
    {"signal": "Phone 1 Hz loudness", "lands": "signal_chunks audio_level", "groups": ["phone"]},
    {"signal": "Phone sonar movement", "lands": "signal_chunks sonar -> recent_sonar_movement", "groups": ["sonar_movement"], "note": "low confidence; only on ticks without live wrist counts"},
    {"signal": "Pod HR / HRV / breathing (trends, lagged)", "lands": "client._physiology", "groups": ["pod", "stack_bed"]},
    {"signal": "Pod toss-and-turn, short awakes, snoring", "lands": "client._physiology", "groups": ["pod"]},
    {"signal": "Pod presence, session gap", "lands": "frame.presence, sensor_inventory", "groups": ["pod"]},
    {"signal": "Eight Sleep stage (lagged, at arrival) + age", "lands": "client._physiology.stage", "groups": ["pod_stage_lagged"]},
    {"signal": "Bed surface temp, room temp, heating level/target, room-from-water", "lands": "frame", "groups": ["bed"]},
    {"signal": "Apple Health SpO2, respiratory rate, HRV, heart rate, wrist temperature", "lands": "apple_health", "groups": ["apple_health"]},
    {"signal": "Caffeine, alcohol, workouts, steps, stress, illness, outdoor temp, opportunity", "lands": "context (daemon ContextRecord)", "groups": ["context"]},
    {"signal": "HomeKit room temp / humidity / CO2", "lands": "room_climate", "groups": ["room"]},
    {"signal": "Body clock (CBTmin / DLMO)", "lands": "circadian_model", "groups": ["circadian"]},
    {"signal": "Prior wake time, sleep debt", "lands": "nightly_summaries", "groups": ["history"]},
    {"signal": "Minutes since bed / onset, planned night", "lands": "controller clocks", "groups": ["clock"]},
    {"signal": "OpenVitals / SleepECG / bundled stager / heuristic outputs", "lands": "computed live", "groups": ["stack_openvitals", "stack_sleepecg", "stack_bundled", "stack_heuristic"]},
    {"signal": "Apple's sleep stages", "lands": "health_sleep", "groups": [], "note": "label only (leakage)"},
    {"signal": "Eight Sleep final hypnogram", "lands": "pod_sleep / eight_nights", "groups": [], "note": "label only; the live lagged stage is the feature"},
]

STAGE_FEATURES_DDL = """
CREATE TABLE IF NOT EXISTS stage_features (
    night_date TEXT NOT NULL,
    epoch_unix REAL NOT NULL,      -- epoch START, UTC seconds, on the 30 s grid
    ts TEXT,                       -- naive LOCAL tick time
    version INTEGER NOT NULL,      -- feature version (ml.personal_stager.FEATURE_VERSION)
    estimator_ran INTEGER,         -- 1 when the live estimator scored this tick
    final_stage TEXT, final_source TEXT, final_conf REAL,
    personal_stage TEXT, personal_conf REAL, personal_live INTEGER,
    sources TEXT,                  -- JSON {source: stage}
    features TEXT NOT NULL,        -- JSON array in the version's feature order (null = absent)
    PRIMARY KEY (night_date, epoch_unix)
);
CREATE INDEX IF NOT EXISTS idx_stage_features_epoch ON stage_features(epoch_unix);
"""


def ensure_schema(conn) -> None:
    conn.executescript(STAGE_FEATURES_DDL)


# ------------------------------------------------------------------------------ small helpers
def _num(v) -> Optional[float]:
    try:
        if isinstance(v, bool):
            return 1.0 if v else 0.0
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _r(v) -> Optional[float]:
    """The stored (and used) precision. Rounding happens BEFORE the model sees a value so the
    logged JSON reproduces the live input exactly."""
    f = _num(v)
    return None if f is None else round(f, 4)


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _std(xs):
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


def _slope(pts):
    if len(pts) < 3:
        return None
    t0 = pts[0][0]
    ts = [t - t0 for t, _ in pts]
    vs = [v for _, v in pts]
    mt, mv = sum(ts) / len(ts), sum(vs) / len(vs)
    den = sum((t - mt) ** 2 for t in ts)
    if den <= 0:
        return None
    return sum((t - mt) * (v - mv) for t, v in zip(ts, vs)) / den * 60.0   # per minute


def _unix(x) -> Optional[float]:
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, datetime):
        return x.timestamp()
    try:
        d = datetime.fromisoformat(str(x).replace("Z", "+00:00"))
    except Exception:
        return None
    return d.timestamp()


def _onehot(value, options, prefix) -> Dict[str, Optional[float]]:
    if value is None:
        return {f"{prefix}{o}": None for o in options}
    return {f"{prefix}{o}": (1.0 if value == o else 0.0) for o in options}


def _clock_h(hhmm) -> Optional[float]:
    try:
        h, m = str(hhmm).split(":")[:2]
        return int(h) + int(m) / 60.0
    except Exception:
        return None


def _wrap12(h: float) -> float:
    return (h + 12.0) % 24.0 - 12.0


# ------------------------------------------------------------------------------ feature groups
def _now_unix(frame, ctx) -> Optional[float]:
    v = _num((ctx or {}).get("now_unix"))
    if v is not None:
        return v
    ts = getattr(frame, "timestamp", None)
    try:
        return ts.timestamp() if ts is not None else None
    except Exception:
        return None


def _clock_feats(now, mss, mso, planned, ctx) -> dict:
    out = {"mins_since_start": mss, "mins_since_onset": mso, "planned_night_min": planned,
           "frac_of_night": (mss / planned) if (mss is not None and planned) else None}
    if now is not None:
        lt = datetime.fromtimestamp(now)
        h = lt.hour + lt.minute / 60.0 + lt.second / 3600.0
        out["hour_sin"] = math.sin(2 * math.pi * h / 24.0)
        out["hour_cos"] = math.cos(2 * math.pi * h / 24.0)
        circ = (ctx or {}).get("circadian") or {}
        for key, name in (("cbtmin_clock", "circ_h_from_cbtmin"), ("dlmo_clock", "circ_h_from_dlmo")):
            c = _clock_h(circ.get(key))
            out[name] = _wrap12(h - c) if c is not None else None
    hist = (ctx or {}).get("history") or {}
    out["hours_awake_before_bed"] = _num(hist.get("hours_awake_before_bed"))
    out["sleep_debt_min"] = _num(hist.get("sleep_debt_min"))
    return out


def _hr_feats(frame, now, sleep_hr_base) -> dict:
    out: dict = {}
    hist = []
    for p in getattr(frame, "hr_history", None) or []:
        t, v = _num(p[0]), _num(p[1])
        if t is not None and v is not None and 20.0 <= v <= 230.0:
            hist.append((t, v))
    hist.sort()
    out["hr_now"] = _num(getattr(frame, "heart_rate", None))
    if hist:
        end = now if now is not None else hist[-1][0]
        out["hr_age_s"] = max(0.0, end - hist[-1][0])
        for w in (2, 5, 10, 30):
            vs = [v for t, v in hist if end - 60.0 * w < t <= end + 1.0]
            out[f"hr_mean_{w}m"] = _mean(vs)
            out[f"hr_std_{w}m"] = _std(vs)
            if w == 2:
                out["hr_n_2m"] = float(len(vs))
            if w == 10:
                pts = [(t, v) for t, v in hist if end - 600.0 < t <= end + 1.0]
                out["hr_slope_10m"] = _slope(pts)
                out["hr_min_10m"] = min(vs) if vs else None
                out["hr_max_10m"] = max(vs) if vs else None
    cur = out.get("hr_mean_5m") or out.get("hr_now")
    base = _num(sleep_hr_base)
    out["hr_rel_base"] = (cur - base) if (cur is not None and base is not None) else None
    night = [v for _, v in (getattr(frame, "hr_night", None) or []) if _num(v) is not None]
    if cur is not None and len(night) >= 20:
        out["hr_night_pct"] = sum(1 for v in night if v < cur) / len(night)
        sd = _std(night)
        out["hr_night_z"] = (cur - _mean(night)) / sd if sd and sd > 0 else None
        s = sorted(night)
        out["hr_above_p05"] = cur - s[int(0.05 * (len(s) - 1))]
    src = str(getattr(frame, "hr_source", None) or "").lower()
    if out.get("hr_now") is None and not hist:
        out.update(hr_src_watch=None, hr_src_band=None, hr_src_pod=None)
    else:
        out["hr_src_watch"] = 1.0 if ("watch" in src or "apple" in src) else 0.0
        out["hr_src_band"] = 1.0 if ("verity" in src or "polar" in src or "band" in src) else 0.0
        out["hr_src_pod"] = 1.0 if (not src or "eight" in src or "pod" in src) else 0.0
    return out


def _ibi_stats(ibis: List[float]) -> dict:
    if len(ibis) < 10:
        return {}
    d = [b - a for a, b in zip(ibis, ibis[1:])]
    return {"mean": _mean(ibis), "rmssd": math.sqrt(sum(x * x for x in d) / len(d)),
            "sdnn": _std(ibis), "pnn50": sum(1 for x in d if abs(x) > 50.0) / len(d)}


def _spectral(ibis: List[float]) -> Tuple[Optional[float], Optional[float]]:
    """log(LF/HF) and the HF peak (breathing, per minute) from a beat sequence."""
    if len(ibis) < 120:
        return None, None
    import numpy as np
    x = np.asarray(ibis, dtype=float)
    bt = np.cumsum(x) / 1000.0
    fs = 4.0
    grid = np.arange(bt[0], bt[-1], 1.0 / fs)
    if grid.size < 240:
        return None, None
    y = np.interp(grid, bt, x)
    k = np.arange(y.size)
    y = y - np.polyval(np.polyfit(k, y, 1), k)
    y = y * np.hanning(y.size)
    p = np.abs(np.fft.rfft(y)) ** 2
    f = np.fft.rfftfreq(y.size, 1.0 / fs)
    lf = p[(f >= 0.04) & (f < 0.15)].sum()
    hb = (f >= 0.15) & (f < 0.4)
    hf = p[hb].sum()
    if lf <= 0 or hf <= 0:
        return None, None
    return float(math.log(lf / hf)), float(f[hb][int(np.argmax(p[hb]))] * 60.0)


def _hrv_feats(frame, now) -> dict:
    out = {"hrv_sensor_rmssd": _num(getattr(frame, "hrv", None))}
    rr = []
    for p in getattr(frame, "rr_history", None) or []:
        t, v = _num(p[0]), _num(p[1])
        if t is not None and v is not None and 300.0 <= v <= 2000.0:
            rr.append((t, v))
    if not rr:
        return out
    rr.sort(key=lambda x: x[0])
    end = now if now is not None else rr[-1][0]
    w5 = [v for t, v in rr if end - 300.0 < t <= end + 1.0]
    w2 = [v for t, v in rr if end - 120.0 < t <= end + 1.0]
    out["ibi_n_5m"] = float(len(w5))
    s5, s2 = _ibi_stats(w5), _ibi_stats(w2)
    out["ibi_mean_5m"] = s5.get("mean")
    out["rmssd_5m"] = s5.get("rmssd")
    out["sdnn_5m"] = s5.get("sdnn")
    out["pnn50_5m"] = s5.get("pnn50")
    out["rmssd_2m"] = s2.get("rmssd")
    try:
        out["lf_hf_log_5m"], out["hf_peak_bpm_5m"] = _spectral(w5)
    except Exception:
        pass
    return out


ACTI_WAKE_PIM = 5.0


def _acti_feats(frame, now, ctx) -> dict:
    out: dict = {}
    rows = (ctx or {}).get("acti")
    if not rows and getattr(frame, "activity_units", None) == "counts":
        rows = [(p[0], p[1], None, None, None, None, None, None)
                for p in (getattr(frame, "activity_history", None) or [])]
    if rows:
        rows = [r for r in rows if _num(r[0]) is not None]
        end = now if now is not None else max(float(r[0]) for r in rows)

        def col(i, w):
            return [_num(r[i]) for r in rows if end - 60.0 * w < float(r[0]) <= end + 1.0
                    and len(r) > i and _num(r[i]) is not None]
        p1, p5, p30 = col(1, 1), col(1, 5), col(1, 30)
        out["acti_n_5m"] = float(len(p5))
        if p5 or p30:
            out["pim_sum_1m"] = sum(p1)
            out["pim_sum_5m"] = sum(p5)
            out["pim_sum_30m"] = sum(p30)
            out["pim_max_5m"] = max(p5) if p5 else None
            z, ma, sd, pm = col(2, 5), col(3, 5), col(4, 5), col(5, 5)
            out["zcm_sum_5m"] = sum(z) if z else None
            out["mad_mean_5m"] = _mean(ma)
            out["std_mean_5m"] = _mean(sd)
            out["pmax_max_5m"] = max(pm) if pm else None
            g, mk = col(6, 5), col(7, 5)
            out["gait_5m"] = sum(1.0 for x in g if x) if g else None
            out["marker_5m"] = sum(1.0 for x in mk if x) if mk else None
            moved = [float(r[0]) for r in rows if _num(r[1]) is not None
                     and float(r[1]) >= ACTI_WAKE_PIM and end - 1800.0 < float(r[0]) <= end + 1.0]
            out["still_min"] = (end - max(moved)) / 60.0 if moved else 30.0
    out["movement_index"] = _num(getattr(frame, "movement", None))
    pod = (ctx or {}).get("pod") or {}
    out["movement_is_bed"] = (1.0 if pod.get("bed_live") else 0.0) if pod else None
    off = getattr(frame, "wearable_off_arm", None)
    out["wearable_off_arm"] = 1.0 if off else (0.0 if (getattr(frame, "hr_history", None)) else None)
    return out


def _sonar_feats(now, ctx) -> dict:
    """The phone's sonar movement reading (``ctx["sonar_movement"]``: handed over by the daemon
    only while no worn wrist band sends counts). Stale or absent -> the missing flag alone."""
    out: dict = {"sonar_move_missing": 1.0}
    mv = (ctx or {}).get("sonar_movement") or {}
    t = _num(mv.get("t")) if isinstance(mv, dict) else None
    if t is None or now is None or abs(now - t) > 180.0 or mv.get("source") != "phone_sonar":
        return out
    idx = _num(mv.get("index"))
    if idx is None:
        return out
    out["sonar_move"] = idx
    out["sonar_moving_frac"] = _num(mv.get("moving_frac"))
    ss = _num(mv.get("still_s"))
    out["sonar_still_min"] = None if ss is None else min(ss, 1800.0) / 60.0
    out["sonar_move_missing"] = 0.0
    return out


def _breath_feats(frame, now, ctx) -> dict:
    out: dict = {}
    br = (ctx or {}).get("breathing") or {}
    if br:
        out["br_rate"] = _num(br.get("rate_bpm"))
        out["br_cv"] = _num(br.get("cv"))
        out["br_quality"] = _num(br.get("quality"))
        t = _num(br.get("t"))
        out["br_age_s"] = (now - t) if (t is not None and now is not None) else None
        src = str(br.get("source") or "")
        out["br_src_wrist"] = 1.0 if src.startswith("wrist") else 0.0
        out["br_src_sonar"] = 1.0 if src == "sonar" else 0.0
    out["resp_rate_frame"] = _num(getattr(frame, "respiratory_rate", None))
    rs = getattr(frame, "respiratory_rate_source", None)
    out["resp_src_bed_live"] = None if out["resp_rate_frame"] is None else (
        1.0 if rs == "pod_live" else 0.0)
    pod = (ctx or {}).get("pod") or {}
    out["bed_breath_regularity"] = _num(pod.get("breath_regularity"))
    post = (ctx or {}).get("posture") or {}
    out["wrist_pitch"] = _num(post.get("pitch"))
    out["wrist_roll"] = _num(post.get("roll"))
    out["wrist_turn_deg_5m"] = _num(post.get("turn_deg"))
    return out


_EV_KINDS = ("snore", "cough", "speech", "noise_spike", "pickup", "breath_pause", "turn")


def _event_feats(now, ctx) -> dict:
    out: dict = {}
    evs = (ctx or {}).get("events")
    if evs is None:
        return out
    parsed = []
    for e in evs:
        t = _unix(e.get("ts")) if isinstance(e, dict) else None
        if t is not None:
            parsed.append((t, e.get("kind"), _num(e.get("value"))))
    end = now if now is not None else (max((t for t, _, _ in parsed), default=0.0))

    def n(kind, w):
        return float(sum(1 for t, k, _ in parsed if k == kind and -30.0 <= end - t <= 60.0 * w))
    for k, w in (("snore", 2), ("snore", 10), ("cough", 10), ("speech", 2), ("speech", 10),
                 ("noise_spike", 10), ("pickup", 2), ("pickup", 10), ("breath_pause", 10),
                 ("turn", 10)):
        out[f"{k}_{w}m"] = n(k, w)
    lv = [(t, v) for t, k, v in parsed if k == "noise_level" and v is not None]
    out["noise_db_last"] = lv[-1][1] if lv else None
    out["noise_db_mean_10m"] = _mean([v for t, v in lv if end - t <= 600.0])
    out["ev_awake"] = 1.0 if any(k in ("pickup", "speech") and -30.0 <= end - t <= 120.0
                                 for t, k, _ in parsed) else 0.0
    out["ev_snore"] = 1.0 if any(k == "snore" and -30.0 <= end - t <= 180.0
                                 for t, k, _ in parsed) else 0.0
    loud = (ctx or {}).get("loudness")
    if loud:
        vals = [v for t, v in loud if end - 60.0 < t <= end + 1.0]
        if vals:
            out["loud_mean_1m"] = _mean(vals)
            out["loud_max_1m"] = max(vals)
            out["loud_std_1m"] = _std(vals)
    return out


def _evidence_breath(now, ctx) -> dict:
    br = (ctx or {}).get("breathing") or {}
    cv, t = _num(br.get("cv")), _num(br.get("t"))
    if cv is None or t is None or now is None or abs(now - t) > 180.0:
        return {"ev_breath_regular": None if not br else 0.0,
                "ev_breath_irregular": None if not br else 0.0}
    return {"ev_breath_regular": 1.0 if cv <= 0.10 else 0.0,
            "ev_breath_irregular": 1.0 if cv >= 0.30 else 0.0}


_POD_STAGE = {"awake": "awake", "wake": "awake", "out": "awake", "light": "light",
              "deep": "deep", "rem": "rem"}


def _pod_feats(frame, now, ctx) -> dict:
    out: dict = {}
    pod = (ctx or {}).get("pod") or {}
    phys = pod.get("phys") or {}
    if phys:
        out["pod_hr"] = _num(phys.get("heart_rate"))
        out["pod_hrv"] = _num(phys.get("hrv"))
        out["pod_rr"] = _num(phys.get("respiratory_rate"))
        st = _unix(phys.get("sample_time"))
        age = (now - st) / 60.0 if (st is not None and now is not None) else None
        out["pod_phys_age_min"] = age
        out["pod_tnt_1h"] = _num(phys.get("tnt_1h"))
        out["pod_short_awakes_1h"] = _num(phys.get("short_awakes_1h"))
        out["pod_snore_s"] = _num(phys.get("snore_s"))
        out["pod_heavy_snore_s"] = _num(phys.get("heavy_snore_s"))
        raw = str(phys.get("stage") or "").lower().split(":")[-1].strip()
        stage = next((v for k, v in _POD_STAGE.items() if k in raw), None) if raw else None
        out.update(_onehot(stage, CLASSES, "pod_stage_"))
        out["pod_stage_age_min"] = age if stage is not None else None
    pres = getattr(frame, "presence", None)
    out["pod_presence"] = None if pres is None else (1.0 if pres else 0.0)
    out["pod_session_gap_min"] = _num(pod.get("session_gap_min"))
    out["bed_temp_f"] = _num(getattr(frame, "bed_temp_f", None))
    out["room_temp_pod_f"] = _num(getattr(frame, "room_temp_f", None))
    dl, tl = _num(getattr(frame, "device_level", None)), _num(getattr(frame, "target_level", None))
    out["device_level"], out["target_level"] = dl, tl
    out["level_gap"] = (tl - dl) if (dl is not None and tl is not None) else None
    out["room_temp_est_f"] = _num(getattr(frame, "room_temp_est_f", None))
    return out


def _bed_feats(now, ctx) -> dict:
    """The bed's own record, staged at the time it was measured and carried to now."""
    m = (_LIVE_MODEL or {}).get("bed")
    series = (((ctx or {}).get("pod") or {}).get("phys") or {}).get("series")
    if not m or not series or now is None:
        return {}
    from sleepctl.ml.bed_stager import answer
    p = answer(m, series, now)
    return {f"bed_p_{c}": v for c, v in p.items()} if p else {}


def _health_feats(now, ctx) -> dict:
    out: dict = {}
    h = (ctx or {}).get("health") or {}
    for metric, name in (("blood_oxygen_saturation", "ah_spo2"), ("respiratory_rate", "ah_rr"),
                         ("heart_rate_variability", "ah_hrv"), ("heart_rate", "ah_hr")):
        rec = h.get(metric)
        if rec:
            t, v = _num(rec[0]), _num(rec[1])
            out[name] = v
            out[f"{name}_age_h"] = (now - t) / 3600.0 if (t is not None and now is not None) else None
    out["ah_wrist_temp_dev"] = _num(h.get("wrist_temp_dev"))
    return out


def _context_feats(now, ctx) -> dict:
    out: dict = {}
    c = (ctx or {}).get("context") or {}
    for k in ("caffeine", "alcohol", "workout_intensity", "steps", "stress", "illness",
              "outdoor_temp_f", "sleep_opportunity_min"):
        out[k] = _num(c.get(k))
    wt = _unix(c.get("workout_timing"))
    out["hours_since_workout"] = ((now - wt) / 3600.0 if (wt is not None and now is not None
                                                          and 0 <= now - wt <= 36 * 3600) else None)
    room = (ctx or {}).get("climate") or {}
    out["room_climate_f"] = _num(room.get("temp_f"))
    out["room_humidity"] = _num(room.get("humidity"))
    out["room_co2"] = _num(room.get("co2_ppm"))
    return out


def _stack_feats(frame, cfg, sleep_hr_base, recent, mss, mso, planned) -> Tuple[dict, dict]:
    """Every live source's own answer this tick (cached runs: no extra network passes)."""
    from sleepctl.controller import state_estimator as se
    out: dict = {}
    src: dict = {}
    t = getattr(cfg, "tunables", None)
    try:
        if str(getattr(t, "live_stager", "openvitals")).lower() == "openvitals":
            hr = getattr(frame, "hr_night", None)
            start = getattr(frame, "night_start_unix", None)
            ts = getattr(frame, "timestamp", None)
            ov = se.live_openvitals() if (hr and start is not None and ts is not None) else None
            res = ov.predict(hr, float(start), ts.timestamp()) if ov is not None else None
            if res is not None:
                from sleepctl.ml.openvitals.live import _classes
                names = ["awake" if c in ("wake", "awake") else c for c in _classes()]
                p = dict(zip(names, res[2]))
                for c in CLASSES:
                    out[f"ov_p_{c}"] = _num(p.get(c))
                src["openvitals"] = "awake" if res[0] in ("wake", "awake") else res[0]
    except Exception:
        pass
    try:
        ecg = se._sleepecg_live(frame, cfg)
        if ecg is not None:
            pw, prem, pn = (list(ecg[2]) + [None, None, None])[:3]
            out.update(ecg_p_wake=_num(pw), ecg_p_rem=_num(prem), ecg_p_nrem=_num(pn))
            src["sleepecg"] = "awake" if ecg[0] == "wake" else ecg[0]
    except Exception:
        pass
    try:
        stager = se._get_stager() if getattr(t, "use_learned_stager", True) else None
        hr_s = se._hr_series(recent, frame) if stager is not None else []
        if stager is not None and len(hr_s) >= int(getattr(t, "stager_min_hr_samples", 5)):
            act = se._activity_series(recent, frame) if getattr(t, "stager_use_motion", False) else None
            est = stager.predict(hr_s, activity_samples=act, minutes_since_start=mss,
                                 minutes_since_onset=mso, smooth=False,
                                 ibi_samples=getattr(frame, "rr_history", None) or None,
                                 total_minutes=planned)
            if est is not None:
                for c, k in (("wake", "st_p_wake"), ("light", "st_p_light"),
                             ("deep", "st_p_deep"), ("rem", "st_p_rem")):
                    out[k] = _num(est.probs.get(c))
                out["st_hrv_variant"] = 1.0 if getattr(est, "variant", "hr") in ("hrv", "hrvonly") else 0.0
                src["bundled"] = "awake" if est.stage_label == "wake" else est.stage_label
    except Exception:
        pass
    try:
        if t is not None:
            h = se.estimate_stage_from_vitals(
                frame, sleep_hr_base, recent,
                awake_movement=t.est_stage_awake_movement, awake_hr_delta=t.est_stage_awake_hr_delta,
                deep_hr_delta=t.est_stage_deep_hr_delta, deep_movement=t.est_stage_deep_movement,
                deep_sustain=t.est_stage_deep_sustain, max_conf=t.est_stage_max_conf)
            if h is not None:
                lab = h[0].value
                out.update(_onehot(lab, ("awake", "light", "deep"), "heur_"))
                out["heur_conf"] = _num(h[1])
                src["heuristic"] = lab
    except Exception:
        pass
    return out, src


def compute_epoch(frame, sleep_hr_base=None, recent=None, cfg=None, *, minutes_since_start=None,
                  minutes_since_onset=None, planned_night_min=None) -> Tuple[Dict[str, Optional[float]], dict]:
    """THE feature function: ``({name: value|None} in FEATURE_NAMES order, {source: stage})``.
    Each group fails soft to None; rounding is applied here, before any use. Stamps the frame
    (``stage_features`` / ``stage_sources``) so the daemon logs exactly this vector."""
    ctx = getattr(frame, "stage_ctx", None) or {}
    now = _now_unix(frame, ctx)
    mss, mso, planned = _num(minutes_since_start), _num(minutes_since_onset), _num(planned_night_min)
    raw: dict = {}
    for fn in (lambda: _clock_feats(now, mss, mso, planned, ctx),
               lambda: _hr_feats(frame, now, sleep_hr_base),
               lambda: _hrv_feats(frame, now),
               lambda: _acti_feats(frame, now, ctx),
               lambda: _breath_feats(frame, now, ctx),
               lambda: _sonar_feats(now, ctx),
               lambda: _event_feats(now, ctx),
               lambda: _evidence_breath(now, ctx),
               lambda: _pod_feats(frame, now, ctx),
               lambda: _bed_feats(now, ctx),
               lambda: _health_feats(now, ctx),
               lambda: _context_feats(now, ctx)):
        try:
            raw.update(fn() or {})
        except Exception:
            pass
    sources: dict = {}
    try:
        st, sources = _stack_feats(frame, cfg, sleep_hr_base, recent or [], mss, mso, planned)
        raw.update(st)
    except Exception:
        pass
    feats = {n: _r(raw.get(n)) for n in FEATURE_NAMES}
    try:
        frame.stage_features = feats
        frame.stage_sources = sources
    except Exception:
        pass
    return feats, sources


def has_core_signal(feats: Dict[str, Optional[float]]) -> bool:
    """Enough for a live call: a heart rate, or a live source's answer."""
    return any(feats.get(k) is not None for k in ("hr_mean_5m", "hr_now", "ov_p_light",
                                                   "st_p_light", "pod_hr"))


# ------------------------------------------------------------------------------ the model
def _vector(feats: Dict[str, Optional[float]], names: Sequence[str]):
    import numpy as np
    return np.array([feats.get(n) if feats.get(n) is not None else np.nan for n in names],
                    dtype=float)


def _fit_prep(X):
    import numpy as np
    finite = np.isfinite(X)
    keep = np.where(finite.any(axis=0))[0]
    Xk = X[:, keep]
    med = np.nanmedian(Xk, axis=0)
    lo = np.nanpercentile(Xk, 1, axis=0)
    hi = np.nanpercentile(Xk, 99, axis=0)
    miss_rate = 1.0 - finite[:, keep].mean(axis=0)
    miss = np.where((miss_rate > 0.0) & (miss_rate < 1.0))[0]
    F = np.where(np.isfinite(Xk), Xk, med)
    F = np.clip(F, lo, hi)
    mu = F.mean(axis=0)
    sd = F.std(axis=0)
    sd = np.where(sd > 1e-9, sd, 1.0)
    return {"keep": keep.tolist(), "med": med.tolist(), "lo": lo.tolist(), "hi": hi.tolist(),
            "mu": mu.tolist(), "sd": sd.tolist(), "miss": miss.tolist()}


def _apply_prep(X, prep):
    import numpy as np
    keep = np.asarray(prep["keep"], dtype=int)
    Xk = X[:, keep] if X.ndim == 2 else X[None, keep]
    med, lo, hi = (np.asarray(prep[k], dtype=float) for k in ("med", "lo", "hi"))
    mu, sd = np.asarray(prep["mu"], dtype=float), np.asarray(prep["sd"], dtype=float)
    fin = np.isfinite(Xk)
    F = np.clip(np.where(fin, Xk, med), lo, hi)
    Z = (F - mu) / sd
    M = (~fin[:, np.asarray(prep["miss"], dtype=int)]).astype(float)
    return np.hstack([Z, M])


def _softmax(Z):
    import numpy as np
    Z = Z - Z.max(axis=1, keepdims=True)
    E = np.exp(Z)
    return E / E.sum(axis=1, keepdims=True)


def _fit_lr(D, y, l2: float = 0.02, iters: int = 250, lr: float = 0.08, power: float = 1.0):
    """Class-weighted multinomial logistic regression (Adam). ``y`` = class indices; ``power``
    tempers the weights."""
    import numpy as np
    n, d = D.shape
    K = len(CLASSES)
    Y = np.zeros((n, K))
    Y[np.arange(n), y] = 1.0
    counts = Y.sum(axis=0)
    cw = np.where(counts > 0, n / (K * np.maximum(counts, 1.0)), 0.0)
    cw = np.clip(cw, 0.0, 5.0)
    if power != 1.0:
        cw = np.where(counts > 0, cw ** power, 0.0)
    w = cw[y]
    wsum = max(float(w.sum()), 1e-9)
    W = np.zeros((d, K))
    b = np.log((counts + 1.0) / (n + K))
    mW, vW, mb, vb = np.zeros_like(W), np.zeros_like(W), np.zeros_like(b), np.zeros_like(b)
    b1, b2, eps = 0.9, 0.999, 1e-8
    for it in range(1, iters + 1):
        P = _softmax(D @ W + b)
        G = (P - Y) * (w / wsum)[:, None]
        gW = D.T @ G + l2 * W
        gb = G.sum(axis=0)
        mW = b1 * mW + (1 - b1) * gW
        vW = b2 * vW + (1 - b2) * gW * gW
        mb = b1 * mb + (1 - b1) * gb
        vb = b2 * vb + (1 - b2) * gb * gb
        W -= lr * (mW / (1 - b1 ** it)) / (np.sqrt(vW / (1 - b2 ** it)) + eps)
        b -= lr * (mb / (1 - b1 ** it)) / (np.sqrt(vb / (1 - b2 ** it)) + eps)
    return W, b


def fit_model(X, y, names: Sequence[str], power: float = 1.0) -> dict:
    """``X`` (n x len(names), NaN = absent), ``y`` class indices -> a JSON-able model."""
    prep = _fit_prep(X)
    D = _apply_prep(X, prep)
    W, b = _fit_lr(D, y, power=power)
    return {"version": MODEL_VERSION, "names": list(names), "prep": prep,
            "W": [[round(float(v), 6) for v in r] for r in W], "b": [round(float(v), 6) for v in b],
            "classes": list(CLASSES)}


def _proba_matrix(model: dict, X):
    import numpy as np
    D = _apply_prep(X, model["prep"])
    return _softmax(D @ np.asarray(model["W"], dtype=float) + np.asarray(model["b"], dtype=float))


def predict_proba(features: Dict[str, Optional[float]], model: Optional[dict] = None
                  ) -> Optional[Dict[str, float]]:
    """``{stage: p}`` for one epoch's feature dict, from ``model`` (default: the live one)."""
    m = model if model is not None else _LIVE_MODEL
    if not m or "W" not in m:
        return None
    x = _vector(features, m["names"])[None, :]
    p = _proba_matrix(m, x)[0]
    return {c: float(p[i]) for i, c in enumerate(m.get("classes") or CLASSES)}


def decide(probs: Dict[str, float]) -> str:
    return max(CLASSES, key=lambda c: probs.get(c, 0.0))


# ------------------------------------------------------------------------------ over time
def transitions(nights: List[dict]) -> List[List[float]]:
    """P(next epoch's stage | this one's) from the reference, lightly smoothed."""
    import numpy as np
    C = np.full((4, 4), 0.5) + 10.0 * np.eye(4)
    for n in nights:
        t, y = n["t"], n["y"]
        for k in np.where(np.abs(np.diff(t) - EPOCH_S) < 1.0)[0]:
            C[y[k], y[k + 1]] += 1.0
    return [[round(float(v), 6) for v in row] for row in C / C.sum(axis=1, keepdims=True)]


def carry(q, trans, epochs: int):
    """``q`` moved ``epochs`` epochs on by how stages follow each other."""
    import numpy as np
    out = np.asarray(q, dtype=float) @ np.linalg.matrix_power(np.asarray(trans, dtype=float), epochs)
    return out / out.sum()


class StageFilter:
    """A causal filter over the model's answers: what the stage was, moved on by how stages
    follow each other, then updated by this epoch. One per night of epochs, in order; asking
    again within the same epoch replaces that epoch's answer."""

    def __init__(self, smooth: dict) -> None:
        import numpy as np
        self.A = np.asarray(smooth["trans"], dtype=float)
        self.beta = float(smooth["beta"])
        self.max_gap = SMOOTH_MAX_GAP
        self.prev = self.cur = None                     # (epoch number, probabilities)

    def step(self, unix: float, p):
        import numpy as np
        e = int(math.floor(float(unix) / EPOCH_S))
        if self.cur is not None and self.cur[0] != e:
            self.prev = self.cur
        base = self.prev
        p = np.asarray(p, dtype=float)
        if base is None or not 0 < e - base[0] <= self.max_gap:
            q = p
        else:
            q = carry(base[1], self.A, e - base[0]) \
                * np.power(np.maximum(p, 1e-6), self.beta)
            q = q / q.sum()
        self.cur = (e, q)
        return q


def _smoothed(P, t, smooth: Optional[dict]):
    import numpy as np
    if not smooth:
        return P
    f = StageFilter(smooth)
    return np.vstack([f.step(u, p) for u, p in zip(t, P)])


# ------------------------------------------------------------------------------ live
_LIVE_MODEL: Optional[dict] = None
_LIVE_FILTER: Optional[StageFilter] = None


def set_live_model(model: Optional[dict]) -> None:
    """The model in use. The filter's memory survives a re-read of the same model (every
    30 min) and starts afresh with a new one."""
    global _LIVE_MODEL, _LIVE_FILTER
    old, new = (_LIVE_MODEL or {}).get("smooth"), (model or {}).get("smooth")
    if old != new or _LIVE_FILTER is None:
        try:
            _LIVE_FILTER = StageFilter(new) if new else None
        except Exception:
            _LIVE_FILTER = None
    _LIVE_MODEL = model


def _live_probs(feats: Dict[str, Optional[float]], now: Optional[float]
                ) -> Optional[Dict[str, float]]:
    """The live model's answer now, filtered over the night when the model asks for it."""
    p = predict_proba(feats, _LIVE_MODEL)
    if not p or _LIVE_FILTER is None or now is None or not has_core_signal(feats):
        return p
    try:
        q = _LIVE_FILTER.step(now, [p.get(c, 0.0) for c in CLASSES])
        return {c: float(q[i]) for i, c in enumerate(CLASSES)}
    except Exception:
        return p


def quiet_probs(frame, cfg=None) -> Optional[Dict[str, float]]:
    """``{stage: p}`` for a tick with no heart rate, from breathing, movement, the phone and
    the clock -- only once that model has beaten the clock alone on held-out nights."""
    q = (_LIVE_MODEL or {}).get("quiet")
    feats = getattr(frame, "stage_features", None)
    if not q or not q.get("enabled") or not feats \
            or not getattr(getattr(cfg, "tunables", None), "personal_stager_live", True):
        return None
    if all(feats.get(k) is None for k in ("resp_rate_frame", "br_rate", "sonar_move",
                                          "movement_index")):
        return None                                     # only the clock: that is the prior's job
    try:
        return predict_proba(feats, q.get("model"))
    except Exception:
        return None


def refresh_live_model(conn) -> Optional[dict]:
    """Load the stored model (the daemon calls this every 30 min). Shadow models load too:
    they still predict for the log; only ``enabled`` ones answer live."""
    rec = _kv_get(conn)
    model = (rec or {}).get("model")
    if model:
        model = dict(model)
        model["enabled"] = bool((rec or {}).get("enabled"))
    set_live_model(model or None)
    return _LIVE_MODEL


def leads_live(cfg) -> bool:
    """True while the stored model has passed its gate and the kill switch is on."""
    m = _LIVE_MODEL
    t = getattr(cfg, "tunables", None)
    return bool(m and m.get("enabled") and getattr(t, "personal_stager_live", True))


def live_estimate(frame, sleep_hr_base, recent, cfg, *, minutes_since_start=None,
                  minutes_since_onset=None, planned_night_min=None):
    """The ONE call from ``estimate_sleep_stage``. Always computes and stamps the epoch's
    features (for the log); returns ``(SleepStage, conf, "personal")`` only when the stored
    model passed its gate, the kill switch (``personal_stager_live`` tunable) is on and the
    epoch has a core signal; else None (the live chain answers, unchanged)."""
    feats, _ = compute_epoch(frame, sleep_hr_base, recent, cfg,
                             minutes_since_start=minutes_since_start,
                             minutes_since_onset=minutes_since_onset,
                             planned_night_min=planned_night_min)
    m = _LIVE_MODEL
    t = getattr(cfg, "tunables", None)
    if not m or not m.get("enabled") or not bool(getattr(t, "personal_stager_live", True)):
        return None
    if not has_core_signal(feats):
        return None
    probs = _live_probs(feats, _now_unix(frame, getattr(frame, "stage_ctx", None) or {}))
    if not probs:
        return None
    from sleepctl.models import SleepStage
    lab = decide(probs)
    cap = float(getattr(t, "est_model_conf_cap", DEFAULT_CONF_CAP) or DEFAULT_CONF_CAP)
    conf = round(min(probs[lab], cap), 3)
    try:
        frame.personal_est = (lab, conf, probs)
    except Exception:
        pass
    try:
        from sleepctl.controller.stage_prior import Est
        return Est(SleepStage(lab), conf, "personal", probs)   # probabilities gate steering
    except Exception:
        return (SleepStage(lab), conf, "personal")


# ------------------------------------------------------------------------------ the log
def _row_values(raw: str, version: int) -> Dict[str, Optional[float]]:
    names = _FEATURE_SETS.get(int(version or 0))
    if not names:
        return {}
    vals = json.loads(raw)
    return {n: (None if v is None else float(v)) for n, v in zip(names, vals)}


def log_epoch(conn, *, night_date: str, now_unix: float, ts_local: str, feats: dict,
              sources: dict, final_stage, final_source, final_conf, estimator_ran: bool,
              personal: Optional[Tuple[str, float]] = None, personal_live: bool = False) -> None:
    epoch = math.floor(float(now_unix) / EPOCH_S) * EPOCH_S
    conn.execute(
        "INSERT OR REPLACE INTO stage_features (night_date, epoch_unix, ts, version, "
        "estimator_ran, final_stage, final_source, final_conf, personal_stage, personal_conf, "
        "personal_live, sources, features) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (night_date, epoch, ts_local, FEATURE_VERSION, 1 if estimator_ran else 0,
         final_stage, final_source, _r(final_conf),
         personal[0] if personal else None, _r(personal[1]) if personal else None,
         1 if personal_live else 0,
         json.dumps(sources or {}, separators=(",", ":")),
         json.dumps([feats.get(n) for n in FEATURE_NAMES], separators=(",", ":"))))
    conn.commit()


def logged_epochs(conn, lo: Optional[float] = None, hi: Optional[float] = None,
                  night_date: Optional[str] = None) -> Dict[float, dict]:
    """``{epoch_unix: {night_date, features, final_stage, ...}}`` from the log ({} when the
    table is missing)."""
    q = ("SELECT night_date, epoch_unix, version, estimator_ran, final_stage, final_source, "
         "final_conf, personal_stage, personal_conf, personal_live, sources, features "
         "FROM stage_features WHERE 1=1")
    args: list = []
    if night_date is not None:
        q += " AND night_date = ?"
        args.append(night_date)
    if lo is not None:
        q += " AND epoch_unix >= ?"
        args.append(float(lo))
    if hi is not None:
        q += " AND epoch_unix <= ?"
        args.append(float(hi))
    try:
        rows = conn.execute(q + " ORDER BY epoch_unix", args).fetchall()
    except Exception:
        return {}
    out = {}
    for r in rows:
        try:
            out[float(r[1])] = {
                "night_date": r[0], "estimator_ran": bool(r[3]), "final_stage": r[4],
                "final_source": r[5], "final_conf": r[6], "personal_stage": r[7],
                "personal_conf": r[8], "personal_live": bool(r[9]),
                "sources": json.loads(r[10] or "{}"), "features": _row_values(r[11], r[2])}
        except Exception:
            continue
    return out


def prune(conn, keep_nights: int = KEEP_NIGHTS) -> int:
    try:
        rows = conn.execute("SELECT DISTINCT night_date FROM stage_features "
                            "ORDER BY night_date DESC").fetchall()
    except Exception:
        return 0
    if len(rows) <= keep_nights:
        return 0
    cutoff = rows[keep_nights - 1][0]
    cur = conn.execute("DELETE FROM stage_features WHERE night_date < ?", (cutoff,))
    conn.commit()
    return cur.rowcount or 0


class EpochLogger:
    """The daemon's side: gathers what is not on the frame (``before_decide``) and writes the
    epoch's row (``after_decide``). Every piece fails soft; the DB reads are cached so a tick
    costs a handful of indexed queries."""

    MODEL_REFRESH_S = 1800.0

    def __init__(self) -> None:
        self._cache: Dict[str, Tuple[float, object]] = {}
        self._schema_ok = False
        self._pruned_at = -1e18

    def _cached(self, key: str, ttl: float, fn):
        mono = time.monotonic()
        hit = self._cache.get(key)
        if hit is not None and mono - hit[0] < ttl:
            return hit[1]
        try:
            val = fn()
        except Exception:
            val = None
        self._cache[key] = (mono, val)
        return val

    # --- context gathering (before the controller decides) ---------------------------------
    def before_decide(self, conn, frame, now, *, client=None, context=None, breathing=None,
                      night_events=None, sonar_movement=None) -> dict:
        now_unix = now.timestamp() if isinstance(now, datetime) else float(now)
        self._cached("model", self.MODEL_REFRESH_S, lambda: refresh_live_model(conn) or True)
        ctx: dict = {"now_unix": now_unix, "breathing": breathing,
                     "sonar_movement": sonar_movement,
                     "events": list(night_events) if night_events is not None else None}
        for key, fn in (("pod", lambda: self._pod(client, now_unix)),
                        ("acti", lambda: self._cached("acti", 20.0, lambda: _acti_rows(conn, now_unix))),
                        ("loudness", lambda: self._cached("loud", 20.0, lambda: _loudness(conn, now_unix))),
                        ("posture", lambda: self._cached("posture", 60.0, lambda: _posture(conn, now_unix))),
                        ("health", lambda: self._cached("health", 300.0, lambda: _health_latest(conn, now_unix))),
                        ("climate", lambda: self._cached("climate", 300.0, lambda: _climate(conn))),
                        ("circadian", lambda: self._cached("circ", 3600.0, lambda: _circadian(conn))),
                        ("history", lambda: self._cached("hist", 3600.0, lambda: _history(conn, now_unix))),
                        ("context", lambda: _context_dict(context))):
            try:
                ctx[key] = fn()
            except Exception:
                ctx[key] = None
        try:
            frame.stage_ctx = ctx
        except Exception:
            pass
        return ctx

    @staticmethod
    def _pod(client, now_unix) -> Optional[dict]:
        if client is None:
            return None
        out = {"phys": dict(getattr(client, "_physiology", None) or {})}
        try:
            fn = getattr(client, "bed_movement_live", None)
            out["bed_live"] = bool(fn()) if fn is not None else False
        except Exception:
            out["bed_live"] = False
        try:
            live = getattr(client, "live", None)
            b = live.breathing() if live is not None else None
            out["breath_regularity"] = (b or {}).get("regularity")
        except Exception:
            pass
        try:
            out["session_gap_min"] = (getattr(client, "sensor_inventory", None) or {}).get("session_gap_min")
        except Exception:
            pass
        return out

    # --- the row (after the controller decided) ---------------------------------------------
    def after_decide(self, conn, frame, now, *, night_date: str, controller=None, cfg=None,
                     session_running: bool = True) -> Optional[dict]:
        if not session_running or frame is None:
            return None
        if not self._schema_ok:
            ensure_schema(conn)
            self._schema_ok = True
        feats = getattr(frame, "stage_features", None)
        sources = getattr(frame, "stage_sources", None) or {}
        ran = feats is not None
        if feats is None:
            mss = mso = None
            try:
                be = getattr(controller, "_bed_entry_time", None)
                so = getattr(controller, "_sleep_onset_time", None)
                mss = (now - be).total_seconds() / 60.0 if be is not None else None
                mso = (now - so).total_seconds() / 60.0 if so is not None else None
            except Exception:
                pass
            feats, sources = compute_epoch(frame, None, [], cfg, minutes_since_start=mss,
                                           minutes_since_onset=mso)
        stage = getattr(frame, "stage", None)
        stage_v = getattr(stage, "value", stage)
        src = getattr(frame, "stage_source", None) or ("sensor" if stage_v not in (None, "unknown") else None)
        pe = getattr(frame, "personal_est", None)
        live = pe is not None and str(src or "").startswith("personal")
        personal = (pe[0], pe[1]) if pe is not None else None
        if personal is None and _LIVE_MODEL:
            try:
                pr = _live_probs(feats, now.timestamp() if isinstance(now, datetime)
                                 else float(now))
                if pr:
                    lab = decide(pr)
                    personal = (lab, pr[lab])
            except Exception:
                personal = None
        now_unix = now.timestamp() if isinstance(now, datetime) else float(now)
        ts_local = (now if isinstance(now, datetime) else datetime.fromtimestamp(now_unix)
                    ).replace(microsecond=0).isoformat()
        log_epoch(conn, night_date=night_date, now_unix=now_unix, ts_local=ts_local, feats=feats,
                  sources=sources, final_stage=stage_v, final_source=src,
                  final_conf=getattr(frame, "stage_confidence", None), estimator_ran=ran,
                  personal=personal, personal_live=bool(live))
        mono = time.monotonic()
        if mono - self._pruned_at > 6 * 3600:
            self._pruned_at = mono
            prune(conn)
        return feats


# --- context readers (each returns None on any failure; cached by EpochLogger) -------------
def _iso(unix: float) -> str:
    return datetime.fromtimestamp(unix, timezone.utc).isoformat()


def _acti_rows(conn, now_unix) -> Optional[list]:
    """The wrist's counts for the last 30 min: (t, pim, zcm, mad, std, pmax, gait, marker)."""
    lo = _iso(now_unix - 1830.0)
    try:
        rows = conn.execute("SELECT ts, pim, zcm, mad, std, pmax, gait, marker FROM actigraphy "
                            "WHERE ts >= ? ORDER BY ts", (lo,)).fetchall()
    except Exception:
        rows = conn.execute("SELECT ts, pim, zcm, mad, std, pmax, NULL, NULL FROM actigraphy "
                            "WHERE ts >= ? ORDER BY ts", (lo,)).fetchall()
    out = []
    for r in rows:
        t = _unix(r[0])
        if t is not None and t <= now_unix + 5.0:
            out.append((t,) + tuple(r[1:]))
    return out or None


def _loudness(conn, now_unix) -> Optional[list]:
    from sleepctl.learning import biosignals
    out = []
    for c in biosignals.chunks(conn, "audio_level", now_unix - 90.0, now_unix):
        rate = float(c.get("rate_hz") or 1.0)
        for i, v in enumerate(c.get("values") or []):
            t = float(c["t0"]) + i / rate
            fv = _num(v)
            if fv is not None and now_unix - 90.0 <= t <= now_unix + 1.0:
                out.append((t, fv))
    return out or None


def _posture(conn, now_unix) -> Optional[dict]:
    from sleepctl.learning import biosignals
    from sleepctl.signals import posture
    st = biosignals._stitch(biosignals.chunks(conn, "wrist_acc_lf", now_unix - 300.0, now_unix),
                            now_unix - 300.0, now_unix)
    if not st or len(st[2]) != 3 or not st[2][0]:
        return None
    t0, rate, ch = st
    ang = [a for a in posture.wrist_angles(t0, rate, *ch, every_s=60.0)
           if now_unix - 330.0 <= a["t"] <= now_unix + 5.0]
    if not ang:
        return None
    vecs = [posture.gravity_vector(a["pitch_deg"], a["roll_deg"]) for a in ang]
    turn = 0.0
    for u, v in zip(vecs, vecs[1:]):
        dot = max(-1.0, min(1.0, sum(x * y for x, y in zip(u, v))))
        turn = max(turn, math.degrees(math.acos(dot)))
    return {"pitch": ang[-1]["pitch_deg"], "roll": ang[-1]["roll_deg"], "turn_deg": turn}


_TEMP_METRICS = ("apple_sleeping_wrist_temperature", "sleeping_wrist_temperature")


def _health_latest(conn, now_unix) -> Optional[dict]:
    """Newest Apple Health reading of each metric that had LANDED by now (received <= now)."""
    now_iso = _iso(now_unix)
    lo_iso = _iso(now_unix - 36 * 3600.0)
    out: dict = {}
    for metric in ("blood_oxygen_saturation", "respiratory_rate", "heart_rate_variability",
                   "heart_rate"):
        r = conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? AND ts >= ? AND "
                         "ts <= ? AND received <= ? ORDER BY ts DESC LIMIT 1",
                         (metric, lo_iso, now_iso, now_iso)).fetchone()
        if r and _unix(r[0]) is not None and _num(r[1]) is not None:
            out[metric] = (_unix(r[0]), float(r[1]))
    rows = conn.execute("SELECT value FROM apple_health WHERE metric IN (?, ?) AND ts <= ? AND "
                        "received <= ? ORDER BY ts DESC LIMIT 15",
                        (*_TEMP_METRICS, now_iso, now_iso)).fetchall()
    vals = [float(r[0]) for r in rows if _num(r[0]) is not None]
    if len(vals) >= 4:
        rest = sorted(vals[1:])
        out["wrist_temp_dev"] = vals[0] - rest[len(rest) // 2]
    return out or None


def _climate(conn) -> Optional[dict]:
    from sleepctl.learning import room_climate
    return room_climate.latest(conn)


def _circadian(conn) -> Optional[dict]:
    from sleepctl.learning import circadian_model
    row = circadian_model.latest(conn)
    return {k: row.get(k) for k in ("cbtmin_clock", "dlmo_clock")} if row else None


def _history(conn, now_unix) -> Optional[dict]:
    """Hours since the last recorded wake, and the 14-night sleep debt (nightly_summaries)."""
    from sleepctl.benchmarks import SLEEP_NEED_MIN
    rows = conn.execute("SELECT date, wake_time, total_sleep_min FROM nightly_summaries "
                        "ORDER BY date DESC LIMIT 14").fetchall()
    if not rows:
        return None
    out: dict = {}
    for r in rows:
        w = _unix(r[1])
        if w is not None and w < now_unix:
            out["hours_awake_before_bed"] = min(48.0, (now_unix - w) / 3600.0)
            break
    debt = [max(0.0, SLEEP_NEED_MIN - float(r[2])) for r in rows if _num(r[2]) is not None]
    out["sleep_debt_min"] = min(600.0, sum(debt)) if debt else None
    return out


def _context_dict(context) -> Optional[dict]:
    if context is None:
        return None
    keys = ("caffeine", "alcohol", "workout_intensity", "workout_timing", "steps", "stress",
            "illness", "outdoor_temp_f", "sleep_opportunity_min")
    return {k: getattr(context, k, None) for k in keys}


# ------------------------------------------------------------------------------ training
def _kv_get(conn) -> Optional[dict]:
    try:
        r = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        return json.loads(r[0]) if r and r[0] else None
    except Exception:
        return None


def _kv_set(conn, value: dict) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                 "SET value = excluded.value", (KV_KEY, json.dumps(value)))
    conn.commit()


def reference_labels(conn) -> Dict[float, str]:
    """``{epoch_unix: stage}`` where the reference is confident: the consensus label (reference
    posterior >= CONF_MIN), else Apple and Eight Sleep agreeing. ({} without the table.)"""
    try:
        from sleepctl.learning.wearable_consensus import ensure_schema, load_report
        ensure_schema(conn)
        from sleepctl.learning.shared_nights import nights as shared_nights
        shared = shared_nights(conn)              # two people in the bed: not this sleeper's signals
        rows = [r[1:] for r in conn.execute(
            "SELECT night_date, epoch_unix, stage, confidence, apple, eightsleep "
            "FROM consensus_hypnogram WHERE COALESCE(fallback, 0) = 0") if r[0] not in shared]
        # a Pod that only echoes Apple agreeing with Apple confirms nothing
        echo = (((load_report(conn) or {}).get("gates") or {}).get("eightsleep")
                or {}).get("echoes_apple")
    except Exception:
        return {}
    out = {}
    for t, stage, conf, apple, eight in rows:
        if stage in CLASSES and (conf is None or float(conf) >= LABEL_CONF_MIN):
            out[float(t)] = stage
        elif not echo and apple in CLASSES and apple == eight:
            out[float(t)] = apple
    # Awake from the app that has proved it catches awakenings Apple sleeps through.
    try:
        from sleepctl.learning.rater_strengths import helper
        app = helper(conn)
        if app:
            for nd, t in conn.execute(
                    f"SELECT night_date, epoch_unix FROM consensus_hypnogram WHERE {app} = 'awake' "
                    "AND apple IS NOT NULL AND COALESCE(fallback, 0) = 0"):
                if nd not in shared:
                    out[float(t)] = "awake"
    except Exception:
        pass
    return out


def chain_fallback(sources: dict) -> Optional[str]:
    """The estimator chain's answer below the overrides and the personal model."""
    for name in ("openvitals", "bundled", "heuristic"):
        if (sources or {}).get(name) in CLASSES:
            return sources[name]
    return None


def _chain_label(row: dict, pod_leads: bool) -> Optional[str]:
    source = str(row.get("final_source") or "")
    if "+marker" in source:
        return None
    if not source.startswith("personal"):
        return row["final_stage"] if row["final_stage"] in CLASSES else None
    if pod_leads:
        for c in CLASSES:
            if row["features"].get(f"pod_stage_{c}") == 1.0:
                return c
    return chain_fallback(row.get("sources"))


def training_nights(conn, labels: Optional[Dict[float, str]] = None) -> List[dict]:
    """Per night: X (features), y (reference), live (the live chain's logged final stage).

    A tapped awakening is wake truth: the epochs within a minute of it are labelled awake
    whatever the reference says. ``live`` is always what the chain WITHOUT this model would
    have said (else, once it leads, it is compared with itself), and None where a marker
    forced the label."""
    import numpy as np
    from sleepctl.learning.wake_truth import declared_events
    labels = reference_labels(conn) if labels is None else labels
    if not labels:
        return []
    rows = logged_epochs(conn)
    marked = set()
    for e in declared_events(conn):
        if e["awake"]:
            first = math.floor((e["t"].timestamp() - 60.0) / EPOCH_S) * EPOCH_S
            marked.update(first + k * EPOCH_S for k in range(5))
    pod_leads = True
    try:
        from sleepctl.learning.live_sources import demote_pod_label
        pod_leads = not demote_pod_label(conn)["demote"]
    except Exception:
        pass
    by_night: Dict[str, list] = {}
    for t, r in rows.items():
        lab = "awake" if t in marked else labels.get(t)
        if lab is None or not r["features"]:
            continue
        by_night.setdefault(r["night_date"], []).append((t, r, lab))
    nights = []
    for nd in sorted(by_night):
        items = by_night[nd]
        ran = [it for it in items if it[1]["estimator_ran"]]
        use = ([it for it in items if it[1]["estimator_ran"] or it[0] in marked]
               if len(ran) >= MIN_NIGHT_EPOCHS else items)
        if len(use) < MIN_NIGHT_EPOCHS:
            continue
        X = np.array([[it[1]["features"].get(n) if it[1]["features"].get(n) is not None
                       else np.nan for n in FEATURE_NAMES] for it in use], dtype=float)
        nights.append({"night_date": nd, "X": X,
                       "t": np.array([it[0] for it in use], dtype=float),
                       "y": np.array([CLASSES.index(it[2]) for it in use], dtype=int),
                       "live": [_chain_label(it[1], pod_leads) for it in use]})
    return nights[-MAX_TRAIN_NIGHTS:]


def _kappa(truth: Sequence[str], pred: Sequence[Optional[str]]) -> Optional[float]:
    from sleepctl.eval.eeg_agreement import cohen_kappa
    pairs = [(a, b) for a, b in zip(truth, pred) if a in CLASSES and b in CLASSES]
    if not pairs:
        return None
    return cohen_kappa([a for a, _ in pairs], [b for _, b in pairs])


def _columns(X, names: Sequence[str]):
    if list(names) == FEATURE_NAMES:
        return X
    return X[:, [FEATURE_NAMES.index(n) for n in names]]


def _names(lean: bool, bed: bool = False) -> List[str]:
    drop = (NIGHT_CONSTANT_GROUPS if lean else ()) + (() if bed else ("stack_bed",))
    return [n for n in FEATURE_NAMES if FEATURE_GROUP[n] not in drop]


def _bed_record(conn, nights: List[dict]) -> Tuple[dict, Optional[dict]]:
    """Put the bed model's held-out answers into ``nights`` (in place, whatever was logged), so
    past nights teach how far to trust it. Returns its report and the model fitted on all."""
    import numpy as np
    from sleepctl.ml import bed_stager
    cols = [FEATURE_NAMES.index(f"bed_p_{c}") for c in CLASSES]
    for n in nights:
        n["X"][:, cols] = np.nan
    try:
        ns = bed_stager.nights(conn, reference_labels(conn))
        ages: Dict[str, list] = {}
        for t, r in sorted(logged_epochs(conn).items()):
            a = (r["features"] or {}).get("pod_phys_age_min")
            if a is not None:
                ages.setdefault(r["night_date"], []).append((t, float(a)))
        got = bed_stager.held_out(ns, ages)
        answers = got.pop("answers")
        for n in nights:
            for k, t in enumerate(n["t"]):
                p = answers.get(float(t))
                if p:
                    n["X"][k, cols] = [_r(p[c]) for c in CLASSES]
        return got, bed_stager.fit(ns)
    except Exception as exc:
        return {"nights": 0, "error": repr(exc)[:200]}, None


def _fit_on(nights: List[dict], names: Sequence[str], power: float = 1.0) -> dict:
    import numpy as np
    X = np.vstack([n["X"][::2] for n in nights])              # neighbours are near-duplicates
    y = np.concatenate([n["y"][::2] for n in nights])
    return fit_model(_columns(X, names), y, names, power=power)


def _held_out(nights: List[dict], names: Sequence[str], power: float = 1.0) -> list:
    """Each night's probabilities from a model that never saw it (None with too few others)."""
    out = []
    for i, nt in enumerate(nights):
        others = nights[:i] + nights[i + 1:]
        out.append(None if len(others) < 2 else
                   _proba_matrix(_fit_on(others, names, power), _columns(nt["X"], names)))
    return out


def tune(nights: List[dict], base: Optional[list] = None) -> dict:
    """``{"config", "adopted", "reason", ...}``: how to fit and read the model. Every candidate
    is scored on held-out nights, and the CHOICE is held out too: each night is judged by the
    candidate the other nights would have picked, so trying twelve cannot win by luck."""
    import numpy as np
    out = {"config": dict(BASE_CONFIG), "adopted": False, "reason": ""}
    if len(nights) < GATE_MIN_NIGHTS:
        out["reason"] = f"{len(nights)} night(s), needs {GATE_MIN_NIGHTS}"
        return out
    if base is not None:
        base = base[-TUNE_MAX_NIGHTS:]
    nights = nights[-TUNE_MAX_NIGHTS:]
    trans = [transitions(nights[:i] + nights[i + 1:]) for i in range(len(nights))]
    truth = [[CLASSES[int(k)] for k in n["y"]] for n in nights]
    asleep = [["awake" if s == "awake" else "light" for s in tr] for tr in truth]
    configs, K, W = [], [], []
    for lean in (False, True):
        for power in TUNE_POWERS:
            plain = not lean and power == 1.0
            P = base if plain and base is not None else _held_out(nights, _names(lean), power)
            for beta in TUNE_SMOOTH:
                k, w = [], []
                for i, n in enumerate(nights):
                    Q = _smoothed(P[i], n["t"], beta and {"trans": trans[i], "beta": beta})
                    pred = [CLASSES[int(c)] for c in Q.argmax(axis=1)]
                    k.append(_kappa(truth[i], pred) or 0.0)
                    w.append(_kappa(asleep[i], ["awake" if s == "awake" else "light"
                                                for s in pred]) or 0.0)
                configs.append({"power": power, "lean": lean, "smooth": beta})
                K.append(k)
                W.append(w)
    K, W, n = np.array(K), np.array(W), len(nights)
    b = configs.index(BASE_CONFIG)
    picks = [int(((K.sum(axis=1) - K[:, i]) / (n - 1)).argmax()) for i in range(n)]
    gains = [float(K[picks[i], i] - K[b, i]) for i in range(n)]
    wake = float(np.mean([W[picks[i], i] - W[b, i] for i in range(n)]))
    best, gain, wins = int(K.mean(axis=1).argmax()), sum(gains) / n, sum(g > 0 for g in gains)
    ok = (best != b and gain >= TUNE_MIN_GAIN and wins > n / 2 and wake >= -TUNE_MAX_WAKE_LOSS)
    out.update({"adopted": bool(ok), "nights": n, "gain": round(gain, 3), "wins": int(wins),
                "wake_gain": round(wake, 3), "kappa_before": round(float(K[b].mean()), 3),
                "kappa_best": round(float(K[best].mean()), 3), "best": configs[best]})
    if ok:
        out["config"] = dict(configs[best])
    out["reason"] = (f"held-out gain {gain:+.3f} over {n} nights, better on {wins}, awake "
                     f"{wake:+.3f}: " + ("adopted" if ok else "the plain model stays"))
    return out


def use_bed(nights: List[dict], cfg: dict) -> dict:
    """``{"used", "reason"}``: does the bed's own record, staged at the time it was measured and
    carried to now (:mod:`sleepctl.ml.bed_stager`), make the model better on held-out nights?"""
    import numpy as np
    out: dict = {"used": False}
    recent = nights[-TUNE_MAX_NIGHTS:]
    col = FEATURE_NAMES.index("bed_p_light")
    have = sum(bool(np.isfinite(n["X"][:, col]).any()) for n in recent)
    if have < GATE_MIN_NIGHTS:
        out["reason"] = f"{have} night(s) with the bed's record, needs {GATE_MIN_NIGHTS}"
        return out
    ks = []
    for bed in (False, True):
        P = _held_out(recent, _names(cfg["lean"], bed), cfg["power"])
        ks.append([])
        for i, n in enumerate(recent):
            Q = _smoothed(P[i], n["t"], cfg["smooth"] and {
                "trans": transitions(recent[:i] + recent[i + 1:]), "beta": cfg["smooth"]})
            ks[-1].append(_kappa([CLASSES[int(c)] for c in n["y"]],
                                 [CLASSES[int(c)] for c in Q.argmax(axis=1)]) or 0.0)
    gains = [b - a for a, b in zip(*ks)]
    gain, wins = sum(gains) / len(gains), sum(g > 0 for g in gains)
    out.update({"used": bool(gain >= BED_MIN_GAIN and wins >= BED_MIN_WINS * len(gains)),
                "gain": round(gain, 3), "wins": wins, "nights": len(gains)})
    out["reason"] = (f"held-out gain {gain:+.3f} over {len(gains)} nights, better on {wins}: "
                     + ("in use" if out["used"] else "not used"))
    return out


def _clock_only(mso: float) -> str:
    from sleepctl.controller.stage_prior import SLEEP_CLASSES, argmax, cycle_prior
    return argmax(cycle_prior(mso), SLEEP_CLASSES)


def quiet_model(nights: List[dict]) -> dict:
    """The model for ticks without a heart rate, and whether it earned its place: held-out,
    after sleep onset, against what is used today (where in a sleep cycle the clock says)."""
    names = [n for n in FEATURE_NAMES if FEATURE_GROUP[n] in QUIET_GROUPS]
    out: dict = {"enabled": False, "nights": 0}
    if len(nights) < 3:
        out["reason"] = f"{len(nights)} night(s), needs {GATE_MIN_NIGHTS}"
        return out
    col, per = FEATURE_NAMES.index("mins_since_onset"), []
    recent = nights[-TUNE_MAX_NIGHTS:]
    for n, P in zip(recent, _held_out(recent, names)):
        use = [k for k, m in enumerate(n["X"][:, col]) if m == m and m >= 0.0]
        if len(use) < MIN_NIGHT_EPOCHS:
            continue
        truth = [CLASSES[int(n["y"][k])] for k in use]
        a = _kappa(truth, [CLASSES[int(P[k].argmax())] for k in use])
        c = _kappa(truth, [_clock_only(float(n["X"][k, col])) for k in use])
        if a is not None and c is not None:
            per.append((a, c))
    n = len(per)
    out["nights"] = n
    if not n:
        out["reason"] = "no night with enough labelled sleep"
        return out
    ka, kc = sum(a for a, _ in per) / n, sum(c for _, c in per) / n
    wins = sum(a > c for a, c in per)
    out.update({"kappa": round(ka, 3), "kappa_clock": round(kc, 3), "wins": wins,
                "enabled": bool(n >= GATE_MIN_NIGHTS and ka >= QUIET_MIN_KAPPA
                                and ka - kc >= QUIET_MIN_GAIN and wins > n / 2)})
    out["reason"] = (f"without a heart rate: held-out kappa {ka:.3f} against {kc:.3f} from the "
                     f"clock alone over {n} night(s), better on {wins}")
    out["model"] = _fit_on(nights, names)
    return out


def validate(nights: List[dict], held: Optional[list] = None) -> dict:
    """Leave-one-night-out: the personal model vs the live chain on the same epochs."""
    per = []
    held = _held_out(nights, _names(False)) if held is None else held
    for nt, P in zip(nights, held):
        if P is None:
            continue
        pred = [CLASSES[int(k)] for k in P.argmax(axis=1)]
        truth = [CLASSES[int(k)] for k in nt["y"]]
        both = [k for k, lv in enumerate(nt["live"]) if lv is not None]
        if len(both) < MIN_NIGHT_EPOCHS:
            continue
        kp = _kappa([truth[k] for k in both], [pred[k] for k in both])
        kl = _kappa([truth[k] for k in both], [nt["live"][k] for k in both])
        if kp is None or kl is None:
            continue
        per.append({"night_date": nt["night_date"], "epochs": len(both),
                    "kappa_personal": round(kp, 3), "kappa_live": round(kl, 3)})
    n = len(per)
    if not n:
        return {"nights": 0, "per_night": []}
    mp = sum(p["kappa_personal"] for p in per) / n
    ml = sum(p["kappa_live"] for p in per) / n
    wins = sum(1 for p in per if p["kappa_personal"] > p["kappa_live"])
    return {"nights": n, "kappa_personal": round(mp, 3), "kappa_live": round(ml, 3),
            "gain": round(mp - ml, 3), "wins": wins, "per_night": per}


def gate(val: dict) -> Tuple[bool, str]:
    n = val.get("nights", 0)
    if n < GATE_MIN_NIGHTS:
        return False, (f"shadow: {n} held-out night(s) with logged features and a confident "
                       f"reference; needs {GATE_MIN_NIGHTS}")
    gain, wins = val["gain"], val["wins"]
    ok = gain >= GATE_MIN_GAIN and wins >= GATE_MIN_WIN_FRAC * n
    msg = (f"held-out kappa {val['kappa_live']:.3f} (live) -> {val['kappa_personal']:.3f} "
           f"(personal) over {n} nights, better on {wins}")
    if ok:
        return True, "enabled: " + msg
    return False, (f"shadow: {msg} -- needs +{GATE_MIN_GAIN} and at least "
                   f"{GATE_MIN_WIN_FRAC:.0%} of nights")


def _coverage(nights: List[dict]) -> Dict[str, float]:
    """Share of training epochs on which each feature GROUP had any value (aggregate only)."""
    import numpy as np
    if not nights:
        return {}
    X = np.vstack([n["X"] for n in nights])
    fin = np.isfinite(X)
    out: Dict[str, float] = {}
    for g in dict.fromkeys(FEATURE_GROUP.values()):
        idx = [i for i, n in enumerate(FEATURE_NAMES) if FEATURE_GROUP[n] == g]
        out[g] = round(float(fin[:, idx].any(axis=1).mean()), 3)
    return out


def _learned_from(conn, nights: List[dict]) -> str:
    """A fingerprint of everything a fit depends on."""
    import hashlib
    h = hashlib.sha256(f"{MODEL_VERSION} {len(FEATURE_NAMES)}".encode())
    for n in nights:
        h.update(n["night_date"].encode() + n["t"].tobytes() + n["y"].tobytes() + n["X"].tobytes())
        h.update(repr(n["live"]).encode())
    try:
        for row in conn.execute("SELECT day, fetched FROM eight_nights ORDER BY day"):
            h.update(repr(tuple(row)).encode())
    except Exception:
        pass
    return h.hexdigest()


def train(conn, *, force_enable: Optional[bool] = None) -> dict:
    """The nightly pass (``wearable_consensus.run``): prune the log, validate, fit on every
    night, store model + status. Never raises."""
    try:
        ensure_schema(conn)
        prune(conn)
    except Exception:
        pass
    now = datetime.now().replace(microsecond=0).isoformat()
    try:
        nights = training_nights(conn)
    except Exception as exc:
        nights = []
        err = repr(exc)[:200]
    else:
        err = None
    status: dict = {"trained_at": now, "feature_version": FEATURE_VERSION,
                    "nights": len(nights), "epochs": int(sum(len(n["y"]) for n in nights)),
                    "enabled": False}
    if err:
        status["error"] = err
    if len(nights) < 2:
        status["reason"] = (f"shadow: {len(nights)} night(s) with logged features and a confident "
                            f"reference -- collecting (needs {GATE_MIN_NIGHTS})")
        prev = _kv_get(conn) or {}
        rec = {**status, "model": prev.get("model")}
        rec["enabled"] = False
        _kv_set(conn, rec)
        return status
    # The pass takes a minute or two and follows every Health upload: nothing new, nothing to do.
    was, stamp = _kv_get(conn) or {}, _learned_from(conn, nights)
    if force_enable is None and was.get("learned_from") == stamp and was.get("model"):
        return {k: v for k, v in was.items() if k != "model"}
    status["learned_from"] = stamp
    try:
        bed, bed_fitted = _bed_record(conn, nights)
        held = _held_out(nights, _names(False))
        val = validate(nights, held)
        ok, reason = gate(val)
        if force_enable is not None:
            ok = bool(force_enable)
        try:
            tuned = tune(nights, held)
        except Exception as exc:
            tuned = {"config": dict(BASE_CONFIG), "adopted": False,
                     "reason": f"failed: {exc!r}"[:200]}
        cfg = tuned["config"]
        try:
            bed["model_gain"] = (use_bed(nights, cfg) if (bed.get("kappa") or 0.0) >= BED_MIN_KAPPA
                                 else {"used": False, "reason": "on its own it does not follow "
                                                                "the stages yet"})
        except Exception as exc:
            bed["model_gain"] = {"used": False, "reason": f"failed: {exc!r}"[:200]}
        model = _fit_on(nights, _names(cfg["lean"], bed["model_gain"]["used"]), cfg["power"])
        if bed_fitted:
            model["bed"] = bed_fitted
        if cfg["smooth"]:
            model["smooth"] = {"trans": transitions(nights), "beta": cfg["smooth"]}
        try:
            quiet = quiet_model(nights)
        except Exception as exc:
            quiet = {"enabled": False, "reason": f"failed: {exc!r}"[:200]}
        if quiet.get("model"):
            model["quiet"] = {"enabled": quiet["enabled"], "model": quiet.pop("model")}
        status.update({"enabled": bool(ok), "reason": reason,
                       "held_out": {k: val.get(k) for k in ("nights", "kappa_personal",
                                                             "kappa_live", "gain", "wins")},
                       "per_night": val.get("per_night", []),
                       "tuning": tuned, "no_heart_rate": quiet, "bed_record": bed,
                       "coverage": _coverage(nights)})
        _kv_set(conn, {**status, "model": model})
    except Exception as exc:
        status.update(enabled=False, reason=f"training failed: {exc!r}"[:200])
        _kv_set(conn, {**status, "model": (_kv_get(conn) or {}).get("model")})
    return status


def status(conn, *, detail: bool = False) -> dict:
    """trained_at, nights, held-out kappa vs live, enabled, reason, per-group coverage. No
    stage data. ``detail`` adds the per-night held-out kappas (private API only)."""
    rec = _kv_get(conn)
    if not rec:
        out = {"trained_at": None, "nights": 0, "enabled": False,
               "reason": "not trained yet (needs logged nights; trains with the morning consensus)"}
    else:
        out = {k: rec.get(k) for k in ("trained_at", "feature_version", "nights", "epochs",
                                       "enabled", "reason", "held_out", "coverage",
                                       "tuning", "no_heart_rate", "bed_record")}
        out["has_model"] = bool(rec.get("model"))
        if detail:
            out["per_night"] = rec.get("per_night")
    try:
        r = conn.execute("SELECT COUNT(DISTINCT night_date), COUNT(*) FROM stage_features").fetchone()
        out["logged_nights"], out["logged_epochs"] = int(r[0] or 0), int(r[1] or 0)
    except Exception:
        out["logged_nights"], out["logged_epochs"] = 0, 0
    out["gate"] = {"min_nights": GATE_MIN_NIGHTS, "min_gain": GATE_MIN_GAIN,
                   "min_win_frac": GATE_MIN_WIN_FRAC}
    return out


def inventory() -> List[dict]:
    """Each signal: logged? used by the model? (Every logged group is a model input; a group
    with no data in training is simply imputed + flagged missing.)"""
    out = []
    for s in SIGNAL_INVENTORY:
        feats = [n for n in FEATURE_NAMES if FEATURE_GROUP[n] in s["groups"]]
        out.append({"signal": s["signal"], "lands": s["lands"], "logged": bool(feats),
                    "used_by_model": bool(feats), "features": len(feats),
                    **({"note": s["note"]} if s.get("note") else {})})
    return out


__all__ = ["FEATURE_NAMES", "FEATURES", "compute_epoch", "live_estimate", "predict_proba",
           "fit_model", "train", "status", "inventory", "EpochLogger", "logged_epochs",
           "reference_labels", "validate", "gate", "ensure_schema", "refresh_live_model",
           "set_live_model", "log_epoch", "prune"]
