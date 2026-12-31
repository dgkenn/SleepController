"""sleepctl dashboard API — FastAPI app wiring all routes + SSE.

The API reuses the sleepctl engine for reads and the control bridge for writes (it never
calls the device directly). Single module for v1 clarity.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import Field, field_validator

from app import bridge, phone_alarm, services
from sleepctl.controller import warm_limit
from app.config import settings
# Every body model below rejects NaN/Infinity (StrictModel); every JSON body is parsed strictly
# and every response sends a stored NaN as null (see app/request_safety.py).
from app.request_safety import (
    OriginGuard,
    SafeJSONResponse as JSONResponse,
    StrictJSONRoute,
    StrictModel as BaseModel,
    cors_origin_list,
    finite_or_none,
    validation_error_handler,
)
from app.db import get_repo
from app.security import (
    AuthDep,
    authenticate,
    create_token,
    decode_token,
    ensure_bootstrap_user,
    _token_from_request,
)

app = FastAPI(title="sleepctl dashboard", version="1.0.0", default_response_class=JSONResponse)
app.router.route_class = StrictJSONRoute     # must precede every route declaration below
app.add_exception_handler(RequestValidationError, validation_error_handler)
# Cross-origin access: none unless CORS_ORIGINS lists explicit origins ("*" grants nothing --
# with the login waived it let any website drive the bed). The web UI is same-origin through
# the Next proxy and needs no CORS. OriginGuard refuses writes sent from another website.
_CORS_ORIGINS = cors_origin_list(settings.cors_origins)
app.add_middleware(
    CORSMiddleware, allow_origins=_CORS_ORIGINS, allow_credentials=bool(_CORS_ORIGINS),
    allow_methods=["*"], allow_headers=["*"],
)
app.add_middleware(OriginGuard, allowed_origins=_CORS_ORIGINS)
# one GET computes at a time (app/read_queue.py: a dozen reads at once took 13 s, not 1.8 s)
from app.read_queue import OneReadAtATime  # noqa: E402
app.add_middleware(OneReadAtATime)


@app.on_event("startup")
def _startup() -> None:
    from app.db import init_schema
    init_schema()  # run the engine + dashboard DDL/migrations ONCE, not on every request/tick
    ensure_bootstrap_user()
    # Long analyses run in a child process, not under this one's interpreter lock.
    from app import read_worker
    from sleepctl.learning import drivers
    drivers.OFFLOAD = read_worker.offload_drivers if read_worker.enabled() else None
    # Optional: connect the work-shift calendar from CALENDAR_ICS_URL (deploy/.env) without the UI.
    try:
        repo = get_repo()
        try:
            if services.seed_calendar_from_env(repo):
                print("calendar: seeded ICS feed from CALENDAR_ICS_URL", flush=True)
        finally:
            repo.close()
    except Exception as exc:
        print(f"calendar env-seed skipped: {exc}", flush=True)
    _start_health_watchdog()
    # Wearable rows the old prune deleted and the box archived: merge them back once, off the
    # startup path (an archive of ~200k rows takes a few seconds).
    def _restore_archives():
        try:
            from app import bridge as _b
            r = get_repo()
            try:
                res = _b.restore_archived_sensor_samples(
                    r.conn, os.path.join(_b.run_dir(), "archive"))
                if res.get("restored") or res.get("errors"):
                    print(f"sensor archive restore: {res}", flush=True)
            finally:
                r.close()
        except Exception as exc:
            print(f"sensor archive restore skipped: {exc}", flush=True)
    import threading as _th
    _th.Thread(target=_restore_archives, name="archive-restore", daemon=True).start()

    # The big tables' read indexes (app/db.py READ_INDEXES): the first build takes seconds on a
    # box with months of Apple Health data, so off the startup path, like the restore above.
    def _read_indexes():
        try:
            from app import slow_reads
            from app.db import ensure_read_indexes

            def say(m):
                print(m, flush=True)
                slow_reads.note(m)
            built = ensure_read_indexes(log=say)
            if not built:
                slow_reads.note("read indexes already there")
        except Exception as exc:
            print(f"read indexes skipped: {exc}", flush=True)
            try:
                from app import slow_reads
                slow_reads.note(f"read indexes skipped: {type(exc).__name__}")
            except Exception:
                pass
    _th.Thread(target=_read_indexes, name="read-indexes", daemon=True).start()
    # The HDS watch app's own port (3476), so "192.168.1.163" alone works in the watch app too.
    try:
        from app import hds_port
        _hds_repo = get_repo()          # one connection for the listener, not one per reading
        import os as _os
        _run = _os.path.join(_os.path.dirname(_os.path.abspath(settings.db_path)), ".run")
        if _os.path.isdir(_run):
            hds_port.seen_file = _os.path.join(_run, "hds_seen.json")
        hds_port.start(lambda data: hds_reading(_hds_repo, data))
    except Exception as exc:
        print(f"HDS port skipped: {exc}", flush=True)
    # Remote command channel (whitelisted commands from the repo's `control` branch).
    try:
        from app import control_channel
        _ctl_repo = get_repo()
        control_channel.start(lambda: _ctl_repo.conn)
    except Exception as exc:
        print(f"control channel skipped: {exc}", flush=True)


def repo_dep():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


def _secret_eq(presented: str, expected: str) -> bool:
    """Constant-time secret compare that never raises. ``secrets.compare_digest`` on two *str*
    raises TypeError when either holds a non-ASCII character, so ``?token=%C3%A9`` used to
    500 every gated endpoint instead of 404/401. Comparing the UTF-8 bytes has no such limit."""
    return secrets.compare_digest((presented or "").encode("utf-8"),
                                  (expected or "").encode("utf-8"))


def _tail(path: str, n: int) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return "".join(fh.readlines()[-n:]).rstrip() or "(empty)"
    except FileNotFoundError:
        return "(file not found)"
    except Exception as exc:  # never let diag crash
        return f"(could not read: {exc})"


def _run_dir() -> str:
    """Locate the .run log directory (next to the SQLite DB / repo root)."""
    db = os.environ.get("SLEEPCTL_DB", "")
    root = os.path.dirname(db) if db else os.getcwd()
    return os.path.join(root, ".run")


@app.get("/diag")
def diag(token: str = "", format: str = "", repo=Depends(repo_dep)):
    """Read-only remote diagnostics: a structured DIAGNOSIS (what's wrong + the fix) followed
    by device/live status + the daemon log tails, as plain text — or the full structured dict
    as JSON with ``?format=json`` (lossless; the plaintext is derived from the same dict, so
    reach for JSON when you need to parse/grep it precisely instead of the summarized text).

    Gated by a secret ``DIAG_TOKEN`` (env). Returns 404 when the token is missing/wrong or the
    feature is disabled, so it's invisible to scanners. Contains NO credentials — only status +
    logs — but it IS reachable over the public Funnel URL, so keep the token strong. This exists so
    the maintainer can read the daemon state remotely without shelling into the host."""
    expected = os.environ.get("DIAG_TOKEN")
    if not expected or not token or not _secret_eq(token, expected):
        raise HTTPException(404, "not found")

    from app.diagnostics import render_diagnosis_text, run_diagnostics
    run = _run_dir()
    report = run_diagnostics(repo, run_dir=run)

    if format == "json":
        return JSONResponse(report)

    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    extra = rt.get("extra") or {}
    device = extra.get("device") or {}
    status_lines = [
        "=== STATUS ===",
        f"updated={rt.get('updated')}  stale={rt.get('stale')}  daemon_alive={rt.get('daemon_alive')}",
        f"live={extra.get('live')}  dry_run={extra.get('dry_run')}  mode={rt.get('mode')}  "
        f"state={rt.get('state')}",
        f"power_on={extra.get('power_on')}  away={extra.get('away')}  bed_presence={extra.get('bed_presence')}",
        f"target_temp_f={rt.get('target_temp_f')}  bed_temp_f={rt.get('bed_temp_f')}  "
        f"room_temp_f={rt.get('room_temp_f')}  stage={rt.get('stage')}",
        f"target_level={rt.get('target_level')}  device_level={extra.get('device_level')}  "
        f"device_target_level={extra.get('device_target_level')}",
        f"device={json.dumps(device)}",
        f"thermal_health={json.dumps(extra.get('thermal_health'))}",
        f"device_error={extra.get('device_error')}",
    ]

    # WATER-LOOP / CAPACITY -- surfaces the richer per-side pyEight fields (device_status()'s
    # last_prime/last_low_water/device_level/device_target_level/now_heating/now_cooling/
    # external_schedule, see eightsleep_cloud.py) plus the three health checks built on them
    # (thermal_capacity, external_conflict, frozen_telemetry -- see app/diagnostics.py /
    # sleepctl.diagnostics_thermal) so a stuck prime, an air-bound loop, a low reservoir, an
    # Eight Sleep app schedule conflict, or frozen telemetry are all visible at a glance
    # instead of requiring a manual debugging session to discover.
    checks_by_id = {c.get("id"): c for c in (report.get("checks") or [])}
    water_loop_lines = [
        "=== WATER-LOOP / CAPACITY ===",
        f"last_prime={device.get('last_prime')}  last_low_water={device.get('last_low_water')}",
        f"now_heating={device.get('now_heating')}  now_cooling={device.get('now_cooling')}",
        f"external_schedule={json.dumps(device.get('external_schedule'))}",
    ]
    for check_id in ("thermal_capacity", "external_conflict", "frozen_telemetry"):
        c = checks_by_id.get(check_id)
        if c is None:
            continue
        line = f"[{str(c.get('status')).upper():<4}] {check_id}: {c.get('detail')}"
        if c.get("remedy"):
            line += f"  (fix: {c['remedy']})"
        water_loop_lines.append(line)

    out = render_diagnosis_text(report)
    out += "\n\n" + "\n".join(status_lines)
    out += "\n\n" + "\n".join(water_loop_lines)
    out += "\n\n=== daemon-crash.log (last 40) ===\n" + _tail(os.path.join(run, "daemon-crash.log"), 40)
    out += "\n\n=== daemon.log (last 60) ===\n" + _tail(os.path.join(run, "daemon.log"), 60)
    out += "\n\n=== daemon.err (last 40) ===\n" + _tail(os.path.join(run, "daemon.err"), 40)
    out += "\n\n=== watchdog.log (last 20) ===\n" + _tail(os.path.join(run, "watchdog.log"), 20)
    return PlainTextResponse(out)


# ------------------------------------------------------------------ models
class LoginBody(BaseModel):
    username: str
    password: str
    remember: bool = True   # "keep me logged in" — persistent, sliding session


class TempBody(BaseModel):
    # The Pod's range; the daemon clamps to the same 55-110F, so anything outside is a mistake.
    target_f: float = Field(ge=55, le=110, allow_inf_nan=False)
    # "web" = the web dashboard, the only source that keeps the accidental-tap guard (a phone
    # with the dashboard open sent phantom taps, 2026-12-05). The app and Watch are exact.
    source: str | None = Field(default=None, max_length=12)


class NudgeBody(BaseModel):
    # +/- adjustment for quick realtime control: up to the whole dial in one batched request
    delta_f: float = Field(ge=-60.0, le=60.0, allow_inf_nan=False)
    source: str | None = Field(default=None, max_length=12)     # see TempBody.source
    # the water °F the app's dial started from (where the bed is heading): the daemon counts the
    # change from there, so the result is what the person saw plus their taps
    from_f: float | None = Field(default=None, ge=55.0, le=111.0, allow_inf_nan=False)


class ModeBody(BaseModel):
    mode: str  # auto | manual | view


_WAKE_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$")


class WakeBody(BaseModel):
    """A wake time is ``HH:MM`` (``HH:MM:SS`` accepted, seconds dropped); anything else is a 422.
    "7:00 AM", "24:00" or "garbage" used to be queued, and the daemon then dropped the alarm
    already armed. The smart window is clamped to 10-60 min (0/None = Auto; 900 armed a buzz at
    01:00 for a 07:00 alarm) and the strength to 0-100."""
    wake_time: str  # HH:MM
    window_min: int | None = None
    vibration_power: int | None = None   # 0=off, 20 low, 50 med, 100 high
    thermal_level: int | None = None     # thermal nudge intensity for wake ramp
    night_type: str | None = None        # work | recovery | normal | auto

    @field_validator("wake_time", mode="before")
    @classmethod
    def _wake_time_hhmm(cls, v):
        m = _WAKE_TIME_RE.match(str(v).strip()) if isinstance(v, str) else None
        if not m:
            raise ValueError("wake_time must be HH:MM (24-hour)")
        return f"{int(m.group(1)):02d}:{m.group(2)}"

    @field_validator("window_min", mode="before")
    @classmethod
    def _window_clamped(cls, v):
        if v is None or isinstance(v, bool):
            return None
        try:
            n = int(float(v))
        except (TypeError, ValueError):
            raise ValueError("window_min must be a number of minutes")
        return None if n <= 0 else max(10, min(60, n))

    @field_validator("vibration_power", mode="before")
    @classmethod
    def _power_clamped(cls, v):
        if v is None or isinstance(v, bool):
            return None
        try:
            n = int(float(v))
        except (TypeError, ValueError):
            raise ValueError("vibration_power must be 0-100")
        return max(0, min(100, n))


class NoteBody(BaseModel):
    date: str
    text: str


class SettingsBody(BaseModel):
    values: dict


# ------------------------------------------------------------------ health/auth
@app.get("/health")
def health():
    return {"ok": True, "ts": datetime.now(timezone.utc).isoformat()}


def remote_address(run_dir: Optional[str] = None) -> Optional[str]:
    """The box's remote (Tailscale funnel) address for the app, "https://<name>.ts.net/api",
    from the watchdog's ``funnel.url``; None when there is none. Never published (the health
    snapshot leaves it out): only the app, signed in, gets it."""
    try:
        if run_dir is None:
            from app import bridge as _b
            run_dir = _b.run_dir()
        with open(os.path.join(run_dir, "funnel.url"), "r", encoding="utf-8-sig") as fh:
            url = fh.read().strip().rstrip("/")
    except Exception:
        return None
    if not re.fullmatch(r"https://[A-Za-z0-9.\-]+\.ts\.net", url):
        return None
    return url + "/api"


@app.get("/remote-address")
def remote_address_get(user: str = AuthDep):
    """Where the app reaches the box away from home. The app asks while it is on the home
    network and keeps the answer: typed by hand before, and left blank it could not reach the
    box at all once you left the house (2026-12-17)."""
    return {"remote_url": remote_address()}


def _issue_session(response: Response, username: str, remember: bool) -> str:
    """Set the session cookie. Remember → a long-lived PERSISTENT cookie; otherwise a
    SESSION cookie (no max_age) that the browser drops when it's closed."""
    ttl_hours = settings.jwt_remember_hours if remember else settings.jwt_session_hours
    token = create_token(username, ttl_hours=ttl_hours, remember=remember)
    kwargs = dict(httponly=True, samesite="lax")
    if remember:
        kwargs["max_age"] = ttl_hours * 3600      # persist across browser restarts
    response.set_cookie("session", token, **kwargs)
    return token


@app.post("/auth/login")
def login(body: LoginBody, response: Response):
    if not authenticate(body.username, body.password):
        raise HTTPException(401, "invalid credentials")
    token = _issue_session(response, body.username, body.remember)
    return {"token": token, "user": body.username, "remember": body.remember}


@app.post("/auth/logout")
def logout(response: Response):
    response.delete_cookie("session")
    return {"ok": True}


@app.get("/auth/me")
def me(request: Request, response: Response, user: str = AuthDep):
    # Sliding renewal: whenever the app checks who's logged in, re-issue a fresh long-lived
    # cookie IF the user opted to stay signed in — so an actively-used session never expires.
    try:
        claims = decode_token(_token_from_request(request) or "")
        if claims.get("rmb"):
            _issue_session(response, user, remember=True)
    except Exception:
        pass
    return {"user": user}


# ------------------------------------------------------------------ status + SSE
@app.get("/status")
def status(repo=Depends(repo_dep), user: str = AuthDep):
    return services.build_status(repo)


@app.get("/report/nightly")
def report_nightly(repo=Depends(repo_dep), user: str = AuthDep):
    """Explainable nightly intelligence report (what happened / what I did + why / learned)."""
    from sleepctl.night_report import build_night_report
    return build_night_report(repo)


@app.get("/perfect-weights")
def perfect_weights(repo=Depends(repo_dep), user: str = AuthDep):
    """The user's personalized perfect-sleep weights vs the evidence prior (per mode)."""
    return services.perfect_weights_view(repo)


@app.get("/wake/catalog")
def wake_catalog(repo=Depends(repo_dep), user: str = AuthDep):
    """Recent mid-sleep awakenings with the converging-signal vector that flagged each."""
    return services.wake_catalog(repo)


class GymConfigBody(BaseModel):
    enabled: bool | None = None
    early_offset_min: int | None = None
    sufficient_sleep_h: float | None = None
    min_safe_sleep_h: float | None = None
    opportunity_value: float | None = None
    lean: str | None = None
    gym_days: list[int] | None = None


@app.get("/gym/advice")
def gym_advice(repo=Depends(repo_dep), user: str = AuthDep):
    """GO-train vs SLEEP-IN call for this morning, from your config + recent sleep."""
    return services.gym_advice(repo)


@app.get("/wake/plan")
def wake_plan(repo=Depends(repo_dep), user: str = AuthDep):
    """Unified smart-alarm plan: gym-aware effective wake time + smart window + silent ladder."""
    return services.wake_plan(repo)


@app.get("/wake/tuning")
def wake_tuning(repo=Depends(repo_dep), user: str = AuthDep):
    """The alarm's learned-to-you window + lift bar, from your morning grogginess check-ins."""
    return services.wake_tuning_view(repo)


@app.get("/learning/phases")
def learning_phases(repo=Depends(repo_dep), user: str = AuthDep):
    """What's been learned across all three sleep phases (onset / maintenance / wake), per mode."""
    return services.learning_phases(repo)


class ShiftConfigBody(BaseModel):
    enabled: bool | None = None
    next_shift: str | None = None   # ISO datetime of the next shift start (null to clear)
    kind: str | None = None         # 'night' | 'call' | 'day'
    source: str | None = None       # 'manual' | 'calendar' (calendar-synced entries are tagged)
    shift_end: str | None = None    # ISO datetime of the shift end (from a calendar event)


@app.get("/shift/plan")
def shift_plan(repo=Depends(repo_dep), user: str = AuthDep):
    """Strategic cross-shift sleep plan: debt, tonight's target, banking, naps, anchor, warnings."""
    return services.shift_plan_view(repo)


@app.get("/shift/config")
def shift_config(repo=Depends(repo_dep), user: str = AuthDep):
    return services.shift_config_view(repo)


@app.put("/shift/config")
def shift_config_update(body: ShiftConfigBody, repo=Depends(repo_dep), user: str = AuthDep):
    # exclude_unset so an explicit null next_shift (clear the shift) is honored.
    return services.shift_config_update(repo, body.model_dump(exclude_unset=True))


class HueConfigBody(BaseModel):
    enabled: bool | None = None
    bridge_ip: str | None = None
    target_ids: list[str] | None = None
    therapy_ids: list[str] | None = None
    kind: str | None = None
    wind_down: bool | None = None
    path_light: bool | None = None
    lights_out: bool | None = None


class HuePairBody(BaseModel):
    bridge_ip: str | None = None


@app.get("/wake/light/config")
def hue_config(repo=Depends(repo_dep), user: str = AuthDep):
    return services.hue_config_view(repo)


@app.put("/wake/light/config")
def hue_config_update(body: HueConfigBody, repo=Depends(repo_dep), user: str = AuthDep):
    return services.hue_config_update(repo, body.model_dump(exclude_none=True))


class PlugConfigBody(BaseModel):
    enabled: bool | None = None
    backend: str | None = None          # "tuya" (local LAN) | "http" (on/off URLs)
    # Hard ceiling on lamp on-time (safety): 1-45 min, never disabled (see services).
    max_on_min: float | None = Field(default=None, ge=1, le=45)
    config: dict | None = None          # backend-specific; holds the plug's local key


@app.get("/wake/plug/config")
def plug_config(repo=Depends(repo_dep), user: str = AuthDep):
    """Wake-therapy smart plug (a non-Hue Wi-Fi plug driving the bright wake lamp)."""
    return services.plug_config_view(repo)


@app.put("/wake/plug/config")
def plug_config_update(body: PlugConfigBody, repo=Depends(repo_dep), user: str = AuthDep):
    return services.plug_config_update(repo, body.model_dump(exclude_none=True))


@app.post("/wake/plug/test")
def plug_test(on: bool = True, repo=Depends(repo_dep), user: str = AuthDep):
    """Fire the plug once so setup can be verified without waiting for an alarm."""
    return services.plug_test(repo, on)


@app.post("/wake/plug/scan")
def plug_scan(repo=Depends(repo_dep), user: str = AuthDep):
    """Find Tuya-protocol plugs on the computer's network (~20 s)."""
    return services.plug_scan(repo)


class TuyaCloudBody(BaseModel):
    region: str = "us"                  # us | eu | cn | in (the data centre of the cloud project)
    api_key: str                        # Tuya IoT "Access ID / Client ID"
    api_secret: str                     # Tuya IoT "Access Secret / Client Secret"
    device_id: str | None = None        # to pick one when the account has several devices


@app.post("/wake/plug/tuya-cloud")
def plug_tuya_cloud(body: TuyaCloudBody, repo=Depends(repo_dep), user: str = AuthDep):
    """One-time: fetch the plug's local key from the Tuya developer cloud and configure it.
    The developer credentials are used for this request only and never stored."""
    return services.plug_tuya_cloud_setup(repo, body.region, body.api_key, body.api_secret,
                                          body.device_id)


class PhoneAlarmBody(BaseModel):
    enabled: bool | None = None
    backend: str | None = None          # "ntfy" (default) | "pushover"
    ntfy: dict | None = None            # {"server": ...}; the topic is generated, not typed
    pushover: dict | None = None        # {"user_key", "app_token"}; "***" keeps the stored one
    generate_topic: bool | None = None  # replace the ntfy topic with a fresh random one
    click_url: str | None = None


@app.get("/wake/phone-alarm/config")
def phone_alarm_config(repo=Depends(repo_dep), user: str = AuthDep):
    """The phone alarm (ntfy / Pushover) that rings at the wake until "I'm awake". Masked."""
    return phone_alarm.config_view(repo)


@app.put("/wake/phone-alarm/config")
def phone_alarm_config_update(body: PhoneAlarmBody, repo=Depends(repo_dep),
                              user: str = AuthDep):
    try:
        return phone_alarm.config_update(repo, body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/wake/phone-alarm/setup")
def phone_alarm_setup(repo=Depends(repo_dep), user: str = AuthDep):
    """The one view that shows the ntfy topic, so the signed-in user can subscribe to it."""
    return phone_alarm.setup_view(repo)


@app.post("/wake/phone-alarm/test")
def phone_alarm_test(repo=Depends(repo_dep), user: str = AuthDep):
    """One short alarm right now (never the repeating kind) to check the phone is set up."""
    return phone_alarm.send_test_alarm(repo)


class LightBody(BaseModel):
    on: bool = True
    minutes: float | None = None        # dose length when turning on (capped at 45)


@app.post("/wake/light")
def wake_light(body: LightBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Turn the therapy lamp on for a dose, or off now. The daemon owns the lamp, so this is a
    command: it takes effect on the next control tick (seconds)."""
    if body.on:
        return _enqueue(repo, "light_on", {"minutes": body.minutes})
    return _enqueue(repo, "light_off")


class AwakeBody(BaseModel):
    reason: str = "unexplained"      # noise | bathroom | mind | unexplained (too_cold/too_warm: the dial)
    source: Literal["watch", "phone"] = "watch"   # older apps send none: the Watch


@app.post("/night/awake")
def night_awake(body: AwakeBody, repo=Depends(repo_dep), user: str = AuthDep):
    """"I'm awake right now" from the Watch or the phone in the night, WITHOUT ending the night: a declared
    awakening with its cause. Ground truth for the wake detector (``marker_vs_stage``, like a
    marker gesture) and, through the daemon, an awakening in tonight's causes and the morning
    "why". Hot / cold go through the dial instead (the change itself declares the awakening)."""
    reason = body.reason if body.reason in ("noise", "bathroom", "mind", "unexplained",
                                             "too_cold", "too_warm") else "unexplained"
    rt = bridge.read_runtime_state(repo.conn)
    stage = ((rt.get("frame") or {}).get("stage") or (rt.get("decision") or {}).get("stage")
             or rt.get("stage"))
    repo.conn.execute(
        "INSERT INTO events (ts, category, severity, code, message, data) VALUES (?,?,?,?,?,?)",
        (datetime.now().isoformat(), "sensor", "info", "marker_vs_stage",
         f"awake ({reason}) from the {body.source} while the stager said {stage or 'unknown'}",
         json.dumps({"stage_at_marker": stage, "kind": f"{body.source}_awake", "reason": reason,
                     "declared_awake": True})))
    repo.conn.commit()
    return _enqueue(repo, "declared_awake", {"reason": reason, "source": body.source})


class AutopilotBody(BaseModel):
    enabled: bool = True


@app.get("/report/doctor")
def doctor_report(nights: int = 14, repo=Depends(repo_dep), user: str = AuthDep):
    """The airway screen as a report for a sleep doctor: per night, blood oxygen, breathing,
    snoring, heart-rate jumps, awakenings and how rested you felt. Private: login only, never in
    the health snapshot."""
    from sleepctl.learning import airway
    return airway.report(repo.conn, nights=max(3, min(int(nights), 60)))


@app.get("/sleep/audit")
def sleep_audit(repo=Depends(repo_dep), user: str = AuthDep):
    """Sleep debt, regularity (SRI, onset/wake spread, social jet lag) and tonight's bedtime,
    from the Watch's measured sleep."""
    from sleepctl.learning import schedule_audit
    wake = None
    try:
        # the alarm the daemon has armed (the Tonight picker / the Eight Sleep app)
        rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
        w = str(((rt.get("extra") or {}).get("wake") or {}).get("wake_time") or "")
        wake = (w[11:16] if "T" in w else w[:5]) or None
    except Exception:
        wake = None
    # No wake_plan fallback: it reports the gym advisor's default (07:00) as if it were an
    # alarm, and the daemon's wind-down does not use it. Armed alarm, else your usual wake.
    usual = False
    if not wake:
        # no alarm yet: the time you usually wake on mornings like the next one
        usual = True
        try:
            from datetime import timedelta
            from sleepctl.learning.habitual_wake import usual_wake
            now = datetime.now()
            morning = (now + timedelta(days=1)).date() if now.hour >= 12 else now.date()
            wake = usual_wake(repo.conn, morning, now)
        except Exception:
            wake = None
    # An early first commitment in the calendar tomorrow (before the usual wake) moves the
    # plan: bedtime, wind-down and the caffeine cutoff follow it. It does not arm an alarm.
    cal = None
    if usual:
        try:
            cal = services.calendar_morning(repo, usual_wake=wake)
        except Exception:
            cal = None
        if cal and cal.get("earlier_than_usual"):
            wake, usual = cal["suggested_wake"], False
    out = schedule_audit.audit(repo.conn, wake_time=wake, wake_is_usual=usual and bool(wake),
                               latency_fallback_min=_plan_onset_latency(repo))
    if cal:
        out["calendar"] = cal
    # Advice fields from sleep regularity + body-clock phase (sleepctl.insight.wiring; additive
    # and advisory: in_bed_by / wake above stay the plan the daemon uses).
    if out.get("tonight"):
        try:
            from app import insights_api
            adv = insights_api.tonight_advice(repo, out)
            out["tonight"].update({k: adv.get(k) for k in ("suggested_bed",
                                                           "suggested_wake_window",
                                                           "regularity_note")})
            out["tonight_advice"] = adv
        except Exception:
            pass
    return out


class PresenceBody(BaseModel):
    at_home: bool
    source: str = Field(default="phone", max_length=20)


@app.post("/presence")
def presence(body: PresenceBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Home / away from the phone's geofence (or the Watch reaching the box at home). Arriving
    lets the evening wind-down fire on your lights; a night away turns away mode on."""
    return services.presence_update(repo, body.at_home, body.source)


@app.get("/presence")
def presence_get(repo=Depends(repo_dep), user: str = AuthDep):
    return services.presence_state(repo)


class RoomClimateBody(BaseModel):
    temp_f: float | None = Field(default=None, ge=40, le=100, allow_inf_nan=False)
    humidity: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    co2_ppm: float | None = Field(default=None, ge=250, le=10000, allow_inf_nan=False)
    source: str = Field(default="homekit", max_length=20)
    # Which room (additive): none / "bedroom" is the bed's room as before; any other room (the
    # work room picked in the app) is stored apart and never becomes the bed's room reading.
    room: str | None = Field(default=None, max_length=40)


@app.post("/room/climate")
def room_climate_post(body: RoomClimateBody, repo=Depends(repo_dep), user: str = AuthDep):
    """The bedroom's temperature / humidity from the home's thermostat or sensor (HomeKit, sent
    by the iPhone app). The temperature becomes the bed's room reading. With a ``room`` other
    than the bedroom: the work room's air (app/day_coach.py), answered with its assessment."""
    from sleepctl.learning import room_climate
    from sleepctl.learning.work_air import is_bedroom
    if not is_bedroom(body.room):
        from app import day_coach
        try:
            return day_coach.record_room_air(repo, body.room, body.temp_f, body.humidity,
                                             body.co2_ppm, body.source)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    try:
        return room_climate.record(repo.conn, body.temp_f, body.humidity, body.source,
                                   co2_ppm=body.co2_ppm)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/room/climate")
def room_climate_get(repo=Depends(repo_dep), user: str = AuthDep):
    """The latest reading and how a sleeper would feel in it (Yan 2022 sleep model)."""
    from sleepctl.learning import room_climate
    cur = room_climate.latest(repo.conn, max_age_min=120)
    feel = None
    if cur and cur.get("temp_f") is not None and cur.get("humidity") is not None:
        feel = room_climate.sleep_feel(cur["temp_f"], cur["humidity"])
    return {"latest": cur, "feel": feel}


# The day (nap coach, shower timing, work-room air, monthly report): app/day_coach.py
from app import day_coach as _day_coach  # noqa: E402
app.include_router(_day_coach.router)


class AppCrashBody(BaseModel):
    platform: str = Field(default="iphone", max_length=12)
    build: str = Field(default="", max_length=20)
    os: str = Field(default="", max_length=40)
    time: float | None = Field(default=None, allow_inf_nan=False)
    exception: str = Field(default="", max_length=300)
    reason: str = Field(default="", max_length=1000)
    frames: list[str] = Field(default_factory=list, max_length=60)


@app.post("/app/crash")
def app_crash(body: AppCrashBody, repo=Depends(repo_dep), user: str = AuthDep):
    """A crash of the iPhone app, reported by it on the next launch (MetricKit)."""
    from app import app_crashes
    return app_crashes.record(repo.conn, body.model_dump())


@app.get("/app/crashes")
def app_crashes_list(repo=Depends(repo_dep), user: str = AuthDep):
    from app import app_crashes
    return {"crashes": app_crashes.recent(repo.conn)}


@app.get("/review/weekly")
def review_weekly(repo=Depends(repo_dep), user: str = AuthDep):
    """The last 7 nights vs the 4 weeks before, the disruptors that showed up, and one
    suggestion (a ready-made experiment when one fits). sleepctl/learning/weekly_review.py."""
    from app import stored_reads
    return stored_reads.serve(repo, "weekly")


class NudgesBody(BaseModel):
    air: bool | None = None
    daylight: bool | None = None
    weekly: bool | None = None
    caffeine_cutoff: bool | None = None
    wind_down: bool | None = None
    easy_day: bool | None = None


@app.get("/nudges/config")
def nudges_get(repo=Depends(repo_dep), user: str = AuthDep):
    return services.nudges_config(repo)


@app.put("/nudges/config")
def nudges_put(body: NudgesBody, repo=Depends(repo_dep), user: str = AuthDep):
    return services.nudges_config_update(repo, body.model_dump(exclude_none=True))


class ArmbandBackupBody(BaseModel):
    mode: str = Field(..., pattern="^(off|auto)$")


@app.get("/armband/backup")
def armband_backup_get(repo=Depends(repo_dep), user: str = AuthDep):
    """The Polar armband as an automatic backup for the Watch: ``{"mode": "off"|"auto",
    "state": "off"|"standby"|"backup", ...}`` (app/armband_backup.py)."""
    from app import armband_backup
    return armband_backup.state(repo)


@app.put("/armband/backup")
def armband_backup_put(body: ArmbandBackupBody, repo=Depends(repo_dep), user: str = AuthDep):
    from app import armband_backup
    armband_backup.set_mode(repo, body.mode)
    return armband_backup.state(repo)


class BreathingBody(BaseModel):
    minutes: float = Field(..., ge=0.5, le=60, allow_inf_nan=False)
    rate_bpm: float = Field(default=6.0, ge=3, le=12, allow_inf_nan=False)
    hr_start: float | None = Field(default=None, ge=25, le=220, allow_inf_nan=False)
    hr_end: float | None = Field(default=None, ge=25, le=220, allow_inf_nan=False)
    # Additive: "wind_down" (the evening session) or "daytime" (the Watch's stress prompt,
    # no bed warmth); and what started it ("stress_prompt" | "manual").
    context: str | None = Field(default=None, max_length=20)
    trigger: str | None = Field(default=None, max_length=20)


@app.post("/breathing")
def breathing_session(body: BreathingBody, repo=Depends(repo_dep), user: str = AuthDep):
    """A wind-down breathing session from the Watch (6 breaths a minute). Logged, so the
    disruptor analysis compares nights with and without one."""
    data = body.model_dump()
    repo.log_event("wellness", "info", "breathing_session",
                   f"breathing {body.minutes:.0f} min at {body.rate_bpm:g}/min"
                   + (f" ({body.context})" if body.context else ""), data)
    return {"ok": True}


@app.get("/morning")
def morning_view(repo=Depends(repo_dep), user: str = AuthDep):
    """Why last night went the way it did, and today's readiness (+ the illness watch)."""
    try:
        audit = sleep_audit(repo=repo, user=user)
    except Exception:
        audit = None
    return services.morning_card(repo, audit)


@app.get("/watch/today")
def watch_today(repo=Depends(repo_dep), user: str = AuthDep):
    """The day at a glance for the Watch (and the phone's Home): tonight's bed/caffeine times,
    last night, today's caffeine/daylight/drinks, the body clock, a travel plan's day. The Watch
    chooses its screen from this, the clock, and whether it can reach the box at home."""
    from app import stored_reads
    return stored_reads.serve(repo, "watch_today")


def watch_today_live(repo):
    try:
        audit = sleep_audit(repo=repo, user="")
    except Exception:
        audit = None
    return services.watch_today(repo, audit)


@app.get("/day/plan")
def day_plan(repo=Depends(repo_dep), user: str = AuthDep):
    """The morning's call for the day (PUSH / MAINTAIN / RECOVER) from readiness, the illness
    watch, sleep debt and last night: training intensity, caffeine cutoff, target bedtime and
    wind-down, the 1-2 actions that matter. Advisory. app/day_features.py."""
    try:
        audit = sleep_audit(repo=repo, user=user)
    except Exception:
        audit = None
    from app import day_features
    return day_features.day_plan_view(repo, audit)


@app.get("/day/energy")
def day_energy(repo=Depends(repo_dep), user: str = AuthDep):
    """Today's alertness forecast (sleep pressure + body clock + sleep inertia) every 15 min,
    the best focus window, the afternoon dip, and today's calendar events laid over it."""
    from app import stored_reads
    return stored_reads.serve(repo, "day_energy")


def day_energy_live(repo):
    try:
        audit = sleep_audit(repo=repo, user="")
    except Exception:
        audit = None
    from app import day_features
    plan = None
    try:
        plan = day_features.day_plan_view(repo, audit)
    except Exception:
        plan = None
    return day_features.energy_view(repo, audit, plan=plan)


@app.get("/day/illness")
def day_illness(repo=Depends(repo_dep), user: str = AuthDep):
    """The getting-sick early warning: level (clear / watch / likely), the signals off your
    baseline, the episode and tonight's adjustment (earlier bed, warmer comfort)."""
    try:
        audit = sleep_audit(repo=repo, user=user)
    except Exception:
        audit = None
    from app import day_features
    return day_features.illness_view(repo, audit)


def _plan_onset_latency(repo):
    """The time to fall asleep the controller's plan uses, so the card and the plan agree."""
    try:
        from sleepctl.controller.sleep_plan import median_onset_latency
        from sleepctl.learning.recovery import watch_measured_nights
        return median_onset_latency(watch_measured_nights(repo.conn, repo.recent_nights(14)))
    except Exception:
        return None


@app.get("/outcomes/disruptors")
def disruptor_outcomes(repo=Depends(repo_dep), user: str = AuthDep):
    """Nights with vs without each candidate disruptor (check-in chips, late onset, warm room,
    short night before), on Watch-measured outcomes and how rested you felt."""
    from app import stored_reads
    return stored_reads.serve(repo, "disruptors")


@app.get("/outcomes/felt")
def felt_outcomes(repo=Depends(repo_dep), user: str = AuthDep):
    """Which measured outcomes track the morning "rested" rating (Spearman, once 8+ nights are
    rated), and remembered vs measured awakenings."""
    from sleepctl.learning import felt
    return felt.analyse(repo.conn)


@app.get("/comfort/correlates")
def comfort_correlates(repo=Depends(repo_dep), user: str = AuthDep):
    """Which thermal measurement (bed setting, bed surface, room, outside, wrist, and the gaps
    between them) best explains what you find comfortable: the temperature you choose, and the
    nights you were cold vs warm. Leave-one-night-out validated; analysis only, it moves nothing
    (sleepctl/learning/comfort_correlates.py)."""
    from sleepctl.learning import comfort_correlates as cc
    return cc.analyse(repo.conn)


@app.get("/thermal/strategy")
def thermal_strategy_report(repo=Depends(repo_dep), user: str = AuthDep):
    """Each temperature signal's job (wrist -> tonight's starting offset, room trend -> warmth
    ahead, cold room -> earlier/stronger warm-ups, fever -> wider warm side and no comfort
    learning) and the bed-surface loop's SHADOW record: per night, what it would have commanded
    beside what the bed got, and the criteria for switching it live
    (sleepctl/learning/thermal_strategy.py, sleepctl/controller/surface_loop.py)."""
    from sleepctl.learning import thermal_strategy as ts
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    out = ts.report(repo.conn)
    out["tonight"] = (rt.get("extra") or {}).get("thermal_strategy")
    out["surface_shadow_now"] = (rt.get("extra") or {}).get("surface_shadow")
    return out


@app.get("/autopilot")
def autopilot_status(repo=Depends(repo_dep), user: str = AuthDep):
    """Autopilot: on/off, tonight's offsets per phase, the best offsets so far and the evidence
    behind each (awakenings per hour and hours tried, per offset)."""
    from sleepctl.learning import autopilot
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    live = (rt.get("extra") or {}).get("autopilot") or {}
    try:
        f = autopilot.fit(repo.conn)
        arms, best, nights = f["arms"], f["best"], f["nights"]
    except Exception:
        arms, best, nights = {}, None, 0
    plan = autopilot._kv_get(repo.conn, autopilot.KV_PLAN, {}) or {}
    return {"enabled": autopilot.enabled(repo.conn), "tonight": plan.get("offsets"),
            "night_date": plan.get("night_date"), "why": plan.get("why"),
            "explore_phase": plan.get("explore_phase"), "best": best, "nights": nights,
            "arms": arms, "phase_offset_f": live.get("phase_offset_f"),
            "neutral_f": live.get("neutral_f"), "leads_min": live.get("leads_min"),
            "phases": {"early": "first 3 h after you fall asleep",
                       "middle": "the middle of the night",
                       "late": "last 3 h before you wake"}}


@app.post("/autopilot")
def autopilot_toggle(body: AutopilotBody, repo=Depends(repo_dep), user: str = AuthDep):
    from sleepctl.learning import autopilot
    autopilot.set_enabled(repo.conn, body.enabled)
    return _enqueue(repo, "autopilot", {"enabled": body.enabled})


class WakeTestBody(BaseModel):
    vibration: bool = True
    lamp: bool = True
    hue: bool = True


@app.post("/wake/test")
def wake_test(body: WakeTestBody | None = None, repo=Depends(repo_dep), user: str = AuthDep):
    """Run the whole smart-wake sequence now: the bed vibrates (the app's pattern, RISE starts
    gentle and builds) about a minute later, the room lights run a 3-minute sunrise, and the
    therapy lamp comes on for 5 minutes. The alarm is put back after about 2 minutes. Each
    part can be left out (``{"vibration": false, "lamp": false}`` = the room-lights sunrise
    alone, 3 minutes)."""
    b = body or WakeTestBody()
    return _enqueue(repo, "wake_test", {"vibration": b.vibration, "lamp": b.lamp, "hue": b.hue})


@app.post("/wake/light/pair")
def hue_pair(body: HuePairBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Press the Hue bridge link button first, then call this to create + store a token."""
    return services.hue_pair(repo, body.bridge_ip)


@app.get("/wake/light/lights")
def hue_lights(repo=Depends(repo_dep), user: str = AuthDep):
    return services.hue_lights(repo)


@app.post("/wake/light/test")
def hue_test(repo=Depends(repo_dep), user: str = AuthDep):
    return services.hue_test(repo)


@app.get("/gym/config")
def gym_config(repo=Depends(repo_dep), user: str = AuthDep):
    return services.gym_config_view(repo)


@app.put("/gym/config")
def gym_config_update(body: GymConfigBody, repo=Depends(repo_dep), user: str = AuthDep):
    return services.gym_config_update(repo, body.model_dump(exclude_none=True))


class BCGBody(BaseModel):
    # Capped at services.BCG_MAX_SAMPLES (~400s at 50Hz -- far beyond a 1s batch) so an
    # unbounded/malicious array can't be used to blow up memory or stall the ingest worker;
    # FastAPI/pydantic reject an oversized batch with a 422 before it ever reaches ingest_bcg.
    fs: float | None = None
    ax: list[float] | None = Field(default=None, max_length=services.BCG_MAX_SAMPLES)
    ay: list[float] | None = Field(default=None, max_length=services.BCG_MAX_SAMPLES)
    az: list[float] | None = Field(default=None, max_length=services.BCG_MAX_SAMPLES)
    mag: list[float] | None = Field(default=None, max_length=services.BCG_MAX_SAMPLES)
    payload: list[dict] | None = Field(default=None, max_length=services.BCG_MAX_SAMPLES)
    source: str | None = None


def _bcg_auth(request: Request, token: str | None) -> None:
    """Phone-friendly auth: accept the dashboard token as a ?token= query param (same trick as
    the SSE stream) or the usual header/cookie. A static ``BCG_INGEST_TOKEN`` shared secret,
    when set, is also accepted as ?token= (non-expiring, funnel-safe). When ``BCG_INGEST_OPEN``
    is set, auth is dropped on the phone endpoints only — for a header-less device on a trusted
    LAN."""
    if settings.bcg_ingest_open:
        return
    from app.security import _token_from_request, decode_token, login_waived
    if login_waived(request):
        return  # no login needed (security.login_waived)
    presented = token or _token_from_request(request) or ""
    if settings.bcg_ingest_token and _secret_eq(presented, settings.bcg_ingest_token):
        return  # static shared-secret ingest token (non-expiring, funnel-safe)
    decode_token(presented)  # raises 401 if invalid


@app.get("/bcg/should-record")
def bcg_should_record(request: Request, token: str | None = None, repo=Depends(repo_dep)):
    """Bed-presence-driven record flag for an optional iOS Shortcuts automation that starts/stops
    the phone recording on bed-in/out. {"record": true|false, "presence": ...}."""
    _bcg_auth(request, token)
    return services.bcg_should_record(repo)


@app.post("/bcg/ingest")
def bcg_ingest(body: BCGBody, request: Request, token: str | None = None,
               fs: float | None = None, source: str | None = None, repo=Depends(repo_dep)):
    """Ingest a raw accelerometer batch from the phone (e.g. an iPhone in bed) → sub-minute
    movement (+ best-effort HR/HRV) published to the daemon. ``fs``/``source``/``token`` come
    from the query string so Sensor Logger's header-less HTTP push works:
    ``POST /bcg/ingest?token=<JWT>&fs=50`` with the app's native JSON body."""
    _bcg_auth(request, token)
    payload = body.model_dump(exclude_none=True)
    if fs is not None:
        payload["fs"] = fs
    if source is not None:
        payload["source"] = source
    return services.ingest_bcg(repo, payload)


class HRBody(BaseModel):
    # A dedicated BLE HR sensor (Polar Verity Sense armband) forwarded by
    # scripts/verity_forwarder.py: an instantaneous HR (bpm) + optional beat-to-beat RR intervals
    # (milliseconds). ``rr`` capped like the BCG batch so an unbounded array can't blow up memory.
    hr: float | None = None
    rr: list[float] | None = Field(default=None, max_length=services.BCG_MAX_SAMPLES)
    source: str | None = None
    # Actigraphy counts from the wearable's own accelerometer (Polar PMD ACC stream):
    # {"pim":..,"zcm":..,"mad":..,"std":..,"pmax":..,"n":..,"fs":..}. Same definitions as the
    # training-set reduction, so unit-comparable with training data.
    acc: dict | None = None
    # Wearable battery percent. MUST be declared here: the endpoint does
    # ``body.model_dump(exclude_none=True)``, so any field absent from this model is silently
    # DROPPED before services.ingest_hr ever sees it. The forwarder has been POSTing
    # ``battery_pct`` since it learned to read the characteristic, ingest_hr has always had code
    # to store it, and the diagnostic has always had a check to report it -- but the value never
    # crossed this boundary, so "no battery reading yet" was permanent. That check is the whole
    # safety net against the 2026-08-06 failure where the band died flat at 00:01 mid-sleep.
    battery_pct: float | None = None
    # Wearable LINK state ("connected" / "lost") plus the stream names, posted by the forwarder
    # when the BLE link opens or closes and re-asserted every couple of minutes. Same trap as
    # battery_pct: without these fields the endpoint's exclude_none dump dropped them and every
    # link post was answered "no usable hr/rr in batch" -- 2026-09-18 logged that rejection every
    # two minutes all evening while the band streamed perfectly, and the health relay showed the
    # link as unknown for the whole night.
    link: str | None = None
    streams: list[str] | None = Field(default=None, max_length=8)


@app.post("/hr/ingest")
def hr_ingest(body: HRBody, request: Request, token: str | None = None,
              source: str | None = None, repo=Depends(repo_dep)):
    """Ingest a cardiac batch (HR + optional RR intervals in ms) from a dedicated BLE HR sensor —
    e.g. a Polar Verity Sense armband via ``scripts/verity_forwarder.py``. The Verity's HR/HRV is
    the AUTHORITATIVE cardiac source; it's merged with the phone accelerometer's movement (never
    clobbering it). Header-less friendly — the phone-endpoint auth (``?token=`` or
    ``BCG_INGEST_OPEN``) applies: ``POST /hr/ingest?token=<JWT>`` with a JSON body."""
    _bcg_auth(request, token)
    payload = body.model_dump(exclude_none=True)
    if source is not None:
        payload["source"] = source
    return services.ingest_hr(repo, payload)


# ---------------------------------------------------- Apple Watch live heart rate over Wi-Fi
# The Health Data Server (HDS) watch app sends each reading as ``PUT /`` with
# ``{"data": "heartRate:72"}`` (Rexios80/hds_desktop's server is the reference). The web server
# rewrites a PUT to its root onto this route (dashboard/web/middleware.ts), so in the watch app the
# address can be the dashboard's, 192.168.1.163:3000 -- or just 192.168.1.163, since the API also
# listens on HDS's default port 3476 (app/hds_port.py). Wi-Fi, not Bluetooth: no range limit to the
# PC and none of the box's Bluetooth trouble. Readings go through ingest_hr like the band's.
_HDS_LINK_EVERY_S = 120.0
_hds_last_link = 0.0


def hds_reading(repo, data) -> dict:
    """One HDS reading (``"<type>:<value>"``): heart rate is stored like the band's, the rest
    (calories, steps, ...) is acknowledged and ignored. Shared by ``PUT /hds`` and the native
    HDS port (app/hds_port.py)."""
    global _hds_last_link
    if not isinstance(data, str) or ":" not in data:
        raise HTTPException(status_code=400, detail='expected {"data": "<type>:<value>"}')
    kind, _, value = data.partition(":")
    if kind.strip() != "heartRate":
        return {"ok": True, "ignored": kind.strip()}   # calories, steps, ... -- not used
    try:
        hr = float(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="heart rate is not a number")
    import time as _time
    now = _time.monotonic()
    if now - _hds_last_link >= _HDS_LINK_EVERY_S:
        services.ingest_hr(repo, {"link": "connected", "source": "apple_watch",
                                  "streams": ["HR (Apple Watch over Wi-Fi)"]})
        _hds_last_link = now
    return services.ingest_hr(repo, {"hr": hr, "source": "apple_watch"})


@app.put("/hds")
def hds_ingest(request: Request, payload: dict = Body(...), token: str | None = None,
               repo=Depends(repo_dep)):
    _bcg_auth(request, token)
    try:
        from app import hds_port
        ip = request.client.host if request.client else "?"
        out = hds_reading(repo, payload.get("data"))
        hds_port._note(ip, "PUT", "/ (:3000)", "ok")
        return out
    except HTTPException as exc:
        from app import hds_port
        hds_port._note(request.client.host if request.client else "?", "PUT", "/ (:3000)",
                       f"rejected {exc.status_code}: {exc.detail}")
        raise


class WatchBatchBody(BaseModel):
    """The Watch's overnight stream, sent every ~30 s: one entry per ~2 s window with the
    latest heart rate and the accelerometer's actigraphy counts over that window (the
    ``scripts/polar_pmd.actigraphy_counts`` definitions, in g, so the controller's thresholds
    apply unchanged)."""
    samples: list[dict] = Field(default_factory=list, max_length=120)
    battery_pct: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    #: Why the Watch is not recording ("start failed: ...", "no heart rate 3 min").
    note: str | None = Field(default=None, max_length=200)


@app.post("/watch/ingest")
def watch_ingest(body: WatchBatchBody, request: Request, token: str | None = None,
                 repo=Depends(repo_dep)):
    """Apple Watch overnight heart rate + motion (ios/Watch/HeartStreamer.swift). Each window
    goes through the same ingest as the Verity's (``services.ingest_hr``, source
    ``apple_watch``): data-quality guards, actigraphy counts for the wake detector, the stager,
    sleep-onset signals. A window with ``"worn": false`` (the Watch is off the wrist) is kept as
    a not-worn row only. Docs: docs/NIGHT_SENSORS.md."""
    _bcg_auth(request, token)
    global _hds_last_link
    import time as _time
    # On the wrist? Each window carries the Watch's own verdict (``worn``; older builds send
    # none). The batch's latest one is the Watch's state now: off the wrist, its windows are
    # stored as not worn (services.note_watch_worn) and the "connected" refresh is held back.
    worn_now = None
    for smp in body.samples:
        if isinstance(smp, dict) and isinstance(smp.get("worn"), bool):
            worn_now = smp["worn"]
    changed = services.note_watch_worn(repo, worn_now) if worn_now is not None else False
    now = _time.monotonic()
    # A batch without a window is only its battery (or a note): the app is there, but nothing is
    # being measured. 2026-12-23 to 12-30 those read as "connected" all week.
    if body.samples and worn_now is not False and (
            changed or now - _hds_last_link >= _HDS_LINK_EVERY_S):
        services.ingest_hr(repo, {"link": "connected", "source": "apple_watch",
                                  "streams": ["HR + motion (Apple Watch app)"]})
        _hds_last_link = now
    if body.battery_pct is not None:
        services.ingest_hr(repo, {"battery_pct": body.battery_pct, "source": "apple_watch"})
    if body.note:
        services.note_watch_problem(repo, body.note)
    ok = bad = 0
    for smp in body.samples:
        if not isinstance(smp, dict):
            bad += 1
            continue
        payload = {"source": "apple_watch"}
        hr = smp.get("hr")
        if isinstance(hr, (int, float)) and math.isfinite(float(hr)):
            payload["hr"] = float(hr)
        if isinstance(smp.get("acc"), dict):
            payload["acc"] = smp["acc"]
        if isinstance(smp.get("t"), (int, float)):
            payload["t"] = float(smp["t"])          # when the window was measured (unix s)
        if isinstance(smp.get("worn"), bool):
            payload["worn"] = smp["worn"]
        if "hr" not in payload and "acc" not in payload and payload.get("worn") is not False:
            bad += 1
            continue
        out = services.ingest_hr(repo, payload)
        if out.get("ok"):
            ok += 1
        else:
            bad += 1
    # Tell the Watch how often to take its 800 Hz heartbeat windows: more often at the moments
    # the beat-to-beat detail matters most (services.bcg_directive).
    try:
        directive = services.bcg_directive(repo)
    except Exception:
        directive = None
    # The alarm, so the Watch can buzz the wrist the moment the bed's alarm goes off (it runs
    # all night in its workout session and posts here every ~30 s).
    try:
        extra = bridge.read_runtime_state(repo.conn).get("extra") or {}
        alarm = extra.get("wake_alert")
    except Exception:
        alarm = None
    return {"ok": True, "ingested": ok, "skipped": bad, "capture": directive, "alarm": alarm}


class SignalsBody(BaseModel):
    """Raw-ish biosignal chunks from the Watch and the iPhone (sleepctl/learning/biosignals.py):
    wrist motion, wrist heartbeat windows, sonar, loudness, camera pulse, ECG, Apple's beats."""
    chunks: list[dict] = Field(default_factory=list, max_length=50)


@app.post("/signals/ingest")
def signals_ingest(body: SignalsBody, request: Request, token: str | None = None,
                   repo=Depends(repo_dep)):
    _bcg_auth(request, token)
    from sleepctl.learning import biosignals
    return biosignals.record_chunks(repo.conn, body.chunks)


@app.get("/signals/check")
def signals_check(repo=Depends(repo_dep), user: str = AuthDep):
    """The latest morning check (camera pulse / ECG HRV, the stand test) against your usual."""
    from sleepctl.learning import biosignals
    return {"check": biosignals.latest_check(repo.conn, within_h=24 * 7)}


class MealBody(BaseModel):
    kind: str = Field(default="meal", max_length=20)     # meal | snack


@app.post("/meal")
def meal(body: MealBody, repo=Depends(repo_dep), user: str = AuthDep):
    """"I ate" from the app: the last meal's time is compared with your nights."""
    repo.log_event("wellness", "info", "meal", f"{body.kind} logged", {"kind": body.kind})
    out: dict = {"ok": True}
    if body.kind == "meal":     # the app schedules the walk prompt (ios/App/MovementCoach.swift)
        from sleepctl.learning.movement_breaks import WALK_AFTER_MEAL_MIN
        out["walk_prompt"] = {"after_min": WALK_AFTER_MEAL_MIN,
                              "text": "A 10-minute walk now blunts the sugar spike."}
    return out


class NightstandBody(BaseModel):
    """The iPhone on the nightstand (ios/App/NightstandMonitor.swift): labels from Apple's sound
    classifier and the motion sensors, never audio."""
    events: list[dict] = Field(default_factory=list, max_length=2000)


@app.post("/nightstand/ingest")
def nightstand_ingest(body: NightstandBody, request: Request, token: str | None = None,
                      repo=Depends(repo_dep)):
    """Snore / cough / talking / noise spikes / noise level / phone pickups, each
    ``{"t": unix s, "kind", "value"?, "conf"?}``. sleepctl/learning/night_events.py."""
    _bcg_auth(request, token)
    from sleepctl.learning import night_events
    out = night_events.record(repo.conn, body.events, source="iphone")
    out["sonar"] = services.sonar_directive(repo)
    return out


@app.post("/automation/sleep")
def automation_sleep(request: Request, payload: dict = Body(...), token: str | None = None,
                     repo=Depends(repo_dep)):
    """iPhone Shortcuts sleep automations (Wind Down / Bedtime / Waking Up) -> wake time armed,
    night started, night ended. See app/automation.py and docs/AUTOMATION.md."""
    _bcg_auth(request, token)
    from app import automation
    return automation.handle(repo.conn, payload)


class PodRawBody(BaseModel):
    side: str | None = None
    records: list[dict] = Field(default_factory=list, max_length=services.POD_RAW_MAX_RECORDS)


@app.post("/pod/raw")
def pod_raw_ingest(body: PodRawBody, request: Request, token: str | None = None,
                   repo=Depends(repo_dep)):
    """The Pod's raw sensor records (a free-sleep Pod, ``scripts/pod_raw_forwarder.py``), one
    batch a second: second-by-second movement, bed-surface/water/room temperature."""
    _bcg_auth(request, token)
    out = services.ingest_pod_raw(repo, body.model_dump())
    out.pop("state", None)
    return out


@app.post("/apple/health")
def apple_health_ingest(request: Request, payload: dict = Body(...), token: str | None = None,
                        repo=Depends(repo_dep)):
    """Apple Watch data from the iPhone: point Health Auto Export's REST API automation here
    (``POST <dashboard>/api/apple/health``, JSON format). Heart rate, HRV, respiratory rate,
    SpO2, wrist temperature and Apple's sleep stages are stored on the box only."""
    _bcg_auth(request, token)
    from app import apple_health
    try:
        out = apple_health.ingest(repo.conn, payload)
    except Exception as exc:
        apple_health.record_attempt(repo.conn, "/apple/health", None, type(exc).__name__)
        raise
    apple_health.record_attempt(repo.conn, "/apple/health", out)
    return out


@app.get("/staging/consensus")
def staging_consensus(request: Request, token: str | None = None, repo=Depends(repo_dep)):
    """Our stager vs Apple vs Bevel: per-night and pooled agreement, each source's fitted
    confusion matrix, and the calibration fitted against the consensus."""
    _bcg_auth(request, token)
    from sleepctl.learning import wearable_consensus as wc
    from sleepctl.learning.eeg_calibration import load_calibration
    return {"report": wc.load_report(repo.conn), "calibration": load_calibration(repo.conn)}


@app.get("/staging/personal")
def staging_personal(request: Request, token: str | None = None, repo=Depends(repo_dep)):
    """The personal stager (ml.personal_stager): when it was trained, on how many nights, its
    leave-one-night-out kappa against the live chain, whether the gate has it live and why,
    plus which signals it logs and uses. Aggregates only -- no stage times."""
    _bcg_auth(request, token)
    from sleepctl.ml import personal_stager as ps
    return {"status": ps.status(repo.conn, detail=True), "signals": ps.inventory(),
            "features": len(ps.FEATURE_NAMES), "feature_version": ps.FEATURE_VERSION}


@app.post("/staging/consensus/run")
def staging_consensus_run(request: Request, token: str | None = None):
    """Rebuild the comparison and refit now (normally automatic after each Health upload).

    The pass takes 4-10 s, so it runs off the request on its own DB connection -- the same
    background runner the Health upload uses, which also keeps the two from overlapping -- and
    this returns at once. GET /staging/consensus shows the result when it is done."""
    _bcg_auth(request, token)
    from app import apple_health
    status = apple_health.kick_consensus(force=True)
    return {"status": status, "started": status == "started"}


@app.post("/apple/shortcut")
def apple_shortcut_ingest(request: Request, payload: dict = Body(...), token: str | None = None,
                          repo=Depends(repo_dep)):
    """The free path: Apple's Shortcuts app ("Find Health Samples" -> "Get Contents of URL").
    Body: {"kind": "sleep"|"heart_rate", "start", "end", "value", "source"} as lists or
    newline-joined text. See app/apple_health.py and docs/APPLE_WATCH.md."""
    _bcg_auth(request, token)
    from app import apple_health
    try:
        out = apple_health.ingest_shortcut(repo.conn, payload)
    except Exception as exc:
        apple_health.record_attempt(repo.conn, "/apple/shortcut", None, type(exc).__name__)
        raise
    apple_health.record_attempt(repo.conn, "/apple/shortcut", out)
    try:   # a vital landed: the illness watch re-checks once the upload burst settles
        from app import day_features
        day_features.mark_vitals_synced(repo, (out or {}).get("kind"), (out or {}).get("stored", 0))
    except Exception:
        pass
    return out


@app.post("/apple/autosleep")
def apple_autosleep_ingest(request: Request, payload: dict = Body(...), token: str | None = None,
                           repo=Depends(repo_dep)):
    """AutoSleep's morning totals from a Shortcut (its "Sleep Rings" / "Readiness" actions):
    {"date", "rings": {...}, "readiness": {...}}. See docs/APPLE_WATCH.md."""
    _bcg_auth(request, token)
    from app import apple_health
    out = apple_health.ingest_autosleep(repo.conn, payload)
    apple_health.record_attempt(repo.conn, "/apple/autosleep", out if out.get("ok") else None,
                                None if out.get("ok") else "bad payload")
    return out


@app.post("/apple/export")
async def apple_export_upload(request: Request, token: str | None = None):
    """Apple Health's full export (export.zip from Health -> profile -> Export All Health Data),
    sent as the raw request body (the /import page does this from the phone). Streamed to disk,
    then imported in the background; poll /apple/export/status."""
    _bcg_auth(request, token)
    import os as _os
    from datetime import datetime as _dt
    from app import apple_export
    root = _os.path.dirname(_os.path.abspath(settings.db_path))
    folder = _os.path.join(root, ".run", "imports")
    _os.makedirs(folder, exist_ok=True)
    path = _os.path.join(folder, f"apple-export-{_dt.now():%Y%m%d-%H%M%S-%f}.zip")
    n, limit = 0, 4 * 1024 ** 3
    with open(path, "wb") as fh:
        async for chunk in request.stream():
            n += len(chunk)
            if n > limit:
                fh.close()
                _os.remove(path)
                raise HTTPException(status_code=413, detail="larger than 4 GB")
            fh.write(chunk)
    if n == 0 or not apple_export.is_apple_export(path):
        _os.remove(path)
        raise HTTPException(status_code=400,
                            detail="not an Apple Health export (expected export.zip with export.xml)")
    apple_export.import_in_background(lambda: get_repo().conn, path)
    return {"ok": True, "received_mb": round(n / 1e6, 1), "state": "importing"}


@app.get("/apple/export/status")
def apple_export_status(request: Request, token: str | None = None, repo=Depends(repo_dep)):
    _bcg_auth(request, token)
    from app import apple_export
    return apple_export.status(repo.conn) or {"state": "none"}


@app.get("/apple/health/summary")
def apple_health_summary(request: Request, token: str | None = None, repo=Depends(repo_dep)):
    _bcg_auth(request, token)
    from app import apple_health
    return apple_health.summary(repo.conn)


@app.get("/admin/tailscale-login")
def admin_tailscale_login(request: Request):
    """The pending Tailscale login URL, if remote access needs a browser re-attach.

    Never published, and served only to the home network (or a real login): this URL would let
    anyone join the tailnet and reach the PC itself, so it stays guarded even with the dashboard
    login switched off. The health branch only says that a login is waiting. Reachable from the
    LAN dashboard, which is exactly where someone is when they can fix it.
    """
    from app.security import _token_from_request, decode_token, lan_request
    if not lan_request(request):
        decode_token(_token_from_request(request) or "")  # raises 401 off the home network
    try:
        with open(os.path.join(_run_dir(), "tailscale-login.url"), "r", encoding="utf-8-sig") as fh:
            url = fh.read().strip()
    except Exception:
        url = ""
    return {"login_url": url or None}


@app.get("/hr/streams")
def hr_streams(request: Request, token: str | None = None, repo=Depends(repo_dep)):
    """What the wearable is delivering RIGHT NOW, per stream and per receiver.

    The referee for two receivers sharing one band (the Windows box and a Pi at the bedside):
    each forwarder asks this before starting the PMD streams, takes the generic heart-rate
    service if another receiver already holds them, and steps up when that receiver's data
    goes stale. Same auth as the ingest endpoint so the same URL/token works for both."""
    _bcg_auth(request, token)
    return services.wearable_stream_ages(repo)


class BedTempBody(BaseModel):
    """A reading from an INDEPENDENT bed-temperature sensor. Either unit; °C is converted."""
    temp_f: float | None = None
    temp_c: float | None = None
    source: str | None = None


@app.post("/bedtemp/ingest")
def bedtemp_ingest(body: BedTempBody, request: Request, token: str | None = None,
                   repo=Depends(repo_dep)):
    """Supply the bed temperature the Pod will not.

    ``ThermalPlanner.resolve`` closes its loop on a measured bed temperature and falls through to
    open-loop feedforward without one. On this deployment the Pod's sensed value is NULL on 100%
    of samples -- 6514 across two days, the same account limitation that makes ``presence`` null
    -- so the loop has never once closed and every thermal decision has been a guess the system
    could not check. Any external sensor that can POST here closes it: a BLE thermometer under
    the sheet, a phone shortcut, a Zigbee probe.

    Same header-less auth as the other sensor endpoints (``?token=`` or ``BCG_INGEST_OPEN``).
    """
    _bcg_auth(request, token)
    temp_f = body.temp_f
    if temp_f is None and body.temp_c is not None:
        temp_f = body.temp_c * 9.0 / 5.0 + 32.0
    if temp_f is None:
        raise HTTPException(status_code=400, detail="one of temp_f or temp_c is required")
    # The device's own operating range. A reading outside it is a broken sensor or a unit
    # mix-up (20 C posted as F), and feeding either into a closed loop is worse than staying open.
    if not (40.0 <= float(temp_f) <= 120.0):
        raise HTTPException(status_code=400,
                            detail="temperature outside the plausible range 40-120F")
    bridge.write_bed_temp_sample(repo.conn, {"temp_f": float(temp_f),
                                             "source": body.source or "external"})
    return {"ok": True, "temp_f": round(float(temp_f), 2)}


@app.get("/stream/status")
async def stream_status(request: Request, token: str | None = None):
    # SSE auth: EventSource can't set headers, so accept the same-origin session cookie
    # or an explicit ?token (from the login response).
    from app.security import decode_token, login_waived
    if not login_waived(request):  # no login needed (security.login_waived)
        decode_token(token or request.cookies.get("session") or "")  # raises 401 if invalid

    async def gen():
        while True:
            repo = get_repo()
            try:
                # build_status is synchronous DB work; run it off the event loop thread so one
                # slow tick (or the several concurrent dashboard tabs each holding an SSE stream)
                # can't stall every other request being served by this process.
                payload = await run_in_threadpool(services.build_status, repo)
            finally:
                repo.close()
            yield f"data: {json.dumps(payload, default=str)}\n\n"
            await asyncio.sleep(5)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ tonight / control
@app.get("/tonight")
def tonight(repo=Depends(repo_dep), user: str = AuthDep):
    rt = bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds)
    extra = rt.get("extra") or {}
    return {
        "mode": rt.get("mode", "auto"),
        "state": rt.get("state"),
        "target_temp_f": rt.get("target_temp_f"),
        "power_on": extra.get("power_on", True),
        "away": extra.get("away", False),
        "wake": extra.get("wake"),
        "smart_wake": extra.get("smart_wake"),
        "session_mode": extra.get("session_mode", "night"),
        "nap": extra.get("nap"),
        "nap_deadline": extra.get("nap_deadline"),
        "device": extra.get("device"),
        "thermal_health": extra.get("thermal_health"),
        "bed_now": services.bed_now(rt),
        "stale": rt.get("stale", True),
        "daemon_alive": rt.get("daemon_alive", False),
        "schedule": services.schedule_brief(repo),
        "recommendation": services.ml_recommendation(repo),
        "setpoint": services.ml_overview(repo)["setpoint"],
    }


def _enqueue(repo, ctype, payload=None):
    cid = bridge.enqueue_command(repo.conn, ctype, payload)
    return {"queued": ctype, "command_id": cid}


@app.post("/control/self-test")
def self_test_start(body: dict | None = Body(default=None), repo=Depends(repo_dep),
                    user: str = AuthDep):
    """Kick off the on-bed self-test / thermal-calibration battery (daemon runs it, pausing
    control). Body: {"mode": "full"|"gentle"|"sensing"} (default full)."""
    mode = (body or {}).get("mode", "full")
    if mode not in ("full", "gentle", "sensing"):
        mode = "full"
    return _enqueue(repo, "self_test", {"mode": mode})


@app.post("/control/self-test/cancel")
def self_test_cancel(repo=Depends(repo_dep), user: str = AuthDep):
    return _enqueue(repo, "self_test_cancel")


@app.get("/control/self-test")
def self_test_status(repo=Depends(repo_dep), user: str = AuthDep):
    """Live self-test report (progress + PASS/FAIL per check + measured calibration)."""
    return {"self_test": bridge.read_self_test(repo.conn),
            "calibration": repo.get_thermal_calibration()}


@app.post("/control/comfort-cal")
def comfort_cal_start(body: dict | None = Body(default=None), repo=Depends(repo_dep),
                      user: str = AuthDep):
    """Start the interactive in-bed comfort sweep. Optional body {"steps_f": [..]}: 2-12
    finite temperatures within the Pod's 55-110F (the daemon drives the bed to each one and
    saves the band from them, so [500] used to write the top level and a 500F band)."""
    payload = {}
    if body is not None and not isinstance(body, dict):
        raise HTTPException(422, "body must be an object")
    steps = (body or {}).get("steps_f")
    if steps not in (None, []):
        payload["steps_f"] = _comfort_steps(steps)
    return _enqueue(repo, "comfort_cal_start", payload)


COMFORT_STEP_MIN_F, COMFORT_STEP_MAX_F = 55.0, 110.0


def _comfort_steps(steps) -> list[float]:
    if not isinstance(steps, list) or not 2 <= len(steps) <= 12:
        raise HTTPException(422, "steps_f must be a list of 2-12 temperatures (F)")
    out = []
    for s in steps:
        f = finite_or_none(s) if not isinstance(s, str) else None
        if f is None or not COMFORT_STEP_MIN_F <= f <= COMFORT_STEP_MAX_F:
            raise HTTPException(
                422, f"steps_f values must be numbers within {COMFORT_STEP_MIN_F:.0f}-"
                     f"{COMFORT_STEP_MAX_F:.0f}F (got {s!r})"[:200])
        out.append(round(f, 1))
    return out


@app.post("/control/comfort-cal/rate")
def comfort_cal_rate(body: dict = Body(...), repo=Depends(repo_dep), user: str = AuthDep):
    """Rate the current comfort step: -2 too cold .. 0 just right .. +2 too warm."""
    rating = body.get("rating") if isinstance(body, dict) else None
    if rating is None:
        raise HTTPException(400, "rating required (-2..2)")
    f = finite_or_none(rating) if not isinstance(rating, str) else None
    if f is None or f != int(f) or not -2 <= f <= 2:
        raise HTTPException(422, "rating must be a whole number from -2 (too cold) to 2 (too warm)")
    return _enqueue(repo, "comfort_cal_rate", {"rating": int(f)})


@app.post("/control/comfort-cal/cancel")
def comfort_cal_cancel(repo=Depends(repo_dep), user: str = AuthDep):
    return _enqueue(repo, "comfort_cal_cancel")


@app.get("/control/comfort-cal")
def comfort_cal_status(repo=Depends(repo_dep), user: str = AuthDep):
    """Live comfort-sweep state + the saved comfort profile + the band actually in force
    (the saved one moved by the morning anchor and re-centred on your own choices)."""
    rt = bridge.read_runtime_state(repo.conn)
    try:
        from sleepctl.learning.comfort_in_force import band_in_force
        in_force = band_in_force(repo)
    except Exception:
        in_force = None
    return {"comfort_cal": (rt.get("extra") or {}).get("comfort_cal"),
            "profile": repo.get_comfort_profile(), "in_force": in_force}


class ComfortBandBody(BaseModel):
    """Direct edit of the learned comfort band. All optional -- omitted fields keep their value."""
    neutral_f: float | None = None
    cool_edge_f: float | None = None
    warm_edge_f: float | None = None
    source: str | None = None


@app.post("/control/comfort-profile")
def set_comfort_profile(body: ComfortBandBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Set the comfort band directly, without re-running the interactive sweep.

    The sweep is the right way to LEARN the band, but it needs a night and the user awake in
    bed rating steps. When the existing band is demonstrably wrong -- e.g. it excludes the
    temperature the user's own history records as their best sleep -- there has to be a way to
    correct it that does not require re-running the whole calibration. Every in-maintenance
    command is clamped to this band, so it decides the night.
    """
    cur = repo.get_comfort_profile() or {}
    prof = {
        "neutral_f": body.neutral_f if body.neutral_f is not None else cur.get("neutral_f"),
        "cool_edge_f": (body.cool_edge_f if body.cool_edge_f is not None
                        else cur.get("cool_edge_f")),
        "warm_edge_f": (body.warm_edge_f if body.warm_edge_f is not None
                        else cur.get("warm_edge_f")),
        "ratings": cur.get("ratings"),
        "source": body.source or "manual",
    }
    lo, hi = prof["cool_edge_f"], prof["warm_edge_f"]
    if lo is None or hi is None:
        raise HTTPException(status_code=400, detail="both cool_edge_f and warm_edge_f are required")
    if float(hi) < float(lo):
        raise HTTPException(status_code=400, detail="warm_edge_f must be >= cool_edge_f")
    # The device itself cannot go outside this, and a band outside it would silently do nothing.
    for k in ("neutral_f", "cool_edge_f", "warm_edge_f"):
        v = prof.get(k)
        if v is not None and not (55.0 <= float(v) <= 110.0):
            raise HTTPException(status_code=400, detail=f"{k} must be within the device range 55-110F")
    if prof.get("neutral_f") is not None:
        # Keep neutral inside its own band; a neutral outside it is not a neutral.
        prof["neutral_f"] = max(float(lo), min(float(hi), float(prof["neutral_f"])))
    repo.save_comfort_profile(prof)
    return {"ok": True, "profile": repo.get_comfort_profile()}


@app.post("/control/{action}")
def control(action: str, repo=Depends(repo_dep), user: str = AuthDep):
    # Maps the dashboard's control buttons to daemon commands. Includes the
    # Eight Sleep app's controls: power on/off the side, away mode, prime.
    mapping = {"start": "start", "pause": "pause", "resume": "resume",
               "stop": "stop", "safe-default": "safe_default",
               "power-on": "power_on", "power-off": "power_off",
               "away-on": "away_on", "away-off": "away_off", "prime": "prime"}
    if action not in mapping:
        raise HTTPException(404, "unknown control action")
    return _enqueue(repo, mapping[action])


def _log_manual_temp(repo, target_f: float) -> None:
    # logged as a MANUAL override so the ML's revealed-preference learner picks it up.
    from sleepctl.models import ActionRecord
    from sleepctl.loop.cycle import ControlCycle
    night = ControlCycle.night_date(datetime.now())
    repo.log_action(ActionRecord(date=night, action_name="manual_override",
                                 params={"target_f": target_f}, source="manual",
                                 applied=True))


@app.post("/tonight/temp")
def set_temp(body: TempBody, repo=Depends(repo_dep), user: str = AuthDep):
    _log_manual_temp(repo, body.target_f)
    p = {"target_f": body.target_f}
    if body.source:
        p["source"] = body.source
    return _enqueue(repo, "set_temp", p)


class BedPrepBody(BaseModel):
    dial: int = Field(ge=-5, le=5)


@app.post("/bed/prep")
def bed_prep(body: BedPrepBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Preheat (+) or pre-cool (-) the bed before you get in: held 90 min, then Auto
    (daemon bed_prep.py). /status ``bed_prep`` says when it is on and when it is ready."""
    if body.dial == 0:
        raise HTTPException(422, "dial must be warmer (+1 to +5) or colder (-1 to -5)")
    state = str(bridge.read_runtime_state(repo.conn).get("state") or "idle").lower()
    if state not in ("idle", "off", "stopped"):
        raise HTTPException(409, "a night is running: change the temperature instead")
    return {"ok": True, **_enqueue(repo, "bed_prep", {"dial": body.dial})}


@app.post("/bed/prep/stop")
def bed_prep_stop(repo=Depends(repo_dep), user: str = AuthDep):
    return {"ok": True, **_enqueue(repo, "bed_prep_stop")}


@app.post("/tonight/temp/nudge")
def nudge_temp(body: NudgeBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Realtime +/- adjustment (the app's fine-tune buttons). The daemon applies
    it against the current target on its next (sub-second) command poll."""
    p = {"delta_f": body.delta_f}
    if body.source:
        p["source"] = body.source
    if body.from_f is not None:
        p["from_f"] = body.from_f
    return _enqueue(repo, "nudge_temp", p)


@app.post("/tonight/mode")
def set_mode(body: ModeBody, repo=Depends(repo_dep), user: str = AuthDep):
    if body.mode not in ("auto", "manual", "view"):
        raise HTTPException(400, "mode must be auto|manual|view")
    return _enqueue(repo, "set_mode", {"mode": body.mode})


@app.post("/tonight/wake")
def set_wake(body: WakeBody, repo=Depends(repo_dep), user: str = AuthDep):
    return _enqueue(repo, "set_wake", {"wake_time": body.wake_time,
                                       "window_min": body.window_min,
                                       "vibration_power": body.vibration_power,
                                       "thermal_level": body.thermal_level,
                                       "night_type": body.night_type})


@app.delete("/tonight/wake")
def clear_wake(repo=Depends(repo_dep), user: str = AuthDep):
    return _enqueue(repo, "clear_wake")


@app.get("/tonight/plan")
def tonight_plan(repo=Depends(repo_dep), user: str = AuthDep):
    """Tonight's wake-aware, benchmark-driven sleep plan (mode, opportunity, cycles,
    sleep debt, smart-wake window, thermal strategy, literature targets)."""
    return services.sleep_plan(repo)


class NapBody(BaseModel):
    duration_min: int | None = Field(default=None, ge=5, le=240)   # e.g. 20 or 90
    # HH:MM, 24-hour (alternative to duration)
    wake_time: str | None = Field(default=None, pattern=r"^([01]?\d|2[0-3]):[0-5]\d$")


@app.post("/tonight/induce")
def induce_sleep(repo=Depends(repo_dep), user: str = AuthDep):
    """'Make me tired': run the onset-induction (warm->cool) cascade now."""
    return _enqueue(repo, "induce_sleep")


@app.post("/tonight/nap")
def start_nap(body: NapBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Start a nap: fall asleep fast, optimise the nap, wake by the deadline."""
    if not body.duration_min and not body.wake_time:
        raise HTTPException(400, "provide duration_min or wake_time")
    return _enqueue(repo, "start_nap", {"duration_min": body.duration_min,
                                        "wake_time": body.wake_time})


@app.post("/tonight/nap/preview")
def nap_preview(body: NapBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Preview the strategy for a nap length without starting it (for the UI)."""
    return services.nap_preview(body.duration_min, body.wake_time)


@app.post("/tonight/session/end")
def end_session(repo=Depends(repo_dep), user: str = AuthDep):
    """End an active induce/nap session and return to normal night control."""
    return _enqueue(repo, "end_session")


@app.get("/maintenance")
def maintenance(repo=Depends(repo_dep), user: str = AuthDep):
    """Sleep-maintenance summary: learned awakening pattern (prevention) + how recent
    awakenings were handled."""
    return services.maintenance_summary(repo)


# ------------------------------------------------------------------ data + notes
@app.get("/nights")
def nights(limit: int = 30, repo=Depends(repo_dep), user: str = AuthDep):
    return [services._night_brief(n) for n in repo.recent_nights(limit)]


@app.get("/nights/{date}")
def night(date: str, repo=Depends(repo_dep), user: str = AuthDep):
    for n in repo.recent_nights(400):
        if n.date == date:
            d = services._night_brief(n)
            d["context"] = _ctx_dict(repo.get_context(date))
            return d
    raise HTTPException(404, "night not found")


class SharedNightBody(BaseModel):
    shared: bool


@app.get("/nights/{date}/shared")
def shared_night(date: str, repo=Depends(repo_dep), user: str = AuthDep):
    """Was there a second person in the bed (learning.shared_nights)? Private: login only."""
    from sleepctl.learning import shared_nights
    return shared_nights.view(repo.conn, date)


@app.post("/nights/{date}/shared")
def mark_shared_night(date: str, body: SharedNightBody, repo=Depends(repo_dep), user: str = AuthDep):
    from sleepctl.learning import shared_nights
    try:
        return shared_nights.mark(repo.conn, date, body.shared)
    except ValueError:
        raise HTTPException(422, "date must be YYYY-MM-DD")


@app.get("/nights/{date}/samples")
def samples(date: str, repo=Depends(repo_dep), user: str = AuthDep):
    return [
        {"ts": s.timestamp.isoformat() if s.timestamp else None, "stage": s.stage.value,
         "heart_rate": s.heart_rate, "hrv": s.hrv, "bed_temp_f": s.bed_temp_f,
         "room_temp_f": s.room_temp_f}
        for s in repo.samples_for_night(date)
    ]


@app.get("/interventions")
def interventions(limit: int = 50, repo=Depends(repo_dep), user: str = AuthDep):
    return [{"ts": i.timestamp.isoformat() if i.timestamp else None,
             "state": i.state.value, "action": i.action.value,
             "magnitude_f": i.magnitude_f, "reason": i.reason}
            for i in repo.recent_interventions(limit)]


# --------------------------------------------------------- wake-up exit survey
class CheckInBody(BaseModel):
    # Bounded and finite: a NaN / 1e308 / negative rating was stored as-is and poisoned the
    # felt-vs-measured analysis and the ML reward (422 instead).
    date: str | None = None
    rested: float | None = Field(default=None, ge=0, le=10, allow_inf_nan=False)  # 0-10 rested
    grogginess: float | None = Field(default=None, ge=0, le=10,
                                     allow_inf_nan=False)       # 0-10 sleep inertia / fogginess
    daytime_energy: float | None = Field(default=None, ge=0, le=10,
                                         allow_inf_nan=False)   # 0-10 expected daytime performance
    awakenings_felt: int | None = Field(default=None, ge=0, le=20)  # how many wakes you remember
    onset_feel: str | None = None        # quick | normal | slow
    factors: dict | None = None          # caffeine/alcohol/late_work/illness/travel/stress

    @field_validator("rested", "grogginess", "daytime_energy", "awakenings_felt", mode="before")
    @classmethod
    def _finite(cls, v):
        # A NaN/Infinity must fail as a 422 whose body can be serialised: the error echoes the
        # input, and a raw NaN there made the 422 itself a 500 (JSON has no NaN).
        if isinstance(v, float) and (v != v or abs(v) == float("inf")):
            return "non-finite"
        return v


# --------------------------------------------------------- wake review (the "I'm awake" flow)
class WakeVerdict(BaseModel):
    ts: str
    verdict: str                          # yes | no | unsure


class WakeReviewBody(BaseModel):
    # Validated (422), not silently dropped: the review's own 1..5 and its five temperature
    # words (WakeReviewSheet.tsx), the same sets wake_review.RESTED_CHOICES/TEMPERATURE_CHOICES.
    night_date: str | None = None
    rested: int | None = Field(default=None, ge=1, le=5)  # 1..5, stored on the 0..10 scale
    temperature: Literal["too_cold", "bit_cold", "right", "bit_warm", "too_warm"] | None = None
    onset_feel: str | None = None         # fast | normal | slow
    note: str | None = None
    verdicts: list[WakeVerdict] | None = None

    @field_validator("rested", mode="before")
    @classmethod
    def _finite(cls, v):
        # NaN/Infinity -> a serialisable 422 (see CheckInBody._finite)
        if isinstance(v, float) and (v != v or abs(v) == float("inf")):
            return "non-finite"
        return v


@app.get("/tonight/wake-review")
def get_wake_review(date: str | None = None, repo=Depends(repo_dep), user: str = AuthDep):
    """The suspected awakenings to confirm or deny, plus any review already filed."""
    from app import wake_review
    return wake_review.review_payload(repo, date)


class RoomCheckBody(BaseModel):
    thermometer_f: float = Field(ge=40, le=100, allow_inf_nan=False)


@app.post("/room/calibrate")
def room_calibrate(body: RoomCheckBody, repo=Depends(repo_dep), user: str = AuthDep):
    """"My thermometer says X": paired with the Pod's room reading right now, it corrects the
    Pod's room sensor (sleepctl/learning/room_comfort.py: calibration)."""
    return _enqueue(repo, "room_calibrate", {"thermometer_f": float(body.thermometer_f)})


class SnoozeBody(BaseModel):
    minutes: int | None = Field(default=None, ge=1, le=30)


@app.post("/tonight/snooze")
def snooze(body: SnoozeBody | None = None, repo=Depends(repo_dep), user: str = AuthDep):
    """Snooze the wake: the bed stops vibrating and the lights and phone go quiet, then all of
    it starts again after ``minutes`` (default ``wake_snooze_min``, 9)."""
    payload = {"source": "app"}
    if body is not None and body.minutes is not None:
        payload["minutes"] = int(body.minutes)
    return _enqueue(repo, "snooze", payload)


@app.post("/tonight/alarm-off")
def alarm_off(repo=Depends(repo_dep), user: str = AuthDep):
    """Turn the ringing alarm off entirely and keep sleeping: the bed stops vibrating, the phone
    alarm stops, the wake lights go off and stay off. The session continues (no morning light,
    no "I'm awake"). Snooze is /tonight/snooze; getting up is /tonight/wake-up."""
    return _enqueue(repo, "alarm_off", {"source": "app"})


# "/tonight/wake" is taken: it SETS the wake time (line ~761). This one says you ARE awake.
@app.post("/tonight/wake-up")
def wake_up(repo=Depends(repo_dep), user: str = AuthDep):
    """End the session AND hand back the review to fill in. One button, one round trip."""
    from app import wake_review
    # "woke_up", not "end_session": this one also starts the morning light dose.
    out = _enqueue(repo, "woke_up")
    payload = wake_review.review_payload(repo)
    return {**payload, "command": out}


@app.post("/tonight/wake-review")
def post_wake_review(body: WakeReviewBody, repo=Depends(repo_dep), user: str = AuthDep):
    from app import wake_review
    data = body.model_dump()
    data["verdicts"] = [v for v in (data.get("verdicts") or [])]
    return wake_review.save_review(repo, data)


# EEG-headband ground truth: upload a scored hypnogram, compare, calibrate the stager to it.
# The file is the raw request body; ``date`` may be "auto" to file it under the controller night
# it overlaps. See app/hypnogram_upload.py and sleepctl/eval/hypnogram_import.py for formats.
def _hypnogram_call(fn, *args, **kw):
    from app.hypnogram_upload import UploadError
    try:
        return fn(*args, **kw)
    except UploadError as exc:
        raise HTTPException(exc.status, str(exc))


@app.post("/nights/{date}/hypnogram")
async def upload_hypnogram(date: str, request: Request, source: str = "", filename: str = "",
                           format: str = "auto", tz: str = "", start: str = "",
                           numeric_scheme: str = "auto", epoch_s: float = 30.0,
                           restage: bool = True, repo=Depends(repo_dep), user: str = AuthDep):
    from app import hypnogram_upload
    body = await request.body()
    return await run_in_threadpool(
        _hypnogram_call, hypnogram_upload.upload, repo, body, date=date, source=source,
        filename=filename, fmt=format, tz=tz, start=start, numeric_scheme=numeric_scheme,
        epoch_s=epoch_s, restage=restage)


@app.get("/nights/{date}/hypnogram")
def hypnogram_report(date: str, restage: bool = True, repo=Depends(repo_dep),
                     user: str = AuthDep):
    """The agreement report: EEG vs what the controller recorded and vs today's restaging."""
    from app import hypnogram_upload
    return _hypnogram_call(hypnogram_upload.report, repo, date, restage=restage)


@app.delete("/nights/{date}/hypnogram")
def hypnogram_delete(date: str, repo=Depends(repo_dep), user: str = AuthDep):
    from app import hypnogram_upload
    return _hypnogram_call(hypnogram_upload.delete, repo, date)


@app.get("/hypnograms")
def hypnogram_nights(repo=Depends(repo_dep), user: str = AuthDep):
    from app import hypnogram_upload
    return hypnogram_upload.nights(repo)


@app.get("/staging/calibration")
def staging_calibration(repo=Depends(repo_dep), user: str = AuthDep):
    from app import hypnogram_upload
    return hypnogram_upload.calibration(repo)


@app.post("/staging/calibration")
def staging_calibrate(repo=Depends(repo_dep), user: str = AuthDep):
    """Fit the personal calibration on every imported night (leave-one-night-out validated)."""
    from app import hypnogram_upload
    return hypnogram_upload.calibrate(repo)


@app.get("/checkin/status")
def checkin_status(repo=Depends(repo_dep), user: str = AuthDep):
    return services.checkin_status(repo)


@app.post("/checkin")
def submit_checkin(body: CheckInBody, repo=Depends(repo_dep), user: str = AuthDep):
    return services.submit_checkin(repo, body.model_dump())


def _ctx_dict(ctx):
    if ctx is None:
        return None
    return {k: (v.isoformat() if isinstance(v, datetime) else v)
            for k, v in vars(ctx).items()}


@app.get("/notes")
def get_notes(date: str | None = None, repo=Depends(repo_dep), user: str = AuthDep):
    if date:
        rows = repo.conn.execute("SELECT * FROM notes WHERE date=? ORDER BY id DESC",
                                 (date,)).fetchall()
    else:
        rows = repo.conn.execute("SELECT * FROM notes ORDER BY id DESC LIMIT 50").fetchall()
    return [dict(r) for r in rows]


@app.post("/notes")
def add_note(body: NoteBody, repo=Depends(repo_dep), user: str = AuthDep):
    repo.conn.execute("INSERT INTO notes (date, text, created) VALUES (?,?,?)",
                      (body.date, body.text, datetime.now(timezone.utc).isoformat()))
    repo.conn.commit()
    return {"ok": True}


# ------------------------------------------------------------------ learning
@app.get("/ml/overview")
def ml_overview(repo=Depends(repo_dep), user: str = AuthDep):
    return services.ml_overview(repo)


@app.get("/ml/recommendation")
def ml_rec(repo=Depends(repo_dep), user: str = AuthDep):
    return services.ml_recommendation(repo)


# ------------------------------------------------------------------ analytics
@app.get("/analytics/trends")
def analytics_trends(metric: str = "wake_events", window: int = 30,
                     repo=Depends(repo_dep), user: str = AuthDep):
    return services.trends(repo, metric, window)


@app.get("/analytics/effectiveness")
def analytics_eff(repo=Depends(repo_dep), user: str = AuthDep):
    return services.effectiveness(repo)


# ------------------------------------------------------------------ settings
@app.get("/settings")
def get_settings(repo=Depends(repo_dep), user: str = AuthDep):
    # Not every settings_kv row is dashboard-settings JSON: the daemon reuses this same table
    # for its own internal sentinels (e.g. LiveDashboardDaemon._persist_session_clear writes ''
    # for "daemon_session_state" to mean "no active session" -- valid for its own reader, which
    # guards on falsiness before parsing, but not valid JSON on its own). A blind json.loads over
    # every row 500'd this endpoint every single time a night/induce/nap session ended normally,
    # which is every morning. Skip whatever doesn't parse as real settings rather than crash the
    # whole page over an internal bookkeeping key that was never meant to be read from here.
    #
    # The same table also holds device credentials (wake_plug_config.config.local_key,
    # hue_config.token, calendar_config.ics_url, phone_alarm_config's ntfy topic and Pushover
    # keys, ...). Those have their own masked views (/wake/plug/config etc.); here every secret-looking key is masked at any depth, so this
    # endpoint never hands a stored credential to the browser.
    # Stored results (whole Data tab replies, app/ready_reply.py) live there too: not settings.
    rows = repo.conn.execute("SELECT key, value FROM settings_kv WHERE key NOT LIKE 'ready_reply:%' "
                             "AND key != 'drivers_analysis_v1'").fetchall()
    stored = {}
    for r in rows:
        try:
            stored[r["key"]] = _redact_secrets(json.loads(r["value"]), r["key"])
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    return {"stored": stored, "defaults": _config_defaults()}


_SECRET_KEY_RE = re.compile(r"local_key|token|secret|password|ics_url|api_key|user_key|topic|receipt",
                            re.IGNORECASE)


def _redact_secrets(value, key: str = ""):
    """Deep copy of ``value`` with every value under a secret-looking key replaced by "***"
    (an empty/null secret stays as-is so the UI can still tell "not set" from "set")."""
    if key and _SECRET_KEY_RE.search(key):
        return "***" if value not in (None, "", [], {}) else value
    if isinstance(value, dict):
        return {k: _redact_secrets(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_secrets(v) for v in value]
    return value


@app.put("/settings")
def put_settings(body: SettingsBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Store each key in settings_kv (and log the change).

    Only some keys are read back by the daemon: ``pod_guard`` and ``thermal_trial`` (plus the
    keys other endpoints own). The old Settings-page numbers -- ``neutral_temp_f``,
    ``deep_bias_temp_f``, ``wake_ramp_temp_f``, ``wake_window_min``, ``wake_vibration_power``,
    ``max_step_f``, ``hrv_target_ms``, ``wake_events_max`` -- are still accepted so an old client
    does not fail, but NOTHING APPLIES THEM: the controller runs on its config tunables, the
    learned neutral (comfort review), Autopilot's curve and the Smart Wake card's window and
    vibration. The page no longer offers them.

    Only those keys are accepted. Every other settings_kv row belongs to an endpoint that
    validates it (the plug's safety cap, Hue, the gym config...) or to the daemon itself, and a
    raw write here used to bypass all of that -- e.g. ``wake_plug_config`` with max_on_min=-1
    disabled the therapy lamp's hard on-time cap."""
    unknown = sorted(str(k) for k in body.values if k not in _SETTINGS_KEYS)
    if unknown:
        raise HTTPException(422, f"not a Settings-page key: {', '.join(unknown)[:200]} "
                                 f"(allowed: {', '.join(sorted(_SETTINGS_KEYS))})")
    for k, v in body.values.items():
        kind = _SETTINGS_KEYS[k]
        if kind is bool and not isinstance(v, bool):
            raise HTTPException(422, f"{k} must be true or false")
        if kind is float and (finite_or_none(v) is None or isinstance(v, str)):
            raise HTTPException(422, f"{k} must be a finite number")
        if k in (warm_limit.KEY, warm_limit.MORNING_KEY) and not warm_limit.valid(v):
            raise HTTPException(422, f"{k} must be 0 (off) or 65 to 95")
    for k, v in body.values.items():
        old = repo.conn.execute("SELECT value FROM settings_kv WHERE key=?", (k,)).fetchone()
        repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (k, json.dumps(v)))
        repo.conn.execute("INSERT INTO settings_changes (ts, key, old_value, new_value) "
                          "VALUES (?,?,?,?)",
                          (datetime.now(timezone.utc).isoformat(), k,
                           old["value"] if old else None, json.dumps(v)))
    repo.conn.commit()
    return {"ok": True}


#: The keys PUT /settings stores, and their type: the two toggles the Settings page edits, plus
#: the legacy numbers an old client may still send (stored, applied by nothing; see above).
_SETTINGS_KEYS: dict = {
    "pod_guard": bool, "thermal_trial": bool,
    # Simple mode (docs/SIMPLE_MODE.md): read by the daemon each minute; on unless set false.
    "simple_control": bool,
    # Your bedtime curve (dial values, read by the daemon each minute): docs/BEDTIME_CURVE.md.
    "bedtime_curve_enabled": bool,
    # Auto is never warmer than this water temperature (0 = off): docs/BED_CONTROL.md.
    warm_limit.KEY: float,
    warm_limit.MORNING_KEY: float,
    **{k: float for k in ("bedtime_get_in_dial", "bedtime_sleep_dial", "bedtime_cool_hold_min",
                          "bedtime_ramp_min", "bedtime_ready_from_hour")},
    **{k: float for k in ("neutral_temp_f", "deep_bias_temp_f", "wake_ramp_temp_f",
                          "wake_window_min", "wake_vibration_power", "max_step_f",
                          "hrv_target_ms", "wake_events_max")},
}


def _config_defaults() -> dict:
    from sleepctl.config import AppConfig
    t = AppConfig.default().tunables
    b = AppConfig.default().benchmarks
    return {
        # Config defaults, reported for reference only: a stored override of these numbers is not
        # applied (see put_settings).
        "neutral_temp_f": t.neutral_temp_f, "deep_bias_temp_f": t.deep_bias_temp_f,
        "wake_ramp_temp_f": t.wake_ramp_temp_f, "wake_window_min": t.wake_window_min,
        "wake_vibration_power": t.wake_vibration_power,
        "max_step_f": t.max_step_f, "hrv_target_ms": b.hrv_target_ms,
        "wake_events_max": b.wake_events_max,
        # Exclusive control: the daemon re-asserts its level whenever the Eight Sleep app (or
        # its schedule) writes over it. ON by default; the Settings page toggles it.
        "pod_guard": True,
        # n-of-1 randomized maintenance-temperature offset. On since 2026-09-20 to answer
        # whether cooling prevents this user's awakenings or causes them; the toggle stops it.
        "thermal_trial": bool(getattr(AppConfig.default().thermal_trial, "enabled", False)),
        # Simple mode: the bed is your temperature + a bedtime warm start + a rise for the alarm.
        "simple_control": False,
        warm_limit.KEY: warm_limit.DEFAULT_F,
        warm_limit.MORNING_KEY: warm_limit.MORNING_DEFAULT_F,
        # Your bedtime curve: cool to get in, warming while you fall asleep.
        "bedtime_curve_enabled": True,          # on for the live bed (run_daemon.py)
        "bedtime_get_in_dial": t.bedtime_get_in_dial, "bedtime_sleep_dial": t.bedtime_sleep_dial,
        "bedtime_cool_hold_min": t.bedtime_cool_hold_min, "bedtime_ramp_min": t.bedtime_ramp_min,
        "bedtime_ready_from_hour": t.bedtime_ready_from_hour,
    }


# ------------------------------------------------------------------ admin / alerts
@app.get("/admin/health")
def admin_health(repo=Depends(repo_dep), user: str = AuthDep):
    return services.data_health(repo)


@app.post("/admin/backtest")
def admin_backtest(user: str = AuthDep):
    """On-demand validation: does the closed loop beat no-control (and stay safe) on the
    response-aware model? Reassurance before trusting it overnight."""
    return services.backtest_summary()


@app.get("/admin/logs")
def admin_logs(limit: int = 50, repo=Depends(repo_dep), user: str = AuthDep):
    rows = repo.conn.execute(
        "SELECT ts, state, thermal_intent, target_temp_f, action, reason, confidence "
        "FROM decisions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = [dict(r) for r in rows]
    # Blinding: arm C annotates its own holds, which would otherwise let the running arm be read
    # straight off this log at the exact moment the user is about to rate the night. Defense in
    # depth only -- a single-user trial cannot be blinded against someone with their own logs and
    # their own bed (see sleepctl.eval.trial.scrub_arm_hints); the real protections are locking
    # the outcome before revealing and measuring how much blinding actually held.
    try:
        from sleepctl.eval.trial import scrub_arm_hints
        for r in out:
            r["reason"] = scrub_arm_hints(r.get("reason"))
    except Exception:
        pass
    return out


@app.get("/alerts")
def get_alerts(repo=Depends(repo_dep), user: str = AuthDep):
    services.generate_alerts(repo)
    return services.active_alerts(repo)


@app.post("/alerts/{alert_id}/ack")
def ack_alert(alert_id: int, repo=Depends(repo_dep), user: str = AuthDep):
    return services.acknowledge_alert(repo, alert_id)


# ---- High-leverage features: pre-emption, readiness, weather, forensics, n-of-1 ----
@app.get("/predictive/preemption")
def predictive_preemption(repo=Depends(repo_dep), user: str = AuthDep):
    return services.preemption_status(repo)


@app.get("/wearable/pipeline")
def wearable_pipeline(repo=Depends(repo_dep), user: str = AuthDep):
    """Is the armband connected, streaming, and actually consumed downstream? Never 500s."""
    try:
        return services.wearable_pipeline(repo, run_dir=_run_dir())
    except Exception as exc:
        return JSONResponse({"verdict": "unknown", "headline": f"pipeline check failed: {exc!r}",
                             "streams": [], "used": {"checks": []}})


@app.get("/morning/readiness")
def morning_readiness(repo=Depends(repo_dep), user: str = AuthDep):
    return services.morning_readiness_summary(repo)


@app.get("/weather/forecast")
def weather_forecast(repo=Depends(repo_dep), user: str = AuthDep):
    return services.weather_forecast(repo)


@app.get("/forensics/awakenings")
def forensics_awakenings(limit: int = 20, repo=Depends(repo_dep), user: str = AuthDep):
    return services.awakening_forensics_summary(repo, limit)


class ExperimentBody(BaseModel):
    name: str = "experiment"
    hypothesis: str = ""
    variable: str = ""
    metric: str = "wake_events"
    min_nights_per_arm: int = Field(default=3, ge=1, le=60)
    washout_nights: int = Field(default=1, ge=0, le=30)
    arm_a: dict = {"label": "control", "params": {}}
    arm_b: dict = {"label": "treatment", "params": {}}


@app.get("/experiments")
def experiments_list(repo=Depends(repo_dep), user: str = AuthDep):
    return services.experiments_list(repo)


@app.post("/experiments")
def experiment_create(body: ExperimentBody, repo=Depends(repo_dep), user: str = AuthDep):
    try:
        return services.experiment_create(repo, body.model_dump())
    except ValueError as exc:            # e.g. an unknown metric: the client's mistake, not a 500
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/experiments/templates")
def experiment_templates(repo=Depends(repo_dep), user: str = AuthDep):
    """Curated one-tap n-of-1 templates, each with an a-priori power estimate."""
    return services.experiment_templates(repo)


class FromTemplateBody(BaseModel):
    key: str = Field(..., max_length=40)


@app.post("/experiments/from-template")
def experiment_from_template(body: FromTemplateBody, repo=Depends(repo_dep), user: str = AuthDep):
    """One tap from the app: two cycles of 3 nights per arm with a 1-night washout (~2 weeks).
    One experiment at a time: 409 while another is running."""
    from sleepctl.experiment_templates import create_from_template
    from sleepctl.experiments import list_experiments
    if list_experiments(repo, status="active"):
        raise HTTPException(status_code=409, detail="an experiment is already running")
    try:
        return create_from_template(repo, body.key, period=3, washout=1)
    except KeyError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/experiments/{exp_id}/analyze")
def experiment_analyze(exp_id: int, repo=Depends(repo_dep), user: str = AuthDep):
    return services.experiment_analyze(repo, exp_id)


@app.post("/experiments/{exp_id}/stop")
def experiment_stop(exp_id: int, repo=Depends(repo_dep), user: str = AuthDep):
    return services.experiment_stop(repo, exp_id)


# ------------------------------------------------------------------ interpretability
@app.get("/insights/decisions")
def insights_decisions(limit: int = 50, repo=Depends(repo_dep), user: str = AuthDep):
    """Recent controller decisions as a human-readable "why it did that" timeline: state,
    intent/action, target temp, reason, and whether it actually moved the bed."""
    return services.insights_decisions(repo, limit)


@app.get("/insights/parameters")
def insights_parameters(repo=Depends(repo_dep), user: str = AuthDep):
    """What's currently learned: the active setpoint profile, measured thermal/comfort/resting
    baselines, and a couple of learner summaries — each with its value, source, and what it does."""
    return services.insights_parameters(repo)
# ---- Meta-learning: what the system has learned, across every learner, + contradiction check
@app.get("/learning/ledger")
def learning_ledger(repo=Depends(repo_dep), user: str = AuthDep):
    return services.learning_ledger_view(repo)
# ======================================================================================
# Goal #2: silent-outage detection -> Web Push. The health evaluator itself already runs
# on every /status + SSE tick (see services._status_alerts). The background watchdog
# below is the belt-and-suspenders half: it keeps evaluating on a fixed interval even
# when NO client/browser tab is open at all (the actual "6-hour silent outage" scenario
# — nobody has the dashboard open to trigger a request). It's a single daemon thread,
# not a new process, so there's nothing extra to deploy/supervise.
# ------------------------------------------------------------------------------------
import threading  # noqa: E402

_HEALTH_WATCHDOG_INTERVAL_S = 60
_health_watchdog_started = False

# TTL safety net for the cached ML recommendation (see services.cached_ml_recommendation):
# refreshed once/night by the nightly close-out, but also periodically here so a long-running
# process never shows a recommendation that's gone stale for days if close-out is ever skipped
# (daemon restart mid-night, simulator daemon, etc). This runs in this background thread, NOT on
# the request/SSE hot path, so build_status still never triggers the refit itself.
_ML_REC_REFRESH_EVERY_N_TICKS = 5  # 5 * 60s = ~5 minutes


_no_watch_gate_thread = None


def _no_watch_gate_refresh(repo) -> None:
    """Once a day (and never while a night is in session) replay the box's recorded live-feed
    nights with the Watch hidden and store whether the bed's own sensors may act
    (sleepctl/eval/no_watch_replay.py). Runs on its own thread: a few seconds a night."""
    global _no_watch_gate_thread
    t = _no_watch_gate_thread
    if t is not None and t.is_alive():
        return
    from sleepctl.eval import no_watch_replay
    from app.db import get_repo as _get_repo
    last = (no_watch_replay.load_gate(repo.conn) or {}).get("evaluated_at")
    if last:
        from datetime import datetime as _dt
        try:
            if (_dt.now() - _dt.fromisoformat(last)).total_seconds() < \
                    no_watch_replay.REFRESH_EVERY_H * 3600:
                return
        except Exception:
            pass
    if services._in_session(repo):
        return

    def _run():
        r = _get_repo()
        try:
            no_watch_replay.refresh_gate(r, no_watch_replay.default_recordings_dir())
        finally:
            r.close()
    _no_watch_gate_thread = threading.Thread(target=_run, name="no-watch-replay", daemon=True)
    _no_watch_gate_thread.start()


def _health_watchdog_loop() -> None:
    import time
    tick = 0
    while True:
        try:
            repo = get_repo()
            try:
                try:    # keep .run/verity.auto in step with the armband-backup setting
                    from app import armband_backup
                    armband_backup.sync_file(repo)
                except Exception:
                    pass
                services.evaluate_and_sync_health_alerts(repo)
                try:
                    services.wellness_nudges(repo)
                except Exception:
                    pass
                try:
                    _day_coach.send_day_nudges(repo)
                except Exception:
                    pass
                try:    # no-Watch mode: replay the box's own nights once a day, store the gate
                    _no_watch_gate_refresh(repo)
                except Exception:
                    pass
                try:    # the evening "charge your Watch" reminder (docs/NO_WATCH.md)
                    from app import battery_reminder
                    battery_reminder.tick(repo)
                except Exception:
                    pass
                try:
                    from app import day_features
                    day_features.illness_tick(repo)
                except Exception:
                    pass
                try:    # tonight's check: watch, heart rate, bed, alarm, phone link
                    from app import evening_check
                    evening_check.tick(repo)
                except Exception:
                    pass
                try:    # what quiet hours held, and the morning / evening summary
                    from app import notification_prefs
                    notification_prefs.flush(repo)
                except Exception:
                    pass
                try:    # the hub: routines due, calendar / presence notes, morning warm-up
                    from app import hub_jobs
                    hub_jobs.tick(repo)
                except Exception:
                    pass
                try:
                    # the closed loop: bind / conclude / publish experiments (cheap when idle)
                    if tick % 10 == 0:
                        from sleepctl.insight import loop as _insight_loop
                        _insight_loop.tick(repo)
                except Exception:
                    pass
                try:    # keep each night's facts before the detailed records are pruned
                    if tick % scorecard_api.EVERY_N_TICKS == 0:
                        scorecard_api.tick(repo)
                except Exception:
                    pass
                tick += 1
                if tick % _ML_REC_REFRESH_EVERY_N_TICKS == 0:
                    from app import read_worker
                    if read_worker.submit({"job": "ml_rec"}, lambda ok: None) is None:
                        services.refresh_ml_recommendation_cache(repo)
            finally:
                repo.close()
        except Exception:
            pass  # never let the watchdog thread die on a transient DB/import hiccup
        try:
            _ensure_watchdog_code_current()
        except Exception:
            pass
        time.sleep(_HEALTH_WATCHDOG_INTERVAL_S)


def _ensure_watchdog_code_current() -> None:
    """Ask a watchdog that is running OLD code to restart itself onto the script on disk. The
    watchdog's own change detection only exists in code the running process may not have (the
    08-28 cadence change sat undeployed for eleven days for exactly that reason), so the check
    lives here, in a process the self-update DOES restart. Same flag file the
    ``/diag/action/restart-watchdog`` endpoint writes; ``app.watchdog_code`` holds the safety
    guard and the rate limit."""
    from app.watchdog_code import maybe_request_restart
    from app.diagnostics import _repo_root
    outcome = maybe_request_restart(_repo_root(), _run_dir())
    if outcome == "requested":
        print("watchdog-code: running watchdog is stale -- requested a watchdog self-restart", flush=True)
        try:
            repo = get_repo()
            try:
                repo.log_event("remote_action", "warn", "restart_watchdog_request",
                               "watchdog is running stale code; requested a self-restart", {"target": "watchdog"})
            finally:
                repo.close()
        except Exception:
            pass


def _start_health_watchdog() -> None:
    global _health_watchdog_started
    if _health_watchdog_started:
        return
    _health_watchdog_started = True
    t = threading.Thread(target=_health_watchdog_loop, name="health-watchdog", daemon=True)
    t.start()


# ------------------------------------------------------------------------------ push
class PushSubscribeBody(BaseModel):
    endpoint: str
    keys: dict  # {"p256dh": ..., "auth": ...}


@app.get("/push/vapid-public-key")
def push_vapid_public_key():
    """Public info only — no auth required so the "Enable alerts" button can fetch the
    key before the user necessarily has a session (mirrors how service workers fetch
    manifest.json unauthenticated)."""
    return services.vapid_public_key()


@app.post("/push/subscribe")
def push_subscribe(body: PushSubscribeBody, repo=Depends(repo_dep), user: str = AuthDep):
    keys = body.keys or {}
    return services.add_push_subscription(repo, body.endpoint, keys.get("p256dh", ""),
                                          keys.get("auth", ""))


@app.post("/push/unsubscribe")
def push_unsubscribe(body: dict = Body(...), repo=Depends(repo_dep), user: str = AuthDep):
    return services.remove_push_subscription(repo, body.get("endpoint", ""))


class ApnsRegisterBody(BaseModel):
    token: str = Field(..., min_length=64, max_length=200)
    env: str = "production"


@app.post("/push/apns/register")
def push_apns_register(body: ApnsRegisterBody, repo=Depends(repo_dep), user: str = AuthDep):
    """The iPhone app's APNs device token (hex). Every alert then also goes to the phone as an
    Apple push (see app/apns.py); nothing is sent until the box has an APNs key configured."""
    from app import apns
    try:
        return apns.register(repo.conn, body.token, body.env)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/push/apns/live-activity")
def push_apns_live_activity(body: ApnsRegisterBody, repo=Depends(repo_dep), user: str = AuthDep):
    """The night Live Activity's own push token: the box keeps the lock screen, Dynamic Island
    and StandBy current overnight and ends the activity in the morning."""
    from app import apns
    try:
        return apns.register_live_activity(repo.conn, body.token, body.env)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/push/apns/unregister")
def push_apns_unregister(body: ApnsRegisterBody, repo=Depends(repo_dep), user: str = AuthDep):
    from app import apns
    apns.unregister(repo.conn, body.token)
    return {"ok": True}


@app.get("/push/apns/status")
def push_apns_status(repo=Depends(repo_dep), user: str = AuthDep):
    """Presence only: key configured, registered device count, HTTP/2 available."""
    from app import apns
    return apns.status(repo.conn)
class ShiftPlanBody(BaseModel):
    shift_h: float = Field(..., ge=-14, le=14, allow_inf_nan=False)  # + = destination ahead (east)
    depart: str                                                        # YYYY-MM-DD
    sleep_h: float = Field(default=8.0, ge=4, le=11, allow_inf_nan=False)
    save: bool = True


@app.post("/circadian/shift-plan")
def circadian_shift_plan(body: ShiftPlanBody, repo=Depends(repo_dep), user: str = AuthDep):
    """Travel / schedule-shift plan with light timing (sleepctl.learning.shift_plan), anchored on
    the body-clock model's CBTmin when it has run. ``save`` makes it the active plan: on the
    days before you leave, the bed's no-alarm wake follows it."""
    from datetime import date as _date
    try:
        depart = _date.fromisoformat(body.depart[:10])
    except ValueError:
        raise HTTPException(status_code=422, detail="depart must be YYYY-MM-DD")
    return services.shift_plan_build(repo, body.shift_h, depart, body.sleep_h, body.save)


@app.get("/circadian/shift-plan")
def circadian_shift_plan_get(repo=Depends(repo_dep), user: str = AuthDep):
    from sleepctl.learning import shift_plan
    return {"plan": shift_plan.active(repo.conn)}


@app.delete("/circadian/shift-plan")
def circadian_shift_plan_clear(repo=Depends(repo_dep), user: str = AuthDep):
    from sleepctl.learning import shift_plan
    shift_plan.clear(repo.conn)
    return {"ok": True}


# ---- Circadian phase model + OAuth-free calendar ingest (#10) ----
@app.get("/circadian")
def circadian(repo=Depends(repo_dep), user: str = AuthDep):
    """Circadian phase estimate (habitual sleep window + midpoint, recent phase shift) and the
    derived wake-maintenance zone — grounded in the user's own recent sleep history."""
    return services.circadian_view(repo)


class CalendarConfigBody(BaseModel):
    enabled: bool | None = None
    ics_url: str | None = None   # secret read-only ICS URL (user data — never hardcoded/logged)


@app.get("/calendar/config")
def calendar_config(repo=Depends(repo_dep), user: str = AuthDep):
    """Whether an ICS feed is configured (URL is masked, never echoed in full)."""
    return services.calendar_config_view(repo)


@app.put("/calendar/config")
def calendar_config_update(body: CalendarConfigBody, repo=Depends(repo_dep), user: str = AuthDep):
    return services.calendar_config_update(repo, body.model_dump(exclude_unset=True))


@app.get("/calendar/events")
def calendar_events(repo=Depends(repo_dep), user: str = AuthDep):
    """Upcoming events parsed from the last cached ICS fetch (no network hit)."""
    return services.calendar_events_view(repo)


@app.post("/calendar/refresh")
def calendar_refresh(repo=Depends(repo_dep), user: str = AuthDep):
    """Force a re-fetch of the configured ICS feed now."""
    return services.calendar_refresh(repo)
# ---- Standing efficacy trial: "does the controller help?" (opt-in, default OFF) ----
class EfficacyConfigBody(BaseModel):
    enabled: bool | None = None
    block_nights: int | None = Field(default=None, ge=1, le=60)   # (1e30 overflowed SQLite)


@app.get("/efficacy")
def efficacy_status(repo=Depends(repo_dep), user: str = AuthDep):
    """Standing-trial status: current config + the CONTROLLED-vs-HELD analysis so far."""
    return services.efficacy_status(repo)


@app.get("/efficacy/config")
def efficacy_config(repo=Depends(repo_dep), user: str = AuthDep):
    return services.efficacy_config_view(repo)


@app.put("/efficacy/config")
def efficacy_config_update(body: EfficacyConfigBody, repo=Depends(repo_dep), user: str = AuthDep):
    return services.efficacy_config_update(repo, body.model_dump(exclude_none=True))
# ---- Safety/quality: data-quality gate + decision guardrail ----
@app.get("/safety/data-quality")
def safety_data_quality(repo=Depends(repo_dep), user: str = AuthDep):
    """Live data-quality-gate state: trust score, top reason, and whether it's forcing a HOLD."""
    return services.data_quality_status(repo)


@app.get("/safety/guardrail")
def safety_guardrail(repo=Depends(repo_dep), user: str = AuthDep):
    """Live decision-guardrail state: current findings and whether a CRITICAL one is forcing
    a safe hold."""
    return services.guardrail_status(repo)


# ---- structured event log: "what happened and when" as one query, not a log grep ----
@app.get("/diag/events")
def diag_events(token: str = "", limit: int = 200, category: str = "", severity: str = "",
                since: str = "", repo=Depends(repo_dep)):
    """Remote structured-incident-timeline pull: the daemons' events table, filterable by
    category / severity / a minimum ISO ``since`` timestamp.

    SAME token gating as ``/diag`` (secret ``DIAG_TOKEN`` env, constant-time compare, 404 when
    missing/wrong/disabled — invisible to scanners). Complements ``/diag``'s log tails with a
    structured, queryable event timeline instead of unstructured text."""
    expected = os.environ.get("DIAG_TOKEN")
    if not expected or not token or not _secret_eq(token, expected):
        raise HTTPException(404, "not found")

    return repo.recent_events(
        limit=limit,
        category=category or None,
        severity=severity or None,
        since_iso=since or None,
    )


def _diag_token_ok(request: Request, token: str) -> bool:
    """DIAG_TOKEN as ``?token=`` or as an ``X-Diag-Token`` header (a header can be supplied by
    a secrets store without the value ever appearing in a URL or a log)."""
    expected = os.environ.get("DIAG_TOKEN")
    presented = token or request.headers.get("x-diag-token") or ""
    return bool(expected and presented and _secret_eq(presented, expected))


@app.get("/diag/night")
def diag_night(request: Request, date: str = "", token: str = "", repo=Depends(repo_dep)):
    """One night's audit: our stager minute by minute beside Eight Sleep / Apple / AutoSleep /
    OpenVitals, the controller's states and levels, and the steering ledger. Personal data:
    token-gated like ``/diag`` (404 when missing/wrong), never in the public snapshot."""
    if not _diag_token_ok(request, token):
        raise HTTPException(404, "not found")
    from datetime import date as _date, datetime as _dt, timedelta as _td
    from app.night_audit import night_audit
    nd = date or (_dt.now() - _td(hours=12)).date().isoformat()
    try:
        _date.fromisoformat(nd)
    except ValueError:
        raise HTTPException(400, "date must be YYYY-MM-DD")
    return night_audit(repo.conn, nd)


@app.post("/diag/action/staging-refit")
def diag_staging_refit(request: Request, token: str = ""):
    """Run the morning staging pass now (consensus + live-stager re-tuning) in the background.
    Token-gated like /diag. Returns at once; results show in the health snapshot."""
    if not _diag_token_ok(request, token):
        raise HTTPException(404, "not found")
    from app.apple_health import kick_consensus
    return {"ok": True, "consensus": kick_consensus(force=True)}


@app.get("/diag/thermal-samples")
def diag_thermal_samples(token: str = "", limit: int = 500, repo=Depends(repo_dep)):
    """Remote pull of the timestamped thermal-response dataset (bed actively heating/cooling),
    for off-box fine-tuning of the controller's lead-time / pre-compensation model.

    SAME token gating as ``/diag`` (secret ``DIAG_TOKEN`` env, constant-time compare, 404 when
    missing/wrong/disabled — invisible to scanners). ``limit`` defaults to 500, capped at 5000."""
    expected = os.environ.get("DIAG_TOKEN")
    if not expected or not token or not _secret_eq(token, expected):
        raise HTTPException(404, "not found")

    from app import bridge
    limit = max(1, min(limit, 5000))
    return bridge.recent_thermal_samples(repo.conn, limit=limit)


@app.get("/diag/sensor-history")
def diag_sensor_history(token: str = "", limit: int = 500, since: str = "", repo=Depends(repo_dep)):
    """Remote pull of the accumulated phone/independent-sensor (accelerometer-derived BCG)
    history -- unlike ``live_sensor`` (a singleton overwritten on every /bcg/ingest for the
    daemon's real-time fusion), ``sensor_samples`` accumulates every ingested sample, for
    off-box model training / nightly learning.

    SAME token gating as ``/diag`` (secret ``DIAG_TOKEN`` env, constant-time compare, 404 when
    missing/wrong/disabled -- invisible to scanners). ``limit`` defaults to 500, capped at 5000.
    Optional ``since`` (ISO timestamp) restricts to rows at or after it."""
    expected = os.environ.get("DIAG_TOKEN")
    if not expected or not token or not _secret_eq(token, expected):
        raise HTTPException(404, "not found")

    from app import bridge
    limit = max(1, min(limit, 5000))
    return bridge.recent_sensor_samples(repo.conn, limit=limit, since=since or None)


@app.get("/diag/inventory")
def diag_inventory(request: Request, token: str = "", repo=Depends(repo_dep)):
    """Row counts per month (and source) of every training-data table, and which archived
    sensor rows were restored. Token-gated like /diag (404 when missing/wrong)."""
    if not _diag_token_ok(request, token):
        raise HTTPException(404, "not found")
    return bridge.data_inventory(repo.conn)


@app.get("/diag/rr-history")
def diag_rr_history(token: str = "", minutes: float = 720.0, repo=Depends(repo_dep)):
    """Remote pull of the RAW beat-to-beat RR-interval series (the personal-model training data).

    ``sensor_samples`` keeps only a derived RMSSD scalar per batch; this returns the underlying
    intervals, from which any HRV metric can be recomputed. Same token gating as ``/diag``
    (secret ``DIAG_TOKEN``, constant-time compare, 404 when missing/wrong so it's invisible to
    scanners). ``minutes`` is the trailing window, capped at 30 days."""
    expected = os.environ.get("DIAG_TOKEN")
    if not expected or not token or not _secret_eq(token, expected):
        raise HTTPException(404, "not found")

    from app import bridge
    minutes = max(1.0, min(float(minutes), 60.0 * 24 * 30))
    series = bridge.recent_rr_intervals(repo.conn, minutes=minutes, max_rows=200000)
    return {"n": len(series), "minutes": minutes, "rr": series}


# ---------------------------------------------------------------- remote deep-dive (token-gated)
# Two "give me the exact data, not a summary" tools for the maintainer, gated identically to
# /diag (secret DIAG_TOKEN, 404 on missing/wrong token so it's invisible to scanners). /diag's
# DIAGNOSIS block is a curated, aggregated verdict; these exist for when that's not enough and
# the maintainer needs the raw material themselves — an exact log slice, or a live device
# round-trip that bypasses whatever runtime_state currently says.
def _diag_gate(token: str) -> None:
    expected = os.environ.get("DIAG_TOKEN")
    if not expected or not token or not _secret_eq(token, expected):
        raise HTTPException(404, "not found")


# file -> real filename in .run/ (see scripts/windows-{dashboard,watchdog}.ps1 for what writes
# each one). Whitelisted on purpose -- no arbitrary path is ever accepted, so there's no
# traversal surface even though this is a public (token-gated) endpoint.
_DIAG_LOG_FILES = {
    "daemon": "daemon.log",
    "daemon-prev": "daemon.prev.log",
    "daemon-err": "daemon.err",
    "daemon-crash": "daemon-crash.log",
    "watchdog": "watchdog.log",
    "api": "api.log",
    "api-err": "api.err",
    "web": "web.log",
    "web-build": "web-build.log",
}
_DIAG_LOGS_MAX_LINES = 1000
_DIAG_LOGS_MAX_BYTES = 200 * 1024  # ~200KB response cap


def _tail_lines_raw(path: str, n: int) -> list[str] | None:
    """Like ``_tail`` but returns the raw list of lines (not a joined/summarized string), and
    None (not a placeholder string) when the file doesn't exist -- callers decide how to render
    "not found" for their format."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.readlines()[-n:]
    except FileNotFoundError:
        return None
    except Exception:
        return None


@app.get("/diag/logs")
def diag_logs(token: str = "", file: str = "daemon", lines: int = 100, grep: str = ""):
    """Raw, filtered log tail -- the deliberately UN-summarized counterpart to /diag: exactly
    the bytes from the file, never paraphrased. Gated exactly like /diag (404 on missing/wrong
    ``DIAG_TOKEN``).

    Params:
      - ``file``: one of daemon | daemon-err | daemon-crash | watchdog | api | api-err | web |
        web-build (whitelisted -> mapped to the real filename in .run/; no arbitrary paths).
      - ``lines``: how many lines to read from the end of the file before filtering (default
        100, capped at 1000).
      - ``grep``: optional case-insensitive filter applied to that tail window. Tried as a
        Python regex (``re.IGNORECASE``) first; if it doesn't compile, falls back to a plain
        case-insensitive substring match so a literal string like "[WARN]" always works.

    Returns the matching lines verbatim as ``text/plain`` (never JSON-wrapped, never
    truncated-per-line) -- capped at ~200KB total so a huge/greedy request can't blow up the
    response. "(file not found)" / "(no matching lines)" placeholders make an empty result
    unambiguous."""
    _diag_gate(token)
    if file not in _DIAG_LOG_FILES:
        raise HTTPException(
            400, f"file must be one of: {', '.join(sorted(_DIAG_LOG_FILES))}"
        )
    n = max(1, min(int(lines), _DIAG_LOGS_MAX_LINES))
    path = os.path.join(_run_dir(), _DIAG_LOG_FILES[file])
    raw = _tail_lines_raw(path, n)
    if raw is None:
        return PlainTextResponse("(file not found)")

    if grep:
        try:
            matcher = re.compile(grep, re.IGNORECASE).search
        except re.error:
            needle = grep.lower()
            matcher = lambda ln, _needle=needle: _needle in ln.lower()  # noqa: E731
        raw = [ln for ln in raw if matcher(ln)]

    if not raw:
        return PlainTextResponse("(no matching lines)")

    out = "".join(raw)
    encoded = out.encode("utf-8", errors="replace")
    if len(encoded) > _DIAG_LOGS_MAX_BYTES:
        out = "(truncated to the last 200KB)\n" + encoded[-_DIAG_LOGS_MAX_BYTES:].decode(
            "utf-8", errors="ignore"
        )
    return PlainTextResponse(out)


def _diag_probe_result(ok: bool, error: str | None = None, latency_ms: float | None = None,
                       device: dict | None = None, frame: dict | None = None,
                       note: str | None = None) -> dict:
    return {"ok": ok, "error": error, "latency_ms": latency_ms, "device": device,
            "frame": frame, "note": note}


async def _run_diag_probe() -> dict:
    """The actual probe coroutine: connect -> timed update -> read -> close. Isolated from the
    sync endpoint so it can be driven by asyncio.wait_for with a hard timeout."""
    from sleepctl.adapters.credentials import load_credentials

    creds = load_credentials()
    if not creds.is_complete():
        return _diag_probe_result(
            False, error="no Eight Sleep credentials configured "
            "(EIGHTSLEEP_EMAIL/EIGHTSLEEP_PASSWORD not set and no credentials.json)",
            note="never attempted a connection")

    try:
        from sleepctl.adapters.eightsleep_cloud import EightSleepClient
    except Exception as exc:
        return _diag_probe_result(False, error=f"pyEight import failed: {exc}")

    client = EightSleepClient(creds.email, creds.password, creds.timezone, creds.side,
                              creds.client_id, creds.client_secret)
    try:
        await client.connect()
        t0 = time.monotonic()
        await client.update()
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)

        frame = client.read_frame()
        device = client.device_status()
        return _diag_probe_result(
            True, latency_ms=latency_ms,
            device={"online": device.get("online"), "has_water": device.get("has_water"),
                    "priming": device.get("priming"), "needs_priming": device.get("needs_priming")},
            frame={
                "heart_rate": frame.heart_rate, "hrv": frame.hrv,
                "respiratory_rate": frame.respiratory_rate,
                "stage": frame.stage.value if frame.stage is not None else None,
                "bed_temp_f": frame.bed_temp_f, "presence": frame.presence,
                "device_level": frame.device_level, "target_level": frame.target_level,
                "data_age_seconds": frame.data_age_seconds,
            },
            note="read-only: opened a brief separate cloud session distinct from the daemon's; "
                 "sent no device command",
        )
    except Exception as exc:
        return _diag_probe_result(False, error=f"{type(exc).__name__}: {exc}")
    finally:
        try:
            await client.close()
        except Exception:
            pass  # never let a close-time error mask (or crash past) the probe's real result


async def _run_alarm_probe() -> dict:
    """Can this account still write the Pod's alarm? Opens its own brief session, like the
    read probe, and asks the server rather than inferring from what the app UI shows."""
    from sleepctl.adapters.credentials import load_credentials

    creds = load_credentials()
    if not creds.is_complete():
        return {"ok": False, "writable": False,
                "detail": "no Eight Sleep credentials configured", "remedy": None}
    try:
        from sleepctl.adapters.eightsleep_cloud import EightSleepClient
    except Exception as exc:
        return {"ok": False, "writable": False, "detail": f"pyEight import failed: {exc}",
                "remedy": None}

    client = EightSleepClient(creds.email, creds.password, creds.timezone, creds.side,
                              creds.client_id, creds.client_secret)
    try:
        await client.connect()
        inner = getattr(client, "_client", None) or getattr(client, "client", None) or client
        probe = getattr(inner, "probe_alarm_capability", None)
        if probe is None:
            return {"ok": False, "writable": False,
                    "detail": "this client build has no alarm probe", "remedy": None}
        return await probe()
    except Exception as exc:
        return {"ok": False, "writable": False,
                "detail": f"{type(exc).__name__}: {exc}", "remedy": None}
    finally:
        try:
            await client.close()
        except Exception:
            pass


@app.get("/diag/alarm-probe")
def diag_alarm_probe(token: str = ""):
    """Does the Pod's alarm API still accept a write from this account?

    Eight Sleep put alarm editing behind a subscription IN THE APP. That says nothing about the
    API — a paywall enforced in the UI leaves the endpoint working, and this controller has always
    gone straight to the API with the owner's own credentials rather than through the app. Rather
    than guess, this attempts the write and reports what the server actually said.

    The attempt is a NO-OP: the existing alarm is read and PUT back byte-for-byte, so nothing
    about the alarm changes while write access is proven either way. Gated exactly like /diag."""
    _diag_gate(token)
    try:
        result = asyncio.run(asyncio.wait_for(_run_alarm_probe(), timeout=_DIAG_PROBE_TIMEOUT_S))
    except asyncio.TimeoutError:
        result = {"ok": False, "writable": False,
                  "detail": f"alarm probe timed out after {_DIAG_PROBE_TIMEOUT_S:.0f}s",
                  "remedy": None}
    except Exception as exc:
        result = {"ok": False, "writable": False,
                  "detail": f"{type(exc).__name__}: {exc}", "remedy": None}
    return JSONResponse(result)


_DIAG_PROBE_TIMEOUT_S = 20.0


@app.get("/diag/preflight")
def diag_preflight(token: str = "", sensor: int = 1, format: str = "",
                   repo=Depends(repo_dep)):
    """GO / NO-GO for tonight — the same verdict ``sleepctl preflight`` prints, over HTTP.

    ``/diag`` answers "what is wrong"; this answers "can it do its job tonight", which is a
    different question with a different answer. DEGRADED spans both "the web UI is down" and "the
    bed is being sent no commands at all", and a HEALTHY box in dry-run mode steers nothing while
    every check stays green. Existing as an endpoint means the answer is reachable from a phone
    without shelling into the host — which is the situation this is actually needed in.

    ``?sensor=0`` for a Pod-only night (a silent Verity stops being blocking). ``?format=json``
    (default) returns the structured report; anything else renders the text form. Gated exactly
    like ``/diag`` (404 on a missing/wrong ``DIAG_TOKEN``); operational metadata only, no
    biometrics. Read-only — it runs the diagnostic battery and reads the DB, nothing else."""
    _diag_gate(token)
    from app.diagnostics import run_diagnostics
    from sleepctl.preflight import evaluate, format_report

    # Reuse ONE battery for both the checks and the verdict derived from them, so the two can
    # never disagree, and a request costs one battery rather than two.
    checks = (run_diagnostics(repo, run_dir=_run_dir()) or {}).get("checks") or []
    rep = evaluate(repo, want_sensor=bool(sensor), checks=checks)
    if format and format != "json":
        return PlainTextResponse(format_report(rep))
    return JSONResponse(rep.to_dict())


@app.get("/diag/probe")
def diag_probe(token: str = ""):
    """A fresh, READ-ONLY Eight Sleep cloud round-trip -- bypasses the daemon's (possibly
    stale) ``runtime_state`` entirely, so it answers "is the cloud/device actually responding
    right now?" independent of whatever the daemon last published. It opens its own brief,
    separate cloud session (distinct from the daemon's persistent one) -- fine, since it's
    read-only: connect() -> timed update() -> read_frame()/device_status() -> close().

    NEVER sends a device command (no set_heating_level / turn_on / prime / anything that
    writes) -- purely observational. Gated exactly like /diag (404 on missing/wrong
    ``DIAG_TOKEN``). Defensive by construction: the whole round-trip runs under a hard
    ``asyncio.wait_for`` timeout so a cloud hang can't wedge the request, ``close()`` always
    runs (in a ``finally``), and every failure mode (missing creds, pyEight not installed, a
    cloud/auth error, a timeout) returns ``{"ok": false, "error": ...}`` -- this endpoint is
    designed to never 500.

    Returns JSON: ``{ok, latency_ms, error, device: {online, has_water, priming,
    needs_priming}, frame: {heart_rate, hrv, respiratory_rate, stage, bed_temp_f, presence,
    device_level, target_level, data_age_seconds}, note}`` -- frame/device fields are None
    when the underlying pyEight property wasn't available, so absence is visible rather than
    silently dropped."""
    _diag_gate(token)
    try:
        result = asyncio.run(asyncio.wait_for(_run_diag_probe(), timeout=_DIAG_PROBE_TIMEOUT_S))
    except asyncio.TimeoutError:
        result = _diag_probe_result(
            False, error=f"probe timed out after {_DIAG_PROBE_TIMEOUT_S:.0f}s")
    except Exception as exc:
        result = _diag_probe_result(False, error=f"probe failed: {type(exc).__name__}: {exc}")
    return JSONResponse(result)


# ---- diagnostics: web-facing summary ----
# Auth-gated (dashboard login cookie via AuthDep) counterparts to /diag + /diag/events, meant
# for the logged-in owner's web app (persistent health badge + /diagnostics page) -- NOT the
# DIAG_TOKEN gate, which the browser doesn't have. Kept at this end-of-file seam so it merges
# cleanly alongside the other diag work happening in parallel.
@app.get("/diagnostics")
def diagnostics_summary(repo=Depends(repo_dep), user: str = AuthDep):
    """The same self-diagnosis battery ``/diag?format=json`` returns, but gated by the normal
    dashboard session cookie instead of ``DIAG_TOKEN`` -- what the web app's health badge and
    ``/diagnostics`` page poll. Never 500s: any failure in the diagnostics engine itself is
    caught and reported as a DOWN verdict with the error as a single check, rather than
    raising past this endpoint."""
    try:
        from app.diagnostics import run_diagnostics
        report = run_diagnostics(repo, run_dir=_run_dir())
        return JSONResponse(report)
    except Exception as exc:  # the diagnostics engine is itself defensive; this is a last resort
        return JSONResponse({
            "verdict": "DOWN",
            "headline": f"diagnostics engine crashed: {exc}",
            "primary_remedy": "check the API's own logs; the diagnostics battery failed to run",
            "checks": [{
                "id": "diagnostics_engine", "title": "Diagnostics engine", "status": "fail",
                "detail": f"{type(exc).__name__}: {exc}", "remedy": None,
            }],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "version": {"sha": None, "branch": None},
        })


@app.get("/diagnostics/events")
def diagnostics_events(limit: int = 200, category: str = "", severity: str = "", since: str = "",
                       repo=Depends(repo_dep), user: str = AuthDep):
    """Auth-gated counterpart to ``/diag/events`` (session cookie, not ``DIAG_TOKEN``) for the
    web diagnostics page's recent-events list. ``repo.recent_events`` already never raises
    (returns ``[]`` on error); this wrapper just adds a belt-and-suspenders try/except so a
    bad query param can never turn into a 500."""
    try:
        return repo.recent_events(
            limit=limit, category=category or None, severity=severity or None,
            since_iso=since or None,
        )
    except Exception:
        return []


# ==============================================================================================
# ---- diagnostics: one-click repair / remote recovery / morning report ----
# Everything below is gated exactly like /diag / /diag/logs / /diag/probe (secret DIAG_TOKEN,
# constant-time compare via ``_diag_gate``, 404 on missing/wrong token -- invisible to
# scanners), with one extra rule for the remote-ACTION endpoints: every parameter is checked
# against a hardcoded allowlist (400 on anything else) and every action is logged to the
# structured events table (``category="remote_action"``) for an audit trail. No arbitrary
# command execution, no path parameters, no shell -- only fixed flag-file writes and fixed safe
# command enqueues (``sleepctl.repair.SAFE_REPAIR_COMMANDS`` / ``bridge.VALID_COMMANDS``).
# ==============================================================================================
@app.post("/diag/repair")
def diag_repair(token: str = "", repo=Depends(repo_dep)):
    """One-click repair: runs the small, safe, idempotent self-healing battery from
    ``sleepctl.repair`` (the SAME logic the standalone ``sleepctl repair`` CLI uses) --
    (a) clears a stuck pending-commands queue, (b) re-enqueues a ``prime``/``safe_default`` if
    the device looks stuck, (c) requests a daemon restart via the ``.run/restart.request``
    protocol if its heartbeat is stale, (d) clears a stale ``.run/watchdog.alert`` only when
    nothing currently looks like it's storming. Returns a JSON report with one
    ``{action, done, detail}`` entry per sub-action. Every sub-action only ever enqueues a
    command from ``sleepctl.repair.SAFE_REPAIR_COMMANDS`` (a subset of ``bridge.VALID_COMMANDS``)
    or writes the two well-known ``.run`` flag files the watchdog already consumes -- never an
    arbitrary/unsafe device command. Safe to call repeatedly (each action is independently
    idempotent; see ``sleepctl/repair.py``)."""
    _diag_gate(token)
    from sleepctl.repair import run_repair

    report = run_repair(repo.conn, _run_dir())
    try:
        done = [a["action"] for a in report["actions"] if a["done"]]
        repo.log_event("repair", "info", "diag_repair", "one-click repair run",
                       {"actions_done": done})
    except Exception:
        pass  # the events log is best-effort; must never break the repair response
    report["verify_with"] = _verify_with(token)  # append-only: act -> re-fetch /diag/all to confirm
    return report


# Hardcoded allowlists -- the ONLY values these remote-action endpoints will ever accept.
_RESTART_TARGETS = {"daemon", "api", "web", "all"}


@app.post("/diag/action/restart")
def diag_action_restart(token: str = "", target: str = "", repo=Depends(repo_dep)):
    """Token-gated remote recovery: request a component restart WITHOUT RDP/SSH. Writes
    ``.run/restart.request`` = ``target`` -- the ONLY mechanism this API uses to restart
    anything; it never kills a process itself. The already-deployed
    ``scripts/windows-watchdog.ps1`` polls for this file each supervise tick, force-stops the
    named component's process(es), deletes the flag, then lets its normal (storm-aware)
    supervise loop bring it back up.

    ``target`` MUST be one of daemon|api|web|all (hardcoded allowlist) -- anything else is a
    400, not a passthrough. Gated identically to ``/diag`` (404 on missing/wrong token)."""
    _diag_gate(token)
    if target not in _RESTART_TARGETS:
        raise HTTPException(400, f"target must be one of: {', '.join(sorted(_RESTART_TARGETS))}")

    run = _run_dir()
    try:
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "restart.request"), "w", encoding="utf-8") as fh:
            fh.write(target)
    except Exception as exc:
        raise HTTPException(500, f"could not write restart.request: {exc}") from exc

    try:
        repo.log_event("remote_action", "warn", "restart_request",
                       f"remote restart requested: target={target}", {"target": target})
    except Exception:
        pass
    return {"requested": target, "verify_with": _verify_with(token)}  # append-only retrofit


@app.post("/diag/action/restart-watchdog")
def diag_action_restart_watchdog(token: str = "", repo=Depends(repo_dep)):
    """Token-gated remote reload of the WATCHDOG ITSELF -- the one thing the per-component
    ``/diag/action/restart`` can't do (it cycles api/web/daemon, but not the supervisor, so a
    change to ``scripts/windows-watchdog.ps1`` needs a manual kill without this). Writes
    ``.run/restart.request`` = ``watchdog``; the watchdog's ``Handle-RestartRequest`` consumes it
    each supervise tick and exits non-zero so its Scheduled Task ("SleepController",
    RestartCount 999) relaunches a fresh watchdog from disk on the new code. This API never kills
    a process itself -- it only writes the one flag file. Gated identically to ``/diag`` (404 on
    missing/wrong token)."""
    _diag_gate(token)
    run = _run_dir()
    try:
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "restart.request"), "w", encoding="utf-8") as fh:
            fh.write("watchdog")
    except Exception as exc:
        raise HTTPException(500, f"could not write restart.request: {exc}") from exc

    try:
        repo.log_event("remote_action", "warn", "restart_watchdog_request",
                       "remote watchdog self-restart requested", {"target": "watchdog"})
    except Exception:
        pass
    return {"requested": "watchdog", "verify_with": _verify_with(token)}  # append-only retrofit


@app.post("/diag/action/reconnect")
def diag_action_reconnect(token: str = "", repo=Depends(repo_dep)):
    """Token-gated remote recovery: enqueue a benign ``safe_default`` re-init so a wedged Eight
    Sleep cloud session gets re-established on the daemon's next control tick -- no restart, no
    interruption of the daemon process itself, just the same command an idle/paused bed already
    accepts. De-duped against an already-pending ``safe_default`` so repeated calls (e.g. an
    impatient maintainer double-tapping the button) don't pile up the queue. Gated identically
    to ``/diag``."""
    _diag_gate(token)
    existing = repo.conn.execute(
        "SELECT 1 FROM commands WHERE type='safe_default' AND status='pending' LIMIT 1"
    ).fetchone()
    if existing:
        command_id = None
        detail = "a 'safe_default' command is already pending; not duplicating"
    else:
        command_id = bridge.enqueue_command(repo.conn, "safe_default")
        detail = "enqueued 'safe_default'"

    try:
        repo.log_event("remote_action", "info", "reconnect_request", detail,
                       {"command_id": command_id})
    except Exception:
        pass
    return {"reconnect_requested": True, "command_id": command_id, "detail": detail,
            "verify_with": _verify_with(token)}  # append-only retrofit


# ---- morning report (Feature #6): daily health + last-night push --------------------------
@app.get("/diag/morning-report")
def diag_morning_report_view(repo=Depends(repo_dep), user: str = AuthDep):
    """Read-only view of today's morning report (health verdict + last-night summary) for the
    dashboard UI -- auth-gated like every other dashboard read (session cookie/JWT), NOT the
    DIAG_TOKEN (this is normal in-app content, not a maintainer-only remote tool). Building it
    is just re-running the same pure ``services.build_morning_report``; it does not send a push
    or touch the once-per-day throttle."""
    return services.build_morning_report(repo)


@app.post("/diag/morning-report/send")
def diag_morning_report_send(token: str = "", force: bool = False, repo=Depends(repo_dep)):
    """Send the daily morning-report push. Token-gated (like the other remote-action endpoints)
    so a Windows Scheduled Task / cron on the box (or the watchdog) can hit it --
    ``POST /diag/morning-report/send?token=...`` -- without any dashboard session. This IS the
    "once-per-day send" scheduling hook chosen for this feature: it is self-throttling
    (``services.maybe_send_morning_report``), so it's safe -- and RECOMMENDED -- to schedule it
    to run every 15-30 minutes rather than trying to hit exactly one precise time each morning;
    the throttle collapses that into at most one routine push per calendar day, PLUS at most one
    immediate push per hour whenever the live health verdict is DOWN (so a real outage doesn't
    have to wait for morning). ``force=true`` bypasses the throttle for manual testing that
    push delivery itself works (still requires the token)."""
    _diag_gate(token)
    result = services.maybe_send_morning_report(repo, force=force)
    try:
        repo.log_event("morning_report", "info", "morning_report_send",
                       f"sent={result['sent']} reason={result['reason']} trigger={result['trigger']}",
                       {"sent": result["sent"], "verdict": result["report"]["health_verdict"]})
    except Exception:
        pass
    return result


# ---- diagnostics: DB backup / state history / black-box ----------------------------------
# Three more remote diagnostics tools, gated exactly like /diag (secret DIAG_TOKEN, 404 on
# missing/wrong token): a 48h+ runtime-state trend (state_history, see sleepctl.storage.schema
# + Repository.record_state_snapshot/state_history) and the black-box flight-recorder dump
# (see sleepctl.diagnostics_blackbox), which together answer "what was the bed doing over the
# last two days" and "what did the daemon see in the ticks right before it died" without
# needing shell access to the host. DB backups themselves (sleepctl.storage.backup) are a CLI
# command (`sleepctl backup`) + a daemon hook, not an HTTP endpoint -- nothing here writes.
@app.get("/diag/history")
def diag_history(token: str = "", hours: int = 48, limit: int = 2000, repo=Depends(repo_dep)):
    """Remote 48h(+) runtime-state trend pull: newest-first ``state_history`` rows (state,
    mode, target_temp_f, bed_temp_f, room_temp_f, stage, confidence, target_level,
    daemon_alive, extra) within the last ``hours``. Both daemons append a throttled (~60s)
    snapshot here every tick, independent of the singleton ``runtime_state`` row -- this is
    what lets you see the trend, not just the latest instant."""
    _diag_gate(token)
    return repo.state_history(hours=hours, limit=limit)


_BLACKBOX_MAX_BYTES = 200 * 1024  # ~200KB response cap, same budget as /diag/logs


@app.get("/diag/blackbox")
def diag_blackbox(token: str = ""):
    """The most recent black-box flight-recorder dump -- the last ~200 daemon ticks (state,
    decision summary, key frame fields, any command applied) leading up to a crash, or the
    clean-shutdown snapshot if nothing has crashed -- as raw JSONL text. Capped like
    /diag/logs (~200KB, truncated from the front if larger)."""
    _diag_gate(token)
    from sleepctl.diagnostics_blackbox import latest_blackbox_path

    path = latest_blackbox_path(_run_dir())
    if path is None:
        return PlainTextResponse("(no blackbox dump found)")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = fh.read()
    except Exception as exc:
        return PlainTextResponse(f"(could not read blackbox dump: {exc})")
    encoded = data.encode("utf-8", errors="replace")
    if len(encoded) > _BLACKBOX_MAX_BYTES:
        data = ("(truncated to the last 200KB)\n"
                + encoded[-_BLACKBOX_MAX_BYTES:].decode("utf-8", errors="ignore"))
    return PlainTextResponse(data)


# ---- diagnostics: bundle / playbook ----
# Two more maintainer tools layered on the same run_diagnostics() battery: a single-artifact
# "send this to Claude" bundle (everything needed to diagnose an issue in one paste/download)
# and the known-issue playbook (symptom -> likely cause -> concrete fix). Both gated exactly
# like /diag (secret DIAG_TOKEN, 404 on missing/wrong token so they're invisible to scanners).
@app.get("/diag/bundle")
def diag_bundle(token: str = "", format: str = "", lines: int = 150, repo=Depends(repo_dep)):
    """One-shot diagnostic bundle: the full ``/diag`` JSON verdict, recent structured events,
    tails of every whitelisted log, ``.run/*.result``/``.run/*.alert`` files, daemon/watchdog
    heartbeat ages, and a REDACTED snapshot of the deploy config (env keys present +
    non-secret values only -- any key matching PASSWORD/SECRET/TOKEN/ICS_URL/CLIENT_SECRET/JWT
    (case-insensitive) is always rendered ``<redacted>``, never its real value).

    Default response is ``text/plain``, clearly sectioned (``===== SECTION =====`` headers)
    and capped at ~1MB so it's paste-friendly straight into a chat -- or ``curl`` it to a file
    and hand the file over. Add ``?format=zip`` for an UNtruncated zip of the individual
    section files instead (one file per log/section) when the text cap would cut something
    off. ``?lines=`` controls the per-log tail length fed into the text/zip (default 150,
    same 1..1000 clamp as ``/diag/logs``).

    Gated exactly like ``/diag`` (404 on missing/wrong ``DIAG_TOKEN``)."""
    _diag_gate(token)
    from app.diag_bundle import collect_bundle, render_bundle_files, render_bundle_text

    n = max(1, min(int(lines), _DIAG_LOGS_MAX_LINES))
    data = collect_bundle(repo, _run_dir(), tail_lines=n)

    if format == "zip":
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, content in render_bundle_files(data).items():
                zf.writestr(name, content)
        buf.seek(0)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        headers = {"Content-Disposition": f'attachment; filename="diag-bundle-{ts}.zip"'}
        return StreamingResponse(buf, media_type="application/zip", headers=headers)

    return PlainTextResponse(render_bundle_text(data))


@app.get("/diag/comfort-correlates")
def diag_comfort_correlates(token: str = "", repo=Depends(repo_dep)):
    """The comfort-correlates ranking (which measurement explains what you find comfortable),
    computed now, for an operator with DIAG_TOKEN. Aggregates only: the per-night table stays
    behind the dashboard login (GET /comfort/correlates)."""
    _diag_gate(token)
    from sleepctl.learning import comfort_correlates as cc
    out = cc.analyse(repo.conn)
    out.pop("per_night", None)
    return out


@app.get("/diag/thermal-strategy")
def diag_thermal_strategy(token: str = "", repo=Depends(repo_dep)):
    """The thermal strategy and the bed-surface shadow loop, aggregated (what the health snapshot
    carries), for an operator with DIAG_TOKEN. Per-night values stay behind the dashboard login
    (GET /thermal/strategy)."""
    _diag_gate(token)
    from sleepctl.learning import thermal_strategy as ts
    out = ts.snapshot(repo.conn)
    out["switch_live_criteria"] = list(ts.SWITCH_CRITERIA)
    return out


@app.get("/diag/playbook")
def diag_playbook(token: str = "", repo=Depends(repo_dep)):
    """The known-issue playbook (id, symptom, likely_cause, fix, auto_fixable) -- the full
    catalog, each entry annotated with whether it currently ``matched`` this instance's live
    diagnostics, plus ``matches`` as its own shorthand list. Gated exactly like ``/diag``."""
    _diag_gate(token)
    from app.diagnostics import run_diagnostics
    from sleepctl.diagnostics_playbook import playbook_catalog

    report = run_diagnostics(repo, run_dir=_run_dir())
    matches = report.get("playbook_matches") or []
    matched_ids = {m["id"] for m in matches}
    entries = [dict(e, matched=(e["id"] in matched_ids)) for e in playbook_catalog()]
    return {"entries": entries, "matches": matches}


# ==============================================================================================
# ---- Claude operator console: /diag/all + manifest + actions + self-update ----
#
# Goal (see docs/CLAUDE_REMOTE_OPS.md): a brand-new Claude session, given only the funnel URL +
# DIAG_TOKEN, can (a) fetch /diag/manifest to learn the whole control plane, (b) fetch /diag/all
# for total system context in ONE request instead of ten, (c) take any safe recovery action
# (including shipping + deploying a code fix), and (d) re-fetch /diag/all (or an action
# response's own ``verify_with`` pointer) to confirm the result. Everything here is gated
# exactly like the rest of /diag* (``_diag_gate`` -- secret DIAG_TOKEN, constant-time compare,
# 404 on missing/wrong token so it's invisible to scanners) and reuses the existing
# diagnostics/bundle/repair/bridge/backup helpers rather than re-deriving any of their logic.
# ==============================================================================================

_DIAG_ALL_NO_DEFAULT = object()


def _diag_safe(fn, default=_DIAG_ALL_NO_DEFAULT):
    """Run ``fn()``; on ANY exception, degrade to ``default`` (or a small ``{"error": ...}``
    dict when no default is given) instead of raising. Used throughout ``/diag/all`` /
    ``/diag/manifest`` so one failing sub-section (a bad import, a locked table, a missing file)
    can never turn a total-context fetch into a 500 -- it just makes that one field visibly
    degrade."""
    try:
        return fn()
    except Exception as exc:
        if default is _DIAG_ALL_NO_DEFAULT:
            return {"error": f"{type(exc).__name__}: {exc}"}
        return default


def _verify_with(token: str) -> str:
    """The path to re-fetch to confirm an action's effect. Deliberately does NOT embed ``token``
    -- these paths are returned verbatim in action response bodies, and a response body is
    exactly the kind of thing that gets pasted/logged/screenshotted, so the DIAG_TOKEN must
    never ride along in it. The caller already has the token (it's how they authenticated the
    action in the first place) and can append ``?token=...`` itself."""
    return "/diag/all"


def _action_result(action: str, result, token: str, ok: bool = True,
                   verify_path: str | None = None) -> dict:
    """Uniform shape for every remote-action endpoint: ``{ok, action, result, verify_with}`` --
    so the act -> verify loop (take an action, then re-fetch ``verify_with``) always looks the
    same regardless of which action was taken. ``verify_path`` overrides the default
    ``/diag/all`` pointer for actions whose own dedicated status endpoint is the more useful
    thing to re-check (e.g. self-update -> ``/diag/update-status``). ``/diag/repair``,
    ``/diag/action/restart`` and ``/diag/action/reconnect`` predate this helper and keep their
    original response shape (append-only), but now also carry a ``verify_with`` key each (see
    the retrofit at their ``return`` statements above). ``token`` is accepted for backward
    compatibility with existing call sites but is intentionally NOT embedded in the returned
    path -- see ``_verify_with``."""
    verify_with = verify_path if verify_path else _verify_with(token)
    return {"ok": ok, "action": action, "result": result, "verify_with": verify_with}


def _backups_info() -> dict:
    """Cheap, read-only summary of what's in ``.run/backups`` -- reuses
    ``sleepctl.storage.backup`` (never re-implements the naming/listing convention)."""
    from sleepctl.storage.backup import default_backup_dir, list_backups

    db_path = os.environ.get("SLEEPCTL_DB", "")
    if not db_path:
        return {"backup_dir": None, "count": 0, "latest": None,
                "detail": "SLEEPCTL_DB not configured"}
    backup_dir = default_backup_dir(db_path)
    files = list_backups(backup_dir)
    return {"backup_dir": backup_dir, "count": len(files),
            "latest": os.path.basename(files[-1]) if files else None}


def _project_state(repo) -> dict:
    """Whole-system snapshot: not just "is it healthy" but "what is every subsystem doing right
    now". Deliberately just gathers the SAME reads the authenticated dashboard UI already calls
    (``services.*`` / ``repo.get_*``) into one place -- no reimplementation -- so a DIAG_TOKEN
    holder without a dashboard login sees the same picture an owner does. Every sub-read is
    independently wrapped by ``_diag_safe`` so one broken subsystem view degrades to an
    ``{"error": ...}`` field rather than breaking the whole payload."""
    return {
        "status": _diag_safe(lambda: services.build_status(repo)),
        "tonight_plan": _diag_safe(lambda: services.sleep_plan(repo)),
        "learning": _diag_safe(lambda: services.learning_ledger_view(repo)),
        "efficacy": _diag_safe(lambda: services.efficacy_status(repo)),
        "safety": {
            "data_quality": _diag_safe(lambda: services.data_quality_status(repo)),
            "guardrail": _diag_safe(lambda: services.guardrail_status(repo)),
        },
        "calendar": {
            "config": _diag_safe(lambda: services.calendar_config_view(repo)),
            "events": _diag_safe(lambda: services.calendar_events_view(repo)),
        },
        "shift_plan": _diag_safe(lambda: services.shift_plan_view(repo)),
        "calibration": {
            "thermal_calibration": _diag_safe(lambda: repo.get_thermal_calibration()),
            "comfort_profile": _diag_safe(lambda: repo.get_comfort_profile()),
            "resting_baseline": _diag_safe(lambda: repo.get_resting_baseline()),
            "self_test": _diag_safe(lambda: bridge.read_self_test(repo.conn)),
        },
    }


def _diag_all_payload(repo) -> dict:
    """Build the single composite ``/diag/all`` document. Reuses ``diag_bundle.collect_bundle``
    for the verdict/checks/events/log-tails/result-files/heartbeats/redacted-config sections
    (the exact same aggregation ``/diag/bundle`` uses -- never re-derived here), then adds what
    that bundle doesn't carry: state history, a black-box pointer, the full playbook catalog
    (not just current matches), the live self-test report, a backups summary, and the whole
    project's live subsystem state. Every section is independently defensive (``_diag_safe``)."""
    from app.diag_bundle import collect_bundle

    run = _run_dir()
    bundle = _diag_safe(lambda: collect_bundle(repo, run, tail_lines=40, events_limit=100),
                        default={})
    diag = (bundle or {}).get("diag") or {}

    rt = _diag_safe(lambda: bridge.read_runtime_state(repo.conn, settings.runtime_stale_seconds),
                    default={})
    extra = rt.get("extra") if isinstance(rt, dict) else {}
    if not isinstance(extra, dict):
        extra = {}

    def _playbook_catalog_annotated():
        from sleepctl.diagnostics_playbook import playbook_catalog
        matches = diag.get("playbook_matches") or []
        matched_ids = {m["id"] for m in matches if isinstance(m, dict) and "id" in m}
        entries = [dict(e, matched=(e["id"] in matched_ids)) for e in playbook_catalog()]
        return {"entries": entries, "matches": matches}

    def _blackbox_info():
        from sleepctl.diagnostics_blackbox import latest_blackbox_path
        path = latest_blackbox_path(run)
        if not path:
            return {"available": False, "path": None, "mtime": None}
        mtime = None
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc).isoformat()
        except OSError:
            pass
        return {"available": True, "path": path, "mtime": mtime}

    return {
        "manifest": "GET /diag/manifest?token=... -> the full capability catalog (every "
                    "diagnostic read + action endpoint, plus the 12-feature coverage map).",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "verdict": diag.get("verdict"),
        "headline": diag.get("headline"),
        "primary_remedy": diag.get("primary_remedy"),
        "checks": diag.get("checks"),
        "playbook_matches": diag.get("playbook_matches"),
        "playbook": _diag_safe(_playbook_catalog_annotated),
        "version": diag.get("version"),
        "runtime_state": rt,
        "device": extra.get("device"),
        "config_redacted": (bundle or {}).get("config_redacted"),
        "heartbeats": (bundle or {}).get("heartbeats"),
        "recent_events": (bundle or {}).get("events"),
        "state_history_recent": _diag_safe(lambda: repo.state_history(hours=48, limit=2000)[:60],
                                           default=[]),
        "blackbox_available": _diag_safe(_blackbox_info),
        "self_test": _diag_safe(lambda: bridge.read_self_test(repo.conn)),
        "log_tails": (bundle or {}).get("logs"),
        "result_and_alert_files": (bundle or {}).get("result_and_alert_files"),
        "backups": _diag_safe(_backups_info),
        "project_state": _diag_safe(lambda: _project_state(repo), default={}),
    }


@app.get("/diag/all")
def diag_all(token: str = "", repo=Depends(repo_dep)):
    """ONE-SHOT total system context: everything a troubleshooter (human or a fresh Claude
    session) needs, so it's one fetch instead of ten separate ``/diag*`` calls. Gated exactly
    like ``/diag`` (404 on missing/wrong ``DIAG_TOKEN``).

    Returns: ``generated_at``, ``verdict``/``headline``/``primary_remedy``/``checks`` (the same
    diagnostics battery ``/diag`` runs), ``playbook_matches`` + the full annotated ``playbook``
    catalog, ``version`` (deployed commit/branch), ``runtime_state`` (the daemon's live
    snapshot, incl. ``extra``) + ``device``, ``config_redacted`` (secrets never included --
    see ``app.diag_bundle``), ``heartbeats``, ``recent_events`` (~100), ``state_history_recent``
    (last ~60 rows of the 48h trend), ``blackbox_available`` (bool + path/mtime),
    ``self_test`` (last report, if any), ``log_tails`` (~40 lines per whitelisted log),
    ``result_and_alert_files``, ``backups`` (count/latest in ``.run/backups``), and
    ``project_state`` -- the whole rest of the project's live state (controller status +
    tonight's plan, learning ledger, efficacy trial, safety gates, calendar/shift, and
    calibration: thermal/comfort/resting-baseline/self-test). A top-level ``manifest`` field
    points at ``GET /diag/manifest`` for the full endpoint catalog.

    Defensive by construction: every section is independently wrapped, and the whole handler is
    wrapped again below -- a single sub-section failure degrades that field to an error/null, it
    can never turn this into a 500."""
    _diag_gate(token)
    try:
        return JSONResponse(_diag_all_payload(repo))
    except Exception as exc:  # last-resort belt-and-suspenders; individual sections already
        return JSONResponse({                                # degrade via _diag_safe above
            "manifest": "GET /diag/manifest?token=... -> the full capability catalog.",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "verdict": "UNKNOWN",
            "error": f"{type(exc).__name__}: {exc}",
        })


# ---------------------------------------------------------------- capability manifest
# A brand-new Claude session's first call: GET /diag/manifest?token=... -> the entire control
# plane in one document, so nothing has to be discovered by trial and error. Kept as an explicit
# module-level list (not generated from FastAPI's route table) so it's readable/greppable and
# each entry can carry a human description + example, not just a path.
_DIAG_MANIFEST: list[dict] = [
    {"method": "GET", "path": "/diag", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"},
                {"name": "format", "required": False,
                  "description": "'json' for the full structured dict; default is a "
                                 "human-readable plaintext summary"}],
     "description": "Self-diagnosis battery: verdict + checks + device/live status + log tails.",
     "example": "/diag?token=...&format=json"},
    {"method": "GET", "path": "/diag/events", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"},
                {"name": "limit", "required": False, "description": "max rows, default 200"},
                {"name": "category", "required": False, "description": "filter, e.g. remote_action"},
                {"name": "severity", "required": False, "description": "filter, e.g. warn"},
                {"name": "since", "required": False, "description": "min ISO timestamp"}],
     "description": "Structured event-log timeline (repo.recent_events), filterable.",
     "example": "/diag/events?token=...&category=remote_action&limit=50"},
    {"method": "GET", "path": "/diag/logs", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"},
                {"name": "file", "required": False,
                  "description": f"one of {', '.join(sorted(_DIAG_LOG_FILES))}; default daemon"},
                {"name": "lines", "required": False, "description": "tail length, default 100, max 1000"},
                {"name": "grep", "required": False, "description": "regex or substring filter"}],
     "description": "Raw, unsummarized log tail (plain text).",
     "example": "/diag/logs?token=...&file=watchdog&lines=200&grep=CRITICAL"},
    {"method": "GET", "path": "/diag/probe", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Fresh READ-ONLY Eight Sleep cloud round-trip, bypassing runtime_state.",
     "example": "/diag/probe?token=..."},
    {"method": "GET", "path": "/diag/history", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"},
                {"name": "hours", "required": False, "description": "lookback window, default 48"},
                {"name": "limit", "required": False, "description": "max rows, default 2000"}],
     "description": "48h+ runtime-state trend (state_history rows, newest-first).",
     "example": "/diag/history?token=...&hours=24"},
    {"method": "GET", "path": "/diag/blackbox", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Most recent flight-recorder dump (last ~200 ticks before a crash), JSONL.",
     "example": "/diag/blackbox?token=..."},
    {"method": "GET", "path": "/diag/bundle", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"},
                {"name": "format", "required": False, "description": "'zip' for an untruncated per-file zip"},
                {"name": "lines", "required": False, "description": "per-log tail length, default 150"}],
     "description": "One-artifact 'send this to Claude' diagnostic bundle (text or zip).",
     "example": "/diag/bundle?token=...&format=zip"},
    {"method": "GET", "path": "/diag/playbook", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Known-issue playbook catalog, each entry flagged if currently matched.",
     "example": "/diag/playbook?token=..."},
    {"method": "POST", "path": "/diag/repair", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "One-click safe self-repair battery (clears stuck queue, re-inits a stuck "
                    "device, restarts a dead daemon, clears a stale alert). Idempotent.",
     "example": "POST /diag/repair?token=..."},
    {"method": "POST", "path": "/diag/action/restart", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"},
                {"name": "target", "required": True, "description": "daemon|api|web|all"}],
     "description": "Request a component restart via .run/restart.request (watchdog-consumed).",
     "example": "POST /diag/action/restart?token=...&target=daemon"},
    {"method": "POST", "path": "/diag/action/reconnect", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Enqueue a benign safe_default re-init (deduped against a pending one).",
     "example": "POST /diag/action/reconnect?token=..."},
    {"method": "GET", "path": "/diag/morning-report", "gate": "session (dashboard login)",
     "params": [],
     "description": "Today's morning health report (verdict + last-night summary). Session-"
                    "gated, not DIAG_TOKEN -- listed here because it's part of the /diag* family.",
     "example": "GET /diag/morning-report (with a dashboard session cookie)"},
    {"method": "POST", "path": "/diag/morning-report/send", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"},
                {"name": "force", "required": False, "description": "bypass the once-per-day throttle"}],
     "description": "Send the daily morning-report push now (self-throttling).",
     "example": "POST /diag/morning-report/send?token=...&force=true"},
    {"method": "GET", "path": "/diag/all", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "ONE-SHOT total system context: verdict, checks, playbook, runtime state, "
                    "device, redacted config, heartbeats, recent events, 48h history, blackbox "
                    "pointer, self-test, log tails, backups, and the whole project's live "
                    "subsystem state (project_state). Start here.",
     "example": "GET /diag/all?token=..."},
    {"method": "GET", "path": "/diag/manifest", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "This capability catalog (every diagnostic read + action endpoint).",
     "example": "GET /diag/manifest?token=..."},
    {"method": "POST", "path": "/diag/action/self-test", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"},
                {"name": "mode", "required": False, "description": "full|gentle|sensing, default full"}],
     "description": "Enqueue the on-bed self-test / thermal-calibration battery.",
     "example": "POST /diag/action/self-test?token=...&mode=full"},
    {"method": "POST", "path": "/diag/action/backup", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Take an immediate consistent SQLite backup into .run/backups (read-only, "
                    "safe from the API process; uses sqlite3's online backup API).",
     "example": "POST /diag/action/backup?token=..."},
    {"method": "POST", "path": "/diag/action/run-diagnostics", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Convenience 're-check now': returns a fresh /diag/all payload wrapped in "
                    "the uniform action-result shape.",
     "example": "POST /diag/action/run-diagnostics?token=..."},
    {"method": "POST", "path": "/diag/action/update", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Highest-privilege action: request a self-update. Writes "
                    ".run/update.request = the DEPLOY_BRANCH env value (default 'main'); the "
                    "watchdog does the actual git fetch/reset/validate/restart -- this endpoint "
                    "never runs git or a shell itself. See docs/CLAUDE_REMOTE_OPS.md for the "
                    "threat model.",
     "example": "POST /diag/action/update?token=..."},
    {"method": "POST", "path": "/diag/action/restart-watchdog", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Reload the watchdog itself: writes .run/restart.request = 'watchdog' so the "
                    "watchdog exits and its Scheduled Task relaunches fresh code from disk (the "
                    "per-component restart can't cycle the supervisor).",
     "example": "POST /diag/action/restart-watchdog?token=..."},
    {"method": "POST", "path": "/diag/action/rebuild-web", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Rebuild the Next.js production build remotely: writes .run/webbuild.request; "
                    "the watchdog runs 'npm run build' and cycles web ONLY on a green build "
                    "(a failed build leaves the current web serving).",
     "example": "POST /diag/action/rebuild-web?token=..."},
    {"method": "GET", "path": "/diag/webbuild-status", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "Outcome of the last remote web rebuild (.run/webbuild.result: exit_code, ok, "
                    "output tail, summary).",
     "example": "GET /diag/webbuild-status?token=..."},
    {"method": "GET", "path": "/diag/update-status", "gate": "DIAG_TOKEN",
     "params": [{"name": "token", "required": True, "description": "DIAG_TOKEN"}],
     "description": "The watchdog-written .run/update.result record from the last self-update "
                    "attempt (branch, git_ok, git_output tail, validate_verdict, restarted, summary).",
     "example": "GET /diag/update-status?token=..."},
]

# Key OPERATIONAL read/write endpoints (session-auth-gated, NOT DIAG_TOKEN -- the normal
# dashboard surface) -- listed here too so a fresh Claude session sees the WHOLE API, not just
# the token-gated troubleshooting mirror. These require a logged-in dashboard session (AuthDep);
# they are not reachable with just DIAG_TOKEN. A curated subset (not exhaustive) covering the
# controller, learning, efficacy, calendar/shift, safety, circadian, and control-command surface.
_OPERATIONAL_MANIFEST: list[dict] = [
    {"method": "GET", "path": "/status", "gate": "session",
     "params": [], "description": "Live controller status: state/mode/temps/device/schedule/alerts.",
     "example": "GET /status"},
    {"method": "GET", "path": "/bed/report", "gate": "session",
     "params": ["night=YYYY-MM-DD"],
     "description": "Every temperature asked of the bed that night and what the bed did.",
     "example": "GET /bed/report"},
    {"method": "GET", "path": "/tonight", "gate": "session",
     "params": [], "description": "Tonight's control snapshot + schedule + ML recommendation.",
     "example": "GET /tonight"},
    {"method": "GET", "path": "/tonight/plan", "gate": "session",
     "params": [], "description": "Tonight's full wake-aware sleep plan (services.sleep_plan).",
     "example": "GET /tonight/plan"},
    {"method": "GET", "path": "/efficacy", "gate": "session",
     "params": [], "description": "Standing efficacy trial status (CONTROLLED-vs-HELD analysis).",
     "example": "GET /efficacy"},
    {"method": "GET", "path": "/efficacy/config", "gate": "session",
     "params": [], "description": "Efficacy trial config (enabled, block_nights).",
     "example": "GET /efficacy/config"},
    {"method": "GET", "path": "/learning/ledger", "gate": "session",
     "params": [], "description": "Meta-learning ledger: what's learned across every learner.",
     "example": "GET /learning/ledger"},
    {"method": "GET", "path": "/learning/phases", "gate": "session",
     "params": [], "description": "What's learned across onset/maintenance/wake phases, per mode.",
     "example": "GET /learning/phases"},
    {"method": "GET", "path": "/calendar/config", "gate": "session",
     "params": [], "description": "Work-shift calendar (ICS) configuration (URL masked).",
     "example": "GET /calendar/config"},
    {"method": "GET", "path": "/calendar/events", "gate": "session",
     "params": [], "description": "Upcoming events from the last cached ICS fetch.",
     "example": "GET /calendar/events"},
    {"method": "POST", "path": "/calendar/refresh", "gate": "session",
     "params": [], "description": "Force a re-fetch of the configured ICS feed.",
     "example": "POST /calendar/refresh"},
    {"method": "GET", "path": "/safety/data-quality", "gate": "session",
     "params": [], "description": "Data-quality gate: trust score, top reason, forced HOLD?",
     "example": "GET /safety/data-quality"},
    {"method": "GET", "path": "/safety/guardrail", "gate": "session",
     "params": [], "description": "Decision-guardrail state: findings + forced safe hold?",
     "example": "GET /safety/guardrail"},
    {"method": "GET", "path": "/circadian", "gate": "session",
     "params": [], "description": "Circadian phase estimate + wake-maintenance zone.",
     "example": "GET /circadian"},
    {"method": "POST", "path": "/control/{action}", "gate": "session",
     "params": [{"name": "action", "required": True,
                  "description": "start|pause|resume|stop|safe-default|power-on|power-off|"
                                 "away-on|away-off|prime"}],
     "description": "Enqueue a control command the daemon applies on its next tick.",
     "example": "POST /control/safe-default"},
]

# The 12 diagnostics features this console was built to make fully remotely usable, and where
# each one is reachable from. Surfaced as `coverage` in GET /diag/manifest so it's easy to
# confirm at a glance that nothing was left stranded behind a dashboard-only view.
_DIAG_COVERAGE: dict[str, dict] = {
    "1": {"feature": "Diagnostics battery verdict (HEALTHY/DEGRADED/DOWN) + checks",
          "endpoint": "GET /diag  (and GET /diag/all)"},
    "2": {"feature": "One-click safe repair", "endpoint": "POST /diag/repair"},
    "3": {"feature": "Structured event-log timeline", "endpoint": "GET /diag/events  (and /diag/all.recent_events)"},
    "4": {"feature": "DB backup action + backups listing",
          "endpoint": "POST /diag/action/backup  (and /diag/all.backups)"},
    "5": {"feature": "One-artifact 'send this to Claude' bundle", "endpoint": "GET /diag/bundle"},
    "6": {"feature": "Daily morning health report", "endpoint": "GET /diag/morning-report, POST /diag/morning-report/send"},
    "7": {"feature": "Live runtime health verdict (web app mirror)", "endpoint": "GET /diagnostics (session-gated)"},
    "8": {"feature": "Black-box flight-recorder dump", "endpoint": "GET /diag/blackbox  (and /diag/all.blackbox_available)"},
    "9": {"feature": "Known-issue playbook matches", "endpoint": "GET /diag/playbook  (and /diag/all.playbook_matches)"},
    "10": {"feature": "48h+ runtime-state trend", "endpoint": "GET /diag/history  (and /diag/all.state_history_recent)"},
    "11": {"feature": "Connectivity/heartbeats + a live cloud probe",
           "endpoint": "GET /diag/probe  (and /diag/all.heartbeats)"},
    "12": {"feature": "Token-gated remote actions (restart/reconnect/self-test/backup/update/"
                       "restart-watchdog/rebuild-web)",
           "endpoint": "POST /diag/action/*"},
}


@app.get("/diag/manifest")
def diag_manifest(token: str = ""):
    """Capability catalog: every diagnostic read + action endpoint (``diag_endpoints``), the key
    session-auth operational endpoints for context (``operational_endpoints``), and a
    ``coverage`` map naming each of this project's 12 diagnostics features and the endpoint that
    serves it. Purpose: a fresh Claude session fetches this ONE URL first and instantly knows
    the whole control plane before touching anything. Gated exactly like ``/diag``."""
    _diag_gate(token)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "note": "diag_endpoints are gated by DIAG_TOKEN (?token=...) and reachable over the "
                "public funnel URL with no dashboard login. operational_endpoints are the "
                "normal in-app dashboard surface, gated by the session cookie/JWT (AuthDep) "
                "instead -- listed here for completeness so a fresh session sees the entire "
                "API, but DIAG_TOKEN alone does not grant access to them.",
        "diag_endpoints": _DIAG_MANIFEST,
        "operational_endpoints": _OPERATIONAL_MANIFEST,
        "coverage": _DIAG_COVERAGE,
    }


# ---------------------------------------------------------------- rounding out the safe action set
@app.post("/diag/action/self-test")
def diag_action_self_test(token: str = "", mode: str = "full", repo=Depends(repo_dep)):
    """Enqueue the on-bed self-test / thermal-calibration battery (``self_test`` is in
    ``bridge.VALID_COMMANDS``) -- the same command ``POST /control/self-test`` sends, just
    reachable with only DIAG_TOKEN (no dashboard session). ``mode`` is one of
    full|gentle|sensing (default full; anything else falls back to full). Logged as
    ``category="remote_action"``. Gated exactly like ``/diag``."""
    _diag_gate(token)
    if mode not in ("full", "gentle", "sensing"):
        mode = "full"
    command_id = bridge.enqueue_command(repo.conn, "self_test", {"mode": mode})
    try:
        repo.log_event("remote_action", "info", "self_test_request",
                       f"remote self-test requested: mode={mode}",
                       {"command_id": command_id, "mode": mode})
    except Exception:
        pass
    return _action_result("self-test", {"command_id": command_id, "mode": mode}, token)


@app.post("/diag/action/backup")
def diag_action_backup(token: str = "", repo=Depends(repo_dep)):
    """Take an immediate, consistent SQLite backup via ``sleepctl.storage.backup.run_backup``
    (the online backup API -- safe to call while the DB is open elsewhere; never a raw file
    copy). Read-only from the API's perspective: it only ever *reads* the live DB and *writes*
    a brand-new file under ``.run/backups`` (pruned to the most recent 7). Logged as
    ``category="remote_action"``. Gated exactly like ``/diag``."""
    _diag_gate(token)
    from sleepctl.storage.backup import run_backup

    db_path = os.environ.get("SLEEPCTL_DB", "")
    if not db_path:
        raise HTTPException(500, "SLEEPCTL_DB is not configured; cannot back up")
    try:
        path = run_backup(db_path, keep=7)
    except Exception as exc:
        raise HTTPException(500, f"backup failed: {exc}") from exc
    try:
        repo.log_event("remote_action", "info", "backup_request",
                       f"remote backup created: {os.path.basename(path)}", {"path": path})
    except Exception:
        pass
    return _action_result("backup", {"path": path}, token)


@app.post("/diag/action/run-diagnostics")
def diag_action_run_diagnostics(token: str = "", repo=Depends(repo_dep)):
    """Convenience 're-check now': re-runs the exact same aggregation ``GET /diag/all`` does and
    returns it as this action's ``result``, so a caller that just took another action can chain
    straight into "and now show me everything" without a second round-trip's worth of URL
    construction. Gated exactly like ``/diag``."""
    _diag_gate(token)
    return _action_result("run-diagnostics", _diag_all_payload(repo), token)


# ---------------------------------------------------------------- self-update (highest privilege)
# Threat model (see docs/CLAUDE_REMOTE_OPS.md for the full writeup):
#   * gated by DIAG_TOKEN like every other /diag* endpoint (404 on missing/wrong token);
#   * the branch is NOT a caller-supplied parameter -- it comes only from this process's own
#     DEPLOY_BRANCH env var (default "main"), so a token holder can request *that an update run*
#     but cannot pick an arbitrary branch/remote/URL through the HTTP layer;
#   * that branch value is still checked against a strict allowlist regex before it's ever
#     written to disk, and the SAME regex is re-checked by the watchdog before it touches git
#     (defense in depth: the file is trusted by construction here, but the watchdog treats it as
#     untrusted input anyway);
#   * this endpoint NEVER executes git or a shell -- it only writes one flag file
#     (``.run/update.request``). All the actual `git fetch`/`git reset --hard`/validate/restart
#     work happens in ``scripts/windows-watchdog.ps1``'s ``Handle-UpdateRequest``, which only
#     ever operates on THIS repo's already-configured ``origin`` remote (no arbitrary remote/URL
#     is ever accepted from anywhere in this path).
_UPDATE_BRANCH_ALLOWLIST_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


@app.post("/diag/action/update")
def diag_action_update(token: str = "", repo=Depends(repo_dep)):
    """Request a self-update + redeploy. Writes ``.run/update.request`` = the ``DEPLOY_BRANCH``
    env value (default ``main``) -- this endpoint does NOT run git itself; the watchdog
    (``scripts/windows-watchdog.ps1``'s ``Handle-UpdateRequest``) consumes the flag file each
    supervise tick, does ``git fetch``/``git reset --hard origin/<branch>``, runs
    ``validate_env.ps1``, and only then triggers a full restart via the existing
    ``.run/restart.request`` mechanism (never restarts on a failed git/validate step). Poll
    ``GET /diag/update-status`` to see the outcome. Gated exactly like ``/diag``; see the
    threat-model comment above this function for why this is safe to expose."""
    _diag_gate(token)
    branch = (os.environ.get("DEPLOY_BRANCH") or "main").strip() or "main"
    if not _UPDATE_BRANCH_ALLOWLIST_RE.match(branch):
        raise HTTPException(
            500, f"DEPLOY_BRANCH {branch!r} fails the allowlist regex; refusing to request an "
                 "update (fix the DEPLOY_BRANCH env var in deploy/.env)")

    run = _run_dir()
    try:
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "update.request"), "w", encoding="utf-8") as fh:
            fh.write(branch)
    except Exception as exc:
        raise HTTPException(500, f"could not write update.request: {exc}") from exc

    try:
        repo.log_event("remote_action", "warn", "update_request",
                       f"remote self-update requested: branch={branch}", {"branch": branch})
    except Exception:
        pass
    return _action_result("update", {"branch": branch}, token, verify_path="/diag/update-status")


@app.get("/diag/update-status")
def diag_update_status(token: str = ""):
    """The watchdog-written outcome of the last self-update attempt --
    ``.run/update.result`` (JSON: ``timestamp``, ``branch``, ``git_ok``, ``git_output`` (tail),
    ``validate_verdict``, ``restarted``, ``summary``). Returns
    ``{"available": false, "detail": ...}`` if no update has ever been requested/completed yet,
    or the raw text if the result file isn't valid JSON for some reason (never 500s). Gated
    exactly like ``/diag``."""
    _diag_gate(token)
    path = os.path.join(_run_dir(), "update.result")
    try:
        # utf-8-sig: PowerShell 5.1's `Set-Content -Encoding UTF8` (used by the watchdog to
        # write this file) prepends a BOM; -sig strips it if present (harmless no-op otherwise).
        with open(path, "r", encoding="utf-8-sig") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return JSONResponse({"available": False,
                             "detail": "no update has been requested/completed yet "
                                       "(.run/update.result not found)"})
    except Exception as exc:
        return JSONResponse({"available": False, "detail": f"could not read update.result: {exc}"})
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed.setdefault("available", True)
            return JSONResponse(parsed)
        return JSONResponse({"available": True, "value": parsed})
    except Exception:
        return PlainTextResponse(raw)


# ---------------------------------------------------------------- remote web rebuild
# Same flag-file protocol as self-update, but for the Next.js PRODUCTION build (which otherwise
# goes stale -- a persistent DEGRADED warning -- with no remote trigger). This endpoint NEVER
# runs npm or a shell; it only writes ``.run/webbuild.request``. The watchdog
# (``scripts/windows-watchdog.ps1``'s ``Handle-WebBuildRequest``) runs ``npm run build`` in
# ``dashboard/web`` and only cycles the web component onto the fresh ``.next`` on a green build --
# a failed build leaves the current web serving untouched.
@app.post("/diag/action/rebuild-web")
def diag_action_rebuild_web(token: str = "", repo=Depends(repo_dep)):
    """Request a remote refresh of the Next.js production build. Writes
    ``.run/webbuild.request`` -- this endpoint does NOT run npm itself; the watchdog consumes the
    flag each supervise tick, runs ``npm run build`` in ``dashboard/web``, and ONLY on a
    successful build cycles web onto the fresh ``.next`` (a failed build leaves the current web
    serving, no downtime). Fixes the stale-PWA DEGRADED warning without RDP/a manual rebuild.
    Poll ``GET /diag/webbuild-status`` for the outcome. Gated exactly like ``/diag``."""
    _diag_gate(token)
    run = _run_dir()
    try:
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "webbuild.request"), "w", encoding="utf-8") as fh:
            fh.write(datetime.now(timezone.utc).isoformat())
    except Exception as exc:
        raise HTTPException(500, f"could not write webbuild.request: {exc}") from exc

    try:
        repo.log_event("remote_action", "warn", "rebuild_web_request",
                       "remote web production rebuild requested", {})
    except Exception:
        pass
    return _action_result("rebuild-web", {"requested": True}, token,
                          verify_path="/diag/webbuild-status")


@app.get("/diag/webbuild-status")
def diag_webbuild_status(token: str = ""):
    """The watchdog-written outcome of the last remote web rebuild -- ``.run/webbuild.result``
    (JSON: ``timestamp``, ``exit_code``, ``ok``, ``output`` (tail), ``summary``). Returns
    ``{"available": false, "detail": ...}`` if no rebuild has ever been requested/completed yet,
    or the raw text if the result file isn't valid JSON for some reason (never 500s). Gated
    exactly like ``/diag``."""
    _diag_gate(token)
    path = os.path.join(_run_dir(), "webbuild.result")
    try:
        # utf-8-sig: the watchdog writes this with PowerShell's `Set-Content -Encoding UTF8`
        # (BOM-prefixed); -sig strips it if present (harmless no-op otherwise).
        with open(path, "r", encoding="utf-8-sig") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return JSONResponse({"available": False,
                             "detail": "no web rebuild has been requested/completed yet "
                                       "(.run/webbuild.result not found)"})
    except Exception as exc:
        return JSONResponse({"available": False, "detail": f"could not read webbuild.result: {exc}"})
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed.setdefault("available", True)
            return JSONResponse(parsed)
        return JSONResponse({"available": True, "value": parsed})
    except Exception:
        return PlainTextResponse(raw)


# ---- alerts: nighttime failure push ----------------------------------------------------
# A device gone offline, an empty water reservoir, a wedged command queue, or the controller
# gone quiet while someone's actually in bed must page the phone immediately, not wait for the
# user to notice by being uncomfortable at 3am -- see ``services.check_and_alert_failures`` for
# the detection + live/night gating + per-condition hourly-rate-limited push (both daemons call
# it every control tick; this endpoint just re-exposes the same check for the web app + a
# maintainer verification tool).
@app.get("/alerts/active")
def alerts_active(repo=Depends(repo_dep), user: str = AuthDep):
    """Current nighttime-failure conditions (device offline, empty reservoir, a wedged command
    queue, or the controller gone quiet while someone's in bed) for the web app's banner --
    session-auth-gated like the rest of the dashboard reads. Re-runs
    ``services.check_and_alert_failures``, which is self-throttled (at most one push per
    condition per hour) and only pushes when it's live + night context, so polling this from the
    web app is safe/idempotent -- same as every other alerts/status read in this file."""
    return {"active": services.check_and_alert_failures(repo)}


@app.post("/diag/action/test-alert")
def diag_action_test_alert(token: str = "", repo=Depends(repo_dep)):
    """Token-gated: send a single TEST nighttime-failure push end-to-end so delivery can be
    verified without waiting for a real 3am failure -- same ``push_sender.deliver_custom`` path
    real conditions use, but bypasses the live/night gate and the per-condition throttle.
    Gated identically to ``/diag`` (secret DIAG_TOKEN, 404 on missing/wrong token)."""
    _diag_gate(token)
    result = services.send_test_night_alert(repo)
    try:
        repo.log_event("remote_action", "info", "test_alert_request",
                       f"test nighttime alert push requested (sent={result['sent']})", result)
    except Exception:
        pass
    return {"ok": result["ok"], "sent": result["sent"], "verify_with": "/alerts/active"}


# ---- insights: 3am wake analysis ----
# The 3AM WAKE targeted analysis (sleepctl.analysis.wake_patterns): the user's #1 problem is
# STAYING ASLEEP, so this surfaces their PERSONAL recurring wake windows (clock time + sleep
# stage exited + confidence), what correlates with each, and a bounded, comfort-aware
# suggestion once the evidence is strong enough. Read-only, session-authenticated like the
# rest of ``/insights/*``; standalone (no efficacy-trial dependency).
@app.get("/insights/wake-patterns")
def insights_wake_patterns(lookback_nights: int = 60, repo=Depends(repo_dep), user: str = AuthDep):
    from sleepctl.analysis.wake_patterns import wake_analysis_report
    from sleepctl.config import AppConfig

    n = max(1, min(int(lookback_nights), 365))
    return wake_analysis_report(repo, lookback_nights=n, cfg=AppConfig.default())


# ---- efficacy micro-trials ----
# Randomized n-of-1 efficacy MICRO-trials (sleepctl.ml.efficacy_trial): on a capped fraction of
# ELIGIBLE (normal, full-length) nights, the controller is randomized active-vs-sham so the
# CAUSAL effect of the controller's interventions can be measured with a confidence interval,
# instead of assumed. Read-only surface (assignment/config live purely in the engine + daemon
# wiring; the dashboard side is already covered by /diag/all for the raw table via /diag/bundle).
@app.get("/efficacy/trials")
def efficacy_trials_view(repo=Depends(repo_dep), user: str = AuthDep):
    """Current causal-effect estimate for the randomized efficacy micro-trial: arm counts +
    the wake_events/deep_pct/hrv/efficiency comparison (mean difference, 95% CI, p-value) plus
    a plain-English verdict. Session-auth gated like the rest of the dashboard (not the secret
    ``DIAG_TOKEN`` used by /diag/*)."""
    from sleepctl.config import AppConfig
    from sleepctl.ml.efficacy_trial import analyze_trials

    cfg = AppConfig.default()
    rows = repo.efficacy_trial_rows(resolved_only=True)
    analysis = analyze_trials(rows, min_nights_before_verdict=cfg.efficacy_trial.min_nights_before_verdict)
    all_rows = repo.efficacy_trial_rows(resolved_only=False)
    n_eligible = sum(1 for r in all_rows if r.get("eligible"))
    n_ineligible = len(all_rows) - n_eligible
    return {
        "config": {
            "enabled": cfg.efficacy_trial.enabled,
            "sham_fraction": cfg.efficacy_trial.sham_fraction,
            "min_nights_before_verdict": cfg.efficacy_trial.min_nights_before_verdict,
            "auto_stop_min_n": cfg.efficacy_trial.auto_stop_min_n,
            "auto_stop_threshold": cfg.efficacy_trial.auto_stop_threshold,
        },
        "n_nights_planned": len(all_rows),
        "n_eligible": n_eligible,
        "n_ineligible": n_ineligible,
        "analysis": analysis,
    }


# n-of-1 THERMAL DOSE-RESPONSE trial (sleepctl.ml.thermal_trial): randomizes tonight's maintenance
# temperature OFFSET across a comfort-clamped ladder so the user's PERSONAL response curve can be
# measured (primary outcome: wake events -- their #1 complaint) rather than shipping population
# defaults. Opt-in: it changes what the bed does overnight, so it is disabled until explicitly
# enabled. Read-only surface; assignment lives in the engine + daemon wiring.
@app.get("/thermal/dose-response")
def thermal_dose_response_view(repo=Depends(repo_dep), user: str = AuthDep):
    """Personal thermal dose-response: per-offset arm counts, the mean wake-events difference vs
    the 0.0 control arm with a confidence interval, a monotonic-trend readout, and an explicit
    ``confident`` flag so a 3-night difference is never presented as an answer."""
    from sleepctl.config import AppConfig
    from sleepctl.ml.thermal_trial import analyze_dose_response

    cfg = AppConfig.default()
    tc = cfg.thermal_trial
    rows = repo.thermal_trial_rows(resolved_only=True)
    analysis = analyze_dose_response(rows, cfg=tc)
    all_rows = repo.thermal_trial_rows(resolved_only=False)
    n_eligible = sum(1 for r in all_rows if r.get("eligible"))
    return {
        "config": {
            "enabled": tc.enabled,
            "offset_ladder_f": tc.offset_ladder_f,
            "control_offset_f": tc.control_offset_f,
            "comfort_band_f": tc.comfort_band_f,
            "experimental_fraction": tc.experimental_fraction,
            "min_nights_before_verdict": tc.min_nights_before_verdict,
        },
        "n_nights_planned": len(all_rows),
        "n_eligible": n_eligible,
        "n_ineligible": len(all_rows) - n_eligible,
        "n_resolved": len(rows),
        "analysis": analysis,
    }


# Advisory CBT-I sleep-window guidance (sleepctl.cbti). PURELY ADVISORY -- it never changes
# controller behaviour, never forces a schedule, and refuses to recommend restriction before
# high-stakes (on-call) nights, since daytime sleepiness in an anaesthesia trainee is a real
# safety issue rather than an inconvenience.
@app.get("/cbti/advice")
def cbti_advice_view(repo=Depends(repo_dep), user: str = AuthDep):
    """Sleep-window recommendation (compress/expand/hold) derived from recent sleep efficiency,
    with its plain-language rationale, confidence, and any safety notes."""
    return services.cbti_advice(repo)


# ---- Daytime wellness: caffeine on board, daylight score, meal timing (#11, #12, #13) ----
# and the alcohol + mood insight reports (#14, #19). These read only logged Health data and the
# night references; none of them touches the control path. The three /day/* endpoints take
# tonight's planned bedtime (and wake) from the same sleep audit the Today card uses, so the
# caffeine cutoff, light dimming and kitchen-closes times all line up with the plan.
def _tonight_bed_wake(repo, user) -> tuple[str | None, str | None]:
    try:
        a = sleep_audit(repo=repo, user=user)
    except Exception:
        return None, None
    t = (a or {}).get("tonight") or {}
    return t.get("in_bed_by"), t.get("wake")


def _with_nudge_gate(repo, kind: str, out: dict) -> dict:
    """Add ``nudge`` to a /day/* reply: may the phone show its own reminder about this factor
    (the evidence gate, sleepctl.insight.evidence), and why. ``{"allowed", "status", "why",
    "gentle", "next_gentle"}``. Asking is not counted as a decision."""
    if isinstance(out, dict):
        g = services.nudge_gate(repo, kind, record=False)
        out["nudge"] = {k: g.get(k) for k in ("allowed", "status", "why", "gentle",
                                              "next_gentle")}
    return out


@app.get("/day/caffeine")
def day_caffeine(repo=Depends(repo_dep), user: str = AuthDep):
    """Caffeine on board now, the day's curve, projected mg at bedtime, a personal "last coffee
    by" time (< threshold at lights-out), and what late caffeine did to deep sleep / onset.
    sleepctl/learning/caffeine_model.py."""
    from app import stored_reads
    return stored_reads.serve(repo, "day_caffeine")


def day_caffeine_live(repo):
    from sleepctl.learning import caffeine_model
    bed, _ = _tonight_bed_wake(repo, "")
    return _with_nudge_gate(repo, "caffeine", caffeine_model.summary(repo.conn, in_bed_by=bed))


@app.get("/day/light")
def day_light(repo=Depends(repo_dep), user: str = AuthDep):
    """Today's daylight against the morning target, day goal and evening-dimming window, plus
    whether the body clock is drifting from the schedule. sleepctl/learning/daylight_score.py."""
    from app import stored_reads
    return stored_reads.serve(repo, "day_light")


def day_light_live(repo):
    from sleepctl.learning import daylight_score
    bed, wake = _tonight_bed_wake(repo, "")
    return _with_nudge_gate(repo, "daylight",
                            daylight_score.score(repo.conn, in_bed_by=bed, scheduled_wake=wake))


@app.get("/day/meals")
def day_meals(repo=Depends(repo_dep), user: str = AuthDep):
    """Today's eating window, a "kitchen closes" time (bedtime - 3 h), and what late dinners do
    to your onset / deep sleep / HRV. sleepctl/learning/meal_timing.py."""
    from app import stored_reads
    return stored_reads.serve(repo, "day_meals")


def day_meals_live(repo):
    from sleepctl.learning import meal_timing
    bed, _ = _tonight_bed_wake(repo, "")
    return _with_nudge_gate(repo, "meal", meal_timing.today(repo.conn, in_bed_by=bed))


@app.get("/insights/alcohol")
def insights_alcohol(repo=Depends(repo_dep), user: str = AuthDep):
    """Your personal dose-response from drinks (0 / 1 / 2+) to HRV, resting HR, deep & REM,
    awakenings and next-morning readiness, with bootstrap CIs and n. sleepctl/learning/
    alcohol_impact.py."""
    from sleepctl.learning import alcohol_impact
    return alcohol_impact.analyse(repo.conn)


@app.get("/insights/mood")
def insights_mood(repo=Depends(repo_dep), user: str = AuthDep):
    """What lifts (or lowers) your mood: State of Mind vs last night's sleep, exercise, daylight,
    alcohol and caffeine, ranked with bootstrap CIs. sleepctl/learning/mood_insights.py."""
    from sleepctl.learning import mood_insights
    return mood_insights.analyse(repo.conn)


# Daytime movement: /fitness/trend, /day/movement, /day/busy (app/movement_api.py)
from app import movement_api  # noqa: E402

app.include_router(movement_api.router)

# The app's night-and-day data center: /datacenter/* and the Eight Sleep history backfill's
# token-gated controls (app/datacenter.py, docs/DATA_CENTER.md)
from app import datacenter  # noqa: E402

app.include_router(datacenter.router)

# Personal biomarkers: /biomarkers, /biomarkers/{key} (app/biomarkers_api.py, docs/BIOMARKERS.md)
from app import biomarkers_api  # noqa: E402

app.include_router(biomarkers_api.router)

# The notification centre, one-tap logging + check-ins from a notification, and the data-coverage
# meter (app/notification_prefs.py, app/quick_log.py, app/coverage.py; docs/FEATURES.md)
from app import coverage as _coverage, notification_prefs as _notification_prefs  # noqa: E402
from app import quick_log as _quick_log  # noqa: E402

app.include_router(_notification_prefs.router)
app.include_router(_quick_log.router)
app.include_router(_coverage.router)

# The insight spine: /insights/feed, /insights/now, /tonight/context, ... (app/insights_api.py,
# docs/INSIGHT_SPINE.md)
from app import insights_api  # noqa: E402

app.include_router(insights_api.router)

# The hub (docs/HUB.md): routines that count by themselves (app/routines_api.py)
from app import routines_api  # noqa: E402

app.include_router(routines_api.router)

# The hub: the daily brief, its one action, what you tried and how it went (app/hub_api.py)
from app import hub_api  # noqa: E402

app.include_router(hub_api.router)

# What the bed was asked for last night, and what it did (app/bed_report.py)
from app import bed_report  # noqa: E402

app.include_router(bed_report.router)

from app import bed_sides  # noqa: E402

app.include_router(bed_sides.router)

# "Your week" (app/scorecard_api.py), tonight's check (app/evening_check.py) and which screens
# get used (app/usage.py)
from app import evening_check, scorecard_api, usage  # noqa: E402

app.include_router(scorecard_api.router)
app.include_router(evening_check.router)
app.include_router(usage.router)
