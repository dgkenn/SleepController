"""What each biomarker is: name, group, unit, good direction, minimum data, evidence.

``good_direction``: ``higher`` / ``lower`` = which way is generally favourable in the cited
literature; ``in_range`` = no direction is better in itself, only a departure from your own
usual range is worth noticing. Status is always judged against YOUR baseline (baseline.py).

Not here on purpose: LF/HF as a "stress balance" (its sympathetic interpretation is not
supported) and any proprietary composite score.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Tuple

from sleepctl.biomarkers.evidence import refs


@dataclass(frozen=True)
class Marker:
    key: str
    name: str
    group: str                 # heart | cardioresp | rhythm | daytime
    unit: str
    good_direction: str        # higher | lower | in_range
    definition: str
    min_data: str
    evidence_summary: str
    ref_ids: Tuple[str, ...]
    decimals: int = 1
    floor: float = 0.0         # minimum robust spread for the usual range (unit of the marker)
    limits: str = ""

    def evidence(self) -> dict:
        return {"summary": self.evidence_summary, "refs": refs(*self.ref_ids)}


_BEATS = ("clean continuous beat-interval runs of >= 5 min during the main sleep episode "
          "(intervals 300-2000 ms, no > 20 % jump between beats)")

MARKERS: List[Marker] = [
    # ------------------------------------------------------------------------------ heart
    Marker("deceleration_capacity", "Deceleration capacity", "heart", "ms", "higher",
           "Average size of the heart's beat-to-beat slowing (phase-rectified signal averaging), "
           "a marker of vagal modulation.",
           _BEATS + "; >= 50 deceleration anchors",
           "Low deceleration capacity predicted death after myocardial infarction better than "
           "ejection fraction or SDNN.", ("bauer2006",), decimals=2, floor=0.3,
           limits="Validated on 24-h ECG Holter in heart-attack survivors; here it is a sleep-only "
                  "value from optical/ballistocardiographic beats, so track it against yourself."),
    Marker("hr_fragmentation", "Heart-rate fragmentation (PIP)", "heart", "%", "lower",
           "Percentage of inflection points in the beat-interval series: how often the heart "
           "rate flips between speeding up and slowing down. IALS, PSS and PAS ride along in "
           "the details.",
           _BEATS + "; >= 50 intervals",
           "Fragmentation rises with age and coronary disease and predicted cardiovascular "
           "events in MESA where classic HRV did not.", ("costa2017", "costa2018"),
           floor=1.0,
           limits="Very sensitive to missed or extra beats: a wrist sensor's detection errors "
                  "look like fragmentation, which is why the artefact filter is strict."),
    Marker("dfa_alpha1", "DFA alpha1 (short-term scaling)", "heart", "", "in_range",
           "Short-term fractal scaling exponent of the beat-interval series (box sizes 4-16 "
           "beats): ~1.0 is the healthy 1/f-like structure, ~0.5 is random, ~1.5 is overly "
           "smooth.",
           _BEATS + "; >= 100 beats per run",
           "A reduced alpha1 (< 0.75) was the strongest HRV predictor of death after myocardial "
           "infarction; DFA was introduced by Peng et al.", ("peng1995", "huikuri2000"),
           decimals=2, floor=0.03,
           limits="alpha1 falls in deep sleep and rises in REM and waking, so the nightly value "
                  "moves with sleep architecture as well as with the heart."),
    Marker("hrv_night_rmssd", "Night HRV (RMSSD)", "heart", "ms", "higher",
           "Median RMSSD of 5-min windows of clean beats during sleep (falls back to the live "
           "feed's HRV, then Apple's overnight SDNN, flagged by source).",
           "one 5-min clean beat window, or live/Apple HRV readings during the sleep episode",
           "Vagally mediated HRV; the input to HRV stability below.", ("plews2013",),
           floor=1.0,
           limits="Different sources (beats, live feed, Apple SDNN) are not interchangeable; the "
                  "baseline only compares values from the same source."),
    Marker("hrv_stability", "HRV stability (7-day CV of ln RMSSD)", "heart", "%", "in_range",
           "Coefficient of variation of the nightly ln RMSSD over the last 7 nights (same "
           "source only).",
           ">= 5 of the last 7 nights with night HRV from one source",
           "Day-to-day variation of ln RMSSD tracked adaptation and over-reaching in athletes; a "
           "change from your usual variability is the signal, not its absolute size.",
           ("plews2012", "plews2013"), decimals=2, floor=0.3,
           limits="Evidence is from athletes' morning readings; overnight values are steadier."),
    Marker("hrv_deep_rmssd", "HRV in deep sleep", "heart", "ms", "higher",
           "Median RMSSD of 5-min beat windows scored deep sleep (stages: the morning consensus, "
           "else Apple's, else the Pod's, else the live stager).",
           "two 5-min clean beat windows in deep sleep (or live HRV readings while staged deep)",
           "NREM, deepest in slow-wave sleep, is the night's most parasympathetic state.",
           ("trinder2001",), floor=1.0,
           limits="Only as good as the stage labels; wearable deep-sleep scoring is approximate."),
    Marker("hrv_nrem_rem_ratio", "NREM / REM HRV ratio", "heart", "x", "higher",
           "RMSSD in NREM (light + deep) divided by RMSSD in REM.",
           "two 5-min clean beat windows in NREM and two in REM",
           "Autonomic balance shifts to parasympathetic in NREM and back toward waking levels "
           "in REM.", ("trinder2001",), decimals=2, floor=0.05,
           limits="Depends on stage labels; RMSSD can rise in REM through irregular breathing."),
    Marker("nocturnal_hr_dip", "Nocturnal heart-rate dip", "heart", "%", "higher",
           "How far mean sleeping heart rate falls below your daytime (10:00-20:00) heart rate: "
           "(day - night) / day x 100.",
           "heart rate covering half the sleep episode, and Apple daytime heart rate in >= 6 "
           "hours of the day before",
           "A blunted sleep heart-rate dip (< 10 %) was independently associated with all-cause "
           "mortality.", ("bendov2007",), floor=1.0,
           limits="Daytime mean includes exercise and stress; sparse daytime readings bias it."),
    Marker("nadir_hr", "Night heart-rate nadir", "heart", "bpm", "lower",
           "Lowest 5-minute rolling mean of the sleeping heart rate.",
           "heart rate covering half the sleep episode",
           "Lower resting heart rates go with lower mortality at population level.",
           ("zhang2016",), floor=1.0),
    Marker("nadir_timing", "Heart-rate nadir timing", "heart", "fraction of night", "in_range",
           "When the nadir happened, as a fraction of the sleep episode (0 = sleep onset, "
           "1 = final wake).",
           "heart rate covering half the sleep episode", "Descriptive: a late nadir is commonly "
           "attributed to late meals, alcohol or a late workout; no outcome study is cited.",
           (), decimals=2, floor=0.05),
    Marker("resting_hr", "Resting heart rate", "heart", "bpm", "lower",
           "Apple Watch's daily resting heart rate.", "one Apple resting heart-rate value that day",
           "Each 10 bpm higher resting heart rate: RR 1.09 for all-cause mortality "
           "(meta-analysis).", ("zhang2016",), floor=1.0),
    Marker("hr_recovery", "Heart-rate recovery (1 min)", "heart", "bpm", "higher",
           "Heart-rate drop in the first minute after a workout ends (Apple's value, else "
           "computed from the Watch's heart rate around the workout's end).",
           "one workout of >= 10 min reaching >= 100 bpm",
           "Slow 1-minute recovery after exercise strongly predicted mortality.",
           ("cole1999",), floor=1.0,
           limits="Depends on how hard the workout ended; a cool-down shrinks it."),
    Marker("vo2max", "VO2max (cardio fitness)", "heart", "ml/kg/min", "higher",
           "Apple's Cardio Fitness estimate.", "one Apple VO2max value",
           "Higher cardiorespiratory fitness: lower mortality with no upper limit of benefit.",
           ("mandsager2018", "kodama2009"), floor=0.5,
           limits="A model estimate from outdoor walks/runs, not a lab test."),
    # ------------------------------------------------------------------------- cardioresp
    Marker("cpc_hfc_fraction", "Stable sleep (CPC high-frequency coupling)", "cardioresp",
           "fraction", "higher",
           "Fraction of 256-s windows in which heart-rate and breathing oscillations are coupled "
           "mainly at the breathing frequency (0.1-0.4 Hz), Thomas's marker of stable NREM sleep.",
           _BEATS + " overlapping a breathing waveform (Watch wrist motion or phone sonar)",
           "High-frequency cardiopulmonary coupling tracks stable (non-CAP) NREM sleep.",
           ("thomas2005",), decimals=2, floor=0.05,
           limits="Simplified: a window is classed by its dominant coupling band instead of the "
                  "original fixed thresholds, with 256-s windows and a motion/sonar breathing "
                  "signal instead of ECG-derived respiration."),
    Marker("resp_rate_night", "Overnight respiratory rate", "cardioresp", "breaths/min",
           "in_range",
           "Median breathing rate during the sleep episode (Apple Watch, else the live feed, "
           "else the wrist/sonar breathing waveform). The deviation from your baseline is shown "
           "with it.",
           "3 Apple readings or 10 live readings during the sleep episode",
           "A mean nocturnal rate >= 16/min predicted cardiovascular and all-cause mortality in "
           "older adults; a rise above your own baseline often comes with illness.",
           ("baumert2019",), floor=0.3),
    Marker("breathing_disturbances", "Breathing disturbances", "cardioresp", "per hour", "lower",
           "Apple Watch's nightly breathing-disturbance rate.",
           "one Apple value for the night",
           "Vendor metric (accelerometer-detected breathing interruptions); evidence is Apple's "
           "own validation.", ("apple_bd",), floor=0.2,
           limits="Not a diagnosis of sleep apnoea; not validated against PSG by independent "
                  "studies cited here."),
    Marker("spo2_min", "Night SpO2 minimum", "cardioresp", "%", "higher",
           "Lowest blood-oxygen reading during the sleep episode.",
           ">= 3 SpO2 readings during the sleep episode",
           "Desaturation depth and duration (hypoxic burden) predicted cardiovascular death; "
           "this is a crude, sparse stand-in.", ("azarbarzin2019",), floor=0.5,
           limits="APPROXIMATE: the Watch samples SpO2 only every so often, so the true minimum "
                  "is usually missed."),
    Marker("spo2_below90", "Night time SpO2 < 90 %", "cardioresp", "% of readings", "lower",
           "Share of the night's SpO2 readings below 90 % (stands in for time below 90 %).",
           ">= 3 SpO2 readings during the sleep episode",
           "Time spent desaturated is part of the hypoxic burden.", ("azarbarzin2019",),
           floor=1.0,
           limits="APPROXIMATE: share of sparse spot readings, not a continuous oximetry trace."),
    # ------------------------------------------------------------------------------ rhythm
    Marker("sleep_regularity", "Sleep Regularity Index", "rhythm", "", "higher",
           "Chance of being in the same state (asleep/awake) at the same clock time on "
           "consecutive days, over the last 7 days, scaled -100..100 (100 = identical days).",
           ">= 4 pairs of consecutive recorded nights in the last 7",
           "More regular sleepers had 20-48 % lower mortality in UK Biobank; regularity "
           "out-predicted duration.", ("phillips2017", "windred2024sri"), floor=2.0,
           limits="Main sleep episode per night only; naps are not counted."),
    Marker("rest_activity_ra", "Rest-activity relative amplitude", "rhythm", "", "higher",
           "(M10 - L5) / (M10 + L5) of hourly step counts over the last 7 days: how much more "
           "active your active hours are than your quietest. L5/M10 start times in details.",
           ">= 5 days of hourly step data in the last 7",
           "Lower relative amplitude was associated with mood disorders, lower wellbeing and "
           "slower cognition.", ("vansomeren1999", "lyall2018"), decimals=3, floor=0.01,
           limits="Steps are a coarse activity measure compared with raw accelerometry."),
    Marker("rest_activity_is", "Interdaily stability", "rhythm", "", "higher",
           "How alike your 24-h activity profiles are across the last 7 days (0..1).",
           ">= 5 days of hourly step data in the last 7",
           "Non-parametric rhythm index (Van Someren).", ("vansomeren1999",), decimals=3,
           floor=0.02),
    Marker("rest_activity_iv", "Intradaily variability", "rhythm", "", "lower",
           "Hour-to-hour fragmentation of activity over the last 7 days (0 = smooth, ~2 = "
           "noise).", ">= 5 days of hourly step data in the last 7",
           "Non-parametric rhythm index (Van Someren).", ("vansomeren1999",), decimals=3,
           floor=0.03),
    Marker("hr_cosinor_amplitude", "24-h heart-rate rhythm amplitude", "rhythm", "bpm", "higher",
           "Amplitude of a 24-h cosine fitted to hourly heart rate (MESOR in details).",
           "heart rate in >= 18 of the day's 24 hours",
           "Cosinor rhythmometry; circadian amplitude (modelled from light) predicted mortality "
           "in UK Biobank.", ("cornelissen2014", "windred2024light"), floor=0.5,
           limits="Activity drives heart rate as much as the clock: a masked, not a pure, "
                  "circadian rhythm."),
    Marker("hr_acrophase", "24-h heart-rate rhythm peak time", "rhythm", "clock hour",
           "in_range", "Clock time of the fitted 24-h heart-rate peak.",
           "heart rate in >= 18 of the day's 24 hours",
           "Cosinor acrophase; earlier and later circadian phase were both associated with "
           "higher mortality in UK Biobank (light-modelled).",
           ("cornelissen2014", "windred2024light"), decimals=2, floor=0.25),
    Marker("wrist_temp_deviation", "Wrist temperature deviation", "rhythm", "degC", "in_range",
           "Night's sleeping wrist temperature minus your previous 30-night median (or Apple's "
           "own deviation when that is what arrived).",
           "one wrist-temperature value for the night (+ 5 earlier nights for an absolute one)",
           "Rises in wearable peripheral temperature against one's own baseline tracked "
           "illness and fever.", ("smarr2020",), decimals=2, floor=0.1,
           limits="Room and bedding temperature move skin temperature too."),
    Marker("social_jet_lag", "Social jet lag", "rhythm", "h", "lower",
           "Difference between the median sleep midpoint on free nights (Fri, Sat) and work "
           "nights (Sun-Thu) over the last 28 days.",
           ">= 2 free and >= 4 work nights in the last 28 days",
           "Work/free-day timing misalignment, linked to poorer wellbeing and higher BMI.",
           ("wittmann2006", "roenneberg2012"), decimals=2, floor=0.1,
           limits="Calendar weekend, not your actual work schedule (shift work breaks it)."),
    # ----------------------------------------------------------------------------- daytime
    Marker("walking_speed", "Walking speed", "daytime", "m/s", "higher",
           "Daily mean of the iPhone's walking speed.", "one value that day",
           "Each 0.1 m/s faster gait: HR 0.88 for death in older adults.",
           ("studenski2011", "apple_mobility"), decimals=2, floor=0.02),
    Marker("walking_step_length", "Step length", "daytime", "cm", "higher",
           "Daily mean of the iPhone's walking step length.", "one value that day",
           "Stride length is a quantitative gait marker of fall risk.",
           ("verghese2009", "apple_mobility"), floor=0.5),
    Marker("walking_steadiness", "Walking steadiness", "daytime", "%", "higher",
           "Apple's Walking Steadiness score.", "one value",
           "Vendor fall-risk classification from gait.", ("apple_mobility",), floor=1.0),
    Marker("walking_asymmetry", "Walking asymmetry", "daytime", "%", "lower",
           "Share of steps with asymmetric timing between the two legs.", "one value that day",
           "Vendor gait metric.", ("apple_mobility",), floor=0.5),
    Marker("walking_double_support", "Double-support time", "daytime", "%", "lower",
           "Share of the gait cycle with both feet on the ground.", "one value that day",
           "Longer double support predicted falls in adults 70+.",
           ("verghese2009", "apple_mobility"), floor=0.5),
    Marker("walking_hr", "Walking heart rate", "daytime", "bpm", "lower",
           "Apple's daily walking heart-rate average.", "one value that day",
           "A lower heart rate for the same everyday effort goes with fitness.",
           ("kodama2009",), floor=1.0),
    Marker("six_minute_walk", "Six-minute walk distance (estimate)", "daytime", "m", "higher",
           "Apple's estimated six-minute walk distance.", "one value",
           "Functional capacity estimate.", ("apple_mobility",), decimals=0, floor=5.0),
    Marker("daylight_minutes", "Daylight", "daytime", "min", "higher",
           "Minutes in daylight that day (Apple Watch ambient light).",
           "daylight readings that day",
           "Brighter days were associated with lower mortality in UK Biobank.",
           ("windred2024light",), decimals=0, floor=5.0),
    Marker("night_noise", "Night noise dose", "daytime", "dB", "lower",
           "Energy-average sound level during the sleep episode: Apple environmental audio "
           "(dBA), else the nightstand phone's uncalibrated level (dBFS, flagged).",
           "3 Apple or 10 phone readings during the sleep episode",
           "Night noise disturbs sleep and is linked to cardiovascular disease.",
           ("basner2014",), floor=1.0,
           limits="The phone's level is uncalibrated: compare it only with itself."),
]

BY_KEY: Dict[str, Marker] = {m.key: m for m in MARKERS}

#: Markers computed per NIGHT (dated by the evening the night started, the noon rule).
NIGHT_KEYS = ("deceleration_capacity", "hr_fragmentation", "dfa_alpha1", "hrv_night_rmssd",
              "hrv_stability", "hrv_deep_rmssd", "hrv_nrem_rem_ratio", "nocturnal_hr_dip", "nadir_hr",
              "nadir_timing", "cpc_hfc_fraction", "resp_rate_night", "breathing_disturbances",
              "spo2_min", "spo2_below90", "wrist_temp_deviation", "night_noise")
#: Markers computed per calendar DAY (some over a trailing window ending that day).
DAY_KEYS = tuple(m.key for m in MARKERS if m.key not in NIGHT_KEYS)

__all__ = ["Marker", "MARKERS", "BY_KEY", "NIGHT_KEYS", "DAY_KEYS"]
