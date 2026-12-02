"""One night, everything needed to audit it off the box: what our live stager called minute by
minute next to every other rater, what the controller did, and what steering decided.

Served only through the token-gated ``GET /diag/night`` (DIAG_TOKEN, over the funnel). It holds
personal sleep data, so it is NEVER part of the public health snapshot.
"""

from __future__ import annotations

import json
from typing import Dict, List, Optional

_RATERS = ("ours", "eightsleep", "apple", "autosleep", "openvitals", "bevel", "sleepwave")


def _rows(conn, sql: str, args=()) -> List[dict]:
    try:
        cur = conn.execute(sql, args)
    except Exception:
        return []
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _minute_timeline(conn, night_date: str) -> List[dict]:
    """raw_samples thinned to one row a minute (the daemon writes ~2 a minute)."""
    rows = _rows(conn, "SELECT COALESCE(sample_ts, ts) AS t, stage, stage_confidence, heart_rate, "
                       "hrv, respiratory_rate, movement, presence, bed_temp_f, commanded_level, "
                       "controller_state, wake_event FROM raw_samples WHERE night_date = ? "
                       "ORDER BY COALESCE(sample_ts, ts)", (night_date,))
    out, last = [], None
    for r in rows:
        minute = str(r["t"])[:16]
        if minute == last:
            continue
        last = minute
        out.append(r)
    return out


def _stage_minutes(labels: List[Optional[str]], epoch_s: float = 30.0) -> Dict[str, float]:
    tot: Dict[str, float] = {}
    for lab in labels:
        if lab:
            tot[lab] = tot.get(lab, 0.0) + epoch_s / 60.0
    return {k: round(v, 1) for k, v in sorted(tot.items())}


def night_audit(conn, night_date: str) -> dict:
    hyp = _rows(conn, "SELECT * FROM consensus_hypnogram WHERE night_date = ? ORDER BY epoch_unix",
                (night_date,))
    minutes = {r: _stage_minutes([h.get(r) for h in hyp]) for r in _RATERS
               if any(h.get(r) for h in hyp)}
    minutes["consensus"] = _stage_minutes([h.get("stage") for h in hyp
                                           if h.get("stage") != "unknown"])
    report_night = None
    try:
        row = conn.execute("SELECT report FROM staging_consensus WHERE id = 1").fetchone()
        rep = json.loads(row[0]) if row and row[0] else {}
        report_night = next((n for n in rep.get("nights", []) if n.get("night_date") == night_date),
                            None)
    except Exception:
        rep = {}
    timeline = _minute_timeline(conn, night_date)
    return {
        "night_date": night_date,
        "stage_minutes": minutes,
        "kappa": (report_night or {}).get("kappa"),
        "pooled_kappa": rep.get("pooled_kappa"),
        "confusion": rep.get("confusion"),
        "epochs": [{k: h.get(k) for k in ("epoch_ts", "stage", "confidence") + _RATERS}
                   for h in hyp],
        "timeline": timeline,
        "controller_states": sorted({r["controller_state"] for r in timeline
                                     if r.get("controller_state")}),
        "steer_events": _rows(conn, "SELECT * FROM steer_events WHERE night_date = ? ORDER BY ts",
                              (night_date,)),
        "nightly_summary": (_rows(conn, "SELECT * FROM nightly_summaries WHERE date = ?",
                                  (night_date,)) or [None])[0],
    }


__all__ = ["night_audit"]
