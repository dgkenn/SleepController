"""The hub's background work (docs/HUB.md part 1), called every minute by the API's loop:
``hub_jobs.tick(repo, now) -> dict``.

Each minute (cheap: a few small reads):
* today's due routines are written into Health (``learning.routines.materialise``);
* the calendar's minutes for today and, overnight, whether you are home are noted for the
  passive factors (``learning.passive_factors``), only when they changed.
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


def _warm(repo, now: datetime, out: dict) -> None:
    today = now.date().isoformat()
    if not (WARM_FROM <= now.hour < WARM_TO) or _kv_get(repo, KV_WARM) == today:
        return
    if _night_running(repo):
        return
    from sleepctl.learning import drivers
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
        _warm(repo, now, out)
    except Exception as e:
        log.warning("hub warm-up failed: %s", type(e).__name__)
    return out
