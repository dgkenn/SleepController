"""The Data tab's and the brief's ready replies (``app/ready_reply.py``): what each is made
from (its fingerprint), how to build it, and the "still collecting" shape while nothing has
ever been built. ``SPECS`` is what ``hub_jobs.tick`` keeps ready.
"""

from __future__ import annotations

from datetime import date, datetime

from app import ready_reply
from app.ready_reply import Spec, digest

TRENDS_SPANS = (90, 30, 365)           # the app's default span first; the others compute inline
NIGHT_TABLES = ("night_reference", "nightly_summaries", "eight_nights", "wake_review")


def _max_row(conn, table: str):
    try:
        return conn.execute(f"SELECT MAX(rowid) FROM {table}").fetchone()[0]
    except Exception:
        return None


def _night_rows(conn) -> list:
    out = []
    for t in NIGHT_TABLES:
        try:
            r = conn.execute(f"SELECT MAX(rowid), COUNT(*) FROM {t}").fetchone()
            out.append((t, r[0], r[1]))
        except Exception:
            out.append((t, None, None))
    return out


def _owner_event(conn):
    """The newest logged event about the owner. The daemon's own (device, thermal, alerts)
    arrive all day and made the brief rebuild on the request almost every time."""
    try:
        return conn.execute("SELECT id FROM events WHERE category NOT IN ('device', 'thermal', "
                            "'alert', 'state', 'sensor', 'lifecycle', 'backup', 'repair') "
                            "ORDER BY id DESC LIMIT 1").fetchone()[0]
    except Exception:
        return None


def _hub_state(conn) -> list:
    """What the owner just did that the brief shows: actions offered / accepted / declined,
    routines, reminders, check-ins and logged events."""
    out = []
    try:
        out.append(conn.execute(
            "SELECT group_concat(id || ':' || COALESCE(state,'') || ':' || COALESCE(status,'') "
            "|| ':' || COALESCE(updated,''), '|') FROM hub_actions").fetchone()[0])
    except Exception:
        out.append(None)
    try:
        out.append([tuple(r) for r in conn.execute(
            "SELECT key, value FROM settings_kv WHERE key LIKE 'hub\\_%' ESCAPE '\\' "
            "AND key NOT LIKE 'hub\\_warm%' ESCAPE '\\' ORDER BY key").fetchall()])
    except Exception:
        out.append(None)
    out += [_max_row(conn, "context"), _owner_event(conn), _max_row(conn, "experiments")]
    return out


def bulk_fp(conn) -> str:
    """Everything the Data tab reads from: finished nights, check-ins, and the arrival of new
    Health / bed rows (these two only make a rebuild DUE, throttled by the spec's gap)."""
    return digest(date.today().isoformat(), _night_rows(conn), _max_row(conn, "context"),
                  _max_row(conn, "biomarker_runs"), _max_row(conn, "apple_health"),
                  _max_row(conn, "raw_samples"))


def brief_fresh_fp(conn) -> str:
    from sleepctl.hub import brief
    now = datetime.now()
    return digest(date.today().isoformat(), brief.phase_of(now), _night_rows(conn),
                  _hub_state(conn))


# ------------------------------------------------------------------ the "collecting" shapes
def _blank():
    """An empty in-memory box: what each builder answers with no data at all (the real shape)."""
    from sleepctl.storage import schema
    return schema.connect(":memory:")


class _BlankRepo:
    def __init__(self):
        self.conn = _blank()
        self.path = ""

    def close(self):
        self.conn.close()


def _empty_with(fn, note: str) -> dict:
    b = _BlankRepo()
    try:
        out = fn(b)
    finally:
        b.close()
    if isinstance(out, dict):
        out["computing"] = True
        out["computed_at"] = None
    return out


def _empty_summary(repo) -> dict:
    from sleepctl.learning import data_summary
    return _empty_with(lambda b: data_summary.build(b), "summary")


def _empty_last_night(repo) -> dict:
    from app import datacenter
    out = _empty_with(lambda b: datacenter.last_night(b), "last night")
    out["notes"] = ["Still collecting your night. It shows here in a moment."]
    return out


def _empty_trends(days: int):
    def make(repo) -> dict:
        from app import datacenter
        from sleepctl.learning import trends
        return _empty_with(lambda b: datacenter.app_trends(trends.build(b.conn, days=days)),
                           "trends")
    return make


def _empty_brief(repo) -> dict:
    from sleepctl.hub import brief
    blank = _blank()
    try:
        out = brief.build(blank, datetime.now())
    finally:
        blank.close()
    out["headline"] = "Getting your brief ready…"
    return out


# ------------------------------------------------------------------ the builds
def _build_summary(repo) -> dict:
    from app import datacenter
    return datacenter.summary(repo)


def _build_last_night(repo) -> dict:
    from app import datacenter
    return datacenter.last_night(repo)


def _build_trends(days: int):
    def build(repo) -> dict:
        from app import datacenter
        from sleepctl.learning import night_metrics, trends
        with night_metrics.shared():
            return datacenter.app_trends(trends.build(repo.conn, days=days))
    return build


def _build_brief(repo) -> dict:
    from sleepctl.hub import brief
    return brief.build(repo, datetime.now())


SUMMARY = Spec("summary", _build_summary, bulk_fp, _empty_summary)
LAST_NIGHT = Spec("last_night", _build_last_night, bulk_fp, _empty_last_night)
TRENDS_SPECS = {d: Spec(f"trends{d}", _build_trends(d), bulk_fp, _empty_trends(d),
                        inline_when_missing=d == 365,
                        min_gap_s=1800.0 if d == 365 else 300.0,     # a year moves slowly
                        night_gap_s=3600.0 if d == 365 else 900.0)
                for d in TRENDS_SPANS}
# the brief: its own "generated" is its age; rebuilt on the request when the owner did something
BRIEF = Spec("brief", _build_brief, bulk_fp, _empty_brief, max_age_s=600.0, min_gap_s=120.0,
             night_gap_s=900.0, stamp=None, inline_when_changed=True,
             fresh_fingerprint=brief_fresh_fp)

#: kept ready by ``hub_jobs.tick``, in this order (one heavy job at a time)
SPECS = ((BRIEF, ""), (LAST_NIGHT, ""), (SUMMARY, "")) + tuple((TRENDS_SPECS[d], "")
                                                              for d in TRENDS_SPANS)


def refresh_due(repo) -> list:
    """The minute loop: with the rebuild process, queue every due reply (it does them one at a
    time, out of the API's way); without it, only the first (they share the API's threads)."""
    from app import read_worker, stored_reads
    worker = read_worker.enabled()
    started = []
    order = SPECS
    if worker:                             # what the Home and Watch screens open on first
        ready = stored_reads.prewarm()
        now = tuple(p for p in ready if p[0].inline_when_changed)
        order = SPECS[:1] + now + SPECS[1:] + tuple(p for p in ready if p not in now)
    for spec, variant in order:
        try:
            if ready_reply.refresh_if_due(repo, spec, variant):
                started.append(spec.name)
                if not worker:
                    break                  # the next one on the next minute
        except Exception:
            pass
    return started
