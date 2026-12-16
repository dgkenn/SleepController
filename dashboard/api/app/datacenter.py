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

and the Eight Sleep history backfill's operator controls (``DIAG_TOKEN``-gated like /diag):

* ``POST /diag/action/eight-backfill``   ask the daemon to run it now (``?restart=true`` walks
                                         the history again; idempotent)
* ``GET  /diag/eight-backfill``          its progress (counts and dates only)

Every field is optional / nullable; a part that fails comes back null rather than failing the
call. Read-only (the backfill request only sets a flag the daemon reads). Login-gated like the
rest of the app; nothing here goes into the public health snapshot except counts.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app import services
from app.db import get_repo
from app.request_safety import SafeJSONResponse, StrictJSONRoute
from app.security import AuthDep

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
    return last_night(repo, date or None)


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
        return movement_api.day_movement(repo=repo, user="")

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
    return today(repo)


# ------------------------------------------------------------------ trends / drivers / records
@router.get("/datacenter/trends")
def trends_get(days: int = 30, repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.learning import trends
    if days not in trends.WINDOWS:
        raise HTTPException(400, "days must be 7, 30, 90 or 365")
    return app_trends(trends.build(repo.conn, days=days))


@router.get("/datacenter/drivers")
def drivers_get(repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.learning import drivers
    return app_drivers(drivers.analyse(repo.conn))


@router.get("/datacenter/records")
def records_get(repo=Depends(_repo), user: str = AuthDep):
    from sleepctl.learning import drivers, records
    findings = _safe(lambda: drivers.analyse(repo.conn).get("findings"), [])

    def monthly():
        from app import day_coach
        return day_coach.monthly(repo)
    return app_records(records.build(repo.conn, findings=findings, monthly=_safe(monthly)))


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
                label, unit, _ = trends._meta(k)
            except Exception:
                label, unit = k, ""
            lst.append({"key": k, "name": label, "unit": unit, "median": (b or {}).get("median"),
                        "low": (b or {}).get("low"), "high": (b or {}).get("high"),
                        "n": (b or {}).get("n")})

    def days(rows):
        return [{"date": r.get("date"), "why": ", ".join(r.get("reasons") or []) or None,
                 "score": r.get("score"), "sleep_min": r.get("sleep_min")} for r in rows or []]
    streaks = out.get("streaks") or {}
    st = [dict(v, key=k) for k, v in streaks.items()] if isinstance(streaks, dict) else streaks
    return dict(out, baselines=lst, baselines_by_key=base, best=days(out.get("best_nights")),
                worst=days(out.get("worst_nights")), streaks=st, streaks_by_key=streaks)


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


__all__ = ["router", "last_night", "today"]
