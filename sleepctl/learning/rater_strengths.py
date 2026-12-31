"""What is each sleep app actually good at? Scored where the truth is known.

Agreement between the apps cannot say: they mostly read the same Watch, so two that agree may
be wrong together. But some moments are certain. A tapped awakening, or a hand on the bed's
temperature in the middle of the night, is somebody awake. So each app's stages are read around
those moments: did it say awake? An app that says awake all night would catch them all, so what
counts is how much MORE often it says awake there than in any other stretch of the same nights.

One use is made of it. If another app reliably catches known awakenings that Apple sleeps
through, its "awake" is added to the labels our own stager learns from (:func:`helper`, read by
``ml.personal_stager.reference_labels``). Which app is good at deep or REM cannot be settled
this way -- only an EEG night can -- so nothing here touches those; the shares are reported.
Aggregates only.
"""

from __future__ import annotations

import bisect
import json
from datetime import datetime
from typing import Dict, List, Optional

KV_KEY = "rater_strengths"
RATERS = ("apple", "autosleep", "eightsleep", "bevel", "sleepwave", "openvitals", "ours")
#: apps whose awake may be added to Apple's (never our own stager, nor the one it is built on)
HELPERS = ("autosleep", "eightsleep", "bevel", "sleepwave")
CLASSES = ("awake", "light", "deep", "rem")
WINDOW_S = 180.0
#: known awakenings closer together than this are one
SAME_S = 600.0
#: to help, an app must catch this many of the awakenings Apple missed, this share of them, and
#: this many times what chance would give it
MIN_CAUGHT, MIN_SHARE, MIN_LIFT = 4, 0.3, 3.0


def _known(conn) -> List[float]:
    from sleepctl.learning.wake_truth import declared_events
    out: List[float] = []
    for e in declared_events(conn):
        t = e["t"].timestamp()
        if e["awake"] and (not out or t - out[-1] > SAME_S):
            out.append(t)
    return out


def build(conn) -> dict:
    """``{"known", "nights", "raters": {app: {...}}, "helper", "reason"}``."""
    out: dict = {"computed": datetime.now().isoformat(timespec="seconds"), "known": 0, "nights": 0,
                 "raters": {}, "helper": None, "reason": "no known awakening in a staged night yet"}
    nights: Dict[str, list] = {}
    for r in conn.execute(f"SELECT night_date, epoch_unix, {', '.join(RATERS)} FROM "
                          "consensus_hypnogram ORDER BY night_date, epoch_unix"):
        nights.setdefault(r[0], []).append((float(r[1]), dict(zip(RATERS, r[2:]))))
    known = _known(conn)
    tally = {a: {"of": 0, "caught": 0, "windows": 0, "chance": 0} for a in RATERS}
    miss = {a: {"of": 0, "caught": 0, "windows": 0, "chance": 0} for a in HELPERS}
    shares = {a: dict.fromkeys(CLASSES, 0) for a in RATERS}
    for rows in nights.values():
        asleep = [t for t, lab in rows if lab["apple"] in CLASSES[1:]]
        if not asleep:
            continue
        # Inside Apple's night only: before and after it every app says awake, which proves little.
        rows = [r for r in rows if asleep[0] <= r[0] <= asleep[-1]]
        times = [t for t, _ in rows]
        for _, lab in rows:
            for a in RATERS:
                if lab[a] in CLASSES:
                    shares[a][lab[a]] += 1
        here = [t for t in known if times[0] + WINDOW_S <= t <= times[-1] - WINDOW_S]
        if not here:
            continue
        out["nights"] += 1
        out["known"] += len(here)

        def said(t) -> Dict[str, Optional[bool]]:
            near = [lab for _, lab in rows[bisect.bisect_left(times, t - WINDOW_S):
                                           bisect.bisect_right(times, t + WINDOW_S)]]
            res = {}
            for a in RATERS:
                got = [lab[a] for lab in near if lab[a] in CLASSES]
                res[a] = "awake" in got if got else None
            return res
        quiet = [t for t in times[::10] if all(abs(t - k) > SAME_S for k in here)]
        for moments, n, hit in ((here, "of", "caught"), (quiet, "windows", "chance")):
            for t in moments:
                s = said(t)
                for a, v in s.items():
                    if v is not None:
                        tally[a][n] += 1
                        tally[a][hit] += v
                        if a in miss and s["apple"] is False:
                            miss[a][n] += 1
                            miss[a][hit] += v
    best = None
    for a in RATERS:
        k, total = tally[a], sum(shares[a].values())
        if not total:
            continue
        rec = {"known_awakenings": k["of"], "caught": k["caught"],
               "caught_share": round(k["caught"] / k["of"], 3) if k["of"] else None,
               "chance_share": round(k["chance"] / k["windows"], 3) if k["windows"] else None,
               "stage_shares": {c: round(v / total, 3) for c, v in shares[a].items()}}
        m = miss.get(a)
        if m and m["of"]:
            share = m["caught"] / m["of"]
            chance = (m["chance"] + 1.0) / (m["windows"] + 1.0)
            rec.update(apple_missed=m["of"], caught_of_missed=m["caught"],
                       lift=round(share / chance, 1))
            if (m["caught"] >= MIN_CAUGHT and share >= MIN_SHARE and share / chance >= MIN_LIFT
                    and (best is None or m["caught"] > best[0])):
                best = (m["caught"], m["of"], a)
        out["raters"][a] = rec
    if best:
        out["helper"] = best[2]
        out["reason"] = (f"{best[2]} caught {best[0]} of the {best[1]} known awakenings Apple slept "
                         f"through, so its awake is added to Apple's")
    elif out["known"]:
        out["reason"] = (f"no app reliably catches the known awakenings Apple misses "
                         f"({out['known']} known over {out['nights']} nights)")
    return out


def run(conn) -> dict:
    """The morning pass: score, store, return."""
    rep = build(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                 "SET value = excluded.value", (KV_KEY, json.dumps(rep)))
    conn.commit()
    return rep


def snapshot(conn) -> Optional[dict]:
    try:
        r = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_KEY,)).fetchone()
        return json.loads(r[0]) if r and r[0] else None
    except Exception:
        return None


def helper(conn) -> Optional[str]:
    """The app whose awake counts beside Apple's, if one has earned it."""
    h = (snapshot(conn) or {}).get("helper")
    return h if h in HELPERS else None


__all__ = ["build", "helper", "run", "snapshot", "KV_KEY"]
