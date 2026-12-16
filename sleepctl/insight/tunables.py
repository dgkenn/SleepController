"""The insight spine's switches (docs/INSIGHT_SPINE.md, "Tunables").

Stored as one JSON object in ``settings_kv`` (``insight_tunables``); anything not stored takes
the default below. ``SLEEPCTL_INSIGHT_<NAME>`` in the environment overrides both (an operator's
kill switch that needs no database write). Read fail-soft: a missing table is the defaults.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict

KV_KEY = "insight_tunables"

#: name -> (default, what it does)
SPEC: Dict[str, tuple] = {
    # ---- B. where the night-outcome score is the outcome / reward
    "outcomes_for_experiments": (True, "Experiments report (and generic ones are judged on) "
                                       "the night-outcome score."),
    "outcomes_for_records": (True, "Best / worst nights are ranked by the night-outcome score."),
    "outcomes_for_reports": (True, "Weekly and monthly reviews carry the night-outcome score."),
    "outcomes_for_perfect_weights": (True, "The Perfect Sleep Index view shows the night-outcome "
                                           "score beside it."),
    "outcomes_for_autopilot": (True, "Autopilot's nightly reward is the night-outcome score "
                                     "(off = awakenings only, as before). The old reward is "
                                     "logged beside it either way."),
    "coverage_min": (0.5, "A night whose coverage score is below this is not judged (records, "
                          "experiments, Autopilot's sleep-outcome evidence)."),
    "autopilot_reference_nights": (5, "Scored nights needed before the outcome reward replaces "
                                      "awakenings (until then the old reward is used)."),
    # ---- C. the evidence gate
    "evidence_gate": (True, "Behavioural nudges consult the personal evidence for their factor."),
    "gentle_default_every_days": (3, "With too little data to judge a factor, its nudge is sent "
                                     "at most once in this many days."),
    "evidence_min_nights": (10, "Nights needed on each side before 'no effect for you' can be "
                                "said (below it the factor is still unknown)."),
    "evidence_null_d": (0.3, "A judged effect smaller than this (standardised), with a "
                             "confidence interval spanning zero, is 'no effect for you'."),
    # ---- D. the feed
    "feed_cap": (12, "Most items the feed keeps after ranking."),
    "feed_default_snooze_days": (7, "A dismissal without a snooze hides the item this long; "
                                    "the same finding comes back only if it changes."),
    # ---- E. the closed loop
    "loop_propose": (True, "The feed proposes a 2-week experiment for the strongest confirmed "
                           "driver when none is running."),
    "loop_experiment_days": (14, "Length of a proposed experiment."),
}

DEFAULTS: Dict[str, Any] = {k: v[0] for k, v in SPEC.items()}


def _coerce(name: str, value: Any) -> Any:
    default = DEFAULTS[name]
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "no", "off", "")
        return bool(value)
    try:
        return type(default)(value)
    except (TypeError, ValueError):
        return default


def _stored(conn) -> dict:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        d = json.loads(row[0]) if row and row[0] else {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def all(conn) -> Dict[str, Any]:  # noqa: A001 - the module is the namespace
    out = dict(DEFAULTS)
    for k, v in _stored(conn).items():
        if k in DEFAULTS:
            out[k] = _coerce(k, v)
    for k in DEFAULTS:
        env = os.environ.get("SLEEPCTL_INSIGHT_" + k.upper())
        if env is not None and env != "":
            out[k] = _coerce(k, env)
    return out


def get(conn, name: str) -> Any:
    return all(conn)[name]


def update(conn, changes: dict) -> Dict[str, Any]:
    """Store the given values (unknown names are ignored). Returns the effective set."""
    cur = _stored(conn)
    for k, v in (changes or {}).items():
        if k in DEFAULTS and v is not None:
            cur[k] = _coerce(k, v)
    conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                 "SET value = excluded.value", (KV_KEY, json.dumps(cur)))
    conn.commit()
    return all(conn)


def describe(conn) -> list:
    cur = all(conn)
    return [{"name": k, "value": cur[k], "default": d, "what": what}
            for k, (d, what) in SPEC.items()]


__all__ = ["all", "get", "update", "describe", "DEFAULTS", "SPEC", "KV_KEY"]
