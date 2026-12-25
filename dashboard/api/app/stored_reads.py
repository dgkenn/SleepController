"""The reads the app makes on opening Home, Watch and Data, answered from a stored copy
(``app/ready_reply.py``) once they cost more than a moment to compute. Measured on the box
2026-12-24: Records 27 s, Nights compared 46 s, /watch/today up to 53 s.

Two kinds:

* **now** reads (the Watch's today, the insight feed, the day cards, today, the night
  timeline): anything the owner just did shows at once. Their ``owner_fp`` is made of the
  owner's own writes (any change the app sends, what the phone logged to Health, what the bed
  is doing), and when it moved the reply is rebuilt on the request.
* **history** reads (records, deviations, nights compared, rhythms, the reports): made of
  finished nights; served stored, rebuilt behind the reader.

A stored copy carries ``computed_at``. A reply that is quick to compute
(``SLEEPCTL_LIVE_UNDER_S``, default 0.12 s) is simply computed, exactly as before.
"""

from __future__ import annotations

import os
from datetime import date, datetime

from fastapi.encoders import jsonable_encoder

from app import data_replies, ready_reply
from app.ready_reply import Spec, digest

#: the spans the app's own pickers offer (ios: DataTrendsSection, DataRhythmsSection)
PROFILE_SPANS = (30, 14, 90)
OTHER_SPANS = (7, 14, 30, 60, 90, 180, 365)


def live_under_s() -> float:
    try:
        return float(os.environ.get("SLEEPCTL_LIVE_UNDER_S", "0.12"))
    except ValueError:
        return 0.12


# ------------------------------------------------------------------ what each is made from
#: Health rows that are the owner logging something (not a sensor streaming)
_OWNER_METRICS = ("dietary_caffeine", "alcoholic_beverages", "dietary_water",
                  "time_in_daylight", "state_of_mind", "mindful_minutes")


def _one(conn, sql: str, args=()):
    try:
        return conn.execute(sql, args).fetchone()[0]
    except Exception:
        return None


def _bed_now(conn) -> list:
    try:
        from app import bridge
        from app.config import settings
        rt = bridge.read_runtime_state(conn, settings.runtime_stale_seconds)
        extra = rt.get("extra") or {}
        return [rt.get("state") == "IDLE" or rt.get("state") is None, bool(extra.get("away")),
                (extra.get("wake") or {}).get("wake_time"), extra.get("session_mode")]
    except Exception:
        return []


def owner_fp(conn) -> str:
    """Moves when the owner did something, or the day turned to its next part."""
    from sleepctl.insight import feed
    marks = ",".join("?" * len(_OWNER_METRICS))
    return digest(
        date.today().isoformat(), feed.phase_of(datetime.now()), ready_reply.owner_mark(conn),
        data_replies._night_rows(conn), _bed_now(conn),
        _one(conn, f"SELECT MAX(rowid) FROM apple_health WHERE metric IN ({marks})",
             _OWNER_METRICS),
        _one(conn, "SELECT MAX(id) FROM events WHERE code = 'meal'"),
        data_replies._max_row(conn, "context"), ready_reply._code_mark())


def insight_fp(conn) -> str:
    """The insight feed and Home's one line: what the owner did ABOUT them (dismissed, tried,
    rated, changed a setting). Not every log: a rebuild costs seconds, and ``max_age_s``
    brings the rest in."""
    from sleepctl.insight import feed
    return digest(
        date.today().isoformat(), feed.phase_of(datetime.now()), data_replies._night_rows(conn),
        _one(conn, "SELECT group_concat(id || ':' || state || ':' || COALESCE(status,''), '|') "
                   "FROM hub_actions WHERE state != 'offered'"),     # not the brief's own offers
        data_replies._max_row(conn, "settings_changes"),
        _one(conn, "SELECT group_concat(id || ':' || COALESCE(dismissed_signature,'') || ':' || "
                   "COALESCE(snooze_until,''), '|') FROM insight_feed_state "
                   "WHERE dismissed_signature IS NOT NULL OR snooze_until IS NOT NULL"),
        _bed_now(conn)[:2], ready_reply._code_mark())


def history_fp(conn) -> str:
    """Finished nights, check-ins and the biomarker runs: what the long analyses read. Not
    the rows that arrive all day (their age, ``max_age_s``, covers those)."""
    return digest(date.today().isoformat(), data_replies._night_rows(conn),
                  data_replies._max_row(conn, "context"),
                  data_replies._max_row(conn, "biomarker_runs"), ready_reply._code_mark())


# ------------------------------------------------------------------ the builds
def _main():
    from app import main
    return main


def _dc():
    from app import datacenter
    return datacenter


def _watch_today(repo, v):
    return _main().watch_today_live(repo)


def _feed(repo, v):
    from app import insights_api
    return insights_api.feed_view(repo, limit=int(v))


def _insights_now(repo, v):
    from app import insights_api
    return insights_api.now_view(repo)


def _day(name):
    def build(repo, v):
        return getattr(_main(), name)(repo)
    return build


def _movement(repo, v):
    from app import movement_api
    return movement_api.day_movement_live(repo)


def _nap(repo, v):
    from app import day_coach
    return day_coach.nap_coach(repo)


def _shower(repo, v):
    from app import day_coach
    return day_coach.shower(repo)


def _monthly(repo, v):
    from app import day_coach
    return day_coach.monthly(repo)


def _timeline(repo, v):
    return _dc().night_timeline(repo, v or None)


def _last_night(repo, v):
    return _dc().last_night(repo, v or None)


def _today(repo, v):
    return _dc().today(repo)


def _records(repo, v):
    return _dc().records_live(repo)


def _profiles(repo, v):
    return _dc().profiles_live(repo, int(v))


def _deviations(repo, v):
    return _dc().deviations_live(repo, int(v))


def _stacked(repo, v):
    return _dc().stacked_live(repo, int(v))


def _weeks(repo, v):
    return _dc().weeks_live(repo)


def _weekly(repo, v):
    from app import services
    return services.weekly_review(repo)


def _disruptors(repo, v):
    from sleepctl.learning import disruptors
    return disruptors.analyse(repo.conn)


def _system_model(repo, v):
    from app import services
    m = services.ml_overview(repo)
    return {"confidence": m.get("model_confidence"), "clean_nights": m.get("clean_nights"),
            "min_nights": m.get("min_nights")}


#: name -> (kind, build)
READS = {
    "watch_today": ("now", _watch_today),
    "feed": ("now", _feed),
    "insights_now": ("now", _insights_now),
    "day_caffeine": ("now", _day("day_caffeine_live")),
    "day_light": ("now", _day("day_light_live")),
    "day_meals": ("now", _day("day_meals_live")),
    "day_energy": ("now", _day("day_energy_live")),
    "day_movement": ("now", _movement),
    "nap_coach": ("now", _nap),
    "shower": ("now", _shower),
    "today": ("now", _today),
    "timeline": ("now", _timeline),
    "past_night": ("now", _last_night),
    "records": ("history", _records),
    "profiles": ("history", _profiles),
    "deviations": ("history", _deviations),
    "stacked": ("history", _stacked),
    "weeks": ("history", _weeks),
    "monthly": ("history", _monthly),
    "weekly": ("history", _weekly),
    "disruptors": ("history", _disruptors),
    "system_model": ("history", _system_model),
}

_specs: dict = {}


def spec(name: str, variant: str = "") -> Spec:
    k = (name, variant)
    got = _specs.get(k)
    if got is None:
        kind, fn = READS[name]

        def build(repo, fn=fn, variant=variant):
            # as FastAPI would encode it, so the stored copy reads back the same
            from sleepctl.learning import night_metrics
            with night_metrics.shared():             # the night table once per build
                return jsonable_encoder(fn(repo, variant))

        common = dict(name=name, build=build, empty=lambda repo: {}, stamp=None,
                      inline_when_missing=True, stamp_stored=True)
        if kind == "now":
            fp = insight_fp if name in ("feed", "insights_now") else owner_fp
            slow = name in ("feed", "insights_now", "timeline")   # change slowly, cost more
            got = Spec(fingerprint=fp, max_age_s=900.0 if slow else 300.0,
                       min_gap_s=240.0, night_gap_s=600.0,
                       inline_when_changed=True, fresh_fingerprint=fp, **common)
        else:
            got = Spec(fingerprint=history_fp, max_age_s=3600.0, min_gap_s=900.0,
                       night_gap_s=3600.0, **common)
        _specs[k] = got
    return got


def serve(repo, name: str, variant: str = ""):
    s = spec(name, variant)
    s.live_under_s = live_under_s()
    return ready_reply.serve(repo, s, variant)


#: kept ready by ``hub_jobs.tick`` besides ``data_replies.SPECS``: the app's defaults first
PREWARM = (("watch_today", ""), ("insights_now", ""), ("feed", "3"), ("day_caffeine", ""),
           ("day_movement", ""), ("day_light", ""), ("day_meals", ""), ("day_energy", ""),
           ("nap_coach", ""), ("shower", ""), ("today", ""), ("timeline", ""),
           ("records", ""), ("profiles", "30"), ("deviations", "30"), ("stacked", "14"),
           ("weeks", ""), ("disruptors", ""), ("weekly", ""), ("monthly", ""),
           ("system_model", ""))


def find(name: str, variant: str) -> Spec:
    """A spec by name (the rebuild process is given names, not objects)."""
    if name in READS:
        return spec(name, variant)
    for s, v in data_replies.SPECS:
        if s.name == name and v == variant:
            return s
    raise KeyError(name)


def prewarm() -> tuple:
    return tuple((spec(n, v), v) for n, v in PREWARM)
