"""Should the accelerometer's wake override stand, and at what threshold? Asked every morning.

``state_estimator`` calls a tick awake when the wrist's counts reach
``est_stage_actigraphy_wake_pim`` in the last minute, ahead of every stager. Scored against the
reference on this sleeper's nights, those labels agreed worse than chance while the stager it
overrides did well, but on only 136 epochs. So the box replays its own logged nights (the
per-epoch log plus the stored counts) with the override off and at other thresholds and moves
only on a clear, held-out win:

* each night is scored with the setting picked on the OTHER nights (leave one night out);
* at least :data:`MIN_NIGHTS` nights better than today's, more than half of all nights, mean
  wake kappa up by :data:`MIN_GAIN`, and enough epochs actually changed;
* never one marked awakening fewer than today's setting catches, on any night.

Compared with the shipped setting every time, so it reverts by itself when the evidence goes.
Only the stage LABEL changes: the wake detector's own motion witness is untouched.
Aggregates only (:func:`snapshot` is published).
"""

from __future__ import annotations

import json
from bisect import bisect_right
from datetime import datetime, timezone
from typing import Dict, List, Optional

from sleepctl.learning.live_sources import _binary
from sleepctl.learning.wake_truth import MARK_WINDOW_S, declared_events
from sleepctl.ml import personal_stager as ps

KV_KEY = "motion_wake_tuning"
DEFAULT = {"enabled": True, "pim": 5.0}
CANDIDATES = (DEFAULT, {"enabled": False, "pim": 5.0}, {"enabled": True, "pim": 3.0},
              {"enabled": True, "pim": 10.0}, {"enabled": True, "pim": 20.0},
              {"enabled": True, "pim": 40.0})
MIN_NIGHTS = 5
MIN_GAIN = 0.05
#: labelled epochs whose label must differ before anything moves (2.5 h)
MIN_CHANGED = 300
#: counts older than this at the tick are not live
STALE_S = 300.0


def _name(c: dict) -> str:
    return f"motion>={c['pim']:g}" if c["enabled"] else "off"


def apply(tunables, chosen: dict) -> None:
    tunables.est_stage_motion_label_enabled = bool(chosen.get("enabled", True))
    pim = chosen.get("pim")
    tunables.est_stage_motion_label_pim = None if pim in (None, DEFAULT["pim"]) else float(pim)


def setting(conn) -> dict:
    """What the daemon should run: the adopted change, else the shipped behaviour."""
    return (snapshot(conn) or {}).get("adopted") or dict(DEFAULT)


def snapshot(conn) -> Optional[dict]:
    try:
        r = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        return json.loads(r[0]) if r and r[0] else None
    except Exception:
        return None


def _counts(conn, lo: float, hi: float):
    """``(times, pims)`` of the wrist counts in the span (``actigraphy.ts`` is UTC)."""
    def iso(u):
        return datetime.fromtimestamp(u, timezone.utc).isoformat()
    try:
        rows = conn.execute("SELECT ts, pim FROM actigraphy WHERE ts BETWEEN ? AND ? AND "
                            "pim IS NOT NULL ORDER BY ts", (iso(lo - 400), iso(hi + 60))).fetchall()
    except Exception:
        return [], []
    times, pims = [], []
    for ts, pim in rows:
        try:
            times.append(datetime.fromisoformat(ts).timestamp())
            pims.append(float(pim))
        except ValueError:
            continue
    return times, pims


def _motion(times, pims, now: float) -> Optional[float]:
    """The largest count in the last live window, as ``_actigraphy_wake`` sees it."""
    j = bisect_right(times, now)
    if not j or times[j - 1] < now - STALE_S:
        return None
    i = bisect_right(times, times[j - 1] - 60.0 - 1e-6)
    return max(pims[i:j])


def _label(row: dict, motion: Optional[float], c: dict) -> Optional[str]:
    """The stage this tick would have had under candidate ``c``; None if it cannot be told."""
    source = str(row.get("final_source") or "")
    final = row.get("final_stage") if row.get("final_stage") in ps.CLASSES else None
    if "+marker" in source:
        return None
    fired = source.startswith("actigraphy_wake")
    # where the Pod's label led, or the phone said awake, the override decides nothing
    if "phone_awake" in source or source.startswith("sensor") or not (fired or row["estimator_ran"]):
        return final
    if c["enabled"] and motion is not None and motion >= c["pim"]:
        return "awake"
    return ps.chain_fallback(row.get("sources")) if fired else final


def _nights(conn, labels: Dict[float, str]) -> List[dict]:
    by: Dict[str, list] = {}
    for t, r in ps.logged_epochs(conn).items():
        by.setdefault(r["night_date"], []).append((t, r))
    markers = [e["t"].timestamp() for e in declared_events(conn)
               if e["awake"] and e["kind"] != "review"]
    out = []
    for night in sorted(by):
        rows = sorted(by[night], key=lambda x: x[0])
        times, pims = _counts(conn, rows[0][0], rows[-1][0])
        here = [m for m in markers if rows[0][0] <= m <= rows[-1][0] + ps.EPOCH_S]
        said = []
        for t, r in rows:
            motion = _motion(times, pims, t + ps.EPOCH_S)
            labs = [_label(r, motion, c) for c in CANDIDATES]
            if all(labs):
                truth = labels.get(t)
                if any(abs(t - m) <= 60.0 for m in here):
                    truth = "awake"
                said.append((t, truth, labs))
        scored = [(truth, labs) for _, truth, labs in said if truth in ps.CLASSES]
        if len(scored) < ps.MIN_NIGHT_EPOCHS:
            continue
        per = []
        for i in range(len(CANDIDATES)):
            asleep = [lab[i] for truth, lab in scored if truth != "awake"]
            per.append({
                "kappa": _binary([(truth, lab[i]) for truth, lab in scored], "awake"),
                "caught": sum(1 for m in here if any(
                    abs(t - m) <= MARK_WINDOW_S and lab[i] == "awake" for t, _, lab in said)),
                "false": sum(1 for a in asleep if a == "awake"), "asleep": len(asleep),
                "changed": sum(1 for _, lab in scored if lab[i] != lab[0])})
        out.append({"marked": len(here), "epochs": len(scored), "per": per})
    return out


def _safe(nights: List[dict], i: int) -> bool:
    return all(n["per"][i]["caught"] >= n["per"][0]["caught"] for n in nights)


def _best(nights: List[dict]) -> int:
    """The candidate with the highest mean wake kappa that loses no marked awakening."""
    def mean(i):
        return sum(n["per"][i]["kappa"] for n in nights) / len(nights)
    ok = [i for i in range(len(CANDIDATES)) if _safe(nights, i)]
    return max(ok, key=lambda i: (mean(i), i == 0)) if ok else 0


def _verdict(nights: List[dict], picks: List[int]) -> dict:
    gains = [n["per"][i]["kappa"] - n["per"][0]["kappa"] for n, i in zip(nights, picks)]
    return {"gain": round(sum(gains) / len(gains), 3), "better": sum(g > 0 for g in gains),
            "changed_epochs": sum(n["per"][i]["changed"] for n, i in zip(nights, picks)),
            "marked_kept": all(n["per"][i]["caught"] >= n["per"][0]["caught"]
                               for n, i in zip(nights, picks))}


def _passes(v: dict, n: int) -> bool:
    return (v["marked_kept"] and v["better"] >= MIN_NIGHTS and v["better"] > n / 2.0
            and v["gain"] >= MIN_GAIN and v["changed_epochs"] >= MIN_CHANGED)


def build(conn, labels: Optional[Dict[float, str]] = None) -> dict:
    labels = ps.reference_labels(conn) if labels is None else labels
    nights = _nights(conn, labels) if labels else []
    n = len(nights)
    out: dict = {"computed": datetime.now().replace(microsecond=0).isoformat(), "nights": n,
                 "adopted": None, "candidates": {}, "held_out": None}
    for i, c in enumerate(CANDIDATES):
        if not nights:
            break
        asleep = sum(x["per"][i]["asleep"] for x in nights)
        out["candidates"][_name(c)] = {
            "kappa_wake": round(sum(x["per"][i]["kappa"] for x in nights) / n, 3),
            "marked_caught": sum(x["per"][i]["caught"] for x in nights),
            "marked": sum(x["marked"] for x in nights),
            "false_alarm_share": (round(sum(x["per"][i]["false"] for x in nights) / asleep, 3)
                                  if asleep else None)}
    if n < MIN_NIGHTS:
        out["reason"] = f"today's behaviour: {n}/{MIN_NIGHTS} comparable nights so far"
        return out
    held = _verdict(nights, [_best(nights[:k] + nights[k + 1:]) for k in range(n)])
    out["held_out"] = held
    pick = _best(nights)
    if pick and _passes(held, n) and _passes(_verdict(nights, [pick] * n), n):
        out["adopted"] = dict(CANDIDATES[pick])
        out["reason"] = (f"{_name(CANDIDATES[pick])}: wake kappa +{held['gain']:.2f} held out, "
                         f"better on {held['better']}/{n} nights, no marked awakening lost")
    else:
        out["reason"] = (f"today's behaviour: held-out gain {held['gain']:+.2f}, better on "
                         f"{held['better']}/{n} nights (needs +{MIN_GAIN}, {MIN_NIGHTS} nights and "
                         f"most of them, no marked awakening lost)")
    return out


def run(conn, labels: Optional[Dict[float, str]] = None) -> dict:
    rep = build(conn, labels)
    conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO "
                 "UPDATE SET value = excluded.value", (KV_KEY, json.dumps(rep)))
    conn.commit()
    return rep
