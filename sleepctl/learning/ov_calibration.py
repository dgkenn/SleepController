"""Morning re-tuning of the live OpenVitals stager against Apple's stages.

Each night that has Apple's hypnogram (``consensus_hypnogram.apple``) and the night's heart rate
is REPLAYED causally (``ml.openvitals.live.replay_causal``: what the live stager would have said
minute by minute) and four per-class log offsets are fitted to maximise agreement with Apple.

Guarding against fitting noise:
  - with fewer than ``MIN_VALIDATE_NIGHTS`` nights the offsets are SHRUNK by n/(n+2) and marked
    "provisional" (one night of a user's labels is real information, not a validation);
  - from ``MIN_VALIDATE_NIGHTS`` on, leave-one-night-out: tuned offsets must beat the raw model on
    the nights they were not fitted on, or they are switched off ("rejected");
  - only the latest ``MAX_NIGHTS`` nights count (a new Watch or firmware moves the target).

Apple, not the consensus, is the reference: the live stager IS OpenVitals, so letting OpenVitals
vote on its own target would be circular (docs/STAGING_GROUND_TRUTH.md).

Private: the calibration (four numbers + agreement figures) lives in ``settings_kv``.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Dict, List, Optional

KV_KEY = "ov_live_calibration"
MIN_VALIDATE_NIGHTS = 3
MAX_NIGHTS = 14
MIN_EPOCHS = 120
#: Heart-rate density (readings per minute) a night needs to be used for tuning.
MIN_HR_PER_MIN = 1.0


def _kv_set(conn, key: str, value) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, json.dumps(value)))
    conn.commit()


def load(conn) -> Optional[dict]:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None


def active_offsets(conn) -> Optional[Dict[str, float]]:
    cal = load(conn) or {}
    return cal.get("offsets") if cal.get("mode") in ("provisional", "validated") else None


def _apple_nights(conn) -> Dict[str, Dict[float, str]]:
    out: Dict[str, Dict[float, str]] = {}
    try:
        rows = conn.execute("SELECT night_date, epoch_unix, apple FROM consensus_hypnogram "
                            "WHERE apple IS NOT NULL AND apple != '' ORDER BY night_date, "
                            "epoch_unix").fetchall()
    except Exception:
        return out
    for nd, t, a in rows:
        out.setdefault(str(nd), {})[round(float(t))] = str(a)
    return {nd: v for nd, v in out.items() if len(v) >= MIN_EPOCHS}


def _replayed(conn, night_date: str, epochs: Dict[float, str], replay=None) -> Dict[float, list]:
    """Causal replay of one night (cached in ``ov_replay``: it is a hundred model runs).
    Empty for a night whose heart rate is sparser than the live feed."""
    from sleepctl.learning.wearable_consensus import night_hr
    lo, hi = min(epochs), max(epochs) + 30.0
    hr = night_hr(conn, lo - 1800.0, hi + 600.0)
    # Only nights with heart rate as dense as the live feed (>= 1 a minute): a night staged from
    # Apple Health's reading-every-few-minutes is a different input, and offsets fitted on it
    # would mis-tune the live stager (2026-12-02: 5 of 6 Apple nights were that sparse).
    span_min = max(1.0, (hi - lo) / 60.0)
    if len(hr) < 30 or len([t for t, _ in hr if lo <= t <= hi]) < MIN_HR_PER_MIN * span_min:
        return {}
    conn.execute("CREATE TABLE IF NOT EXISTS ov_replay (night_date TEXT PRIMARY KEY, data TEXT)")
    row = conn.execute("SELECT data FROM ov_replay WHERE night_date = ?", (night_date,)).fetchone()
    if row and row[0] and row[0] != "{}":
        return {float(k): v for k, v in json.loads(row[0]).items()}
    if replay is None:
        from sleepctl.ml.openvitals.live import replay_causal as replay
    probs = replay(hr, lo, hi)
    conn.execute("INSERT OR REPLACE INTO ov_replay (night_date, data) VALUES (?, ?)",
                 (night_date, json.dumps({str(k): v for k, v in probs.items()})))
    conn.commit()
    return probs


def _pairs(probs: Dict[float, list], epochs: Dict[float, str]):
    P, y = [], []
    for t, lab in epochs.items():
        p = probs.get(t)
        if p is None:
            p = probs.get(t - 30.0) or probs.get(t + 30.0)   # grids may be a step apart
        if p is not None and lab in ("awake", "light", "deep", "rem"):
            P.append(p)
            y.append(lab)
    return P, y


def _kappa(P, y, offsets, classes) -> Optional[float]:
    import numpy as np
    from sleepctl.learning.wearable_consensus import cohen_kappa
    from sleepctl.ml.openvitals.live import apply_offsets
    pred = [classes[int(np.argmax(apply_offsets(p, offsets, classes)))] for p in P]
    return cohen_kappa(y, pred)


def calibrate(conn, replay=None, classes=None) -> dict:
    """Refit and store. ``replay``/``classes`` are injectable for tests."""
    from sleepctl.ml.openvitals.live import fit_offsets
    if classes is None:
        from sleepctl.ml.openvitals.live import _classes
        classes = _classes()
    nights = sorted(_apple_nights(conn).items())[-MAX_NIGHTS:]
    data = []
    for nd, epochs in nights:
        P, y = _pairs(_replayed(conn, nd, epochs, replay=replay), epochs)
        if len(P) >= MIN_EPOCHS:
            data.append((nd, P, y))
    n = len(data)
    result = {"fitted": datetime.now().isoformat(timespec="seconds"), "nights": n,
              "reference": "apple", "classes": list(classes)}
    if n == 0:
        result.update(mode="none", offsets=None,
                      rationale="no night with both Apple's stages and the night's heart rate")
        _kv_set(conn, KV_KEY, result)
        return result
    allP = [p for _, P, _ in data for p in P]
    ally = [l for _, _, y in data for l in y]
    full = fit_offsets(allP, ally, classes)
    raw_k = _kappa(allP, ally, None, classes)
    if n < MIN_VALIDATE_NIGHTS:
        shrink = n / (n + 2.0)
        offsets = {c: round(v * shrink, 3) for c, v in full.items()}
        result.update(mode="provisional", offsets=offsets, shrink=round(shrink, 3),
                      kappa_raw=raw_k, kappa_tuned=_kappa(allP, ally, offsets, classes),
                      rationale=f"{n} night(s): offsets shrunk x{shrink:.2f} until "
                                f"{MIN_VALIDATE_NIGHTS} nights allow a held-out check")
    else:
        held_raw, held_tuned = [], []
        for i, (_, P, y) in enumerate(data):
            trP = [p for j, (_, Q, _) in enumerate(data) if j != i for p in Q]
            trY = [l for j, (_, _, Y) in enumerate(data) if j != i for l in Y]
            w = fit_offsets(trP, trY, classes)
            held_raw.append(_kappa(P, y, None, classes) or 0.0)
            held_tuned.append(_kappa(P, y, w, classes) or 0.0)
        mr, mt = sum(held_raw) / n, sum(held_tuned) / n
        ok = mt > mr + 0.01
        result.update(mode="validated" if ok else "rejected", offsets=full if ok else None,
                      kappa_raw=round(mr, 3), kappa_tuned=round(mt, 3),
                      rationale=(f"held-out kappa {mr:.2f} -> {mt:.2f} over {n} nights"
                                 + ("" if ok else ": no held-out gain, raw model kept")))
    for k in ("kappa_raw", "kappa_tuned"):
        if isinstance(result.get(k), float):
            result[k] = round(result[k], 3)
    _kv_set(conn, KV_KEY, result)
    return result


def snapshot(conn) -> dict:
    """Mode, night count and agreement only (public-safe: no stage minutes)."""
    cal = load(conn) or {}
    return {k: cal.get(k) for k in ("mode", "nights", "kappa_raw", "kappa_tuned", "fitted")}


__all__ = ["calibrate", "load", "active_offsets", "snapshot", "KV_KEY"]
