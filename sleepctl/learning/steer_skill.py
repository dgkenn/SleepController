"""What the bed may steer by, decided each morning from its own record.

One row per night in ``steer_skill``, made while Apple's hypnogram for the night is at hand, from
what the controller logged at every tick (``decisions``: the stage, its probabilities, and the
look-ahead's forecast):

* **trust, decision by decision.** The bed asks three separate questions: awake or asleep, deep
  or not, REM or not. Each has its own agreement with the reference, and its own gate, so good
  wake detection is not held back by weak deep detection (``wearable_consensus.staging_trust``
  is the older all-or-nothing gate; it still decides while a question has no nights of its own).
* **honest percentages.** When the stager says 70%, how often is it right? The answer replaces
  the number wherever a probability sizes a move.
* **the forecast's skill** against the obvious alternative, "the stage stays what it is".

``policy`` turns these, the hand-change pattern's hindcast and the coin-toss trials into a status
per move for ``controller.look_ahead``: watch -> trial -> on / off.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from sleepctl.controller.look_ahead import MOVES
from sleepctl.controller.stage_prior import CLASSES, normalize

QUESTIONS = ("awake", "deep", "rem")
WINDOW = 7                    # nights judged
MIN_NIGHTS, MIN_KAPPA = 3, 0.4
MIN_EPOCHS = 60
BINS = 10
CAL_NIGHTS, CAL_MIN_EPOCHS, CAL_PRIOR = 14, 600, 100.0
MIN_SKILL = 0.03
FRESH_DAYS = 3                # the reference for a night can still arrive
BACKFILL = 6                  # nights computed in one morning at most
HINDCAST_MIN, HINDCAST_SHARE = 4, 0.5

DDL = "CREATE TABLE IF NOT EXISTS steer_skill (night TEXT PRIMARY KEY, at TEXT, data TEXT)"


# ----------------------------------------------------------------------------- one night
def ticks(conn, night: str) -> List[Tuple[float, Optional[str], Optional[dict], Optional[dict]]]:
    """``[(unix, stage, probs, look_ahead)]`` for the night's asleep ticks."""
    out = []
    for ts, payload in conn.execute(
            "SELECT ts, log_payload FROM decisions WHERE night_date = ? AND state IN "
            "('maintenance', 'wake_recovery', 'wake_window') ORDER BY ts", (night,)):
        try:
            p = json.loads(payload or "{}")
            t = datetime.fromisoformat(ts).timestamp()
        except (TypeError, ValueError):
            continue
        chain = p.get("stage_chain") or {}
        out.append((t, p.get("stage"), None if chain.get("weak") else normalize(chain.get("probs")),
                    p.get("look_ahead")))
    return out


def _kappa(tp: int, fp: int, fn: int, tn: int) -> Optional[float]:
    n = tp + fp + fn + tn
    if not n or not tp + fn or not tn + fp:
        return None
    po = (tp + tn) / n
    pe = ((tp + fp) * (tp + fn) + (fn + tn) * (fp + tn)) / n ** 2
    return None if pe >= 1 else (po - pe) / (1 - pe)


def score(rows: Sequence[tuple], truth: Dict[float, str]) -> Optional[dict]:
    """One night against the reference (``{epoch unix on the 30 s grid: stage}``)."""
    def at(t: float) -> Optional[str]:
        return truth.get(round(t / 30.0) * 30.0)
    seen = [(at(t), s, p, la) for t, s, p, la in rows if at(t) in CLASSES]
    if len(seen) < MIN_EPOCHS:
        return None
    out: dict = {"epochs": len(seen), "kappa": {}, "bins": {}, "forecast": None}
    judged = [(r, s) for r, s, _, _ in seen if s in CLASSES]
    for q in QUESTIONS:
        c = [0, 0, 0, 0]
        for r, s in judged:
            c[(0 if r == q else 1) if s == q else (2 if r == q else 3)] += 1
        k = _kappa(*c)
        out["kappa"][q] = None if k is None else round(k, 3)
        bins = [[0, 0.0, 0] for _ in range(BINS)]          # n, sum of p, times it was so
        for r, _, p, _ in seen:
            if p:
                b = bins[min(BINS - 1, int(p[q] * BINS))]
                b[0], b[1], b[2] = b[0] + 1, b[1] + p[q], b[2] + (r == q)
        out["bins"][q] = [[n, round(sp, 3), h] for n, sp, h in bins]
    f_err = s_err = 0.0
    n = 0
    for t, _, p, la in rows:
        fc = normalize((la or {}).get("forecast"))
        r = at(t + float((la or {}).get("lead_min") or 0) * 60.0) if fc and p else None
        if r in CLASSES:
            n += 1
            f_err += sum((fc[c] - (r == c)) ** 2 for c in CLASSES)
            s_err += sum((p[c] - (r == c)) ** 2 for c in CLASSES)
    if n >= MIN_EPOCHS:
        out["forecast"] = {"n": n, "err": round(f_err / n, 4), "err_stays": round(s_err / n, 4)}
    return out


def update(conn, now: Optional[datetime] = None, truth: Optional[Dict[float, str]] = None) -> List[str]:
    """The morning pass: score the fresh nights, and any missing one still in the log."""
    now = now or datetime.now()
    conn.execute(DDL)
    have = {r[0] for r in conn.execute("SELECT night FROM steer_skill")}
    last = (now - timedelta(hours=12)).date()
    # in the morning ``last`` is the night just ended; from noon on it is tonight
    ended = 0 if 4 <= now.hour < 12 else 1
    todo = [(last - timedelta(days=i)).isoformat() for i in range(ended, CAL_NIGHTS + ended)]
    todo = [n for i, n in enumerate(todo) if i < FRESH_DAYS or n not in have][:BACKFILL]
    if truth is None:
        from sleepctl.ml.personal_stager import reference_labels
        truth = {round(t / 30.0) * 30.0: s for t, s in (reference_labels(conn) or {}).items()}
    wrote = []
    for night in todo:
        got = score(ticks(conn, night), truth)
        if got is not None:
            conn.execute("INSERT OR REPLACE INTO steer_skill VALUES (?,?,?)",
                         (night, now.isoformat(timespec="seconds"), json.dumps(got)))
            wrote.append(night)
    conn.commit()
    return wrote


def load(conn, limit: int = CAL_NIGHTS) -> List[Tuple[str, dict]]:
    """The latest nights, newest first."""
    try:
        rows = conn.execute("SELECT night, data FROM steer_skill ORDER BY night DESC LIMIT ?",
                            (limit,)).fetchall()
        return [(r[0], json.loads(r[1])) for r in rows]
    except Exception:
        return []


# ------------------------------------------------------------------- what the nights say
def trust(conn, nights: Optional[list] = None) -> Dict[str, dict]:
    """``{question: {"trusted": bool | None, "kappa", "nights", "passing"}}``; None: too few
    nights with an answer to say."""
    nights = load(conn) if nights is None else nights
    out = {}
    for q in QUESTIONS:
        ks = [d["kappa"].get(q) for _, d in nights[:WINDOW]]
        ks = [k for k in ks if k is not None]
        mean = sum(ks) / len(ks) if ks else None
        passing = sum(1 for k in ks if k >= MIN_KAPPA)
        out[q] = {"trusted": (passing >= MIN_NIGHTS and mean >= MIN_KAPPA
                              if len(ks) >= MIN_NIGHTS else None),
                  "kappa": None if mean is None else round(mean, 3), "nights": len(ks),
                  "passing": passing}
    return out


def calibration(conn, nights: Optional[list] = None) -> Dict[str, list]:
    """``{question: [(said, was)]}`` rising in both; empty until there is enough to go by. Each
    bin is drawn towards what was said by ``CAL_PRIOR`` epochs' worth."""
    nights = load(conn) if nights is None else nights
    if len(nights) < MIN_NIGHTS or sum(d["epochs"] for _, d in nights) < CAL_MIN_EPOCHS:
        return {}
    out = {}
    for q in QUESTIONS:
        pts = []                                         # [weight, said, was]
        for b in range(BINS):
            n = sum(d["bins"][q][b][0] for _, d in nights)
            if not n:
                continue
            said = sum(d["bins"][q][b][1] for _, d in nights) / n
            was = sum(d["bins"][q][b][2] for _, d in nights)
            pts.append([float(n), said, (was + CAL_PRIOR * said) / (n + CAL_PRIOR)])
        merged: List[list] = []                          # pool what does not rise
        for pt in pts:
            merged.append(pt)
            while len(merged) > 1 and merged[-2][2] > merged[-1][2]:
                b_, a_ = merged.pop(), merged.pop()
                w = a_[0] + b_[0]
                merged.append([w, (a_[0] * a_[1] + b_[0] * b_[1]) / w,
                               (a_[0] * a_[2] + b_[0] * b_[2]) / w])
        out[q] = [(round(s, 4), round(w, 4)) for _, s, w in merged]
    return out


def calibrate(probs: Optional[dict], table: Dict[str, list]) -> Optional[dict]:
    """The probabilities as they have turned out to be, summing to 1 (light takes the rest)."""
    p = normalize(probs)
    if p is None or not table:
        return p
    out = {}
    for q in QUESTIONS:
        pts = [(0.0, 0.0)] + list(table.get(q) or []) + [(1.0, 1.0)]
        x = p[q]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if x <= x1:
                out[q] = y0 if x1 <= x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
                break
        else:
            out[q] = x
    out["light"] = max(0.0, 1.0 - sum(out.values()))
    return normalize(out)


def forecast_skill(nights: list) -> dict:
    """1 - its error over the error of "the stage stays what it is"; above 0 is better."""
    f = [d["forecast"] for _, d in nights if d.get("forecast")]
    n = sum(x["n"] for x in f)
    stays = sum(x["err_stays"] * x["n"] for x in f)
    skill = 1.0 - sum(x["err"] * x["n"] for x in f) / stays if stays else None
    return {"nights": len(f), "skill": None if skill is None else round(skill, 3),
            "ok": bool(len(f) >= MIN_NIGHTS and skill is not None and skill >= MIN_SKILL)}


# ------------------------------------------------------------------------------- the trials
def trial_rows(repo, move: str) -> List[dict]:
    """The move's coin-tossed episodes with their outcome. What counts as success: no change by
    hand (anticipate), the stage was reached (ahead), no awakening (protect).

    Each episode counts in the arm the coin chose. Judging by whether the water moved (as for
    deepen) put every protect, whose point is that nothing moves, and every small or cut-short
    move among the untreated, so a move that made you reach for the phone counted FOR itself."""
    rows = [dict(r, applied=r["arm"], delivered=True if r["arm"] else None)
            for r in repo.maneuver_records(move) if r.get("randomised")]
    if move == "protect":
        return [dict(r, succeeded=0 if r["caused_wake"] else 1) for r in rows]
    if move == "anticipate":
        try:
            hands = [datetime.fromisoformat(r[0]) for r in
                     repo.conn.execute("SELECT ts FROM hand_change_log")]
        except Exception:
            hands = []
        for r in rows:
            t0 = datetime.fromisoformat(str(r["ts"]))
            t1 = t0 + timedelta(minutes=float(r["horizon_min"]))
            r["succeeded"] = 0 if any(t0 < h.replace(tzinfo=None) <= t1 for h in hands) else 1
    return rows


def policy(repo, now: Optional[datetime] = None) -> dict:
    """``{"moves": {move: {"status", "why", ...}}, "trust", "calibration", "forecast"}``."""
    from sleepctl.learning import hand_pattern as hp
    from sleepctl.learning.deepening import learn_maneuver_response
    conn = repo.conn
    nights = load(conn)
    tr, fc = trust(conn, nights), forecast_skill(nights)
    ran, changes = hp.load(conn, now)
    try:
        acted = {r[0] for r in conn.execute("SELECT DISTINCT night_date FROM steer_events WHERE "
                                            "maneuver = 'anticipate' AND applied = 1")}
    except Exception:
        acted = set()
    seen = hp.hindcast(ran, changes, acted)
    wins = hp.windows(ran, changes)
    proven = {
        "anticipate": (seen["asked"] >= HINDCAST_MIN
                       and seen["came"] >= HINDCAST_SHARE * seen["asked"],
                       f"your usual change came on {seen['came']} of {seen['asked']} nights it was "
                       "predicted for"),
        "ahead_deep": (bool(tr["deep"]["trusted"]) and fc["ok"],
                       f"deep detection {tr['deep']['kappa']}, forecast skill {fc['skill']}"),
        "ahead_rem": (bool(tr["rem"]["trusted"]) and fc["ok"],
                      f"REM detection {tr['rem']['kappa']}, forecast skill {fc['skill']}"),
        "protect": (bool(tr["deep"]["trusted"]), f"deep detection {tr['deep']['kappa']}"),
    }
    moves = {}
    for m in MOVES:
        ready, why = proven[m]
        got = learn_maneuver_response(trial_rows(repo, m), m, "succeeded")
        if got.is_personalized:
            status = "off" if not got.enabled else "on" if ready else "watch"
            why = f"{why}; tried {got.n_act} times, held back {got.n_ctrl}: " \
                  f"{(got.deepen_rate_act or 0):.0%} against {(got.deepen_rate_ctrl or 0):.0%}"
        else:
            status = "trial" if ready else "watch"
        moves[m] = {"status": status, "why": why, "acted": got.n_act, "withheld": got.n_ctrl}
    moves["anticipate"].update(windows=wins, hindcast=seen)
    return {"moves": moves, "trust": tr, "forecast": fc,
            "calibration": calibration(conn, nights), "nights": len(nights)}


def morning(repo, now: Optional[datetime] = None) -> dict:
    """The daily pass (``wearable_consensus.run``). Counts only in what it returns."""
    from sleepctl.learning import hand_pattern as hp
    return {"changes": hp.record(repo.conn, now), "scored": len(update(repo.conn, now))}


def snapshot(repo) -> dict:
    """For the health report, which is public: no times and no temperatures of the sleeper."""
    p = policy(repo)
    for m in p["moves"].values():
        w = m.pop("windows", None)
        if w is not None:
            m["windows"] = len(w)
    p["calibration"] = {q: len(v) for q, v in p["calibration"].items()}
    return p


__all__ = ["calibrate", "calibration", "forecast_skill", "load", "morning", "policy", "score",
           "snapshot", "ticks", "trust", "update"]
