"""The hub's background work (docs/HUB.md part 1), called every minute by the API's loop:
``hub_jobs.tick(repo, now) -> dict``.

Each minute (cheap: a few small reads):
* today's due routines are written into Health (``learning.routines.materialise``);
* the calendar's minutes for today and, overnight, whether you are home are noted for the
  passive factors (``learning.passive_factors``), only when they changed.
Keeps the Data tab's and the brief's replies READY (``app/ready_reply.py``): when what they are
made from changed (and not more often than their gap: 5 min by day, 15 min while a night runs)
it rebuilds them in a background thread, one heavy job at a time, so a read is answered from the
stored copy at once, also on a restarted API and at night. The drivers analysis the same.
Between 05:00 and 12:00, once per day and once no night session is running: warms
``drivers.analyse`` (and ``hub.brief.build`` where that exists) so findings are ready before the
app asks. Never raises; the dict says what ran.
"""

from __future__ import annotations

import logging
from datetime import datetime

log = logging.getLogger("sleepctl.hub_jobs")

WARM_FROM, WARM_TO = 5, 12
KV_WARM = "hub_warm_day"
_CAL_EVERY_S = 600.0
_last_cal: dict = {}


def _night_running(repo) -> bool:
    try:
        from app import bridge, services
        from app.config import settings
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
        return (not rt.get("stale", False)
                and str(rt.get("state") or "").lower() in services._LA_PHASES)
    except Exception:
        return False


def _kv_get(repo, key: str):
    row = repo.conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _kv_put(repo, key: str, value: str) -> None:
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    repo.conn.commit()


def _notes(repo, now: datetime, out: dict) -> None:
    from sleepctl.learning import passive_factors as pf
    try:        # presence, overnight only
        if now.hour >= 22 or now.hour < 4:
            from app import services
            st = services.presence_state(repo) or {}
            if st.get("at_home") is not None:
                out["away_noted"] = pf.record_presence(repo.conn, now, bool(st["at_home"]))
    except Exception:
        pass
    try:        # the calendar's minutes today
        import time
        key = getattr(repo, "path", "")
        if time.monotonic() - _last_cal.get(key, -1e9) >= _CAL_EVERY_S:
            _last_cal[key] = time.monotonic()
            from app import movement_api
            events, ok = movement_api._calendar_events(repo)
            if ok:
                out["busy_noted"] = pf.record_busy(repo.conn, now.date(),
                                                   pf.busy_minutes(events, now.date()))
    except Exception:
        pass


NIGHT_DRIVERS_GAP_S = 900.0


def keep_ready(repo, now: datetime, out: dict) -> None:
    """Start the background rebuild of whatever is due. Never blocks, never raises."""
    if abs((datetime.now() - now).total_seconds()) > 300:
        return                           # a replayed clock (tests): nothing real to keep ready
    from app import data_replies, ready_reply
    from sleepctl.learning import drivers
    night = _night_running(repo)
    ready_reply.set_night(night)
    try:
        st = drivers.stored(repo.conn, now.date())
        due = st is None or not st["fresh"]
        if due and st is not None and night:
            try:
                age = (datetime.now() - datetime.fromisoformat(st["computed_at"])).total_seconds()
            except Exception:
                age = 1e9
            due = age >= NIGHT_DRIVERS_GAP_S
        if due and drivers.refresh_async(repo.conn, now.date()) is not None:
            out["drivers_refresh"] = True
    except Exception as e:
        log.warning("drivers refresh failed: %s", type(e).__name__)
    started = data_replies.refresh_due(repo)
    if started:
        out["ready"] = started


def _warm(repo, now: datetime, out: dict) -> None:
    today = now.date().isoformat()
    if not (WARM_FROM <= now.hour < WARM_TO) or _kv_get(repo, KV_WARM) == today:
        return
    if _night_running(repo):
        return
    from sleepctl.learning import drivers
    if drivers.OFFLOAD is None or drivers.refresh_async(repo.conn, now.date()) is None:
        drivers.analyse(repo.conn, today=now.date(), use_cache=True)
    out["drivers"] = True
    try:
        import importlib
        brief = importlib.import_module("sleepctl.hub.brief")
    except Exception:
        brief = None
    if brief is not None:
        try:
            brief.build(repo, now)
            out["brief"] = True
        except Exception as e:
            log.warning("hub brief warm-up failed: %s", type(e).__name__)
    _kv_put(repo, KV_WARM, today)
    out["warmed"] = True


def tick(repo, now: datetime | None = None) -> dict:
    """One minute of hub work. Returns what ran (empty when nothing was due); never raises."""
    now = now or datetime.now()
    out: dict = {}
    try:
        from sleepctl.learning import routines
        n = routines.materialise(repo.conn, now)
        if n:
            out["routines"] = n
    except Exception as e:
        log.warning("routines tick failed: %s", type(e).__name__)
    try:
        _notes(repo, now, out)
    except Exception:
        pass
    try:
        keep_ready(repo, now, out)
    except Exception as e:
        log.warning("hub ready replies failed: %s", type(e).__name__)
    try:
        _warm(repo, now, out)
    except Exception as e:
        log.warning("hub warm-up failed: %s", type(e).__name__)
    return out
