"""Worker for the open-source models that live in their own Python environment.

Run ONLY by ``sleepctl.ml.oss_sidecar`` with the sidecar environment's interpreter
(``.run/venv-oss``, made by the watchdog), never imported by the daemon or the API: its packages
(SleepECG, Arcascope ``circadian``) pin numpy/scipy/pandas versions the main environment must
not be forced onto. Standard library + those packages only; no ``sleepctl`` imports.

Protocol: one JSON object on stdin ``{"cmd": ..., ...}``, one JSON object on stdout.

  ping       -> {"ok": true, "versions": {...}}
  sleep_comfort {"temp_c", "rh", "clo", "quilt_cm"} -> {"ok", "sensation", "skin_c", "set_c"}
  sleepecg   {"beats": [seconds since start...], "start_clock": "HH:MM:SS",
              "age": int|null, "gender": 0|1|null, "classifier": "wrn-gru-mesa"}
             -> {"ok": true, "epoch_s": 30, "classes": ["wake","rem","nrem"], "probs": [[...]...]}
  circadian  {"hours": [h0, h1, ...] (hours since the series start), "lux": [...],
              "start_clock_h": float (local clock hour of hours[0]), "model": "Hannay19TP"}
             -> {"ok": true, "cbtmin_h": [...], "dlmo_h": [...]} (hours since the series start)

Licences: SleepECG BSD-3-Clause (its bundled MESA classifier: see its documentation);
circadian (Arcascope) Apache-2.0/MIT. Installed by pip into the sidecar environment, not
vendored into this repository.
"""

from __future__ import annotations

import json
import sys
import warnings


def _ping(_req):
    out = {}
    for mod in ("sleepecg", "circadian", "pythermalcomfort", "numpy", "scipy"):
        try:
            m = __import__(mod)
            out[mod] = getattr(m, "__version__", "?")
        except Exception:
            out[mod] = None
    return {"ok": True, "versions": out}


def _sleepecg(req):
    import datetime as dt

    import numpy as np
    import sleepecg

    beats = np.asarray(req.get("beats") or [], dtype=float)
    if beats.size < 600:
        return {"ok": False, "error": "too few beats"}
    hh, mm, ss = (int(x) for x in str(req.get("start_clock", "23:00:00")).split(":"))
    subject = sleepecg.SubjectData(gender=req.get("gender"), age=req.get("age"))
    rec = sleepecg.SleepRecord(sleep_stage_duration=30,
                               recording_start_time=dt.time(hh % 24, mm % 60, ss % 60),
                               heartbeat_times=beats, subject_data=subject)
    clf = sleepecg.load_classifier(str(req.get("classifier") or "wrn-gru-mesa"), "SleepECG")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        probs = sleepecg.stage(clf, rec, return_mode="prob")
    # columns follow SleepStage for this mode: 0 undefined, 1 NREM, 2 REM, 3 WAKE
    probs = np.asarray(probs, dtype=float)
    if probs.ndim != 2 or probs.shape[1] < 4:
        return {"ok": False, "error": f"unexpected output shape {list(probs.shape)}"}
    out = []
    for row in probs:
        w, r, n = float(row[3]), float(row[2]), float(row[1])
        s = w + r + n
        out.append(None if s <= 0 or row[0] > max(w, r, n)
                   else [round(w / s, 4), round(r / s, 4), round(n / s, 4)])
    return {"ok": True, "epoch_s": 30, "classes": ["wake", "rem", "nrem"], "probs": out,
            "mode": getattr(clf, "stages_mode", None)}


def _circadian(req):
    import numpy as np
    from circadian import models

    hours = np.asarray(req.get("hours") or [], dtype=float)
    lux = np.asarray(req.get("lux") or [], dtype=float)
    if hours.size < 48 or hours.size != lux.size:
        return {"ok": False, "error": "need matching hours/lux, at least 48 points"}
    # The models' clock is hours since a midnight; shift so hours[0] sits at its clock hour.
    t = hours - hours[0] + float(req.get("start_clock_h", 0.0))
    name = str(req.get("model") or "Hannay19TP")
    model = getattr(models, name)()
    # Start from the model's own entrained state: integrate a few regular days first would be
    # better, but the series is long (>= 7 days) and the first days are discarded below.
    traj = model.integrate(t, input=np.clip(lux, 0.0, 1e5))
    cbt = [float(x) for x in np.asarray(model.cbt(traj)).ravel()]
    try:
        dlmo = [float(x) for x in np.asarray(model.dlmos(traj)).ravel()]
    except Exception:
        dlmo = []
    off = float(req.get("start_clock_h", 0.0))
    return {"ok": True, "model": name,
            "cbtmin_h": [round(x - off, 3) for x in cbt],
            "dlmo_h": [round(x - off, 3) for x in dlmo]}


def _sleep_comfort(req):
    """Yan et al. 2022 two-node sleep model (pythermalcomfort): an hour under a duvet in this
    room -> thermal sensation and skin temperature at the end of it."""
    from pythermalcomfort.models import two_nodes_gagge_sleep

    n = 60
    t = float(req["temp_c"])
    r = two_nodes_gagge_sleep(tdb=[t] * n, tr=[t] * n, v=[float(req.get("v", 0.1))] * n,
                              rh=[float(req["rh"])] * n, clo=[float(req.get("clo", 0.4))] * n,
                              thickness_quilt=[float(req.get("quilt_cm", 3.0))] * n)
    return {"ok": True, "sensation": round(float(r.t_sens[-1]), 2),
            "skin_c": round(float(r.t_skin[-1]), 2), "set_c": round(float(r.set[-1]), 2)}


CMDS = {"ping": _ping, "sleepecg": _sleepecg, "circadian": _circadian,
        "sleep_comfort": _sleep_comfort}


def main() -> int:
    try:
        req = json.loads(sys.stdin.read() or "{}")
        fn = CMDS.get(str(req.get("cmd")))
        out = fn(req) if fn else {"ok": False, "error": f"unknown cmd {req.get('cmd')!r}"}
    except Exception as exc:  # report, never a traceback on stdout
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
