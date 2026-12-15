"""The comfort band the controller is actually steering against, persisted for everyone else.

There are two comfort notions in this system and, until this module, only the controller knew
which one was in force:

  * the stored ``comfort_profile`` row: the comfort sweep's measurement (awake, in summer), or
    a band set by hand. It is an INPUT.
  * the band the daemon attaches to the controller at every ``_attach_profiles``: that row moved
    by the morning-review anchor (``comfort_feedback``) and then re-centred on what the sleeper
    has actually been choosing in bed (``comfort_revealed``), which outranks the sweep.

The health check, the health snapshot and the dashboard all read the first. So on 2026-12-14,
a night run on the sleeper's own chosen band (neutral 82 F, band 80-85 F), the snapshot still
showed the summer band (67.0 / 69.0 / 69.5) and the comfort-band check warned that 100% of
maintenance "sat at the WARM ceiling (73.0 F)" and advised lowering ``warm_edge_f`` -- advice
that would have made a cold-sensitive sleeper colder, against a ceiling their own choices had
already replaced.

The daemon now records the band it attached (``settings_kv`` key ``comfort_band_in_force``),
and readers use :func:`band_in_force`. The stored sweep row is deliberately NOT overwritten
with it: it is what the anchor and the revealed blend start from, so feeding their output back
in would stack the anchor again on every attach and walk the bed warmer on its own.

Operational numbers only (°F setpoints and their provenance); no physiology.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

KV_KEY = "comfort_band_in_force"
EDGES = ("cool_edge_f", "neutral_f", "warm_edge_f")
#: ``source`` of a band re-centred on the sleeper's own choices (``comfort_revealed``).
REVEALED_SOURCE = "revealed_choices"


def _complete(band) -> bool:
    return isinstance(band, dict) and all(band.get(k) is not None for k in EDGES)


def record(conn, band: Optional[dict], base: Optional[dict] = None,
           now: Optional[datetime] = None) -> Optional[dict]:
    """Persist the band just attached to the controller. Returns what was stored, or None when
    there is no complete band to record (then any earlier record is left alone)."""
    if not _complete(band):
        return None
    rec = {k: round(float(band[k]), 2) for k in EDGES}
    rec["source"] = band.get("source")
    # The sleeper's own choices set this band: pinning at its warm edge is their preference
    # being honoured, not a learned limit overriding them.
    rec["user_chosen"] = bool(band.get("revealed"))
    if band.get("anchor_offset_f") is not None:
        rec["anchor_offset_f"] = band.get("anchor_offset_f")
    if isinstance(base, dict):
        rec["base"] = {k: base.get(k) for k in EDGES + ("source",)}
    rec["computed_at"] = (now or datetime.now()).isoformat(timespec="seconds")
    try:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                     "DO UPDATE SET value = excluded.value", (KV_KEY, json.dumps(rec)))
        conn.commit()
    except Exception:
        return None
    return rec


def load(conn) -> Optional[dict]:
    """The band the daemon last attached, or None (never recorded / table absent)."""
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        rec = json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None
    return rec if _complete(rec) else None


def _stored(repo) -> Optional[dict]:
    try:
        cur = repo.conn.execute("SELECT * FROM comfort_profile ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
        cols = [c[0] for c in cur.description or ()]
    except Exception:
        return None
    if not row:
        return None
    rec = dict(zip(cols, tuple(row)))
    return {k: rec.get(k) for k in EDGES + ("source",)}


def _anchor_offset(repo, neutral_f: float) -> float:
    try:
        from sleepctl.config import AppConfig
        from sleepctl.learning.comfort_feedback import comfort_anchor
        return float(comfort_anchor(repo, AppConfig.default(), neutral_f)["offset_f"])
    except Exception:
        return 0.0


def band_in_force(repo) -> Optional[dict]:
    """The comfort band the controller steers against.

    The daemon's record when there is one (``recorded`` True). Otherwise -- before the daemon
    has attached a profile with this code -- the stored band shifted by the comfort anchor,
    exactly as the daemon would start from (``recorded`` False, ``user_chosen`` False). None
    when there is no two-sided band at all.
    """
    rec = load(getattr(repo, "conn", None))
    if rec is not None:
        return dict(rec, recorded=True)
    prof = _stored(repo)
    if not prof or prof.get("cool_edge_f") is None or prof.get("warm_edge_f") is None:
        return None
    out = {k: (float(prof[k]) if prof.get(k) is not None else None) for k in EDGES}
    out.update(source=prof.get("source"), user_chosen=False, recorded=False)
    if out["neutral_f"]:
        off = _anchor_offset(repo, out["neutral_f"])
        if off:
            for k in EDGES:
                out[k] = round(out[k] + off, 2)
            out["anchor_offset_f"] = round(off, 2)
    return out


__all__ = ["KV_KEY", "REVEALED_SOURCE", "band_in_force", "load", "record"]
