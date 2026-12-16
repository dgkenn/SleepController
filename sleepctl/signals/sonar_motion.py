"""Body movement from the nightstand phone's sonar echo (the ``sonar`` signal chunks).

Input
-----
The phone plays an inaudible 19 kHz tone and mixes the microphone down at that frequency: one
in-phase / quadrature pair ten times a second (``ios/App/NightstandMonitor.swift`` ``Sonar``).
The pair is a fixed point (the speaker's direct path and the room's static reflections) plus the
sleeper's echo, which turns around that point by a fraction of the 1.8 cm wavelength with every
breath -- slowly, in the 0.1-0.6 Hz respiratory band (``respiration`` reads the breathing there).

Method
------
A body movement (a turn, a limb) moves the reflecting surface by centimetres within a second or
two: the echo spins through whole wavelengths, vanishes in the phone's 100 ms averaging and
comes back somewhere else. In the I/Q pair that is broadband -- energy ABOVE the respiratory
band -- where a still sleeper leaves only sensor noise. So:

1. each contiguous run is high-passed at ``HF_CUTOFF_HZ`` (1.5 Hz: above breathing and its
   harmonics) and cut into ``BLOCK_S`` (5 s) blocks; a block's energy is the RMS of the
   high-passed I/Q vector;
2. the night's own baseline is the 25th percentile of the block energies over the window
   handed in (the last half hour): a sleeper is still most of the time, so the low quartile is
   the still level whatever the phone's volume, distance or the room's noise;
3. a block is MOVING above ``MOVE_RATIO`` (3x) that baseline; the movement index of the last
   minute is how far above baseline its blocks are, 0 (still) .. 1 (10x or more).

Nothing is said (``None``) without two minutes of blocks, without a carrier (a tone the
microphone does not hear measures nothing), or on garbage input.

Confidence
----------
This is a LOW-confidence stand-in for wrist counts (``CONFIDENCE`` 0.5 against the wrist's 1):
the echo also sees a bed partner, a pet or a fan, and it does not know whether it is aimed at
the sleeper at all. Hence the two readings the staging code may take from it:

* :func:`restless` -- a moving block in the last ``RESTLESS_S``. May only DOUBT deep sleep.
* :func:`still` -- no moving block for ``STILL_S`` AND the sonar demonstrably sees the body
  (``body_seen``: a clean breathing window from the same echo). May stand in for stillness
  where nothing else measures it.

Neither is ever a reason to call the sleeper awake, and nothing here reaches the frame's
``movement`` / actigraphy fields the wake and bed-exit logic read.

Pure: no I/O. Tested on synthetic echoes only (tests/test_sonar_motion.py).
"""

from __future__ import annotations

import math
from typing import List, Optional, Sequence, Tuple

import numpy as np

from . import filters as F

SOURCE = "phone_sonar"
#: Weight of this reading next to the wrist's own counts (1.0).
CONFIDENCE = 0.5

BLOCK_S = 5.0
HF_CUTOFF_HZ = 1.5
HF_WIDTH_HZ = 0.5
EDGE_S = 2.0
MOVE_RATIO = 3.0
#: Baseline = this percentile of the window's block energies.
BASE_PCTL = 25.0
#: A block this far above baseline is index 1.0.
FULL_RATIO = 10.0
#: Two minutes of blocks before anything is said.
MIN_BLOCKS = 24
#: The stored series is rounded to 1e-5 (biosignals.record_chunks): a baseline below a couple of
#: steps is the rounding flickering, not a noise level.
BASE_FLOOR = 2e-5
#: The tone's steady part must stand this far above the baseline energy, or there is no echo.
CARRIER_MIN_RATIO = 10.0
#: A hole longer than this between blocks ends a still stretch (no data is not stillness).
GAP_S = 15.0

INDEX_S = 60.0
FRAC_S = 180.0
MAX_AGE_S = 180.0
RESTLESS_S = 120.0
STILL_S = 300.0

Block = Tuple[float, float, float, float]      # (t_start, t_end, hf_rms, carrier)

__all__ = ["blocks", "summarize", "fresh", "restless", "still", "SOURCE", "CONFIDENCE",
           "MAX_AGE_S", "RESTLESS_S", "STILL_S"]


@F.safe(list)
def blocks(t0: float, rate_hz: float, i, q) -> List[Block]:
    """One contiguous run of the echo as ``[(t_start, t_end, hf_rms, carrier), ...]`` (whole
    ``BLOCK_S`` blocks only). ``carrier`` is the length of the block's mean I/Q vector."""
    fs = F.valid_rate(rate_hz)
    t0 = float(t0)
    if fs is None or not math.isfinite(t0) or fs / 2.0 < HF_CUTOFF_HZ * 1.2:
        return []
    arrs = F.prepare(i, q)
    if arrs is None or len(arrs) != 2:
        return []
    a, b = arrs
    blk = max(2, int(round(BLOCK_S * fs)))
    nb = a.size // blk
    if nb < 2:
        return []
    ha = F.highpass(a, fs, HF_CUTOFF_HZ, lo_width=HF_WIDTH_HZ)
    hb = F.highpass(b, fs, HF_CUTOFF_HZ, lo_width=HF_WIDTH_HZ)
    # The filter rings for about 1/width seconds at the two ends of a run (its newest end is
    # always "now"): those samples are left out of their blocks' energy.
    edge = min(blk // 2, int(round(EDGE_S * fs)))
    e2 = ha ** 2 + hb ** 2
    out: List[Block] = []
    for k in range(nb):
        s = slice(k * blk, (k + 1) * blk)
        lo = s.start + (edge if k == 0 else 0)
        hi = s.stop - (edge if k == nb - 1 and s.stop > a.size - edge else 0)
        hf = math.sqrt(float(np.mean(e2[lo:hi])))
        car = math.hypot(float(np.mean(a[s])), float(np.mean(b[s])))
        if math.isfinite(hf) and math.isfinite(car):
            out.append((t0 + s.start / fs, t0 + s.stop / fs, hf, car))
    return out


@F.safe(lambda: None)
def summarize(all_blocks: Sequence[Block], body_seen: bool = False) -> Optional[dict]:
    """The blocks of the window (any number of runs) as one reading, or None::

        {"t": end of the newest block (unix s), "index": 0..1 over the last minute,
         "moving_frac": share of moving blocks in the last 3 min,
         "last_move_age_s": seconds from the newest moving block to ``t`` (None: none seen),
         "still_s": the unbroken still stretch ending at ``t``,
         "body_seen": bool, "quality": 0..1, "n_blocks": int,
         "source": "phone_sonar", "confidence": 0.5}
    """
    bl = sorted((float(a), float(b), float(h), float(c)) for a, b, h, c in all_blocks
                if all(math.isfinite(float(v)) for v in (a, b, h, c)) and float(b) > float(a))
    if len(bl) < MIN_BLOCKS:
        return None
    hf = np.array([x[2] for x in bl])
    base = max(float(np.percentile(hf, BASE_PCTL)), BASE_FLOOR)
    t_end = bl[-1][1]
    recent = [x for x in bl if x[1] > t_end - FRAC_S]
    carrier = float(np.median([x[3] for x in recent]))
    if carrier < CARRIER_MIN_RATIO * base:
        return None                                   # no tone in the echo: nothing measured
    ratio = hf / base
    moving = ratio > MOVE_RATIO
    last_min = [r for x, r in zip(bl, ratio) if x[1] > t_end - INDEX_S]
    index = float(np.mean(np.clip((np.array(last_min) - 1.0) / (FULL_RATIO - 1.0), 0.0, 1.0)))
    frac = [bool(m) for x, m in zip(bl, moving) if x[1] > t_end - FRAC_S]
    last_move = None
    for x, m in zip(reversed(bl), reversed(moving)):
        if m:
            last_move = t_end - x[1]
            break
    start = t_end
    prev_start = None
    for x, m in zip(reversed(bl), reversed(moving)):
        if m or (prev_start is not None and prev_start - x[1] > GAP_S):
            break
        start = prev_start = x[0]
    return {"t": float(t_end), "index": round(index, 4),
            "moving_frac": round(sum(frac) / max(1, len(frac)), 4),
            "last_move_age_s": None if last_move is None else round(float(last_move), 1),
            "still_s": round(float(t_end - start), 1),
            "body_seen": bool(body_seen),
            "quality": round(min(1.0, len(bl) / 120.0), 2), "n_blocks": len(bl),
            "source": SOURCE, "confidence": CONFIDENCE}


# --------------------------------------------------------------------------- what staging reads
def _age(mv, now_unix) -> Optional[float]:
    try:
        if not mv or mv.get("source") != SOURCE:
            return None
        age = float(now_unix) - float(mv["t"])
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    if not math.isfinite(age) or abs(age) > MAX_AGE_S:
        return None
    return max(0.0, age)


def fresh(mv, now_unix) -> bool:
    """Is ``mv`` (a :func:`summarize` reading) usable at ``now_unix``?"""
    return _age(mv, now_unix) is not None


def restless(mv, now_unix) -> Optional[bool]:
    """A movement in the last ``RESTLESS_S``. None without a fresh reading."""
    age = _age(mv, now_unix)
    if age is None:
        return None
    try:
        lm = mv.get("last_move_age_s")
        return lm is not None and float(lm) + age <= RESTLESS_S
    except (TypeError, ValueError):
        return None


def still(mv, now_unix) -> Optional[bool]:
    """False: a movement within ``STILL_S``. True: an unbroken still stretch that long AND the
    echo sees the body (``body_seen``). None: no fresh reading, or stillness it cannot vouch
    for (no breathing in the echo, too short a stretch)."""
    age = _age(mv, now_unix)
    if age is None:
        return None
    try:
        lm = mv.get("last_move_age_s")
        if lm is not None and float(lm) + age < STILL_S:
            return False
        if mv.get("body_seen") and float(mv.get("still_s") or 0.0) >= STILL_S:
            return True
    except (TypeError, ValueError):
        return None
    return None
