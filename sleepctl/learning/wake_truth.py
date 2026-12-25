"""Calibrate wake detection on declared truth: the marker gestures and the morning note.

Every arm-shake or double tap records the stage the stager held at that declared-awake
instant, and every "awake 00:15-00:25" in the morning note contributes the stage held at the
middle of that interval (sleepctl.learning.declared_awakenings). Their agreement rate is the
only wake-detection score that rests on a fact. When enough exist, the stager's wake
probability is scaled toward the rate that would have caught them -- bounded, so thin data
cannot flood the night with wake."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import List, Optional

#: A marker is scored over this window: the label at the instant of the tap is from before the
#: box could react, and a tap made after waking may land when the sleeper has dozed off again.
MARK_WINDOW_S = 180.0
#: A recalled or counted awakening this close to a tap is the same one.
SAME_AWAKENING_S = 300.0
#: An awakening recalled in the morning (note, check-in) counts this much against a tap's 1.
RECALL_WEIGHT = 0.5
#: ...and a bare count ("awake about twice"), which cannot be placed in time, this much.
FELT_WEIGHT = 0.25
MIN_MARKERS = 10
TARGET_AGREEMENT = 0.8
BIAS_MIN, BIAS_MAX = 0.7, 1.6


def local_naive(ts) -> Optional[datetime]:
    """An event timestamp as naive local time (old bridge rows were stamped in UTC)."""
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.astimezone().replace(tzinfo=None) if t.tzinfo is not None else t


def declared_events(conn, limit: int = 2000) -> List[dict]:
    """``marker_vs_stage`` events oldest first:
    ``{"t", "kind", "awake", "stage"}`` (``awake`` False = denied in a wake review)."""
    try:
        rows = conn.execute("SELECT ts, data FROM events WHERE code = 'marker_vs_stage' "
                            "ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    except Exception:
        return []
    out = []
    for r in rows:
        try:
            d = json.loads(r[1]) if r[1] else {}
        except Exception:
            continue
        t = local_naive(r[0])
        if t is not None:
            out.append({"t": t, "kind": str(d.get("kind") or "gesture"),
                        "awake": bool(d.get("declared_awake", True)),
                        "stage": d.get("stage_at_marker")})
    out.sort(key=lambda e: e["t"])
    return out


def latest_awake_marker(conn, now: datetime, within_s: float = 120.0) -> Optional[datetime]:
    """When the sleeper last declared themselves awake, if within ``within_s`` of ``now``."""
    try:
        rows = conn.execute("SELECT ts, data FROM events WHERE code = 'marker_vs_stage' "
                            # asked on every control tick: only the newest events, not the log
                            "AND id > (SELECT MAX(id) FROM events) - 2000 "
                            "ORDER BY id DESC LIMIT 8").fetchall()
    except Exception:
        return None
    for r in rows:
        try:
            d = json.loads(r[1]) if r[1] else {}
        except Exception:
            continue
        t = local_naive(r[0])
        if (t is not None and d.get("declared_awake", True) and d.get("kind") != "review"
                and -30.0 <= (now - t).total_seconds() <= within_s):
            return t
    return None


def scored_awake(conn, t: datetime) -> Optional[bool]:
    """Did the DETECTOR say awake anywhere around ``t``? Labels a marker forced ("+marker") are
    not its own. From the per-epoch log, else the per-tick samples; None with neither."""
    u = t.timestamp()
    try:
        rows = conn.execute(
            "SELECT final_stage FROM stage_features WHERE epoch_unix BETWEEN ? AND ? AND "
            "COALESCE(final_source, '') NOT LIKE '%+marker%'",
            (u - MARK_WINDOW_S, u + MARK_WINDOW_S)).fetchall()
    except Exception:
        rows = []
    if not rows:
        w = timedelta(seconds=MARK_WINDOW_S)
        try:
            rows = conn.execute("SELECT stage FROM raw_samples WHERE ts BETWEEN ? AND ?",
                                ((t - w).isoformat(), (t + w).isoformat())).fetchall()
        except Exception:
            rows = []
    stages = [r[0] for r in rows if r[0] and r[0] != "unknown"]
    return ("awake" in stages) if stages else None


def felt_counts(conn, nights: int, skip: set) -> List[tuple]:
    """``(remembered, seen)`` per checked-in night not in ``skip``: how many awakenings the
    sleeper counted (at most 3, the app's "3+") and how many of those the label had -- separate
    awake bouts away from the start and end of the logged night."""
    try:
        from sleepctl.learning.felt import KV_FELT
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (KV_FELT,)).fetchone()
        answers = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        return []
    out = []
    for night in sorted(answers, reverse=True)[:int(nights)]:
        felt = (answers[night] or {}).get("awakenings_felt")
        if not felt or night in skip:
            continue
        try:
            rows = conn.execute(
                "SELECT epoch_unix, final_stage FROM stage_features WHERE night_date = ? AND "
                "COALESCE(final_source, '') NOT LIKE '%+marker%' ORDER BY epoch_unix",
                (night,)).fetchall()
        except Exception:
            continue
        if not rows:
            continue
        lo, hi = rows[0][0] + 1200.0, rows[-1][0] - 600.0
        bouts, last = 0, None
        for t, stage in rows:
            if stage == "awake" and lo <= t <= hi:
                bouts += 1 if last is None or t - last > SAME_AWAKENING_S else 0
                last = t
        k = min(int(felt), 3)
        out.append((k, min(k, bouts)))
    return out


def wake_truth_profile(repo, nights: int = 30, min_markers: int = MIN_MARKERS) -> dict:
    events = declared_events(repo.conn, limit=int(nights) * 40)
    n = 0
    awake = 0
    misses = 0.0        # declared AWAKE, scored asleep -- the detector missed it (weighted)
    weight = 0.0
    caught = 0.0
    at_instant = 0
    false_alarms = 0    # declared ASLEEP, scored awake -- the detector cried wolf
    n_denied = 0
    by_kind: dict = {}
    marked = []
    for e in events:
        if not e["awake"]:
            # A wake review can declare either direction: "that was not an awakening".
            if e["stage"] is not None:
                n_denied += 1
                false_alarms += 1 if e["stage"] == "awake" else 0
            continue
        # a review verdict already carries the label of the episode it was asked about
        hit = None if e["kind"] == "review" else scored_awake(repo.conn, e["t"])
        if hit is None:
            if e["stage"] is None:
                continue
            hit = e["stage"] == "awake"
        marked.append(e["t"])
        by_kind[e["kind"]] = by_kind.get(e["kind"], 0) + 1
        at_instant += 1 if e["stage"] == "awake" else 0
        n += 1
        weight += 1.0
        awake += 1 if hit else 0
        caught += 1.0 if hit else 0.0
        misses += 0.0 if hit else 1.0
    n_markers = n
    try:
        from sleepctl.learning.declared_awakenings import declared_instants
        declared = declared_instants(repo, nights=nights)
    except Exception:
        declared = []
    for ts, st in declared:
        when = local_naive(ts)
        if when is not None and any(abs((when - m).total_seconds()) <= SAME_AWAKENING_S
                                    for m in marked):
            continue                     # the same awakening, already tapped at the time
        # Recalled from memory in the morning: real evidence, at a lower weight than a tap.
        n += 1
        weight += RECALL_WEIGHT
        hit = st == "awake"
        awake += 1 if hit else 0
        caught += RECALL_WEIGHT if hit else 0.0
        misses += 0.0 if hit else RECALL_WEIGHT
    n_notes = n - n_markers
    n_felt = 0
    spoken_for = {(m - timedelta(hours=12)).date().isoformat() for m in marked}
    for k, seen in felt_counts(repo.conn, nights, spoken_for):
        n += k
        n_felt += k
        awake += seen
        weight += FELT_WEIGHT * k
        caught += FELT_WEIGHT * seen
        misses += FELT_WEIGHT * (k - seen)
    src = f"{n_markers} gesture(s) + {n_notes} from morning notes"
    if n_felt:
        src += f" + {n_felt} counted at check-in"
    if n_denied:
        src += f", {n_denied} denied in a wake review"
    if n < min_markers:
        return {"n": n, "n_markers": n_markers, "n_notes": n_notes, "n_denied": n_denied,
                "agreement": (round(caught / weight, 2) if weight else None), "bias": 1.0,
                "by_kind": by_kind, "n_felt": n_felt,
                "personalized": False,
                "rationale": f"learning -- {n}/{min_markers} declared awakenings ({src}) before "
                             f"the wake threshold is tuned to them"}
    r = caught / weight
    # SYMMETRIC. Missing an awakening and inventing one are both errors, and until the wake
    # review existed only the first could ever be measured -- a marker gesture, by
    # construction, is never evidence that the detector cried wolf. A denial is exactly that
    # evidence, and it pulls the bias the other way.
    miss_rate = misses / weight
    false_alarm_rate = (false_alarms / n_denied) if n_denied else 0.0
    bias = max(BIAS_MIN, min(BIAS_MAX,
                             1.0 + 1.5 * (miss_rate - (1.0 - TARGET_AGREEMENT) - false_alarm_rate)))
    rationale = (f"{awake}/{n} declared awakenings ({src}) were scored awake; wake "
                 f"probability scaled x{bias:.2f}")
    if n_denied:
        rationale += (f" -- {false_alarms}/{n_denied} denied awakening(s) had been scored "
                      f"awake, which pulls it back down")
    return {"n": n, "n_markers": n_markers, "n_notes": n_notes, "n_denied": n_denied,
            "agreement": round(r, 2), "miss_rate": round(miss_rate, 3), "by_kind": by_kind,
            "n_felt": n_felt,
            "agreement_at_instant": round(at_instant / n_markers, 2) if n_markers else None,
            "false_alarm_rate": round(false_alarm_rate, 3),
            "bias": round(bias, 3), "personalized": True, "rationale": rationale}
