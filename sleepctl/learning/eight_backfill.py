"""One-time, paced backfill of the account's whole Eight Sleep history (read-only).

Eight Sleep only serves what is asked for, and the daemon's live reads cover the last week. The
data center's trends, drivers and records want every night the Pod ever recorded: its stages,
5-minute heart rate / HRV / breathing, bed and room temperature and toss-and-turns. This job
walks the account's history backwards a window at a time and keeps it in the SAME stores the
live path uses, so nothing downstream needs to know where a night came from:

* ``trends`` windows (``WINDOW_DAYS`` each, newest first) -> ``eight_nights`` (each night whole,
  ``wearable_consensus.store_eight_nights``) and ``pod_sleep`` (the Pod's hypnogram,
  ``store_pod_hypnogram``) -- exactly what the daemon logs as "Eight Sleep: kept N night(s)
  with their heart rate/HRV/breathing series" and "Eight Sleep staging: stored N new stage
  segments";
* then the ``intervals`` feed, page by page (``next`` cursor) -> ``eight_intervals`` (the raw
  sessions, kept whole) plus any night the trends feed did not carry.

Guarantees:

* **read-only**: it calls only ``fetch_trends_window`` and ``fetch_intervals_page`` on the
  source, both plain GETs (``EightSleepDirectClient``); nothing here can reach the Pod's
  temperature, alarm, away or schedule endpoints;
* **paced**: one request per ``PACE_S`` at most, and only in daytime quiet hours
  (``QUIET_HOURS``) unless an operator asked for it (``request``) -- and NEVER while a sleep
  session or nap is running, whoever asked;
* **resumable**: the cursor is saved in ``settings_kv`` (``STATE_KV``) after every step, so a
  restart (a deploy, a reboot) carries on where it stopped; a failed request does not move it;
* **idempotent**: the stores compare before writing (an unchanged night stores nothing), so a
  re-run -- or a restart from scratch -- adds nothing that is already there.

Triggered from the daemon's control tick (``LiveDashboardDaemon._eight_backfill``) and on request
through the token-gated ``POST /diag/action/eight-backfill``. Private data stays in the DB; the
health snapshot carries the job's counts only (``snapshot``).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

STATE_KV = "eight_backfill_state"
REQUEST_KV = "eight_backfill_request"
WINDOW_DAYS = 14
PACE_S = 120.0
ERROR_PACE_S = 600.0
#: How far back to look at most (the Pod 2 era included).
MAX_DAYS_BACK = 6 * 365
#: This many consecutive empty windows (~12 weeks) means the account's history has started.
EMPTY_WINDOWS_TO_STOP = 6
MAX_INTERVAL_PAGES = 500
#: Daytime local hours in which the job runs on its own (never during a session in any case).
QUIET_HOURS = (10, 18)
#: An operator's request is honoured this long (then the quiet hours apply again).
REQUEST_TTL_H = 12.0

INTERVALS_DDL = """
CREATE TABLE IF NOT EXISTS eight_intervals (
    id TEXT PRIMARY KEY,           -- Eight Sleep's interval id (or its start time)
    ts TEXT,                       -- interval start (UTC ISO, as Eight Sleep sent it)
    fetched TEXT,
    data TEXT                      -- the interval JSON: stages, timeseries, score
);
"""


# ------------------------------------------------------------------ state
def _kv_get(conn, key: str) -> Optional[dict]:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None


def _kv_put(conn, key: str, value: Optional[dict]) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    if value is None:
        conn.execute("DELETE FROM settings_kv WHERE key = ?", (key,))
    else:
        conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                     "DO UPDATE SET value = excluded.value", (key, json.dumps(value)))
    conn.commit()


def _now_iso(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def fresh_state(today: date) -> dict:
    return {"version": 1, "phase": "trends", "cursor": (today + timedelta(days=1)).isoformat(),
            "horizon": (today - timedelta(days=MAX_DAYS_BACK)).isoformat(),
            "started": None, "updated": None, "last_step": None, "finished": None,
            "windows": 0, "empty_streak": 0, "nights_seen": 0, "nights_kept": 0,
            "segments_added": 0, "oldest_night": None, "newest_night": None,
            "interval_pages": 0, "intervals_kept": 0, "intervals_next": None,
            "errors": 0, "consecutive_errors": 0, "last_error": None}


def state(conn, today: Optional[date] = None) -> dict:
    st = _kv_get(conn, STATE_KV)
    return st if isinstance(st, dict) and st.get("version") == 1 else \
        fresh_state(today or datetime.now().date())


def request(conn, now: Optional[datetime] = None, restart: bool = False) -> dict:
    """An operator asked for the backfill now (``POST /diag/action/eight-backfill``): the
    daemon runs it outside the quiet hours for ``REQUEST_TTL_H`` (still never in a session).
    ``restart`` walks the history again from today (idempotent: it re-adds nothing)."""
    now = now or datetime.now()
    if restart:
        _kv_put(conn, STATE_KV, None)
    _kv_put(conn, REQUEST_KV, {"at": _now_iso(now), "restart": bool(restart)})
    return status(conn)


def _requested(conn, now: datetime) -> bool:
    r = _kv_get(conn, REQUEST_KV) or {}
    try:
        at = datetime.fromisoformat(str(r.get("at")))
    except Exception:
        return False
    return timedelta(0) <= now - at <= timedelta(hours=REQUEST_TTL_H)


def due(conn, now: datetime, session_running: bool) -> tuple:
    """(run now?, why not)."""
    if session_running:
        return False, "a sleep session is running"
    st = state(conn, now.date())
    if st.get("phase") == "done":
        return False, "finished"
    asked = _requested(conn, now)
    if not asked and not (QUIET_HOURS[0] <= now.hour < QUIET_HOURS[1]):
        return False, "outside the daytime quiet hours"
    last = st.get("last_step")
    pace = ERROR_PACE_S if st.get("consecutive_errors") else PACE_S
    if last:
        try:
            if (now - datetime.fromisoformat(last)).total_seconds() < pace:
                return False, "paced"
        except Exception:
            pass
    return True, "requested" if asked else "quiet hours"


# ------------------------------------------------------------------ the steps
def _store_days(conn, days: list, st: dict) -> None:
    from sleepctl.adapters.eightsleep_direct import session_segments
    from sleepctl.learning.wearable_consensus import store_eight_nights, store_pod_hypnogram
    days = [d for d in days or [] if (d or {}).get("day") and d.get("sessions")]
    if not days:
        return
    st["nights_seen"] += len(days)
    st["nights_kept"] += store_eight_nights(conn, days)
    st["segments_added"] += store_pod_hypnogram(conn, session_segments(days))
    labels = sorted(str(d["day"]) for d in days)
    st["oldest_night"] = min([labels[0]] + ([st["oldest_night"]] if st.get("oldest_night") else []))
    st["newest_night"] = max([labels[-1]] + ([st["newest_night"]] if st.get("newest_night") else []))


async def _trends_step(conn, source, st: dict) -> None:
    hi = date.fromisoformat(st["cursor"])
    lo = hi - timedelta(days=WINDOW_DAYS)
    days = await source.fetch_trends_window(lo, hi)
    with_sessions = [d for d in days or [] if (d or {}).get("sessions")]
    _store_days(conn, with_sessions, st)
    st["windows"] += 1
    st["empty_streak"] = 0 if with_sessions else st["empty_streak"] + 1
    st["cursor"] = lo.isoformat()
    if st["empty_streak"] >= EMPTY_WINDOWS_TO_STOP or st["cursor"] <= st["horizon"]:
        st["phase"] = "intervals"


def _ensure_intervals(conn) -> None:
    conn.executescript(INTERVALS_DDL)


def _night_label(iv: dict) -> Optional[str]:
    """Eight Sleep's day label for an interval: the local date it ended (its wake date)."""
    from sleepctl.learning.night_metrics import to_unix
    t0 = to_unix((iv or {}).get("ts"))
    if t0 is None:
        return None
    dur = 0.0
    for run in iv.get("stages") or []:
        try:
            dur += float((run or {}).get("duration") or 0)
        except (TypeError, ValueError):
            pass
    return datetime.fromtimestamp(t0 + dur).date().isoformat()


async def _intervals_step(conn, source, st: dict, now: datetime) -> None:
    ivs, nxt = await source.fetch_intervals_page(st.get("intervals_next"))
    _ensure_intervals(conn)
    st["interval_pages"] += 1
    kept, extra_days = 0, []
    have_days = {r[0] for r in conn.execute("SELECT day FROM eight_nights").fetchall()} \
        if _has_table(conn, "eight_nights") else set()
    for iv in ivs or []:
        if not isinstance(iv, dict) or not iv.get("ts"):
            continue
        iid = str(iv.get("id") or iv.get("ts"))
        blob = json.dumps(iv, separators=(",", ":"), sort_keys=True)
        row = conn.execute("SELECT data FROM eight_intervals WHERE id = ?", (iid,)).fetchone()
        if row and row[0] == blob:
            continue
        conn.execute("INSERT INTO eight_intervals (id, ts, fetched, data) VALUES (?,?,?,?) "
                     "ON CONFLICT(id) DO UPDATE SET fetched=excluded.fetched, data=excluded.data",
                     (iid, str(iv.get("ts")), _now_iso(now), blob))
        kept += 1
        label = _night_label(iv)
        if label and label not in have_days and iv.get("stages"):
            extra_days.append({"day": label, "sessions": [iv], "source": "intervals"})
    conn.commit()
    st["intervals_kept"] += kept
    if extra_days:
        merged: dict = {}
        for d in extra_days:
            merged.setdefault(d["day"], {"day": d["day"], "sessions": [], "source": "intervals"})
            merged[d["day"]]["sessions"] += d["sessions"]
        _store_days(conn, list(merged.values()), st)
    st["intervals_next"] = nxt or None
    if not nxt or not ivs or st["interval_pages"] >= MAX_INTERVAL_PAGES:
        st["phase"] = "done"
        st["finished"] = _now_iso(now)


def _has_table(conn, name: str) -> bool:
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (name,)).fetchone() is not None
    except Exception:
        return False


async def step(conn, source: Any, now: Optional[datetime] = None, *,
               session_running: bool = False, force: bool = False) -> dict:
    """Run at most ONE paced request of the backfill. Returns ``{"ran", "why", "state"}``.

    ``source`` needs only ``fetch_trends_window(start, end)`` and
    ``fetch_intervals_page(next_token)`` (both GETs). ``force`` skips the quiet-hours and pace
    gates (tests, an explicit operator run) but never the session gate."""
    now = now or datetime.now()
    if session_running:
        return {"ran": False, "why": "a sleep session is running", "state": state(conn, now.date())}
    if not force:
        ok, why = due(conn, now, session_running)
        if not ok:
            return {"ran": False, "why": why, "state": state(conn, now.date())}
    st = state(conn, now.date())
    if st["phase"] == "done":
        return {"ran": False, "why": "finished", "state": st}
    st["started"] = st.get("started") or _now_iso(now)
    st["last_step"] = _now_iso(now)
    phase = st["phase"]
    try:
        if phase == "trends":
            if not callable(getattr(source, "fetch_trends_window", None)):
                st["phase"] = "intervals"
            else:
                await _trends_step(conn, source, st)
        elif phase == "intervals":
            if not callable(getattr(source, "fetch_intervals_page", None)):
                st["phase"], st["finished"] = "done", _now_iso(now)
            else:
                await _intervals_step(conn, source, st, now)
        st["consecutive_errors"] = 0
        why = f"{phase} step"
    except Exception as exc:          # the cursor did not move: the same window next time
        st["errors"] += 1
        st["consecutive_errors"] = st.get("consecutive_errors", 0) + 1
        st["last_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        # The source URL carries the account id; keep only the error's tail after the path.
        if "/users/" in st["last_error"]:
            st["last_error"] = st["last_error"].split("/users/")[0] + "/users/..."
        why = "request failed; will retry"
    st["updated"] = _now_iso(now)
    _kv_put(conn, STATE_KV, st)
    if st["phase"] == "done":
        _kv_put(conn, REQUEST_KV, None)
    return {"ran": True, "why": why, "state": st}


async def run_to_end(conn, source, max_steps: int = 10000,
                     now: Optional[datetime] = None) -> dict:
    """Every step back to back (tests and offline tools only; the daemon paces it)."""
    res: dict = {}
    for _ in range(max_steps):
        res = await step(conn, source, now=now, force=True)
        if res["state"].get("phase") == "done" or not res["ran"]:
            break
    return res.get("state") or state(conn)


def status(conn) -> dict:
    """The job's progress: counts, dates and the phase (no physiology)."""
    st = state(conn)
    keep = ("phase", "cursor", "started", "updated", "finished", "windows", "nights_seen",
            "nights_kept", "segments_added", "oldest_night", "newest_night", "interval_pages",
            "intervals_kept", "errors", "last_error")
    out = {k: st.get(k) for k in keep}
    out["requested"] = _kv_get(conn, REQUEST_KV)
    out["quiet_hours"] = list(QUIET_HOURS)
    out["pace_s"] = PACE_S
    out["window_days"] = WINDOW_DAYS
    return out


def snapshot(conn) -> dict:
    """For the public health snapshot: the job's phase and counts only."""
    st = state(conn)
    return {k: st.get(k) for k in ("phase", "windows", "nights_kept", "segments_added",
                                   "interval_pages", "intervals_kept", "errors", "finished")}


__all__ = ["step", "run_to_end", "request", "due", "status", "snapshot", "state", "STATE_KV",
           "REQUEST_KV", "WINDOW_DAYS", "PACE_S", "QUIET_HOURS"]
