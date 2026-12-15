"""Open-source models run in their own Python environment (the "sidecar").

Two published models feed the controller through here:

* **SleepECG** (Brunner & Billinger, BSD-3; github.com/cbrnr/sleepecg): wake / REM / NREM from
  heartbeat times with a GRU trained on MESA. Tested on SHHS ECG: kappa 0.70 (wake/REM/NREM).
  Unlike OpenVitals (heart rate only) it reads heart-rate VARIABILITY, so it is a second,
  partly independent live vote whenever beat intervals are flowing (the Polar Verity's PPI).
* **circadian** (Arcascope, Apache-2.0): Hannay 2019 two-population model. Turns a light
  history into the body clock's phase: CBTmin (core temperature minimum) and DLMO (dim-light
  melatonin onset). With Apple Watch activity it reached DLMO MAE ~2 h in shift workers.

Their packages pin numpy/scipy/pandas versions the daemon's environment must not be forced
onto, so they live in ``.run/venv-oss`` (the watchdog creates it) and are called through
``oss_worker.py`` as a subprocess with a timeout. Anything missing -> ``None``, and every
caller falls back to what it did before.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Callable, Dict, List, Optional, Sequence, Tuple

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oss_worker.py")
DEFAULT_TIMEOUT_S = 60.0
_AVAIL_TTL_S = 600.0
_avail: Dict[str, object] = {"at": 0.0, "ok": False, "versions": None}
_avail_lock = threading.Lock()


def run_dir() -> str:
    db = os.environ.get("SLEEPCTL_DB", "")
    root = os.path.dirname(db) if db else os.getcwd()
    return os.path.join(root, ".run")


def python_path() -> Optional[str]:
    """The sidecar interpreter: ``SLEEPCTL_OSS_PYTHON``, else ``.run/venv-oss``'s."""
    env = os.environ.get("SLEEPCTL_OSS_PYTHON", "").strip()
    if env:
        return env if os.path.isfile(env) else None
    base = os.path.join(run_dir(), "venv-oss")
    for rel in (("Scripts", "python.exe"), ("bin", "python")):
        p = os.path.join(base, *rel)
        if os.path.isfile(p):
            return p
    return None


def call(cmd: str, payload: Optional[dict] = None,
         timeout: float = DEFAULT_TIMEOUT_S) -> Optional[dict]:
    """Run one worker command; the parsed reply when ``ok``, else None. Never raises."""
    py = python_path()
    if not py:
        return None
    req = dict(payload or {})
    req["cmd"] = cmd
    try:
        kw = {}
        if sys.platform == "win32":
            kw["creationflags"] = 0x08000000      # CREATE_NO_WINDOW
        proc = subprocess.run([py, "-I", WORKER], input=json.dumps(req), capture_output=True,
                              text=True, timeout=timeout, **kw)
        out = json.loads(proc.stdout or "{}")
    except Exception:
        return None
    return out if isinstance(out, dict) and out.get("ok") else None


def available(force: bool = False) -> bool:
    """The sidecar answers ``ping`` with SleepECG and circadian importable (cached 10 min)."""
    with _avail_lock:
        if not force and time.monotonic() - float(_avail["at"]) < _AVAIL_TTL_S and _avail["at"]:
            return bool(_avail["ok"])
    out = call("ping", timeout=30.0)
    vers = (out or {}).get("versions") or {}
    ok = bool(vers.get("sleepecg")) and bool(vers.get("circadian"))
    with _avail_lock:
        _avail.update(at=time.monotonic(), ok=ok, versions=vers or None)
    return ok


def versions() -> Optional[dict]:
    return _avail.get("versions")  # type: ignore[return-value]


# ------------------------------------------------------------------ beats
def beat_times(batches: Sequence[Tuple[float, Sequence[float]]]) -> List[float]:
    """Absolute beat times (unix s) from ``(batch_end_unix, [rr_ms...])`` batches, the way the
    receivers store them (``rr_intervals``: the batch's ingest time, then its intervals).
    Each batch is laid back from its end time; overlapping or out-of-order beats are dropped
    so the series is strictly increasing."""
    out: List[float] = []
    for end, rrs in sorted(batches, key=lambda b: b[0]):
        t = float(end)
        local: List[float] = []
        for rr in reversed([float(x) for x in rrs if 250.0 <= float(x) <= 2500.0]):
            local.append(t)
            t -= rr / 1000.0
        for bt in reversed(local):
            if not out or bt > out[-1] + 0.2:
                out.append(round(bt, 3))
    return out


def rr_batches(conn, lo_unix: float, hi_unix: float) -> List[Tuple[float, List[float]]]:
    """``rr_intervals`` rows in [lo, hi] as ``(unix, [rr_ms...])``, one source: the one with the
    most beats in the span (a continuous strap over a sparse late upload)."""
    from datetime import timezone
    a = datetime.fromtimestamp(lo_unix, timezone.utc).isoformat()
    b = datetime.fromtimestamp(hi_unix, timezone.utc).isoformat()
    try:
        latest = conn.execute("SELECT source FROM rr_intervals WHERE ts >= ? AND ts <= ? "
                              "GROUP BY source ORDER BY SUM(COALESCE(n, 0)) DESC, MAX(id) DESC "
                              "LIMIT 1", (a, b)).fetchone()
        if latest is None:
            return []
        rows = conn.execute("SELECT ts, rr_ms FROM rr_intervals WHERE ts >= ? AND ts <= ? "
                            "AND source IS ? ORDER BY ts", (a, b, latest[0])).fetchall()
    except Exception:
        return []
    out = []
    for ts, rr in rows:
        try:
            out.append((datetime.fromisoformat(ts).timestamp(), [float(v) for v in json.loads(rr)]))
        except Exception:
            continue
    return out


# ------------------------------------------------------------------ SleepECG
MIN_BEATS = 600            # ~10 min of beats
MIN_COVERAGE = 0.5         # beats must cover half the span staged


def sleepecg_stage(beats_unix: Sequence[float], age: Optional[int] = None,
                   gender: Optional[int] = None, timeout: float = DEFAULT_TIMEOUT_S
                   ) -> Optional[Dict[str, object]]:
    """``{"start": unix, "epoch_s": 30, "probs": [[wake, rem, nrem] | None, ...]}`` or None."""
    if len(beats_unix) < MIN_BEATS:
        return None
    t0 = float(beats_unix[0])
    span = float(beats_unix[-1]) - t0
    if span <= 0 or len(beats_unix) * 0.6 < MIN_COVERAGE * span:   # >= 0.6 s per beat
        return None
    clock = datetime.fromtimestamp(t0).strftime("%H:%M:%S")
    out = call("sleepecg", {"beats": [round(b - t0, 3) for b in beats_unix],
                            "start_clock": clock, "age": age, "gender": gender},
               timeout=timeout)
    if not out:
        return None
    return {"start": t0, "epoch_s": float(out.get("epoch_s") or 30), "probs": out.get("probs") or []}


class LiveSleepECG:
    """SleepECG on the night so far, refreshed in the background so a control tick never
    waits on the subprocess. ``predict`` returns the newest epoch's ``(label, conf, probs)``
    from the last finished run (None until one has finished, or when it is stale)."""

    RERUN_S = 300.0          # one run per 5 min: SleepECG's windows look ~2.5 min ahead anyway
    STALE_S = 900.0          # an answer older than this is not used

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._last_start = 0.0
        self._result: Optional[Tuple[float, float, Tuple[str, float, List[float]]]] = None
        self._night: Optional[float] = None

    def _run(self, night_start: float, now: float, loader: Callable[[float, float], list],
             age, gender) -> None:
        try:
            beats = beat_times(loader(night_start, now))
            res = sleepecg_stage(beats, age=age, gender=gender)
            label = None
            if res and res["probs"]:
                probs = res["probs"]
                k = len(probs) - 1
                while k >= 0 and probs[k] is None:
                    k -= 1
                end_k = res["start"] + (k + 1) * res["epoch_s"] if k >= 0 else 0
                if k >= 0 and now - end_k <= 600.0:
                    p = [float(x) for x in probs[k]]
                    i = max(range(3), key=lambda j: p[j])
                    label = (("wake", "rem", "nrem")[i], p[i], p)
            with self._lock:
                self._result = (night_start, now, label) if label else None
        except Exception:
            with self._lock:
                self._result = None
        finally:
            with self._lock:
                self._running = False

    def predict(self, night_start: float, now: float, loader: Callable[[float, float], list],
                age: Optional[int] = None, gender: Optional[int] = None
                ) -> Optional[Tuple[str, float, List[float]]]:
        with self._lock:
            if self._night != night_start:
                self._night, self._result, self._last_start = night_start, None, 0.0
            due = not self._running and now - self._last_start >= self.RERUN_S
            if due and now - night_start >= 20 * 60:
                self._running, self._last_start = True, now
                threading.Thread(target=self._run, name="sleepecg-live", daemon=True,
                                 args=(night_start, now, loader, age, gender)).start()
            r = self._result
        if r is None or r[0] != night_start or now - r[1] > self.STALE_S:
            return None
        return r[2]


_LIVE: Optional[LiveSleepECG] = None


def live_sleepecg() -> Optional[LiveSleepECG]:
    global _LIVE
    if not available():
        return None
    if _LIVE is None:
        _LIVE = LiveSleepECG()
    return _LIVE


def blend_with_openvitals(ov_probs: Sequence[float], ov_classes: Sequence[str],
                          ecg_probs: Sequence[float], ecg_weight: float = 0.5
                          ) -> Dict[str, float]:
    """One posterior over OpenVitals' classes from both models. SleepECG's NREM mass is split
    between light and deep in OpenVitals' own proportion (SleepECG cannot tell them apart)."""
    ov = {c: float(p) for c, p in zip(ov_classes, ov_probs)}
    w = max(0.0, min(1.0, float(ecg_weight)))
    e_wake, e_rem, e_nrem = (float(x) for x in ecg_probs)
    nrem_ov = ov.get("light", 0.0) + ov.get("deep", 0.0)
    split_l = ov.get("light", 0.0) / nrem_ov if nrem_ov > 1e-9 else 0.8
    ecg = {"awake": e_wake, "rem": e_rem, "light": e_nrem * split_l,
           "deep": e_nrem * (1.0 - split_l)}
    out = {c: (1.0 - w) * ov.get(c, 0.0) + w * ecg.get(c, 0.0) for c in ov}
    s = sum(out.values()) or 1.0
    return {c: v / s for c, v in out.items()}


# ------------------------------------------------------------------ circadian
def circadian_phase(hours: Sequence[float], lux: Sequence[float], start_clock_h: float,
                    model: str = "Hannay19TP", timeout: float = 120.0) -> Optional[dict]:
    out = call("circadian", {"hours": list(hours), "lux": list(lux),
                             "start_clock_h": float(start_clock_h), "model": model},
               timeout=timeout)
    return out


__all__ = ["available", "call", "beat_times", "rr_batches", "sleepecg_stage", "LiveSleepECG",
           "live_sleepecg", "blend_with_openvitals", "circadian_phase", "python_path"]
