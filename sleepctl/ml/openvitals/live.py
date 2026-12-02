"""OpenVitals as the LIVE stager: the vendored whole-night model run on the night so far.

The networks look both ways in time (see the package docstring), so live they only see the past:
each call stages the night from bed entry to now and reads the newest epoch. Measured on
2026-12-01 against Apple's stages (once-a-minute heart rate): kappa 0.42 live vs 0.50 whole-night
and 0.24 for the previous live stager; waiting 5-20 min before labelling did not help, so the
label is the newest epoch.

PERSONAL TUNING: a per-class log-probability offset (``offsets``, one number per class) fitted
each morning against Apple's stages by ``learning.ov_calibration`` from a causal REPLAY of the
night (:func:`replay_causal`), i.e. exactly the labels the live stager would have produced. On the
first night it moved kappa 0.42 -> 0.58 in-sample (it over-called wake and deep for this user).

Pure numpy + onnxruntime; no I/O beyond the model file.
"""

from __future__ import annotations

import json
import math
import time
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from sleepctl.ml import openvitals as ov

#: Re-run the model at most this often (seconds); between runs the cached label stands.
RERUN_S = 60.0
#: Need this much of the night (seconds of epochs with heart rate) before staging at all.
MIN_NIGHT_S = 20 * 60
#: Ignore an offset outside this range (a corrupt calibration must not pin one class).
OFFSET_CAP = 3.0


def _classes() -> List[str]:
    return [ov.CLASS_MAP[c] for c in
            json.loads(ov._load().get_modelmeta().custom_metadata_map["classes"])]


def apply_offsets(probs: Sequence[float], offsets: Optional[Dict[str, float]],
                  classes: Sequence[str]) -> np.ndarray:
    """Posterior after the personal per-class log offsets, renormalised."""
    p = np.asarray(probs, dtype=float)
    if offsets:
        w = np.array([max(-OFFSET_CAP, min(OFFSET_CAP, float(offsets.get(c, 0.0) or 0.0)))
                      for c in classes])
        lp = np.log(np.maximum(p, 1e-9)) + w
        lp -= lp.max()
        p = np.exp(lp)
    s = p.sum()
    return p / s if s > 0 else p


class LiveOpenVitals:
    """Stateful per process: caches the last run so a 30 s tick does not re-run the network."""

    def __init__(self, offsets: Optional[Dict[str, float]] = None) -> None:
        self.offsets = dict(offsets or {})
        self._last_run = 0.0
        self._last: Optional[Tuple[str, float, List[float]]] = None
        self._last_key = None

    def set_offsets(self, offsets: Optional[Dict[str, float]]) -> None:
        self.offsets = dict(offsets or {})
        self._last_run = 0.0

    def predict(self, hr: Sequence[Tuple[float, float]], start: float, now: float,
                force: bool = False) -> Optional[Tuple[str, float, List[float]]]:
        """``(label, confidence, probs)`` for the newest epoch, or None (too little night yet,
        no heart rate near now, or the model unavailable)."""
        if not ov.available() or not hr:
            return None
        key = (round(start), len(hr))
        # The cache holds only going FORWARD within the same night: a clock step backwards
        # (DST, a replay) or a new night start always re-runs.
        if (not force and self._last is not None and key[0] == (self._last_key or (None,))[0]
                and 0.0 <= now - self._last_run < RERUN_S):
            return self._last
        pts = [(t, v) for t, v in hr if start <= t <= now]
        if len(pts) < 10 or (pts[-1][0] - pts[0][0]) < MIN_NIGHT_S:
            return None
        if now - pts[-1][0] > ov.MAX_COVER_GAP:
            return None                      # no heart rate near now: say nothing
        out = ov.stage(pts, start=start, end=now)
        if not out or not out["probs"]:
            return None
        labels = out["labels"]
        k = len(labels) - 1
        while k >= 0 and labels[k] is None:
            k -= 1
        if k < 0 or (len(labels) - 1 - k) * ov.EPOCH_SECONDS > ov.MAX_COVER_GAP:
            return None
        classes = _classes()
        p = apply_offsets(out["probs"][k], self.offsets, classes)
        i = int(p.argmax())
        self._last = (classes[i], float(p[i]), [float(x) for x in p])
        self._last_run, self._last_key = now, key
        return self._last


def replay_causal(hr: Sequence[Tuple[float, float]], start: float, end: float,
                  step_s: float = 300.0) -> Dict[float, List[float]]:
    """What the live stager WOULD have said: stage [start, t] every ``step_s`` and keep the raw
    probabilities of the epochs that ended inside each step. Returns {epoch_start_unix: probs}."""
    pts = sorted((float(t), float(v)) for t, v in hr if v is not None)
    out: Dict[float, List[float]] = {}
    t = start + MIN_NIGHT_S
    while t <= end + step_s:
        cut = [x for x in pts if start <= x[0] <= t]
        if len(cut) >= 10:
            res = ov.stage(cut, start=start, end=t)
            if res:
                s0 = res["start"]
                for k, lab in enumerate(res["labels"]):
                    e0 = s0 + k * ov.EPOCH_SECONDS
                    if lab is not None and t - step_s < e0 + ov.EPOCH_SECONDS <= t:
                        out[round(e0)] = list(res["probs"][k])
        t += step_s
    return out


def fit_offsets(probs: Sequence[Sequence[float]], labels: Sequence[str],
                classes: Optional[Sequence[str]] = None, kappa_fn=None,
                lower: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    """Per-class log offsets maximising Cohen's kappa against ``labels`` (coordinate search on a
    grid, a few sweeps). Small and bounded on purpose: four numbers, |w| <= 2, and no lower than
    ``lower[class]`` where given (see ``ov_calibration.DEEP_OFFSET_FLOOR``)."""
    if kappa_fn is None:
        from sleepctl.learning.wearable_consensus import cohen_kappa as kappa_fn
    classes = list(classes or _classes())
    X = np.log(np.maximum(np.asarray(probs, dtype=float), 1e-9))
    y = list(labels)

    def score(w):
        pred = [classes[i] for i in (X + w).argmax(1)]
        k = kappa_fn(y, pred)
        return -1.0 if k is None or math.isnan(k) else k

    w = np.zeros(len(classes))
    best = score(w)
    for _ in range(4):
        moved = False
        for j in range(len(classes)):
            lo_j = max(-2.0, float((lower or {}).get(classes[j], -2.0)))
            for dv in np.linspace(-2.0, 2.0, 21):
                if dv < lo_j - 1e-9:
                    continue
                w2 = w.copy()
                w2[j] = dv
                s = score(w2)
                if s > best + 1e-4:
                    best, w, moved = s, w2, True
        if not moved:
            break
    return {c: round(float(v), 3) for c, v in zip(classes, w)}


__all__ = ["LiveOpenVitals", "replay_causal", "fit_offsets", "apply_offsets"]
