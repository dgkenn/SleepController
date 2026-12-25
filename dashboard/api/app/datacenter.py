"""The app's night-and-day DATA CENTER (docs/DATA_CENTER.md -- the iOS app relies on these shapes):

* ``GET /datacenter/last-night?date=``   one night in full (learning.night_detail)
* ``GET /datacenter/today``              readiness, day plan, energy, movement, daylight,
                                         caffeine, last meal, stress, air (composed from the
                                         existing /day/* and /morning functions, server side)
* ``GET /datacenter/trends?days=7|30|90`` every metric's series, your baseline band, the slope
                                         (learning.trends)
* ``GET /datacenter/drivers``            what moves your numbers, with CIs and honest small-n
                                         gating (learning.drivers)
* ``GET /datacenter/records``            normal ranges, best / worst nights and why, streaks,
                                         the monthly report (learning.records)
* ``GET /datacenter/night-timeline?date=`` one night on ONE 1-minute grid: stages, heart rate,
                                         HRV, breathing, bed / commanded / room temperature and
                                         movement, plus markers (awakenings and their cause, what
                                         the bed did and when, what you logged)
* ``GET /datacenter/summary``            the Data tab's first section in one read: last night in a
                                         sentence, what is outside your usual, what is waiting and
                                         why, and when each source last delivered
                                         (learning.data_summary)
* ``GET /datacenter/profiles?days=14|30|90`` the Rhythms: your usual by hour of the day or night,
                                         with the latest night / day over it (learning.profiles)
* ``GET /datacenter/deviations?days=14|30|60`` every measure by night, how far from your usual
* ``GET /datacenter/nights-stacked?days=7|14|30`` recent nights as bars on one clock
* ``GET /datacenter/weeks``              this week against your last four
* ``GET /datacenter/system``             the system in one read: health verdict and checks,
                                         daemon, Pod, wearable, what has been learned, alerts

and the Eight Sleep history backfill's operator controls (``DIAG_TOKEN``-gated like /diag):

* ``POST /diag/action/eight-backfill``   ask the daemon to run it now (``?restart=true`` walks
                                         the history again; idempotent)
* ``GET  /diag/eight-backfill``          its progress (counts and dates only)

Every field is optional / nullable; a part that fails comes back null rather than failing the
call. Read-only (the backfill request only sets a flag the daemon reads). Login-gated like the
rest of the app; nothing here goes into the public health snapshot except counts.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app import services
from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute
from app.security import AuthDep

log = logging.getLogger(__name__)

router = APIRouter(route_class=StrictJSONRoute, default_response_class=SafeJSONResponse)


def _repo():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _audit(repo) -> dict:
    """``GET /sleep/audit`` (debt, tonight's bedtime), as the day endpoints compute it."""
    try:
        from app.main import sleep_audit
        return sleep_audit(repo=repo, user="") or {}
    except Exception:
        return {}


# ------------------------------------------------------------------ last night
def last_night(repo, night_date: Optional[str] = None) -> dict:
    from sleepctl.learning import night_detail
    nd = night_date or night_detail.latest_night(repo.conn)
    if not nd:
        return night_detail.empty(None) | {"notes": ["No night recorded yet."]}
    band = None
    try:
        from sleepctl.learning.comfort_in_force import band_in_force
        band = band_in_force(repo)
    except Exception:
        band = None
    cov, sentence = None, None
    try:
        from app import night_coverage
        cov = night_coverage.for_night(repo.conn, nd)
        sentence = night_coverage.sentence(cov)
    except Exception:
        pass
    return night_detail.build(repo.conn, nd, band=band, coverage=cov, coverage_sentence=sentence)


@router.get("/datacenter/last-night")
def last_night_get(date: str = "", repo=Depends(_repo), user: str = AuthDep):
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "date must be YYYY-MM-DD")
    if date:                                   # a named night
        from app import stored_reads
        return stored_reads.serve(repo, "past_night", date)
    from app import data_replies, ready_reply
    return ready_reply.serve(repo, data_replies.LAST_NIGHT)


# ------------------------------------------------------------------ today
def _stress(repo, now: datetime) -> Optional[dict]:
    """Today's stress picture: the latest HRV / stand check, today's State of Mind entries and
    the check-in's stress rating, folded into low / moderate / high (None without inputs)."""
    from sleepctl.learning import biosignals
    from sleepctl.learning.night_metrics import parse_local
    check = _safe(lambda: biosignals.latest_check(repo.conn, within_h=24))
    moods = []
    try:
        lo = (now.date() - timedelta(days=1)).isoformat()
        for ts, v in repo.conn.execute(
                "SELECT ts, value FROM apple_health WHERE metric = 'state_of_mind' AND "
                "substr(ts, 1, 10) >= ?", (lo,)).fetchall():
            d = parse_local(ts)
            if d is not None and d.date() == now.date() and v is not None:
                moods.append({"t": d.strftime("%H:%M"), "valence": round(float(v), 2)})
    except Exception:
        pass
    moods.sort(key=lambda m: m["t"])
    checkin = None
    try:
        r = repo.conn.execute("SELECT stress FROM context WHERE date IN (?, ?) AND stress IS NOT "
                              "NULL ORDER BY date DESC LIMIT 1",
                              (now.date().isoformat(),
                               (now.date() - timedelta(days=1)).isoformat())).fetchone()
        checkin = float(r[0]) if r and r[0] is not None else None
    except Exception:
        pass
    if not check and not moods and checkin is None:
        return None
    mood_mean = (round(sum(m["valence"] for m in moods) / len(moods), 2) if moods else None)
    rv = (check or {}).get("rmssd_vs_usual")
    high = ((mood_mean is not None and mood_mean <= -0.3) or (isinstance(rv, (int, float))
            and rv <= 0.8) or (checkin is not None and checkin >= 7))
    moderate = ((mood_mean is not None and mood_mean < 0) or (isinstance(rv, (int, float))
                and rv < 0.95) or (checkin is not None and checkin >= 5))
    level = "high" if high else "moderate" if moderate else "low"
    return {"level": level, "mood_today": moods, "mood_mean": mood_mean,
            "hrv_check": check, "checkin_stress": checkin,
            "text": {"high": "A high-stress day by your own signals: a wind-down breathing "
                             "session before bed helps.",
                     "moderate": "Some strain today; keep the evening calm.",
                     "low": "Calm by your signals so far."}[level]}


def today(repo, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now()
    conn = repo.conn
    audit = _audit(repo)
    tonight = audit.get("tonight") or {}
    bed, wake = tonight.get("in_bed_by"), tonight.get("wake")
    from app import day_features
    readiness = _safe(lambda: day_features.readiness_now(repo, audit, now))
    plan = _safe(lambda: day_features.day_plan_view(repo, audit))
    energy = _safe(lambda: day_features.energy_view(repo, audit, plan=plan))

    def movement():
        from app import movement_api
        return movement_api.day_movement_live(repo)

    def daylight():
        from sleepctl.learning import daylight_score
        return daylight_score.score(conn, now=now, in_bed_by=bed, scheduled_wake=wake)

    def caffeine():
        from sleepctl.learning import caffeine_model
        return caffeine_model.summary(conn, now=now, in_bed_by=bed)

    def last_meal():
        from sleepctl.learning import meal_timing
        m = meal_timing.today(conn, now=now, in_bed_by=bed)
        out = {"time": m.get("last_meal")}
        out.update({k: m.get(k) for k in ("meals_logged", "first_meal", "kitchen_closes",
                                          "bedtime", "last_meal_before_bed_h", "late_dinner",
                                          "eating_window_h", "prompt")})
        return out

    def air():
        from app import day_coach
        from sleepctl.learning import room_climate
        return {"bedroom": room_climate.latest(conn),
                "work": day_coach.day_air(repo, now=now, claim=False)}

    return {"date": now.date().isoformat(), "generated": now.isoformat(timespec="seconds"),
            "tonight": {"in_bed_by": bed, "wake": wake} if (bed or wake) else None,
            "readiness": readiness, "day_plan": plan, "energy": energy,
            "movement": _safe(movement), "daylight": _safe(daylight),
            "caffeine": _safe(caffeine), "last_meal": _safe(last_meal),
            "stress": _safe(lambda: _stress(repo, now)), "air": _safe(air)}


@router.get("/datacenter/today")
def today_get(repo=Depends(_repo), user: str = AuthDep):
    from app import stored_reads
    return stored_reads.serve(repo, "today")


# ------------------------------------------------------------------ trends / drivers / records
@router.get("/datacenter/trends")
def trends_get(days: int = 30, repo=Depends(_repo), user: str = AuthDep):
    from app import data_replies, ready_reply
    from sleepctl.learning import trends
    if days not in trends.WINDOWS:
        raise HTTPException(400, "days must be 7, 30, 90 or 365")
    spec = data_replies.TRENDS_SPECS.get(days)
    if spec is not None:                        # the app's spans: stored, at once
        return ready_reply.serve(repo, spec)
    return app_trends(trends.build(repo.conn, days=days))


@router.get("/datacenter/drivers")
def drivers_get(repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.learning import drivers
    return app_drivers(drivers.analyse(repo.conn))


@router.get("/datacenter/records")
def records_get(repo=Depends(_repo), user: str = AuthDep):
    from app import stored_reads
    return stored_reads.serve(repo, "records")


def records_live(repo) -> dict:
    from sleepctl.learning import drivers, records
    findings = _safe(lambda: drivers.analyse(repo.conn).get("findings"), [])

    def monthly():
        from app import day_coach
        return day_coach.monthly(repo)
    return app_records(records.build(repo.conn, findings=findings, monthly=_safe(monthly)))


# ------------------------------------------------------------------ summary / rhythms
def summary(repo, now: Optional[datetime] = None) -> dict:
    """The Data tab's Summary. Also starts the biomarker run (as ``GET /biomarkers`` does) when
    it has never run or is a few hours old, so a first visit fills the section."""
    from app.biomarkers_api import REFRESH_AFTER_H
    from app.config import settings
    from sleepctl.biomarkers import engine
    from sleepctl.learning import data_summary
    from sleepctl.timing import timed
    with timed("last_night"):
        ln = _safe(lambda: last_night(repo))
    out = data_summary.build(repo, now=now, last_night=ln)
    try:
        engine.refresh_in_child(settings.db_path, max_age_h=REFRESH_AFTER_H)
    except Exception:
        pass
    return out


@router.get("/datacenter/summary")
def summary_get(repo=Depends(_repo), user: str = AuthDep):
    from app import data_replies, ready_reply
    return ready_reply.serve(repo, data_replies.SUMMARY)


@router.get("/datacenter/profiles")
def profiles_get(days: int = 30, repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.learning import profiles
    if days not in profiles.DAYS:
        raise HTTPException(400, "days must be 14, 30 or 90")
    from app import stored_reads
    return stored_reads.serve(repo, "profiles", str(days))


def profiles_live(repo, days: int) -> dict:
    from sleepctl.learning import profiles
    return profiles.build(repo.conn, days=days)


# ------------------------------------------------------------------ patterns (D1, D2, D5)
@router.get("/datacenter/deviations")
def deviations_get(days: int = 30, repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.learning import deviations
    if days not in deviations.DAYS:
        raise HTTPException(400, "days must be 14, 30 or 60")
    from app import stored_reads
    return stored_reads.serve(repo, "deviations", str(days))


def deviations_live(repo, days: int) -> dict:
    from sleepctl.learning import deviations
    return deviations.build(repo.conn, days=days)


@router.get("/datacenter/nights-stacked")
def nights_stacked_get(days: int = 14, repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.learning import stacked_nights
    if days not in stacked_nights.DAYS:
        raise HTTPException(400, "days must be 7, 14 or 30")
    from app import stored_reads
    return stored_reads.serve(repo, "stacked", str(days))


def stacked_live(repo, days: int) -> dict:
    from sleepctl.learning import stacked_nights
    return stacked_nights.build(repo.conn, days=days)


@router.get("/datacenter/weeks")
def weeks_get(repo=Depends(_repo), user: str = AuthDep):
    from app import stored_reads
    return stored_reads.serve(repo, "weeks")


def weeks_live(repo) -> dict:
    from sleepctl.learning import weeks
    return weeks.build(repo.conn)


# ------------------------------------------------------------------ the app's shapes
# The iPhone's Data tab (ios/Shared/DataCenterModels.swift) reads lists where the engine keeps
# keyed tables. Each reply carries both: the app's list under the documented name, the engine's
# table under ``*_by_key`` (docs/DATA_CENTER.md).
def app_trends(out: dict) -> dict:
    table = out.get("metrics") or {}
    if not isinstance(table, dict):
        return out
    order = [k for k in (out.get("order") or []) if k in table] + \
            [k for k in table if k not in (out.get("order") or [])]
    lst = []
    for k in order:
        m = table[k] or {}
        lst.append({"key": k, "name": m.get("label"), "unit": m.get("unit"),
                    "series": m.get("series") or [], "baseline": m.get("baseline"),
                    "trend": {"slope_per_week": m.get("slope_per_week"), "p": m.get("p"),
                              "direction": m.get("direction")},
                    "latest": m.get("latest"), "n": m.get("n"), "better": m.get("better")})
    return dict(out, metrics=lst, metrics_by_key=table)


def app_drivers(out: dict) -> dict:
    from sleepctl.learning import smalln
    for f in out.get("findings") or []:
        f.setdefault("n", (f.get("n_with") or 0) + (f.get("n_without") or 0))
        f.setdefault("strength", f.get("size"))
    waiting = []
    for w in out.get("not_enough") or []:
        nw, no = int(w.get("n_with") or 0), int(w.get("n_without") or 0)
        waiting.append({"factor": w.get("label") or w.get("factor"), "outcome": None,
                        "n": min(nw, no), "needed": smalln.MIN_N,
                        "n_with": nw, "n_without": no})
    return dict(out, waiting=waiting)


def app_records(out: dict) -> dict:
    from sleepctl.learning import trends
    base = out.get("baselines") or {}
    lst = []
    if isinstance(base, dict):
        for k, b in base.items():
            try:
                label, unit, better = trends._meta(k)
            except Exception:
                label, unit, better = k, "", None
            lst.append({"key": k, "name": label, "unit": unit, "median": (b or {}).get("median"),
                        "low": (b or {}).get("low"), "high": (b or {}).get("high"),
                        "n": (b or {}).get("n"), "better": better})

    def days(rows):
        return [{"date": r.get("date"), "why": ", ".join(r.get("reasons") or []) or None,
                 "score": r.get("score"), "sleep_min": r.get("sleep_min")} for r in rows or []]
    streaks = out.get("streaks") or {}
    st = [dict(v, key=k) for k, v in streaks.items()] if isinstance(streaks, dict) else streaks
    return dict(out, baselines=lst, baselines_by_key=base, best=days(out.get("best_nights")),
                worst=days(out.get("worst_nights")), streaks=st, streaks_by_key=streaks)


# ------------------------------------------------------------------ one night, aligned
#: The timeline's grid. Every series has exactly ``n`` entries, entry ``i`` at
#: ``start_unix + i * TIMELINE_EPOCH_S``; a minute nothing measured is ``null``.
TIMELINE_EPOCH_S = 60
#: A night longer than this is cut (a session left running): the app draws one night.
TIMELINE_MAX_MIN = 20 * 60
#: How far before getting into bed a logged event still belongs on the night's timeline.
EVENT_LOOKBACK_S = {"meal": 6 * 3600, "caffeine": 10 * 3600, "alcohol": 8 * 3600,
                    "lights": 3 * 3600}
#: A meal this close to getting into bed is a late meal.
LATE_MEAL_S = 3 * 3600
_BED_WORDS = {"warmer": "Warmer", "warm": "Warmer", "cooler": "Cooler", "cool": "Cooler",
              "hold": "Held", "revert": "Reverted", "escalate": "Stronger step"}
_SOUND_WORDS = {"snore": "Snoring", "cough": "Cough", "speech": "Talking",
                "noise_spike": "Noise"}


def _minute_bins(points, start: int, n: int, how: str = "mean", nd: int = 1) -> list:
    """(unix, value) points on the timeline's grid: the mean (or max) of each minute."""
    acc: dict = {}
    for t, v in points or []:
        i = int((t - start) // TIMELINE_EPOCH_S)
        if 0 <= i < n and v is not None:
            acc.setdefault(i, []).append(float(v))
    out: list = [None] * n
    for i, vals in acc.items():
        out[i] = round(max(vals) if how == "max" else sum(vals) / len(vals), nd)
    return out


def _has(series: list) -> bool:
    return any(v is not None for v in series)


def _local_minute(t: float) -> str:
    return datetime.fromtimestamp(t).isoformat(timespec="minutes")


def _bed_markers(conn, night_date: str, lo: Optional[float] = None,
                 hi: Optional[float] = None) -> list:
    """What the bed did and when (``interventions``): runs of the same action within 10 minutes
    become one marker with a count, so a night of holds does not bury the changes."""
    from sleepctl.learning.night_metrics import finite, to_unix
    try:
        rows = conn.execute("SELECT ts, action, magnitude_f, reason FROM interventions WHERE "
                            "night_date = ? ORDER BY ts, id", (night_date,)).fetchall()
    except Exception:
        return []
    out: list = []
    for ts, action, mag, reason in rows:
        t = to_unix(ts)
        if t is None:
            continue
        a = str(action or "adjust").lower()
        m = finite(mag)
        last = out[-1] if out else None
        if last and last["type"] == a and t - last["_end"] <= 600:
            last["count"] += 1
            last["_end"] = t
            if m:
                last["_mag"] = (last["_mag"] or 0.0) + abs(m)
            continue
        out.append({"t_unix": int(t), "t": _local_minute(t), "kind": "bed", "type": a,
                    "count": 1, "_end": t, "_mag": abs(m) if m else None,
                    "detail": (str(reason)[:160] if reason else None)})
    out += _hold_markers(conn, lo, hi)
    for mk in out:
        if mk.get("label"):
            continue
        word = _BED_WORDS.get(mk["type"], mk["type"].replace("_", " ").capitalize())
        mag = mk.pop("_mag")
        mk.pop("_end")
        label = word
        if mag and mk["type"] not in ("hold",):
            label += f" {mag:.1f}°F"
        if mk["count"] > 1:
            label += f" (x{mk['count']})"
        mk["label"] = label
        mk["magnitude_f"] = round(mag, 1) if mag else None
    return out


def _hold_markers(conn, lo: Optional[float], hi: Optional[float]) -> list:
    """The steady hold's corrections (``events`` code ``steady_hold_correction``,
    docs/THERMAL_STRATEGY.md): your chosen level nudged to keep the surface where you set it.
    Runs in the same direction within 10 minutes become one marker."""
    import json
    from sleepctl.learning.night_metrics import finite, to_unix
    if lo is None or hi is None:
        return []
    try:
        rows = conn.execute("SELECT ts, data FROM events WHERE code = 'steady_hold_correction' "
                            "AND ts >= ? AND ts <= ? ORDER BY ts",
                            (datetime.fromtimestamp(lo).isoformat(),
                             datetime.fromtimestamp(hi).isoformat())).fetchall()
    except Exception:
        return []
    out: list = []
    for ts, data in rows:
        t = to_unix(ts)
        try:
            d = json.loads(data) if data else {}
        except Exception:
            d = {}
        d = d if isinstance(d, dict) else {}
        delta = finite(d.get("level_delta"))
        if t is None or not delta:
            continue
        typ = "hold_warmer" if delta > 0 else "hold_cooler"
        last = out[-1] if out else None
        if last and last["type"] == typ and t - last["_end"] <= 600:
            last["count"] += 1
            last["_end"] = t
            continue
        ref, meas = finite(d.get("reference_f")), finite(d.get("measured_f"))
        out.append({"t_unix": int(t), "t": _local_minute(t), "kind": "bed", "type": typ,
                    "count": 1, "_end": t, "magnitude_f": None,
                    "detail": (f"surface {meas:.1f}\u00b0F against your {ref:.1f}\u00b0F"
                               if ref is not None and meas is not None else None)})
    for mk in out:
        mk.pop("_end")
        mk["label"] = ("Held steady: a touch " + ("warmer" if mk["type"] == "hold_warmer"
                                                  else "cooler")
                       + (f" (x{mk['count']})" if mk["count"] > 1 else ""))
    return out


def _logged_markers(conn, lo: float, hi: float) -> list:
    """What you logged around the night: meals (``events``), caffeine and drinks (Apple
    Health), lights (any ``events`` row whose code names a light), and the sounds the
    nightstand phone heard (one marker per kind per 5 minutes)."""
    import json
    from sleepctl.learning.night_metrics import finite, to_unix
    out: list = []

    def add(t: float, typ: str, label: str, detail: Optional[str] = None, value=None):
        out.append({"t_unix": int(t), "t": _local_minute(t), "kind": "event", "type": typ,
                    "label": label, "detail": detail, "value": value})

    # meals and lights from the event log (naive local stamps, like the rest of that table)
    try:
        a = datetime.fromtimestamp(lo - max(EVENT_LOOKBACK_S.values())).isoformat()
        b = datetime.fromtimestamp(hi).isoformat()
        rows = conn.execute("SELECT ts, code, message, data FROM events WHERE ts >= ? AND "
                            "ts <= ? AND (code = 'meal' OR code LIKE '%light%') ORDER BY ts",
                            (a, b)).fetchall()
    except Exception:
        rows = []
    for ts, code, message, data in rows:
        t = to_unix(ts)
        if t is None:
            continue
        if code == "meal":
            if t < lo - EVENT_LOOKBACK_S["meal"]:
                continue
            try:
                kind = (json.loads(data) if data else {}).get("kind") or "meal"
            except Exception:
                kind = "meal"
            late = lo - t <= LATE_MEAL_S
            word = "Snack" if kind == "snack" else "Meal"
            add(t, "meal", ("Late " + word.lower()) if late else word,
                f"{(lo - t) / 3600:.1f} h before bed" if t < lo else "during the night")
        elif t >= lo - EVENT_LOOKBACK_S["lights"]:
            add(t, "lights", "Lights", str(message or code)[:120])

    # caffeine and drinks (Apple Health; stamps carry the phone's own offset)
    for metric, typ, unit in (("dietary_caffeine", "caffeine", "mg"),
                              ("alcoholic_beverages", "alcohol", "drinks")):
        d_lo = (datetime.fromtimestamp(lo) - timedelta(days=1)).date().isoformat()
        d_hi = (datetime.fromtimestamp(hi) + timedelta(days=1)).date().isoformat()
        try:
            rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? AND "
                                "substr(ts, 1, 10) >= ? AND substr(ts, 1, 10) <= ?",
                                (metric, d_lo, d_hi)).fetchall()
        except Exception:
            rows = []
        for ts, v in rows:
            t, f = to_unix(ts), finite(v)
            if t is None or f is None or f <= 0 or not (lo - EVENT_LOOKBACK_S[typ] <= t <= hi):
                continue
            if typ == "caffeine":
                add(t, typ, f"Caffeine {f:.0f} mg", None, round(f, 1))
            else:
                add(t, typ, "1 drink" if abs(f - 1) < 0.05 else f"{f:g} drinks", None,
                    round(f, 2))

    # sounds the nightstand phone heard
    try:
        from sleepctl.learning import night_events
        seen: set = set()
        for t, kind, _ in night_events.events_between(conn, lo, hi):
            key = (kind, int(t // 300))
            if key in seen or len(seen) >= 60:
                continue
            seen.add(key)
            add(t, "sound", _SOUND_WORDS.get(kind, str(kind).replace("_", " ").capitalize()),
                "heard by the nightstand phone")
    except Exception:
        pass
    return out


def night_timeline(repo, night_date: Optional[str] = None) -> dict:
    """One night on one 1-minute grid (docs/DATA_CENTER.md section 7). Never raises: a series
    nothing measured is absent, a night without a timeline has ``n`` 0."""
    from sleepctl.learning import night_detail
    from sleepctl.learning.night_metrics import eight_by_night, eight_series, finite
    conn = repo.conn
    nd = night_date or night_detail.latest_night(conn)
    out: dict = {"date": nd, "source": None, "start_unix": None, "end_unix": None,
                 "epoch_s": TIMELINE_EPOCH_S, "n": 0, "in_bed": None, "series": {},
                 "sources": {}, "band_f": None, "markers": []}
    if not nd:
        return out
    detail = _safe(lambda: last_night(repo, nd), {}) or {}
    out["source"] = detail.get("source")
    out["in_bed"] = detail.get("in_bed")
    out["band_f"] = (detail.get("temps") or {}).get("band_f")
    eight = _safe(lambda: eight_by_night(
        conn, (date.fromisoformat(nd) - timedelta(days=1)).isoformat()).get(nd, []), []) or []
    span = _safe(lambda: night_detail._span(conn, nd, eight))
    if span is None:
        return out
    lo, hi = float(span[0]), float(span[1])
    start = int(lo // TIMELINE_EPOCH_S) * TIMELINE_EPOCH_S
    n = min(TIMELINE_MAX_MIN, int((hi - start) // TIMELINE_EPOCH_S) + 1)
    if n <= 0:
        return out
    end = start + n * TIMELINE_EPOCH_S
    out.update(start_unix=start, end_unix=end, n=n)

    raw = lambda col: _safe(lambda: night_detail._raw(conn, nd, col), []) or []      # noqa: E731
    es = lambda key: _safe(lambda: eight_series(eight, key), []) or []               # noqa: E731
    series, sources = out["series"], out["sources"]

    def put(name: str, candidates, how: str = "mean", decimals: int = 1) -> None:
        for src, points in candidates:
            binned = _safe(lambda: _minute_bins(points(), start, n, how, decimals)) or []
            if _has(binned):
                series[name], sources[name] = binned, src
                return

    # stages: the same hypnogram /datacenter/last-night publishes (consensus, ours, Apple, Pod)
    stage: list = [None] * n
    for row in ((detail.get("stages") or {}).get("hypnogram") or []):
        try:
            i = int((float(row[0]) - start) // TIMELINE_EPOCH_S)
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= i < n:
            stage[i] = row[1]
    if _has(stage):
        series["stage"] = stage
        mix = detail.get("stage_source_mix") or {}
        sources["stage"] = max(mix, key=mix.get) if mix else None

    put("hr", (("ours", lambda: [(t, v) for t, v in raw("heart_rate") if 25 <= v <= 220]),
               ("apple", lambda: night_detail._health(conn, "heart_rate", lo, hi)),
               ("eightsleep", lambda: es("heartRate"))))
    put("hrv", (("ours", lambda: [(t, v) for t, v in raw("hrv") if 3 <= v <= 250]),
                ("eightsleep", lambda: es("rmssd") or es("hrv"))))
    put("resp", (("ours", lambda: [(t, v) for t, v in raw("respiratory_rate") if 4 <= v <= 40]),
                 ("eightsleep", lambda: es("respiratoryRate"))))
    put("bed_f", (("ours", lambda: raw("bed_temp_f")),
                  ("eightsleep", lambda: [(t, v * 9 / 5 + 32) for t, v in es("tempBedC")])))
    put("room_f", (("ours", lambda: raw("room_temp_f")),
                   ("eightsleep", lambda: [(t, v * 9 / 5 + 32) for t, v in es("tempRoomC")])))

    def commanded():
        from sleepctl.controller.calibration import level_to_fahrenheit
        return [(t, level_to_fahrenheit(int(v))) for t, v in raw("commanded_level")]
    put("target_f", (("commanded", commanded),))
    put("movement", (("ours", lambda: [(t, v) for t, v in raw("movement") if v >= 0]),
                     ("eightsleep", lambda: es("tnt"))), how="max", decimals=3)

    # markers: awakenings and their cause, what the bed did, what you logged
    markers: list = []
    for w in detail.get("awakenings") or []:
        t = finite(w.get("t_unix"))
        if t is None:
            continue
        mins = finite(w.get("min")) or 0.0
        cause = str(w.get("cause") or "unknown")
        ev = w.get("evidence") or []
        markers.append({"t_unix": int(t), "t": _local_minute(t), "kind": "awakening",
                        "type": cause, "min": mins,
                        "label": f"Awake {mins:g} min" + ("" if cause == "unknown"
                                                          else f" ({cause})"),
                        "detail": "; ".join(str(e) for e in ev)[:240] if isinstance(ev, list)
                        else str(ev)[:240]})
    markers += _safe(lambda: _bed_markers(conn, nd, lo, hi), []) or []
    markers += _safe(lambda: _logged_markers(conn, lo, hi), []) or []
    for m in markers:
        m["before_bed_min"] = round((start - m["t_unix"]) / 60.0) if m["t_unix"] < start else None
    markers.sort(key=lambda m: m["t_unix"])
    out["markers"] = markers
    return out


@router.get("/datacenter/night-timeline")
def night_timeline_get(date: str = "", repo=Depends(_repo), user: str = AuthDep):
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "date must be YYYY-MM-DD")
    from app import stored_reads
    return stored_reads.serve(repo, "timeline", date)


# ------------------------------------------------------------------ the system, in one read
_CHECK_ORDER = {"fail": 0, "warn": 1, "ok": 2, "info": 3}


def system(repo) -> dict:
    """What the app's System screen shows (docs/DATA_CENTER.md section 8), composed from the
    functions behind /diagnostics, /status, /admin/health, /autopilot, /wearable/pipeline,
    /staging/personal, /biomarkers and /alerts. Each part that fails comes back null."""
    from app import bridge
    from app.config import settings
    conn = repo.conn
    rt = _safe(lambda: bridge.read_runtime_state(conn, settings.runtime_stale_seconds), {}) or {}
    extra = rt.get("extra") or {}

    def run_dir():
        from app.main import _run_dir
        return _run_dir()

    def health():
        from app.diagnostics import run_diagnostics
        rep = run_diagnostics(repo, run_dir=run_dir())
        checks = [{k: c.get(k) for k in ("id", "title", "status", "detail", "remedy")}
                  for c in rep.get("checks") or [] if isinstance(c, dict)]
        checks.sort(key=lambda c: _CHECK_ORDER.get(str(c.get("status")), 9))
        counts = {k: sum(1 for c in checks if c.get("status") == k) for k in _CHECK_ORDER}
        return {"verdict": rep.get("verdict"), "headline": rep.get("headline"),
                "primary_remedy": rep.get("primary_remedy"), "counts": counts, "checks": checks,
                "version": rep.get("version"), "generated_at": rep.get("generated_at")}

    status = _safe(lambda: services.build_status(repo), {}) or {}

    def daemon():
        return {"alive": bool(rt.get("daemon_alive")), "stale": bool(rt.get("stale")),
                "live": status.get("live"), "updated": rt.get("updated"),
                "state": status.get("state"), "mode": status.get("mode"),
                "in_session": bool(_safe(lambda: services._in_session(repo), False))}

    def device():
        dev = extra.get("device") if isinstance(extra.get("device"), dict) else {}
        now = status.get("bed_now") or {}
        out = {k: dev.get(k) for k in ("online", "has_water", "priming", "needs_priming",
                                       "sensor_connected", "firmware_version", "simulated")}
        out.update(power_on=status.get("power_on"), away=status.get("away"),
                   error=status.get("device_error"), bed_now_f=now.get("now_f"),
                   heading_f=now.get("heading_f"), room_f=status.get("room_temp_f"),
                   reported=bool(dev))
        hold = status.get("hold") if isinstance(status.get("hold"), dict) else None
        out["hold"] = (None if not hold else {k: hold.get(k) for k in (
            "live", "status", "reference_f", "measured_f", "error_f", "correcting")})
        return out

    def wearable():
        w = services.wearable_pipeline(repo, run_dir=run_dir()) or {}
        return {"verdict": w.get("verdict"), "headline": w.get("headline"),
                "remedy": w.get("remedy"), "battery_pct": (w.get("battery") or {}).get("pct"),
                "watch_live": (status.get("watch_stream") or {}).get("live")}

    def autopilot_part():
        from sleepctl.learning import autopilot
        plan = autopilot._kv_get(conn, autopilot.KV_PLAN, {}) or {}
        fit = _safe(lambda: autopilot.fit(conn), {}) or {}
        return {"enabled": autopilot.enabled(conn), "nights": fit.get("nights") or 0,
                "best": fit.get("best"), "tonight": plan.get("offsets"),
                "why": plan.get("why"), "explore_phase": plan.get("explore_phase")}

    def comfort_band():
        from sleepctl.learning.comfort_in_force import band_in_force
        b = band_in_force(repo)
        return None if not b else {k: b.get(k) for k in (
            "cool_edge_f", "neutral_f", "warm_edge_f", "source", "user_chosen", "recorded",
            "computed_at")}

    def staging_trust():
        from sleepctl.learning.wearable_consensus import staging_trust as trust
        return trust(conn)

    def personal_stager():
        from sleepctl.ml import personal_stager as ps
        s = ps.status(conn)
        return {"enabled": bool(s.get("enabled")), "nights": s.get("nights"),
                "trained_at": s.get("trained_at"), "reason": s.get("reason"),
                "logged_nights": s.get("logged_nights"),
                "min_nights": (s.get("gate") or {}).get("min_nights")}

    def model():
        # the model is refitted over every night ever: stored (app/stored_reads.py)
        from app import stored_reads
        m = stored_reads.serve(repo, "system_model")
        return {k: m.get(k) for k in ("confidence", "clean_nights", "min_nights")}

    def biomarkers():
        from sleepctl.biomarkers import engine
        s = engine.summary(conn)
        ms = s.get("markers") or []
        return {"total": len(ms), "with_value": sum(1 for m in ms if m.get("latest")),
                "with_range": sum(1 for m in ms if m.get("status") not in (None, "insufficient")),
                "outside_range": sum(1 for m in ms if m.get("status") in ("high", "low")),
                "backfill_complete": s.get("backfill_complete"), "last_run": s.get("last_run")}

    def thermal_strategy():
        from sleepctl.learning import thermal_strategy as ts
        snap = ts.snapshot(conn)
        tonight = extra.get("thermal_strategy") if isinstance(extra.get("thermal_strategy"),
                                                              dict) else {}
        loop, hold = snap.get("surface_loop") or {}, snap.get("steady_hold") or {}
        return {"nights_recorded": snap.get("nights_recorded"),
                "wrist_validated": snap.get("wrist_validated"),
                "nights_excluded_from_learning": snap.get("nights_excluded_from_learning"),
                "tonight": ({k: tonight.get(k) for k in ("status", "terms", "extra_f")}
                            if tonight else None),
                "surface_loop": {k: loop.get(k) for k in ("nights_active", "mean_abs_div_f",
                                                          "actuates")},
                "steady_hold": {k: hold.get(k) for k in ("nights", "held_min", "pct_within_05",
                                                         "pct_within_1", "corrections")}}

    def alerts():
        return [{k: a.get(k) for k in ("id", "ts", "type", "severity", "message")}
                for a in services.active_alerts(repo)]

    def nights():
        from sleepctl.learning import night_metrics
        t = night_metrics.table(conn, days=30)
        return {"last_30_days": sum(1 for x in t.values() if x.get("sleep_min") is not None),
                "with_stages": sum(1 for x in t.values() if x.get("deep_min") is not None)}

    return {"generated": datetime.now().isoformat(timespec="seconds"),
            "health": _safe(health), "daemon": _safe(daemon), "device": _safe(device),
            "wearable": _safe(wearable),
            "learning": {"autopilot": _safe(autopilot_part), "comfort_band": _safe(comfort_band),
                         "staging_trust": _safe(staging_trust),
                         "personal_stager": _safe(personal_stager), "model": _safe(model),
                         "biomarkers": _safe(biomarkers),
                         "thermal_strategy": _safe(thermal_strategy)},
            "alerts": _safe(alerts, []), "nights": _safe(nights)}


@router.get("/datacenter/system")
def system_get(repo=Depends(_repo), user: str = AuthDep):
    return system(repo)


# ------------------------------------------------------------------ the Eight Sleep backfill
def _diag_ok(request: Request, token: str) -> bool:
    from app.main import _diag_token_ok
    return _diag_token_ok(request, token)


@router.post("/diag/action/eight-backfill")
def eight_backfill_request(request: Request, token: str = "", restart: bool = False,
                           repo=Depends(_repo)):
    """Ask the daemon to run the Eight Sleep history backfill now (outside the daytime quiet
    hours, for 12 h; never during a sleep session). Read-only towards Eight Sleep: the daemon
    only GETs history. Returns the job's progress (counts and dates)."""
    if not _diag_ok(request, token):
        raise HTTPException(404, "not found")
    from sleepctl.learning import eight_backfill
    st = eight_backfill.request(repo.conn, restart=restart)
    try:
        repo.log_event("remote_action", "info", "eight_backfill_request",
                       "Eight Sleep history backfill requested" + (" (restart)" if restart else ""),
                       {"restart": bool(restart)})
    except Exception:
        pass
    in_session = _safe(lambda: services._in_session(repo), False)
    return {"ok": True, "queued": True, "session_running": bool(in_session),
            "note": ("waits for the session to end" if in_session else
                     "the daemon starts within a few minutes"), "status": st}


@router.get("/diag/eight-backfill")
def eight_backfill_status(request: Request, token: str = "", repo=Depends(_repo)):
    if not _diag_ok(request, token):
        raise HTTPException(404, "not found")
    from sleepctl.learning import eight_backfill
    return eight_backfill.status(repo.conn)


__all__ = ["router", "last_night", "today", "night_timeline", "system", "summary"]
