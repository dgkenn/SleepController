"""Daytime coaching endpoints and pushes (docs/WELLNESS.md, "The day"):

* ``GET  /day/nap-coach``        -- should you nap now? (sleep debt, before 15:00)
* ``POST /day/nap-coach/arm``    -- one tap: a 20-min nap on the bed (the existing nap session)
* ``GET  /day/shower``           -- tonight's warm-shower window (1-2 h before bed)
* ``GET  /day/air``              -- the work room's air (HomeKit via ``POST /room/climate``
                                    with ``room``); ``?claim=true`` takes the rate-limited
                                    "open a window" prompt
* ``GET  /reports/monthly``      -- 30-day trends and one focus with its experiment
* ``GET/PUT /day/nudges/config`` -- the pushes below on/off

Pushes (``send_day_nudges``, from the API's minute loop next to ``services.wellness_nudges``),
each at most once in its window and never during a sleep session: the nap suggestion
(12:00-14:30), the shower window, the monthly report on the 1st, and -- on an evening a drink
is logged (17:00-23:00) -- what that many drinks usually costs YOUR night
(``sleepctl.learning.alcohol_impact``; silent until it has enough nights to say so).

The logic lives in ``sleepctl.learning`` (nap_coach, shower_timing, work_air, monthly_report);
this module only gathers the inputs. Arming a nap enqueues the SAME ``start_nap`` command as
``POST /tonight/nap``: no new steering.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from app import bridge, services
from app.db import get_repo
from app.request_safety import StrictJSONRoute, StrictModel as BaseModel
from app.security import AuthDep

router = APIRouter(route_class=StrictJSONRoute)

CONFIG_KV = "day_nudges_config"
SENT_KV = "day_nudges_sent"
KINDS = ("nap", "shower", "monthly", "alcohol", "recap")
RECAP_BEFORE_BED_MIN = (120, 210)     # before the evening check-in (2 h) and the wind-down
NAP_NUDGE_HOURS = ((12, 0), (14, 30))
MONTHLY_NUDGE_HOURS = (9, 20)
WORK_ROOM = "work"


def repo_dep():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


# ------------------------------------------------------------------ inputs
def _audit(repo) -> dict:
    """``GET /sleep/audit`` (debt, tonight's bedtime), computed the same way the card does."""
    try:
        from app.main import sleep_audit
        return sleep_audit(repo=repo, user="") or {}
    except Exception:
        return {}


def _last_night_h(conn, today: date) -> Optional[float]:
    try:
        r = conn.execute("SELECT date, total_sleep_min FROM night_reference WHERE "
                         "total_sleep_min IS NOT NULL ORDER BY date DESC LIMIT 1").fetchone()
    except Exception:
        return None
    if not r:
        return None
    try:
        if (today - date.fromisoformat(str(r[0])[:10])).days > 1:
            return None          # not last night
    except ValueError:
        return None
    return float(r[1]) / 60.0


def _vibration_ok(conn) -> bool:
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key='alarm_write_denied'"
                           ).fetchone()
        return not bool(row and row[0] and json.loads(row[0]).get("denied"))
    except Exception:
        return True


def _sent(repo) -> dict:
    return services._kv_json(repo, SENT_KV, {}) or {}


def _active_experiment(repo) -> Optional[str]:
    try:
        from sleepctl.experiments import list_experiments
        ex = list_experiments(repo, status="active")
        if ex:
            return ex[0].get("name") or "your experiment"
    except Exception:
        pass
    return None


# ------------------------------------------------------------------ builders
def nap_coach(repo, now: Optional[datetime] = None, audit: Optional[dict] = None) -> dict:
    from sleepctl.learning import nap_coach as nc
    now = now or datetime.now()
    audit = _audit(repo) if audit is None else audit
    return nc.suggest(audit.get("debt_h"), now,
                      last_sleep_h=_last_night_h(repo.conn, now.date()),
                      session_running=services._in_session(repo),
                      napped_today=_sent(repo).get("nap_armed") == now.date().isoformat(),
                      vibration_ok=_vibration_ok(repo.conn))


def shower(repo, now: Optional[datetime] = None, audit: Optional[dict] = None) -> dict:
    from sleepctl.learning import shower_timing
    now = now or datetime.now()
    audit = _audit(repo) if audit is None else audit
    return shower_timing.plan((audit.get("tonight") or {}).get("in_bed_by"), now)


def day_air(repo, now: Optional[datetime] = None, claim: bool = False,
            room: Optional[str] = None) -> dict:
    from sleepctl.learning import work_air
    now = now or datetime.now()
    reading = work_air.latest(repo.conn, room=room)
    out = {"latest": reading, **work_air.assess(reading)}
    prompt = work_air.prompt_due(repo.conn, reading, now,
                                 session_running=services._in_session(repo))
    if prompt and claim:
        work_air.claim(repo.conn, prompt, now, room=(reading or {}).get("room"))
    out["prompt"] = prompt
    return out


def monthly(repo, today: Optional[date] = None) -> dict:
    from sleepctl.learning import monthly_report
    return monthly_report.build(repo.conn, today or datetime.now().date(),
                                active_experiment=_active_experiment(repo))


# ------------------------------------------------------------------ pushes
def config(repo) -> dict:
    cfg = services._kv_json(repo, CONFIG_KV, {}) or {}
    return {k: bool(cfg.get(k, True)) for k in KINDS}


def config_update(repo, changes: dict) -> dict:
    cfg = config(repo)
    for k in KINDS:
        if changes.get(k) is not None:
            cfg[k] = bool(changes[k])
    services._kv_put(repo, CONFIG_KV, cfg)
    return cfg


def _alcohol_nudge(repo, now: datetime, sent: dict) -> Optional[dict]:
    """The evening drink nudge, at most one an evening: a drink stamped this evening (Apple
    Health ``alcoholic_beverages``, whichever upload brought it), 17:00-23:00 local, and the
    personal estimate for that many drinks -- or nothing when the estimate has too few nights
    (``alcohol_impact.drink_estimate``'s own minimum). A dose with no answer is remembered
    (``alcohol_asked``) so the fit is not rerun every minute. Never raises."""
    try:
        from sleepctl.learning import alcohol_impact as ai
        today = now.date().isoformat()
        asked = str(sent.get("alcohol_asked") or "")
        n = ai.evening_nudge(repo.conn, now,
                             asked=asked.split(":", 1)[1] if asked.startswith(today + ":") else None)
        if not n:
            return None
        if not n.get("body"):
            sent = dict(_sent(repo))
            sent["alcohol_asked"] = f"{today}:{n['bucket']}"
            services._kv_put(repo, SENT_KV, sent)
            return None
        # The evidence gate (sleepctl.insight.evidence): the drink nudge goes out with a
        # confirmed personal effect, or as a rate-limited gentle default while the drivers
        # analysis cannot judge alcohol yet; never when your data says it makes no difference.
        g = services.nudge_gate(repo, "alcohol", now)
        if not g["allowed"]:
            sent = dict(_sent(repo))           # remembered, so the fit is not rerun every minute
            sent["alcohol_asked"] = f"{today}:{n['bucket']}"
            services._kv_put(repo, SENT_KV, sent)
            return None
        return {"kind": "alcohol", "key": today, "title": n["title"], "body": n["body"],
                "why": g["why"], "gentle": g["gentle"]}
    except Exception:
        return None


def _recap_nudge(repo, now: datetime, audit: dict) -> Optional[dict]:
    """What today means for tonight, about 3 h before bed. Only when there is something to act
    on: an ordinary day sends nothing. Never raises."""
    try:
        from app import day_features
        from sleepctl.learning.day_plan import evening_min
        bed = evening_min((audit.get("tonight") or {}).get("in_bed_by"))
        if bed is None:
            return None
        at = now.hour * 60 + now.minute + (1440 if now.hour < 12 else 0)
        if not RECAP_BEFORE_BED_MIN[0] <= bed - at <= RECAP_BEFORE_BED_MIN[1]:
            return None
        ill = (day_features.illness_view(repo, audit, now) or {}).get("level")
        r = day_features.recap(repo, audit, now, illness_level=ill)
        if r["quiet"]:
            return None
        return {"kind": "recap", "title": "Tonight", "body": r["text"],
                "why": "From what you logged and did today."}
    except Exception:
        return None


def due_day_nudges(repo, now: Optional[datetime] = None) -> list:
    """``[{"kind", "key", "title", "body"}]`` due now (local naive ``now``), not yet sent."""
    now = now or datetime.now()
    cfg = config(repo)
    if services._in_session(repo):
        return []
    sent = _sent(repo)
    today = now.date().isoformat()
    out = []
    audit = None
    if (cfg["nap"] and sent.get("nap") != today
            and NAP_NUDGE_HOURS[0] <= (now.hour, now.minute) < NAP_NUDGE_HOURS[1]):
        audit = _audit(repo)
        n = nap_coach(repo, now, audit)
        if n.get("suggest"):
            out.append({"kind": "nap", "key": today, "title": "A 20-minute nap?",
                        "body": (n.get("reason") or "") + " Tap to arm a nap on the bed: it wakes "
                                "you before deep sleep. Best before 15:00.",
                        "why": n.get("reason") or "Your sleep debt is high."})
    evening = (now - timedelta(hours=6)).date().isoformat()   # 00:30 still belongs to tonight
    if cfg["shower"] and sent.get("shower") != evening and (now.hour >= 16 or now.hour < 3):
        from sleepctl.learning import shower_timing
        audit = _audit(repo) if audit is None else audit
        p = shower(repo, now, audit)
        if shower_timing.nudge_due(p, now):
            out.append({"kind": "shower", "key": evening, "title": "Warm shower time",
                        "body": f"A warm shower or bath now (104-108 °F, 10+ min) helps you fall "
                                f"asleep faster; you're in bed by {p.get('in_bed_by')}.",
                        "why": "Timed 1-2 hours before tonight's bedtime (a schedule reminder)."})
    if cfg["recap"] and sent.get("recap") != evening and (now.hour >= 17 or now.hour < 3):
        audit = _audit(repo) if audit is None else audit
        n = _recap_nudge(repo, now, audit)
        if n:
            out.append({**n, "key": evening})
    if cfg["alcohol"] and sent.get("alcohol") != today:
        n = _alcohol_nudge(repo, now, sent)
        if n:
            out.append(n)
    month = now.strftime("%Y-%m")
    if (cfg["monthly"] and now.day == 1 and sent.get("monthly") != month
            and MONTHLY_NUDGE_HOURS[0] <= now.hour < MONTHLY_NUDGE_HOURS[1]):
        rep = monthly(repo, now.date())
        if rep.get("nights", 0) >= 7 or rep.get("metrics"):
            focus = (rep.get("focus") or {}).get("title")
            out.append({"kind": "monthly", "key": month, "title": "Your month in health",
                        "body": (rep.get("headline") or "")
                        + (f" Next month's focus: {focus}." if focus else ""),
                        "why": "The last 30 days against the 30 before."})
    return out


def send_day_nudges(repo, now: Optional[datetime] = None) -> list:
    due = due_day_nudges(repo, now)
    if not due:
        return []
    sent = _sent(repo)          # read after: the drink nudge may have noted a dose it asked
    for n in due:
        try:
            services._phone_push(repo, n["title"], n["body"][:400],
                                 tag=f"sleepctl-day-{n['kind']}", level="active")
        except Exception:
            pass
        services.nudge_sent(repo, n, now)
        sent[n["kind"]] = n["key"]
        try:
            repo.log_event("wellness", "info", f"day_nudge_{n['kind']}", n["body"][:200], {})
        except Exception:
            pass
    services._kv_put(repo, SENT_KV, sent)
    return due


# ------------------------------------------------------------------ routes
@router.get("/day/nap-coach")
def nap_coach_get(repo=Depends(repo_dep), user: str = AuthDep):
    from app import stored_reads
    return stored_reads.serve(repo, "nap_coach")


class NapArmBody(BaseModel):
    duration_min: int = Field(default=20, ge=15, le=25)
    override: bool = False      # nap after 15:00 anyway


@router.post("/day/nap-coach/arm")
def nap_coach_arm(body: NapArmBody | None = None, repo=Depends(repo_dep), user: str = AuthDep):
    """One tap: the same nap as ``POST /tonight/nap`` with 20 minutes (a power nap: the bed's
    nap program, the Pod's vibration at the deadline). Refused after 15:00 without override."""
    from sleepctl.learning import nap_coach as nc
    body = body or NapArmBody()
    now = datetime.now()
    err = nc.check_arm(now, body.duration_min, override=body.override,
                       session_running=services._in_session(repo))
    if err:
        raise HTTPException(status_code=409, detail=err)
    cid = bridge.enqueue_command(repo.conn, "start_nap",
                                 {"duration_min": int(body.duration_min), "wake_time": None})
    sent = _sent(repo)
    sent["nap_armed"] = now.date().isoformat()
    services._kv_put(repo, SENT_KV, sent)
    try:
        repo.log_event("wellness", "info", "nap_coach_armed",
                       f"coach nap {body.duration_min} min" + (" (override)" if body.override
                                                               else ""),
                       {"duration_min": body.duration_min, "override": body.override})
    except Exception:
        pass
    return {"queued": "start_nap", "command_id": cid, "duration_min": body.duration_min,
            "wake": nap_coach(repo, now).get("wake")}


@router.get("/day/shower")
def shower_get(repo=Depends(repo_dep), user: str = AuthDep):
    from app import stored_reads
    return stored_reads.serve(repo, "shower")


@router.get("/day/air")
def day_air_get(claim: bool = False, room: Optional[str] = None, repo=Depends(repo_dep),
                user: str = AuthDep):
    return day_air(repo, claim=claim, room=room)


@router.get("/reports/monthly")
def monthly_get(repo=Depends(repo_dep), user: str = AuthDep):
    from app import stored_reads
    return stored_reads.serve(repo, "monthly")


class DayNudgesBody(BaseModel):
    nap: bool | None = None
    shower: bool | None = None
    monthly: bool | None = None
    alcohol: bool | None = None
    recap: bool | None = None


@router.get("/day/nudges/config")
def day_nudges_get(repo=Depends(repo_dep), user: str = AuthDep):
    return config(repo)


@router.put("/day/nudges/config")
def day_nudges_put(body: DayNudgesBody, repo=Depends(repo_dep), user: str = AuthDep):
    return config_update(repo, body.model_dump(exclude_none=True))


def record_room_air(repo, room: str, temp_f, humidity, co2_ppm, source: str) -> dict:
    """``POST /room/climate`` for a room that is not the bedroom: stored apart (it must never
    become the bed's room reading) and answered with the assessment and, when due, the
    rate-limited "open a window" prompt, already counted (the phone shows it)."""
    from sleepctl.learning import work_air
    work_air.record(repo.conn, room, temp_f, humidity, co2_ppm=co2_ppm, source=source)
    out = day_air(repo, claim=True, room=str(room).strip()[:40])
    return {"ok": True, "room": str(room).strip()[:40], **out}


__all__ = ["router", "send_day_nudges", "due_day_nudges", "record_room_air"]
