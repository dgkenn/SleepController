"""Replay report for No-Watch mode: the box's own recorded nights with the Watch hidden.

For every night with a recording of the bed's live feed (``<run>/pod_live/pod-live-DATE.ndjson.gz``,
:class:`sleepctl.adapters.eight_live.LiveRecorder`) and a reference (Apple Watch stages, else the
Eight Sleep app's, in ``health_sleep``), the recording is fed through the SAME code the live night
runs (``LiveState`` -> ``no_watch.epoch_from_live`` -> ``NoWatchDetector`` ->
``no_watch.onset_decision``) with no heart rate at all, and compared:

* ONSET: the assumed onset (what the controller does today: bed entry + the median latency of the
  OTHER nights, leave-one-out) and the detector's onset, each as an error in minutes against the
  reference onset;
* AWAKENINGS: the detector's events against the reference's awake bouts (>= 3 min): found,
  missed, false.

Live ACTING is gated on this report (``gate_from_report``). Stated margins, over >= 10 nights:

* onset passes when the median absolute error is at least ``ONSET_MIN_IMPROVEMENT_MIN`` (2 min)
  lower than the baseline's, the mean absolute error at least ``ONSET_MIN_IMPROVEMENT_FRAC`` (15%)
  lower, and no night is made worse by more than ``ONSET_MAX_REGRESSION_MIN`` (10 min);
* awakenings pass when there are at least ``AWAKE_MIN_BOUTS`` (10) reference bouts, precision
  >= ``AWAKE_MIN_PRECISION`` (0.6) and recall >= ``AWAKE_MIN_RECALL`` (0.4).

``refresh_gate`` runs it once a day when no night is in session, stores the verdict with its
reason (``settings_kv`` ``no_watch_gate``) and logs ``no_watch_promoted`` / ``no_watch_demoted``
when it changes. The controller reads it (``no_watch.acting``): until it passes, shadow only.

By hand, on the box:   python -m sleepctl.eval.no_watch_replay --db <db> [--recordings DIR] [--json]
Nothing here writes to the bed. Real recordings are private and never leave the box.
"""

from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import statistics
import sys
from datetime import datetime, timedelta
from typing import Iterable, List, Optional, Tuple

from sleepctl.adapters.eight_live import LiveState
from sleepctl.controller import no_watch as nw

GATE_KV = "no_watch_gate"
MIN_NIGHTS = 10
ONSET_MIN_IMPROVEMENT_MIN = 2.0
ONSET_MIN_IMPROVEMENT_FRAC = 0.15
ONSET_MAX_REGRESSION_MIN = 10.0
AWAKE_MIN_BOUTS = 10
AWAKE_MIN_PRECISION = 0.6
AWAKE_MIN_RECALL = 0.4
#: reference awake bouts shorter than this are not counted (the feed's resolution is a minute)
BOUT_MIN_MIN = 3.0
#: an event matches a bout when it falls within this many minutes of it
MATCH_TOL_MIN = 5.0
DEFAULT_LATENCY_MIN = 20.0
LATENCY_BOUNDS = (5.0, 45.0)
REFRESH_EVERY_H = 20.0
HISTORY_MAX = 30


# ------------------------------------------------------------------ the recordings
def read_recording(path: str) -> Iterable[Tuple[float, str]]:
    """``(rx_unix, line)`` from one night's recording, in file order."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for raw in fh:
            try:
                rec = json.loads(raw)
                yield float(rec["rx"]), str(rec["line"])
            except Exception:
                continue


def epochs_from_lines(lines: Iterable[Tuple[float, str]], start_unix: float,
                      end_unix: float) -> List[nw.Epoch]:
    """One :class:`no_watch.Epoch` a minute from ``start_unix`` to ``end_unix`` (the live
    daemon's cadence), the feed replayed through a fresh ``LiveState`` on its own receive times."""
    live = LiveState()
    out: List[nw.Epoch] = []
    next_t = start_unix + 60.0
    for rx, line in lines:
        if rx > end_unix + 60.0:
            break
        while rx > next_t and next_t <= end_unix:
            ep = nw.epoch_from_live(live, datetime.fromtimestamp(next_t), now=next_t)
            if ep is not None:
                out.append(ep)
            next_t += 60.0
        live.add_line(line, now=rx)
    while next_t <= end_unix:
        ep = nw.epoch_from_live(live, datetime.fromtimestamp(next_t), now=next_t)
        if ep is not None:
            out.append(ep)
        next_t += 60.0
    return out


def default_recordings_dir() -> str:
    """Where the daemon keeps the live recordings (run_daemon.py: ``SLEEPCTL_EIGHT_LIVE_DIR``, else
    ``pod_live`` next to the database)."""
    d = os.environ.get("SLEEPCTL_EIGHT_LIVE_DIR")
    if d:
        return d
    db = os.environ.get("SLEEPCTL_DB", "")
    return os.path.join(os.path.dirname(os.path.abspath(db)) if db else os.getcwd(), "pod_live")


# ------------------------------------------------------------------ one night
def simulate(epochs: List[nw.Epoch], entry: datetime, assumed_at: datetime,
             shared: bool = False) -> dict:
    """What the controller would have done with these epochs and acting on: the onset stamp it
    would have used (and whether the bed's feed supplied it), and the awakenings it would have seen."""
    det = nw.NoWatchDetector()
    stamp, seen, delayed = assumed_at, False, False
    decided = False
    for ep in epochs:
        det.add(ep)
        if decided or ep.ts <= entry:
            continue
        call = det.onset_call(entry, assumed_at, ep.ts, shared=shared)
        leave, st, sn, delayed = nw.onset_decision(call, assumed_at, ep.ts, delayed)
        if leave:
            stamp, seen, decided = st, sn, True
    return {"onset": stamp, "seen": seen,
            "awakenings": det.awakenings(stamp, shared=shared)}


def _naive(d: datetime) -> datetime:
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def reference(conn, entry: datetime) -> Optional[dict]:
    """The reference night from Health: ``{"onset", "final", "awake": [(start, end)]}`` (naive
    local), Apple's stages first, else the Eight Sleep app's. None when there are none."""
    from sleepctl.learning import autopilot
    lo, hi = entry - timedelta(hours=1), entry + timedelta(hours=15)
    for kinds in (("apple",), ("eightsleep",)):
        got = autopilot._apple_awake(conn, lo, hi, kinds=kinds)
        if got:
            onset, final, awake = got
            return {"onset": _naive(onset), "final": _naive(final), "kind": kinds[0],
                    "awake": [(_naive(a), _naive(b)) for a, b in awake]}
    return None


def _entry(conn, night_date: str) -> Optional[datetime]:
    try:
        row = conn.execute(
            "SELECT MIN(ts) FROM raw_samples WHERE night_date = ? AND controller_state IS NOT NULL "
            "AND controller_state != 'idle'", (night_date,)).fetchone()
        return datetime.fromisoformat(str(row[0])) if row and row[0] else None
    except Exception:
        return None


def _median(xs):
    return float(statistics.median(xs)) if xs else None


def _mean(xs):
    return float(sum(xs) / len(xs)) if xs else None


def _bouts(ref: dict) -> List[Tuple[datetime, datetime]]:
    return [(a, b) for a, b in ref["awake"] if (b - a).total_seconds() / 60.0 >= BOUT_MIN_MIN]


def _matches(ts: datetime, bout: Tuple[datetime, datetime]) -> bool:
    tol = timedelta(minutes=MATCH_TOL_MIN)
    return bout[0] - tol <= ts <= bout[1] + tol


# ------------------------------------------------------------------ the report
def evaluate(conn, recordings_dir: str, days: int = 60, now: Optional[datetime] = None) -> dict:
    """The replay report over the recorded nights of the last ``days`` days."""
    now = now or datetime.now()
    since = (now - timedelta(days=days)).date().isoformat()
    files = sorted(glob.glob(os.path.join(recordings_dir, "pod-live-*.ndjson.gz")))
    prepared = []
    skipped = {"no_entry": 0, "no_reference": 0, "unreadable": 0}
    for path in files:
        night = os.path.basename(path)[len("pod-live-"):-len(".ndjson.gz")]
        if night < since:
            continue
        entry = _entry(conn, night)
        if entry is None:
            skipped["no_entry"] += 1
            continue
        ref = reference(conn, entry)
        if ref is None or ref["onset"] <= entry:
            skipped["no_reference"] += 1
            continue
        prepared.append((night, path, entry, ref))
    latencies = [(r["onset"] - e).total_seconds() / 60.0 for _, _, e, r in prepared]
    rows, found, missed, false_n, matched_events, n_events, ref_bouts = [], 0, 0, 0, 0, 0, 0
    for i, (night, path, entry, ref) in enumerate(prepared):
        others = [x for j, x in enumerate(latencies) if j != i]
        lat = (max(LATENCY_BOUNDS[0], min(LATENCY_BOUNDS[1], _median(others)))
               if len(others) >= 3 else DEFAULT_LATENCY_MIN)
        assumed = entry + timedelta(minutes=lat)
        try:
            end = min(ref["final"] + timedelta(minutes=10), entry + timedelta(hours=14))
            eps = epochs_from_lines(read_recording(path), entry.timestamp(), end.timestamp())
        except Exception:
            skipped["unreadable"] += 1
            continue
        sim = simulate(eps, entry, assumed)
        err_base = abs((assumed - ref["onset"]).total_seconds()) / 60.0
        err_det = abs((sim["onset"] - ref["onset"]).total_seconds()) / 60.0
        bouts = [b for b in _bouts(ref) if b[0] > sim["onset"] - timedelta(minutes=MATCH_TOL_MIN)]
        events = sim["awakenings"]
        night_found = sum(1 for b in bouts if any(_matches(a.ts, b) for a in events))
        night_false = sum(1 for a in events if not any(_matches(a.ts, b) for b in _bouts(ref)))
        ref_bouts += len(bouts)
        found += night_found
        missed += len(bouts) - night_found
        false_n += night_false
        n_events += len(events)
        matched_events += len(events) - night_false
        rows.append({"night": night, "reference": ref["kind"],
                     "entry": entry.isoformat(timespec="minutes"),
                     "ref_onset": ref["onset"].isoformat(timespec="minutes"),
                     "assumed": assumed.isoformat(timespec="minutes"),
                     "detected": sim["onset"].isoformat(timespec="minutes"),
                     "seen_by_bed": bool(sim["seen"]),
                     "err_base_min": round(err_base, 1), "err_det_min": round(err_det, 1),
                     "ref_bouts": len(bouts), "found": night_found,
                     "missed": len(bouts) - night_found, "false": night_false})
    base = [r["err_base_min"] for r in rows]
    det = [r["err_det_min"] for r in rows]
    regress = [d - b for d, b in zip(det, base)]
    onset = {"median_abs_err_base_min": _round(_median(base)),
             "median_abs_err_det_min": _round(_median(det)),
             "mean_abs_err_base_min": _round(_mean(base)),
             "mean_abs_err_det_min": _round(_mean(det)),
             "max_regression_min": _round(max(regress) if regress else None),
             "nights_seen_by_bed": sum(1 for r in rows if r["seen_by_bed"])}
    awake = {"ref_bouts": ref_bouts, "found": found, "missed": missed, "false": false_n,
             "events": n_events,
             "precision": _round(matched_events / n_events, 3) if n_events else None,
             "recall": _round(found / ref_bouts, 3) if ref_bouts else None}
    rep = {"generated": now.isoformat(timespec="seconds"), "n_nights": len(rows),
           "skipped": skipped, "nights": rows, "onset": onset, "awake": awake}
    _judge(rep)
    return rep


def _round(x, n=1):
    return None if x is None else round(float(x), n)


def _judge(rep: dict) -> None:
    """Add ``passed`` and ``why`` to ``rep['onset']`` and ``rep['awake']``."""
    n = rep["n_nights"]
    on, aw = rep["onset"], rep["awake"]
    if n < MIN_NIGHTS:
        on["passed"], on["why"] = False, (f"only {n} replayable night(s); {MIN_NIGHTS} are needed "
                                          f"before the bed's own sensors may set the onset")
        aw["passed"], aw["why"] = False, (f"only {n} replayable night(s); {MIN_NIGHTS} are needed")
        return
    mb, md = on["median_abs_err_base_min"], on["median_abs_err_det_min"]
    ab, ad = on["mean_abs_err_base_min"], on["mean_abs_err_det_min"]
    gain = mb - md
    frac = (ab - ad) / ab if ab else 0.0
    ok = (gain >= ONSET_MIN_IMPROVEMENT_MIN and frac >= ONSET_MIN_IMPROVEMENT_FRAC
          and on["max_regression_min"] <= ONSET_MAX_REGRESSION_MIN)
    on["passed"] = bool(ok)
    on["why"] = (f"over {n} nights the median onset error is {md} min against {mb} min for the "
                 f"assumed onset (needs {ONSET_MIN_IMPROVEMENT_MIN:g} min better), the mean is "
                 f"{frac:.0%} lower (needs {ONSET_MIN_IMPROVEMENT_FRAC:.0%}), the worst night is "
                 f"{on['max_regression_min']} min worse (at most {ONSET_MAX_REGRESSION_MIN:g})"
                 + ("" if ok else ": not enough"))
    p, r = aw["precision"], aw["recall"]
    ok = (aw["ref_bouts"] >= AWAKE_MIN_BOUTS and p is not None and r is not None
          and p >= AWAKE_MIN_PRECISION and r >= AWAKE_MIN_RECALL)
    aw["passed"] = bool(ok)
    aw["why"] = (f"over {n} nights {aw['found']} of {aw['ref_bouts']} awake bouts found, "
                 f"{aw['missed']} missed, {aw['false']} false alarms (precision {p}, recall {r}; "
                 f"needs {AWAKE_MIN_BOUTS}+ bouts, precision {AWAKE_MIN_PRECISION:g}, recall "
                 f"{AWAKE_MIN_RECALL:g})" + ("" if ok else ": not enough"))


# ------------------------------------------------------------------ the gate
def load_gate(conn) -> Optional[dict]:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (GATE_KV,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None


def _log(conn, code: str, message: str, data: dict) -> None:
    try:
        conn.execute("INSERT INTO events (ts, category, severity, code, message, data) "
                     "VALUES (?,?,?,?,?,?)",
                     (datetime.now().isoformat(timespec="seconds"), "controller", "info", code,
                      message, json.dumps(data)))
        conn.commit()
    except Exception:
        pass


def store_gate(conn, rep: dict, now: Optional[datetime] = None) -> dict:
    """Keep the verdict and why (``no_watch_gate``); log a promotion or demotion when it changes."""
    now = now or datetime.now()
    prev = load_gate(conn) or {}
    gate = {"evaluated_at": now.isoformat(timespec="seconds"), "nights": rep["n_nights"],
            "onset": {k: rep["onset"].get(k) for k in ("passed", "why", "median_abs_err_base_min",
                                                       "median_abs_err_det_min")},
            "awake": {k: rep["awake"].get(k) for k in ("passed", "why", "found", "missed",
                                                       "false", "ref_bouts")},
            "history": list(prev.get("history") or [])}
    was = (bool((prev.get("onset") or {}).get("passed")), bool((prev.get("awake") or {}).get("passed")))
    cur = (bool(gate["onset"]["passed"]), bool(gate["awake"]["passed"]))
    if cur != was or not gate["history"]:
        gate["history"].append({"at": gate["evaluated_at"], "onset": cur[0], "awake": cur[1],
                                "why": f"onset: {gate['onset']['why']} | awakenings: "
                                       f"{gate['awake']['why']}"})
        gate["history"] = gate["history"][-HISTORY_MAX:]
        for part, a, b in (("onset", was[0], cur[0]), ("awakenings", was[1], cur[1])):
            if a != b:
                _log(conn, "no_watch_promoted" if b else "no_watch_demoted",
                     f"No-Watch mode: {part} {'now acts' if b else 'back to shadow'}: "
                     f"{gate['onset' if part == 'onset' else 'awake']['why']}",
                     {"part": part, "nights": rep["n_nights"]})
    try:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (GATE_KV, json.dumps(gate)))
        conn.commit()
    except Exception:
        pass
    return gate


def refresh_gate(repo, recordings_dir: str, now: Optional[datetime] = None, days: int = 60,
                 in_session: bool = False) -> Optional[dict]:
    """Once a day (``REFRESH_EVERY_H``), never while a night is in session: replay the box's own
    nights and store the gate. Returns the report, or None when it did not run. Never raises."""
    now = now or datetime.now()
    try:
        if in_session or not os.path.isdir(recordings_dir):
            return None
        prev = load_gate(repo.conn) or {}
        last = prev.get("evaluated_at")
        if last and (now - datetime.fromisoformat(last)).total_seconds() < REFRESH_EVERY_H * 3600:
            return None
        rep = evaluate(repo.conn, recordings_dir, days=days, now=now)
        store_gate(repo.conn, rep, now=now)
        return rep
    except Exception:
        return None


# ------------------------------------------------------------------ the text report + CLI
def format_report(rep: dict) -> str:
    on, aw = rep["onset"], rep["awake"]
    lines = [f"No-Watch replay: {rep['n_nights']} night(s) with a recording and a reference "
             f"(skipped: {rep['skipped']})", "",
             "Sleep onset (error in minutes against the Watch/Apple stages)",
             f"  assumed onset (today)   median {on['median_abs_err_base_min']}   "
             f"mean {on['mean_abs_err_base_min']}",
             f"  bed's own sensors       median {on['median_abs_err_det_min']}   "
             f"mean {on['mean_abs_err_det_min']}   (worst night {on['max_regression_min']} min "
             f"worse; {on['nights_seen_by_bed']} night(s) seen by the bed)",
             f"  -> {'PASSES' if on['passed'] else 'shadow only'}: {on['why']}", "",
             "Awakenings",
             f"  reference bouts {aw['ref_bouts']}   found {aw['found']}   missed {aw['missed']}   "
             f"false {aw['false']}   precision {aw['precision']}   recall {aw['recall']}",
             f"  -> {'PASSES' if aw['passed'] else 'shadow only'}: {aw['why']}", ""]
    for r in rep["nights"]:
        lines.append(f"  {r['night']}  ref {r['ref_onset'][11:]}  assumed {r['assumed'][11:]} "
                     f"({r['err_base_min']:>4})  bed {r['detected'][11:]} ({r['err_det_min']:>4})  "
                     f"bouts {r['found']}/{r['ref_bouts']} found, {r['false']} false")
    return "\n".join(lines)


def main(argv: Optional[list] = None) -> int:
    import sqlite3
    ap = argparse.ArgumentParser(prog="no_watch_replay", description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="the box's SQLite database")
    ap.add_argument("--recordings", default=None,
                    help="the live-feed recordings (default: <db dir>/pod_live)")
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--store", action="store_true", help="also store the gate (what the daemon does daily)")
    ap.add_argument("--now", default=None, help="ISO time to count days back from (tests)")
    a = ap.parse_args(argv)
    rec = a.recordings or os.path.join(os.path.dirname(os.path.abspath(a.db)), "pod_live")
    conn = sqlite3.connect(a.db)
    try:
        now = datetime.fromisoformat(a.now) if a.now else None
        rep = evaluate(conn, rec, days=a.days, now=now)
        if a.store:
            store_gate(conn, rep, now=now)
    finally:
        conn.close()
    print(json.dumps(rep, indent=1) if a.json else format_report(rep))
    return 0


if __name__ == "__main__":     # pragma: no cover
    sys.exit(main())
