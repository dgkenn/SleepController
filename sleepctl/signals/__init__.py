"""Pure signal processing for wearable / phone sensor streams (numpy only, no I/O, no DB).

Modules
-------
* :mod:`.respiration` -- breathing rate, breath times, breathing pauses (wrist accel / sonar)
* :mod:`.sonar_motion` -- body movement from the phone's sonar echo (a low-confidence stand-in
  for wrist counts)
* :mod:`.posture` -- wrist orientation, turns, orientation clusters (proxy for body position)
* :mod:`.bcg` -- wrist ballistocardiography beats (high-rate accelerometer, still)
* :mod:`.ecg` -- single-lead ECG R peaks (Pan-Tompkins-lite)
* :mod:`.ppg` -- fingertip camera PPG pulse detection
* :mod:`.orthostatic` -- active stand test (HR rise, Ewing 30:15 ratio)
* :mod:`.audio_apnea` -- snore/silence/gasp breathing-pause screening proxy
* :mod:`.filters` -- shared numpy DSP helpers

Conventions: timestamps are unix seconds (float), ``t0`` is the time of the first sample,
``rate_hz`` the (uniform) sample rate. Every public function returns plain Python types and
returns an empty result (``[]``, ``None`` or an empty beat dict) instead of raising on short,
empty or malformed input.
"""

from . import (audio_apnea, bcg, ecg, filters, orthostatic, posture, ppg, respiration,
               sonar_motion)

__all__ = ["audio_apnea", "bcg", "ecg", "filters", "orthostatic", "posture", "ppg",
           "respiration", "sonar_motion"]
