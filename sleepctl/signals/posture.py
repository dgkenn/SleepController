"""Wrist orientation, turns and orientation clusters from the watch accelerometer.

Axes and sign convention (Apple Watch / CoreMotion)
---------------------------------------------------
* ``x`` -- across the face, toward 3 o'clock;
* ``y`` -- up the face, toward 12 o'clock;
* ``z`` -- out of the face (toward the viewer).

Raw CoreMotion accelerometer readings are in g and at rest equal the *gravity vector* expressed
in the device frame, which points toward the earth: a watch lying face-up reads ``(0, 0, -1)``.
All vectors in this module ("gravity vectors") use that convention. If a source reports proper
acceleration instead (``(0, 0, +1)`` face-up, e.g. Android), negate it before calling.

Angles (tilt-sensing formulas, e.g. Pedley 2013, Freescale AN3461, with Apple's frame):

* ``pitch_deg = asin(-g_y)`` -- elevation of the 12 o'clock direction above horizontal
  (+90: 12 o'clock points at the ceiling, -90: at the floor);
* ``roll_deg = atan2(-g_x, -g_z)`` -- rotation about the 12 o'clock axis
  (0: face up, +/-180: face down, +90: the 3 o'clock edge points up, -90: the 9 o'clock edge up).

Turns use the great-circle angle between unit gravity vectors, so they are free of the
pitch/roll singularity at +/-90 deg pitch.

Wrist orientation is only a **proxy** for body position: the same sleeping posture allows many
arm positions (hand under the pillow, arm across the chest) and an arm can move without the body
turning. Treat cluster labels and turns as "the watch's orientation changed", corroborate with
other signals before calling them a body-position change.
"""

from __future__ import annotations

import math
from typing import List, Optional, Sequence, Tuple

import numpy as np

from . import filters as F

MIN_GRAVITY_G = 0.2          # median vector shorter than this -> no usable orientation
MIN_SHARE = 0.10             # every cluster must hold >= 10 % of the intervals
SPLIT_GAIN = 0.5             # adding a cluster must at least halve the inertia (elbow)
MIN_SPREAD = (2.0 * math.sin(math.radians(10.0) / 2.0)) ** 2  # squared chord of 10 deg: one pose

__all__ = ["wrist_angles", "turns", "clusters", "cluster_centers", "cluster_label",
           "gravity_vector"]


def gravity_vector(pitch_deg: float, roll_deg: float) -> Tuple[float, float, float]:
    """Unit gravity vector (CoreMotion convention) for a pitch/roll pair from ``wrist_angles``."""
    p, r = math.radians(float(pitch_deg)), math.radians(float(roll_deg))
    up = (math.cos(p) * math.sin(r), math.sin(p), math.cos(p) * math.cos(r))
    return (-up[0], -up[1], -up[2])


def _vectors(angles: Sequence[dict]) -> Tuple[np.ndarray, np.ndarray, List[int]]:
    """(times, unit vectors Nx3, indices into ``angles`` that were usable)."""
    ts, vs, idx = [], [], []
    if angles is None or isinstance(angles, (str, bytes, dict)):
        return np.zeros(0), np.zeros((0, 3)), []
    for i, a in enumerate(angles):
        try:
            t, p, r = float(a["t"]), float(a["pitch_deg"]), float(a["roll_deg"])
        except (TypeError, ValueError, KeyError, IndexError):
            continue
        if not (math.isfinite(t) and math.isfinite(p) and math.isfinite(r)):
            continue
        ts.append(t)
        vs.append(gravity_vector(p, r))
        idx.append(i)
    return np.asarray(ts, dtype=float), np.asarray(vs, dtype=float).reshape(-1, 3), idx


def _angle_deg(u: np.ndarray, v: np.ndarray) -> float:
    c = float(np.dot(u, v) / (np.linalg.norm(u) * np.linalg.norm(v)))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


@F.safe(list)
def wrist_angles(t0: float, rate_hz: float, x, y, z, every_s: float = 60.0) -> List[dict]:
    """Median gravity direction per ``every_s`` interval -> ``[{"t", "pitch_deg", "roll_deg"}]``.

    ``t`` is the interval centre (unix s). The median (per axis) rejects brief arm movements.
    Intervals with less than half their samples, or a median vector shorter than 0.2 g, are
    skipped.
    """
    fs = F.valid_rate(rate_hz)
    t0 = float(t0)
    every_s = float(every_s)
    if fs is None or not math.isfinite(t0) or not (every_s > 0 and math.isfinite(every_s)):
        return []
    ax = [F.to_array(v) for v in (x, y, z)]
    if any(a is None for a in ax):
        return []
    n = min(a.size for a in ax)
    if n == 0:
        return []
    X = np.vstack([a[:n] for a in ax])
    per = max(1, int(round(every_s * fs)))
    out = []
    for s0 in range(0, n, per):
        seg = X[:, s0:s0 + per]
        good = np.all(np.isfinite(seg), axis=0)
        if good.sum() < max(1, per // 2):
            continue
        g = np.median(seg[:, good], axis=1)
        mag = float(np.linalg.norm(g))
        if not math.isfinite(mag) or mag < MIN_GRAVITY_G:
            continue
        g = g / mag
        pitch = math.degrees(math.asin(max(-1.0, min(1.0, -float(g[1])))))
        roll = math.degrees(math.atan2(-float(g[0]), -float(g[2])))
        tc = t0 + (s0 + per / 2.0) / fs
        out.append({"t": float(tc), "pitch_deg": float(pitch), "roll_deg": float(roll)})
    return out


@F.safe(list)
def turns(angles: Sequence[dict], min_change_deg: float = 30.0,
          min_hold_s: float = 60.0) -> List[float]:
    """Times (unix s) where wrist orientation changed by >= ``min_change_deg`` and held.

    Walks the series keeping a reference (settled) orientation. A sample at least
    ``min_change_deg`` away from it starts a candidate; the candidate is accepted when the
    following samples stay within ``min_change_deg / 2`` of it for at least ``min_hold_s``
    (hold = last-sample time - first-sample time + one sampling interval). The reported time is
    the boundary between the last old-orientation sample and the first new one. Brief
    excursions (arm lifted and put back) are ignored.
    """
    ts, vs, _ = _vectors(angles)
    if ts.size < 2:
        return []
    order = np.argsort(ts, kind="stable")
    ts, vs = ts[order], vs[order]
    min_change, min_hold = float(min_change_deg), float(min_hold_s)
    dt = float(np.median(np.diff(ts))) if ts.size > 1 else 0.0
    tol = min_change / 2.0
    ref = vs[0]
    out: List[float] = []
    i = 1
    while i < ts.size:
        if _angle_deg(vs[i], ref) < min_change:
            i += 1
            continue
        j = i
        while j + 1 < ts.size and _angle_deg(vs[j + 1], vs[i]) < tol:
            j += 1
        hold = ts[j] - ts[i] + dt
        if hold >= min_hold:
            out.append(float((ts[i - 1] + ts[i]) / 2.0))
            new = vs[i:j + 1].mean(axis=0)
            ref = new / np.linalg.norm(new)
            i = j + 1
        else:
            i += 1
    return out


def _kmeans(V: np.ndarray, k: int, iters: int = 50) -> Tuple[np.ndarray, np.ndarray, float]:
    """Spherical k-means with deterministic farthest-point initialisation."""
    mean = V.mean(axis=0)
    first = int(np.argmax(V @ mean)) if np.linalg.norm(mean) > 0 else 0
    C = [V[first]]
    for _ in range(1, k):
        d = np.min(np.stack([np.sum((V - c) ** 2, axis=1) for c in C]), axis=0)
        C.append(V[int(np.argmax(d))])
    C = np.asarray(C)
    labels = np.zeros(V.shape[0], dtype=int)
    for _ in range(iters):
        D = np.stack([np.sum((V - c) ** 2, axis=1) for c in C], axis=1)
        new = np.argmin(D, axis=1)
        for c in range(k):
            m = V[new == c]
            if m.size:
                s = m.mean(axis=0)
                nrm = np.linalg.norm(s)
                C[c] = s / nrm if nrm > 0 else C[c]
        if np.array_equal(new, labels) and _ > 0:
            break
        labels = new
    D = np.stack([np.sum((V - c) ** 2, axis=1) for c in C], axis=1)
    labels = np.argmin(D, axis=1)
    inertia = float(np.sum(D[np.arange(V.shape[0]), labels]))
    return labels, C, inertia


@F.safe(list)
def clusters(angles: Sequence[dict], max_k: int = 4) -> List[int]:
    """k-means labels (aligned with ``angles``) of the unit gravity vectors.

    k starts at 1 and grows while (a) the current clusters are not already tight (mean squared
    chord > ~(10 deg)^2), (b) adding one more cluster at least halves the inertia (elbow) and
    (c) every resulting cluster holds >= 10 % of intervals. Labels are renumbered by cluster size
    (0 = most common orientation). Entries of ``angles`` that are unusable get label -1.
    """
    ts, V, idx = _vectors(angles)
    n_all = len(angles) if angles is not None and not isinstance(angles, (str, bytes, dict)) else 0
    if n_all == 0:
        return []
    out = [-1] * n_all
    if V.shape[0] == 0:
        return out
    if V.shape[0] < 2:
        out[idx[0]] = 0
        return out
    max_k = int(max(1, min(int(max_k), V.shape[0])))
    best_labels, _, inertia = _kmeans(V, 1)
    for k in range(2, max_k + 1):
        if inertia / V.shape[0] <= MIN_SPREAD:
            break
        labels, _, new_inertia = _kmeans(V, k)
        shares = np.bincount(labels, minlength=k) / V.shape[0]
        if new_inertia > SPLIT_GAIN * inertia or shares.min() < MIN_SHARE:
            break
        best_labels, inertia = labels, new_inertia
    counts = np.bincount(best_labels)
    rank = {int(c): r for r, c in enumerate(sorted(range(counts.size), key=lambda c: (-counts[c], c)))}
    for j, i in enumerate(idx):
        out[i] = int(rank[int(best_labels[j])])
    return out


@F.safe(list)
def cluster_centers(angles: Sequence[dict], labels: Sequence[int]) -> List[Tuple[float, float, float]]:
    """Unit gravity-vector centre of each label 0..max(labels), for :func:`cluster_label`."""
    ts, V, idx = _vectors(angles)
    lab = [labels[i] for i in idx] if labels is not None else []
    if not lab or len(lab) != V.shape[0]:
        return []
    lab = np.asarray(lab, dtype=int)
    out = []
    for c in range(int(lab.max()) + 1):
        m = V[lab == c]
        if m.size == 0:
            out.append((0.0, 0.0, 0.0))
            continue
        s = m.mean(axis=0)
        nrm = float(np.linalg.norm(s)) or 1.0
        out.append(tuple(float(v) for v in s / nrm))
    return out


def cluster_label(center_xyz) -> str:
    """Plain-English name for a gravity-vector cluster centre (CoreMotion convention).

    Names describe the *watch*: "face up" (screen toward the ceiling), "face down", "on its side"
    (screen vertical, crown/band edge up or down), "pointing up"/"pointing down" (12 o'clock
    toward ceiling/floor, i.e. forearm roughly vertical). A "tilted" prefix is used when no axis
    dominates. This is a proxy for body position, not a measurement of it: e.g. "face up" is
    common lying supine with arms at the sides, "on its side" lying on the side, but arm
    placement varies.
    """
    try:
        g = np.asarray([float(v) for v in center_xyz], dtype=float)
        if g.size != 3 or not np.all(np.isfinite(g)):
            return "unknown"
        nrm = float(np.linalg.norm(g))
        if nrm < 1e-9:
            return "unknown"
        gx, gy, gz = (g / nrm).tolist()
    except (TypeError, ValueError):
        return "unknown"
    ax = int(np.argmax(np.abs([gx, gy, gz])))
    comp = [gx, gy, gz][ax]
    if ax == 2:
        name = "face up" if comp < 0 else "face down"
    elif ax == 1:
        name = "pointing up" if comp < 0 else "pointing down"
    else:
        name = "on its side"
    return name if abs(comp) >= 0.8 else f"tilted {name}"
