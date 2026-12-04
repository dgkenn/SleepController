"""The wake review: end the session, then say what the night was actually like.

Two things no sensor can supply, collected in the one moment the sleeper is certainly awake
and looking at the app:

  * how the night FELT -- every learner in this system scores itself against objective
    numbers derived from the same model whose staging the plausibility audit keeps rejecting;
  * a verdict on each awakening the detector believes it found. A CONFIRMED one is a declared
    awake instant, exactly like a marker gesture. A DENIED one is a declared ASLEEP instant at
    a moment the detector called wake -- false-alarm evidence, which nothing else has ever
    produced, and which the marker gesture by construction cannot.

Kept deliberately short: three taps and the awakening list. A survey nobody finishes at 6 a.m.
measures nothing.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import List, Optional

#: Wake ticks closer together than this are one awakening, not several.
EPISODE_GAP_MIN = 10.0
#: Episodes shorter than this are not worth asking about (a single flagged tick).
MIN_EPISODE_TICKS = 1
#: The most awakenings to ask about. Beyond this the list is a chore, not a question.
MAX_EPISODES = 8
RESTED_CHOICES = (1, 2, 3, 4, 5)
TEMPERATURE_CHOICES = ("too_cold", "bit_cold", "right", "bit_warm", "too_warm")
ONSET_CHOICES = ("fast", "normal", "slow")
VERDICTS = ("yes", "no", "unsure")


#: How far back "the session you just woke from" can have been running.
SESSION_LOOKBACK_H = 18.0
#: Non-idle ticks further apart than this (with no idle tick between) are separate sessions.
SESSION_GAP_MIN = 240.0


def night_date_for(now: Optional[datetime] = None, repo=None) -> str:
    """The night a review filed now belongs to.

    With a repo: the night the most recent sleep session STARTED under -- the latest run of
    non-idle ``raw_samples`` in the last ``SESSION_LOOKBACK_H`` hours, walked back to its first
    tick (an idle tick, or a gap over ``SESSION_GAP_MIN``, ends the walk). The controller labels
    each tick by a noon cutoff, so a day sleeper (04:00-12:05) has the tail of the session filed
    under the next date, and tapping "I'm awake" at 12:10 used to open an empty review for a
    night that had not happened yet. Falls back to the plain noon cutoff when there is no
    recent session (or no repo).
    """
    now = now or datetime.now()
    fallback = (now - timedelta(hours=12)).date().isoformat()
    if repo is None:
        return fallback
    prev_date = (now - timedelta(hours=36)).date().isoformat()
    try:
        rows = repo.conn.execute(
            "SELECT ts, night_date, controller_state FROM raw_samples "
            "WHERE night_date IN (?, ?) AND ts >= ? AND ts <= ? ORDER BY ts DESC",
            (fallback, prev_date,
             (now - timedelta(hours=SESSION_LOOKBACK_H)).isoformat(),
             (now + timedelta(minutes=5)).isoformat())).fetchall()
    except Exception:
        return fallback
    start_date, last_t = None, None
    for r in rows:
        idle = r[2] is None or str(r[2]) == "idle"
        if idle:
            if start_date is not None:
                break  # the tick before this session began
            continue   # idle after the session ended
        try:
            t = datetime.fromisoformat(str(r[0]))
        except Exception:
            continue
        if last_t is not None and (last_t - t).total_seconds() / 60.0 > SESSION_GAP_MIN:
            break
        start_date, last_t = r[1], t
    return str(start_date) if start_date else fallback


def suspected_awakenings(repo, night_date: str) -> List[dict]:
    """The awakenings the detector believes it found, clustered into episodes.

    One row per episode: when it started, how long the flagged run lasted, and the stage the
    stager held. These are what the sleeper is asked to confirm or deny.
    """
    try:
        rows = repo.conn.execute(
            # The voter's wake events AND every tick the controller spent answering an
            # awakening (WAKE_RECOVERY): a sustained awakening the voter did not log is still
            # one the bed acted on, and its verdict is exactly what the learners need.
            "SELECT ts, stage FROM raw_samples WHERE night_date = ? "
            "AND (wake_event = 1 OR controller_state = 'wake_recovery') "
            "ORDER BY ts ASC", (night_date,)).fetchall()
    except Exception:
        return []
    eps: List[dict] = []
    for r in rows:
        try:
            t = datetime.fromisoformat(str(r[0]))
        except Exception:
            continue
        stage = str(r[1] or "unknown")
        if eps and (t - eps[-1]["_last"]).total_seconds() / 60.0 <= EPISODE_GAP_MIN:
            eps[-1]["_last"] = t
            eps[-1]["n_ticks"] += 1
            eps[-1]["stages"].add(stage)
        else:
            eps.append({"ts": t.isoformat(), "_last": t, "_start": t, "n_ticks": 1,
                        "stages": {stage}})
    out = []
    for e in eps:
        if e["n_ticks"] < MIN_EPISODE_TICKS:
            continue
        mins = (e["_last"] - e["_start"]).total_seconds() / 60.0
        out.append({"ts": e["ts"], "minutes": round(mins, 1), "n_ticks": e["n_ticks"],
                    "stages": sorted(e["stages"])})
    # Longest first: if the list has to be cut, keep the ones most worth asking about.
    out.sort(key=lambda e: (-e["n_ticks"], e["ts"]))
    out = out[:MAX_EPISODES]
    out.sort(key=lambda e: e["ts"])
    return out


def get_review(repo, night_date: str) -> Optional[dict]:
    try:
        row = repo.conn.execute(
            "SELECT night_date, ts, rested, temperature, onset_feel, note, verdicts "
            "FROM wake_review WHERE night_date = ?", (night_date,)).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    try:
        verdicts = json.loads(row[6]) if row[6] else []
    except Exception:
        verdicts = []
    return {"night_date": row[0], "ts": row[1], "rested": row[2], "temperature": row[3],
            "onset_feel": row[4], "note": row[5], "verdicts": verdicts}


def review_payload(repo, night_date: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """Everything the popup needs: the night, its suspected awakenings, and any review
    already filed for it (so a second visit shows the answers rather than asking again)."""
    night_date = night_date or night_date_for(now, repo)
    return {"night_date": night_date,
            "awakenings": suspected_awakenings(repo, night_date),
            "review": get_review(repo, night_date)}


def _clean(value, allowed):
    return value if value in allowed else None


def save_review(repo, payload: dict, now: Optional[datetime] = None) -> dict:
    """Store the review and turn its verdicts into declared instants the learners can read."""
    now = now or datetime.now()
    night_date = str(payload.get("night_date") or night_date_for(now, repo))
    rested = payload.get("rested")
    try:
        rested = int(rested) if rested is not None else None
    except (TypeError, ValueError):
        rested = None
    if rested is not None and rested not in RESTED_CHOICES:
        rested = None
    temperature = _clean(payload.get("temperature"), TEMPERATURE_CHOICES)
    onset_feel = _clean(payload.get("onset_feel"), ONSET_CHOICES)
    note = (str(payload.get("note"))[:500] if payload.get("note") else None)
    verdicts = []
    for v in (payload.get("verdicts") or []):
        ts, verdict = str(v.get("ts") or ""), _clean(v.get("verdict"), VERDICTS)
        if ts and verdict:
            verdicts.append({"ts": ts, "verdict": verdict})
    previous = get_review(repo, night_date)
    repo.conn.execute(
        "INSERT INTO wake_review (night_date, ts, rested, temperature, onset_feel, note, verdicts) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(night_date) DO UPDATE SET "
        "ts=excluded.ts, rested=excluded.rested, temperature=excluded.temperature, "
        "onset_feel=excluded.onset_feel, note=excluded.note, verdicts=excluded.verdicts",
        (night_date, now.isoformat(), rested, temperature, onset_feel, note,
         json.dumps(verdicts)))
    # A re-save replaces this night's declared instants rather than adding to them: without
    # this every save re-inserted one event per verdict, so saving the same review 12 times
    # read to wake_truth as 12 independent confirmations of a single awakening.
    stale_ts = {v["ts"] for v in verdicts}
    stale_ts.update(str(v.get("ts")) for v in ((previous or {}).get("verdicts") or [])
                    if isinstance(v, dict) and v.get("ts"))
    _clear_declared(repo, night_date, stale_ts)
    n_events = _record_declared(repo, night_date, verdicts)
    _feed_learners(repo, night_date, rested, note, now)
    repo.conn.commit()
    return {"ok": True, "night_date": night_date, "verdicts": len(verdicts),
            "declared_instants": n_events}


def rested_to_ten(rested) -> float:
    """The review's 1..5 "rested" on the check-in's 0..10 scale (1 -> 0, 3 -> 5, 5 -> 10)."""
    return (float(rested) - 1.0) * 2.5


def _feed_learners(repo, night_date: str, rested, note, now: datetime) -> None:
    """Hand the review's answers to what already consumes subjective data.

    The review is the morning check-in now, but only its verdicts and temperature were read:
    ``rested`` never reached ``context.subjective_quality`` (the ML reward and confounder
    handling) or ``thermal_trials.subjective_rating`` (always NULL), and its note never reached
    the note parsers that find declared awakenings ("woke 3:10") and cold/warm complaints."""
    if rested is not None:
        # The review asks 1..5; the check-in, ``context.subjective_quality`` and every reader
        # of it (felt, disruptors, the ML reward) use 0..10. Storing the raw 1..5 put two scales
        # in one column: a "5/5 fully rested" read as a so-so 5/10.
        score = rested_to_ten(rested)
        try:
            from sleepctl.models import ContextRecord
            ctx = repo.get_context(night_date) or ContextRecord(date=night_date)
            ctx.subjective_quality = score
            repo.save_context(ctx)
        except Exception:
            pass
        try:
            repo.conn.execute("UPDATE thermal_trials SET subjective_rating = ? "
                              "WHERE night_date = ?", (score, night_date))
        except Exception:
            pass
    if note:
        try:
            # One note per review: a re-save replaces it rather than stacking copies.
            tag = f"[wake review {night_date}] "
            repo.conn.execute("DELETE FROM notes WHERE text LIKE ?", (tag + "%",))
            nxt = (datetime.fromisoformat(night_date) + timedelta(days=1)).date().isoformat()
            repo.conn.execute("INSERT INTO notes (date, text, created) VALUES (?, ?, ?)",
                              (nxt, tag + note, now.isoformat()))
        except Exception:
            pass


def _clear_declared(repo, night_date: str, legacy_ts: set) -> None:
    """Drop the review-sourced ``marker_vs_stage`` events already filed for this night.

    Matched by the ``night_date`` stored in the event data; rows written before that field
    existed are matched by their instant instead (one of this night's verdict timestamps).
    Marker-gesture events (``kind`` != "review") are never touched.
    """
    try:
        rows = repo.conn.execute(
            "SELECT id, ts, data FROM events WHERE code = 'marker_vs_stage'").fetchall()
    except Exception:
        return
    doomed = []
    for r in rows:
        try:
            data = json.loads(r[2]) if r[2] else {}
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("kind") != "review":
            continue
        nd = data.get("night_date")
        if nd == night_date or (nd is None and str(r[1]) in legacy_ts):
            doomed.append((r[0],))
    if doomed:
        repo.conn.executemany("DELETE FROM events WHERE id = ?", doomed)


def _record_declared(repo, night_date: str, verdicts: List[dict]) -> int:
    """A confirmed awakening is a declared-awake instant; a denied one is declared asleep.

    Written into the same ``marker_vs_stage`` event stream the marker gesture uses, with the
    stage the stager actually held at that moment, so ``wake_truth`` reads both sources
    without knowing where they came from.
    """
    n = 0
    for v in verdicts:
        if v["verdict"] == "unsure":
            continue
        try:
            row = repo.conn.execute(
                "SELECT stage FROM raw_samples WHERE night_date = ? AND ts >= ? "
                "AND stage IS NOT NULL AND stage != 'unknown' ORDER BY ts ASC LIMIT 1",
                (night_date, v["ts"])).fetchone()
        except Exception:
            row = None
        stage = str(row[0]) if row is not None else None
        declared_awake = v["verdict"] == "yes"
        try:
            repo.conn.execute(
                "INSERT INTO events (ts, category, severity, code, message, data) "
                "VALUES (?,?,?,?,?,?)",
                (v["ts"], "sensor", "info", "marker_vs_stage",
                 f"wake review: {'confirmed' if declared_awake else 'denied'} "
                 f"while the stager said {stage or 'unknown'}",
                 json.dumps({"stage_at_marker": stage, "kind": "review",
                             "declared_awake": declared_awake, "night_date": night_date})))
            n += 1
        except Exception:
            continue
    return n
