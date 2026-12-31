"""Which live stage source is actually right for this sleeper? A nightly scoreboard.

The live stage is whichever source wins a fixed order (docs/LIVE_STAGING_INPUTS.md): the Pod's
own stage when its heart-rate sample is fresh, else OpenVitals, the bundled stager, a rule. That
order was set by belief, not by measurement: "Eight Sleep agrees with Apple at kappa ~0.85" is
true of its FINAL hypnogram, while the label the controller reads in the night is the newest
run of a hypnogram still being written, 30-40 minutes behind. On 2026-12-16 the box's own
numbers said the live label (the Pod's on ~85% of ticks) agreed with Eight Sleep's final
hypnogram at kappa 0.30 and with Apple at 0.30, called 0-44 minutes of deep a night, and had
failed the steering trust gate on 7 of 7 nights. Nothing measured which source was at fault.

This module measures it, every morning, from the per-tick log the personal stager keeps
(``stage_features``: what every source said at the tick, the lagged Pod stage with its age, and
the stage the controller used) against the confident reference labels
(``personal_stager.reference_labels``):

* each source on its own epochs: 4-class kappa, awake-vs-asleep kappa, deep-vs-not kappa (the
  two decisions the controller makes, docs/WHAT_THE_STAGER_IS_FOR.md) and the share of deep it
  calls next to the reference's on the same epochs;
* the final label split by the source that supplied it;
* the Pod's lagged label twice: against the reference NOW (what the controller assumes) and
  against the reference at the time the label was MEASURED (now minus its age). A label that is
  good-but-late scores high on the second and low on the first; a poor one scores low on both.

* head to head: on the epochs where both the Pod's lagged label and another source answered,
  each one's kappa per night.

The source order then follows the measurement (:func:`pod_policy`): the Pod's lagged label
stops overriding the live estimator once that estimator has beaten it head to head on enough of
this sleeper's nights (>= :data:`GATE_MIN_NIGHTS` nights, mean gain >= :data:`GATE_MIN_GAIN`,
at least half the nights won), and takes the lead back if that stops being true. Demoted, the
Pod's stages still feed the night's history, the backfilled architecture and the nowcast
(``controller.stage_prior``), where their age is accounted for. Until the gate has its nights
the order is what it always was.

Aggregates only (no stage times); the health snapshot publishes them.
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

CLASSES = ("awake", "light", "deep", "rem")
EPOCH_S = 30.0
KV_KEY = "live_source_scores"
#: a source is scored once it has this many labelled epochs (an hour) ...
MIN_EPOCHS = 120
#: ... and named "best" only with this many (about three nights' worth of sleep)
MIN_EPOCHS_BEST = 1500
#: a label older than this is not compared at its measured time (the reference night is over)
MAX_AGE_MIN = 120.0
#: the Pod's label gives way to the live estimator after this many head-to-head nights ...
GATE_MIN_NIGHTS = 5
#: ... with this mean kappa gain, on at least this share of them
GATE_MIN_GAIN = 0.05
GATE_MIN_WIN_FRAC = 0.5


def _kappa(pairs: Sequence[Tuple[str, str]], classes: Sequence[str]) -> Optional[float]:
    """Cohen's kappa of (truth, predicted) pairs over ``classes``; None with nothing to score."""
    idx = {c: i for i, c in enumerate(classes)}
    use = [(idx[a], idx[b]) for a, b in pairs if a in idx and b in idx]
    n = len(use)
    if not n:
        return None
    k = len(classes)
    cm = [[0] * k for _ in range(k)]
    for a, b in use:
        cm[a][b] += 1
    po = sum(cm[i][i] for i in range(k)) / n
    rows = [sum(cm[i]) for i in range(k)]
    cols = [sum(cm[i][j] for i in range(k)) for j in range(k)]
    pe = sum(rows[i] * cols[i] for i in range(k)) / float(n * n)
    if pe >= 1.0:
        return 1.0 if po >= 1.0 else 0.0
    return (po - pe) / (1.0 - pe)


def _binary(pairs: Sequence[Tuple[str, str]], positive: str) -> Optional[float]:
    two = [("y" if a == positive else "n", "y" if b == positive else "n") for a, b in pairs]
    return _kappa(two, ("y", "n"))


def _score(pairs: List[Tuple[str, str]], nights: set) -> dict:
    """One source's agreement with the reference on its own epochs."""
    def r(x):
        return None if x is None else round(x, 3)
    asleep = [(a, b) for a, b in pairs if a != "awake"]
    called = [b for _, b in pairs if b != "awake"]
    return {
        "epochs": len(pairs), "nights": len(nights),
        "kappa": r(_kappa(pairs, CLASSES)),
        "kappa_wake": r(_binary(pairs, "awake")),
        "kappa_deep": r(_binary(pairs, "deep")),
        # share of SLEEP called deep, next to the reference's on the same epochs
        "deep_share": r(sum(1 for b in called if b == "deep") / len(called)) if called else None,
        "ref_deep_share": (r(sum(1 for a, _ in asleep if a == "deep") / len(asleep))
                           if asleep else None),
    }


def _pod_label(feats: dict) -> Optional[str]:
    """The lagged Pod stage the client held at the tick, from its one-hot features."""
    for c in CLASSES:
        if feats.get(f"pod_stage_{c}") == 1.0:
            return c
    return None


def _head_to_head(per_night: Dict[str, Tuple[list, list]]) -> Optional[dict]:
    """The Pod's lagged label against one source on the SAME epochs, night by night."""
    rows = []
    for night in sorted(per_night):
        pod_pairs, src_pairs = per_night[night]
        if len(pod_pairs) < MIN_EPOCHS:
            continue
        kp, ks = _kappa(pod_pairs, CLASSES), _kappa(src_pairs, CLASSES)
        if kp is None or ks is None:
            continue
        rows.append((len(pod_pairs), kp, ks, _binary(pod_pairs, "deep"), _binary(src_pairs, "deep")))
    if not rows:
        return None
    n = len(rows)

    def mean(i):
        vals = [r[i] for r in rows if r[i] is not None]
        return round(sum(vals) / len(vals), 3) if vals else None
    return {"nights": n, "epochs": sum(r[0] for r in rows),
            "kappa_pod": mean(1), "kappa_source": mean(2),
            "gain": round(sum(r[2] - r[1] for r in rows) / n, 3),
            "nights_won": sum(1 for r in rows if r[2] > r[1]),
            "kappa_deep_pod": mean(3), "kappa_deep_source": mean(4)}


def pod_policy(rep: dict, live: str = "openvitals") -> dict:
    """Should the Pod's lagged label keep overriding the live estimator (``live``)? Demoted
    only on a measured head-to-head win; ``{"demote", "reason", "source"}``."""
    h = (rep.get("head_to_head") or {}).get(live)
    if not h:
        return {"demote": False, "source": live,
                "reason": f"no night yet with both the Pod's label and {live} logged"}
    n, gain, wins = h["nights"], h["gain"], h["nights_won"]
    if n < GATE_MIN_NIGHTS:
        return {"demote": False, "source": live,
                "reason": (f"collecting: {n}/{GATE_MIN_NIGHTS} nights compared "
                           f"({live} {h['kappa_source']:.2f} vs the Pod's label "
                           f"{h['kappa_pod']:.2f} so far)")}
    ok = gain >= GATE_MIN_GAIN and wins >= GATE_MIN_WIN_FRAC * n
    return {"demote": bool(ok), "source": live,
            "reason": (f"{live} {h['kappa_source']:.2f} vs the Pod's label {h['kappa_pod']:.2f} "
                       f"on the same epochs over {n} nights (better on {wins}): "
                       + ("the Pod's label no longer overrides it" if ok
                          else f"the Pod's label keeps the lead (needs +{GATE_MIN_GAIN} and "
                               f"half the nights)"))}


def build(conn, labels: Optional[Dict[float, str]] = None,
          rows: Optional[Dict[float, dict]] = None, live: str = "openvitals") -> dict:
    """Score every logged live source against the reference. ``labels`` / ``rows`` are for
    tests; by default they are read from the database. Never raises."""
    out: dict = {"computed": datetime.now().replace(microsecond=0).isoformat(),
                 "nights": 0, "epochs": 0, "sources": {}, "final_by_source": {},
                 "pod_lagged": None, "head_to_head": {}, "best": None, "note": None,
                 "pod_policy": {"demote": False, "source": live,
                                "reason": "no comparison yet"}}
    try:
        from sleepctl.ml import personal_stager as ps
        labels = ps.reference_labels(conn) if labels is None else labels
        rows = ps.logged_epochs(conn) if rows is None else rows
    except Exception as exc:
        out["error"] = repr(exc)[:200]
        return out
    if not labels or not rows:
        out["note"] = "no night has both logged live sources and a confident reference yet"
        return out

    per: Dict[str, List[Tuple[str, str]]] = {}
    per_nights: Dict[str, set] = {}
    by_final: Dict[str, List[Tuple[str, str]]] = {}
    by_final_nights: Dict[str, set] = {}
    pod_now: List[Tuple[str, str]] = []
    pod_then: List[Tuple[str, str]] = []
    pod_nights: set = set()
    ages: List[float] = []
    nights: set = set()
    n_ref = 0
    # head to head: {source: {night: ([(truth, pod)], [(truth, source)])}}
    h2h: Dict[str, Dict[str, Tuple[list, list]]] = {}
    led_by_night: Dict[str, Tuple[list, list]] = {}

    def add(store, store_n, key, truth, pred, night):
        if pred in CLASSES:
            store.setdefault(key, []).append((truth, pred))
            store_n.setdefault(key, set()).add(night)

    for t, r in rows.items():
        truth = labels.get(t)
        if truth not in CLASSES:
            continue
        n_ref += 1
        night = r.get("night_date")
        nights.add(night)
        final = r.get("final_stage")
        if "+marker" in str(r.get("final_source") or ""):
            final = None                  # the sleeper's own word, not a stager's
        add(per, per_nights, "final", truth, final, night)
        src = str(r.get("final_source") or "none").split("+")[0]
        add(by_final, by_final_nights, src, truth, final, night)
        for name, lab in (r.get("sources") or {}).items():
            add(per, per_nights, str(name), truth, lab, night)
        add(per, per_nights, "personal", truth, r.get("personal_stage"), night)
        if src == "personal" and final in CLASSES and r.get("personal_stage") in CLASSES:
            a, b = led_by_night.setdefault(night, ([], []))
            a.append((truth, r["personal_stage"]))
            b.append((truth, final))
        feats = r.get("features") or {}
        pod = _pod_label(feats)
        if pod is not None:
            pod_now.append((truth, pod))
            pod_nights.add(night)
            age = feats.get("pod_stage_age_min")
            if isinstance(age, (int, float)) and 0.0 <= age <= MAX_AGE_MIN:
                ages.append(float(age))
                then = labels.get(t - round(age * 60.0 / EPOCH_S) * EPOCH_S)
                if then in CLASSES:
                    pod_then.append((then, pod))
            for name, lab in (r.get("sources") or {}).items():
                if lab in CLASSES:
                    a, b = h2h.setdefault(str(name), {}).setdefault(night, ([], []))
                    a.append((truth, pod))
                    b.append((truth, lab))

    out["nights"], out["epochs"] = len(nights), n_ref
    out["sources"] = {k: _score(v, per_nights[k]) for k, v in sorted(per.items())
                      if len(v) >= MIN_EPOCHS}
    total_final = sum(len(v) for v in by_final.values()) or 1
    out["final_by_source"] = {
        k: dict(_score(v, by_final_nights[k]), share=round(len(v) / total_final, 3))
        for k, v in sorted(by_final.items()) if len(v) >= MIN_EPOCHS}
    if len(pod_now) >= MIN_EPOCHS:
        lag = _score(pod_now, pod_nights)
        lag["median_age_min"] = round(statistics.median(ages), 1) if ages else None
        then = _score(pod_then, pod_nights) if len(pod_then) >= MIN_EPOCHS else None
        lag["kappa_at_measured_time"] = then["kappa"] if then else None
        lag["kappa_deep_at_measured_time"] = then["kappa_deep"] if then else None
        out["pod_lagged"] = lag

    out["head_to_head"] = {k: v for k, v in ((name, _head_to_head(per_night))
                                             for name, per_night in sorted(h2h.items())) if v}
    out["pod_policy"] = pod_policy(out, live=live)
    # While the personal model leads: its own answer against the label finally used, which has
    # been through the share correction, the late Pod stages, the evidence and the hysteresis.
    led = _head_to_head(led_by_night)
    if led:
        out["after_the_model"] = {
            "nights": led["nights"], "epochs": led["epochs"], "kappa_model": led["kappa_pod"],
            "kappa_final": led["kappa_source"], "gain": led["gain"], "nights_better": led["nights_won"],
            "kappa_deep_model": led["kappa_deep_pod"], "kappa_deep_final": led["kappa_deep_source"]}

    ranked = [(v["kappa"], k) for k, v in out["sources"].items()
              if k not in ("final", "personal") and v["kappa"] is not None
              and v["epochs"] >= MIN_EPOCHS_BEST]
    if ranked:
        ranked.sort(reverse=True)
        out["best"] = ranked[0][1]
    out["note"] = _note(out)
    return out


def _note(rep: dict) -> Optional[str]:
    """One plain sentence on what the numbers say (no stage data)."""
    parts = []
    final = (rep.get("sources") or {}).get("final")
    if final and final.get("kappa") is not None:
        parts.append(f"the live label agrees with the reference at kappa {final['kappa']:.2f} "
                     f"over {rep.get('nights', 0)} night(s)")
    pod = rep.get("pod_lagged")
    if pod and pod.get("kappa") is not None:
        s = f"the Pod's label read as 'now' scores {pod['kappa']:.2f}"
        if pod.get("kappa_at_measured_time") is not None:
            s += (f" and {pod['kappa_at_measured_time']:.2f} against the time it was measured "
                  f"(median {pod.get('median_age_min')} min earlier)")
        parts.append(s)
    best = rep.get("best")
    if best and final and (rep["sources"][best].get("kappa") or 0) > (final.get("kappa") or 0):
        parts.append(f"{best} alone scores {rep['sources'][best]['kappa']:.2f}")
    return "; ".join(parts) if parts else None


def run(conn, live: str = "openvitals") -> dict:
    """The morning pass (``wearable_consensus.run``): score, store, return. Never raises."""
    rep = build(conn, live=live)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO "
                     "UPDATE SET value = excluded.value", (KV_KEY, json.dumps(rep)))
        conn.commit()
    except Exception as exc:
        rep["error"] = repr(exc)[:200]
    return rep


def snapshot(conn) -> Optional[dict]:
    """The last stored scoreboard (aggregates only), or None."""
    try:
        r = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        return json.loads(r[0]) if r and r[0] else None
    except Exception:
        return None


def demote_pod_label(conn) -> dict:
    """Tonight's answer for the controller: ``{"demote", "reason"}`` from the last stored
    scoreboard (not demoted when there is none)."""
    pol = (snapshot(conn) or {}).get("pod_policy") or {}
    return {"demote": bool(pol.get("demote")),
            "reason": pol.get("reason") or "no comparison yet"}


__all__ = ["build", "run", "snapshot", "pod_policy", "demote_pod_label", "KV_KEY"]
