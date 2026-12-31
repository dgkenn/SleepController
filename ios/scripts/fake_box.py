#!/usr/bin/env python3
"""A bed computer for the app's UI tests (CI only; never the real box).

The REAL API (dashboard/api) and the REAL live control daemon (dashboard/daemon/live_daemon.py)
run against a simulated Pod (sleepctl.loop.live.SimulatedLiveClient) on the wall clock, in a
throwaway database. The UI tests press a button in the app, then ask this box what arrived:

  GET  /__test__/requests?since=N   every request the app made (method, path, status, JSON body)
  GET  /__test__/commands?since=N   the daemon's command queue (type, payload, status)
  GET  /__test__/events?since=N     the daemon's events (marker_vs_stage, user overrides, ...)
  POST /__test__/scenario           put the bed in a state: {"name": "ringing" | "night" |
                                    "checkin_due" | "alert" | "bed_report" | "sides_setup" |
                                    "foreign_alarm" | "foreign_ringing" | "away" | "prep_on" |
                                    "prep_reached" | "prep_old" | "clear" | "idle" | "manual"}
  POST /__test__/report             the tests' result rows -> <dir>/results.jsonl
  GET  /__test__/health             ok once the API and the daemon both run

Usage:  fake_box.py up --dir /tmp/fakebox [--port 8000] [--history 60]
                                                         (API + daemon, until killed; --history
                                                         seeds synthetic nights for the Data tab)
        fake_box.py selftest --dir /tmp/fakebox              (every app endpoint, end to end)
"""
import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
for p in (ROOT, os.path.join(ROOT, "dashboard", "api"), os.path.join(ROOT, "dashboard", "daemon")):
    if p not in sys.path:
        sys.path.insert(0, p)


def _env(dirpath: str) -> None:
    os.makedirs(dirpath, exist_ok=True)
    os.environ["SLEEPCTL_DB"] = os.path.join(dirpath, "box.db")
    os.environ["SLEEPCTL_NO_LOGIN"] = "1"
    os.environ.setdefault("SLEEPCTL_VERITY", "0")
    os.environ.setdefault("SLEEPCTL_HOST", "uitest")
    # nothing here may reach a real device or service
    for k in ("EIGHTSLEEP_EMAIL", "EIGHTSLEEP_PASSWORD", "FREESLEEP_URL", "HUE_BRIDGE",
              "HUE_USERNAME", "SMART_PLUG_HOST"):
        os.environ.pop(k, None)


# --------------------------------------------------------------------------- the daemon

def run_daemon(dirpath: str) -> None:
    _env(dirpath)
    from sleepctl.config import AppConfig
    from sleepctl.loop.live import SimulatedLiveClient
    from app.db import get_repo, init_schema
    from live_daemon import LiveDashboardDaemon

    class WallClockPod(SimulatedLiveClient):
        """The scripted night's physiology, stamped with the real time, so the daemon's alarm,
        snooze and hold logic run on the same clock as the phone."""

        def now(self) -> datetime:
            return datetime.now()

        async def fetch_night_summary(self, date: str):
            # Like the real Pod's adapter: no summary of its own. The script's summary carries
            # the script's own start (2026-06-23 23:00), and "I'm awake" filed it as last
            # night's bedtime and wake time: the night's timeline then covered June and came
            # back with nothing in it (BoxDataFlowTests, 2026-12-17).
            from sleepctl.models import NightSummary
            return NightSummary(date=date)

        def read_frame(self):
            # the scripted night never runs out: an exhausted script reports an empty bed,
            # which ended every night the tests started (the alarm buttons vanished)
            if self.source.exhausted:
                from sleepctl.adapters.simulator import SimulatorActuator, SimulatorSource
                self.source = SimulatorSource("normal", seed=7)
                self.actuator = SimulatorActuator(self.source)
                self._extra = 0
            f = super().read_frame()
            try:
                f.timestamp = datetime.now()
            except Exception:
                pass
            return f

    init_schema()
    client = WallClockPod(scenario="normal", seed=7, pod_scenario="realistic")
    d = LiveDashboardDaemon(AppConfig.default(), client, get_repo(), dry_run=False, verbose=True)
    asyncio.run(d.run(poll_seconds=5.0, command_poll_seconds=0.5, telemetry_seconds=5.0))


# --------------------------------------------------------------------------- the API

def _seed(repo) -> None:
    """Three weeks of nights (Sleep tab, Last night, trends) and an alarm, once."""
    from sleepctl.models import NightSummary
    if repo.recent_nights(1):
        return
    today = datetime.now().date()
    for k in range(21, 0, -1):
        d = today - timedelta(days=k)
        total = 400 + (k * 37) % 90
        repo.save_night_summary(NightSummary(
            date=d.isoformat(),
            bedtime=datetime.combine(d, datetime.min.time()) - timedelta(hours=1),
            wake_time=datetime.combine(d, datetime.min.time()) + timedelta(hours=7),
            total_sleep_min=float(total), sleep_onset_latency_min=12.0,
            deep_min=70.0 + k % 20, rem_min=95.0 + k % 25, light_min=float(total - 170),
            wake_events=2 + k % 4, waso_min=20.0, sleep_efficiency=0.88,
            avg_hr=56.0, avg_hrv=48.0 + k % 9, avg_respiratory_rate=14.0,
            outcome_score=0.6))
    try:
        _seed_timeline(repo, today - timedelta(days=1))
    except Exception as exc:          # the night's rollup above is enough for every other test
        print(f"fake box: no minute-by-minute night seeded ({exc!r})", flush=True)


def _seed_timeline(repo, d) -> None:
    """Last night minute by minute (the Data tab's aligned timeline, GET
    /datacenter/night-timeline): stages in 90-min cycles, a 3-min awakening the controller
    logged as cold with the bed's warm step after it, a meal two hours before bed."""
    nd = d.isoformat()
    t0 = datetime.combine(d, datetime.min.time()) - timedelta(hours=1)        # as the rollup
    rows = []
    for m in range(8 * 60):
        t = (t0 + timedelta(minutes=m)).isoformat()
        if m < 12 or 180 <= m < 183:
            st = "awake"
        else:
            cyc = (m - 12) % 90
            st = "light" if cyc < 40 else "deep" if cyc < 65 else "rem"
        hr = 62.0 - 8.0 * min(1.0, m / 200.0) + (m * 7 % 5) * 0.4 + (6.0 if st == "awake" else 0.0)
        rows.append((t, nd, st, 0.8, hr, 45.0 + (m * 3 % 9) + (8.0 if st == "deep" else 0.0),
                     14.0 + (m % 4) * 0.1, 0.6 if st == "awake" else 0.05 + (m % 7) * 0.01, 1,
                     80.0 + (m % 6) * 0.1, 68.0, -10 if m < 183 else 0, "maintenance",
                     1 if st == "awake" and m >= 12 else 0, t))
    repo.conn.executemany(
        "INSERT INTO raw_samples (ts, night_date, stage, stage_confidence, heart_rate, hrv, "
        "respiratory_rate, movement, presence, bed_temp_f, room_temp_f, commanded_level, "
        "controller_state, wake_event, sample_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    at = (t0 + timedelta(minutes=180)).isoformat()
    repo.conn.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES "
                      "(?,?,?,?,?,?)", (at, "sleep", "info", "awakening", "awakening (too_cold)",
                                        json.dumps({"at": at, "cause": "too_cold", "bed_f": 78.0})))
    repo.conn.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES "
                      "(?,?,?,?,?,?)", ((t0 - timedelta(hours=2)).isoformat(), "wellness", "info",
                                        "meal", "meal logged", json.dumps({"kind": "meal"})))
    repo.conn.execute("INSERT INTO interventions (ts, night_date, controller_state, action, "
                      "magnitude_f, reason, held, reverted) VALUES (?,?,?,?,?,?,?,?)",
                      ((t0 + timedelta(minutes=183)).isoformat(), nd, "wake_recovery", "warmer",
                       1.0, "cold wake", 0, 0))
    repo.conn.commit()


def _bed_report_standin() -> dict:
    """GET /bed/report in the shape of the contract: one of each kind of ask, and an alert."""
    night = (datetime.now().date() - timedelta(days=1)).isoformat()

    def at(minutes_ago: int) -> str:
        return (datetime.now().astimezone() - timedelta(minutes=minutes_ago)).isoformat(
            timespec="seconds")

    def ask(ago, by, target, reach, held, drift, ended, status):
        return {"at": at(ago), "by": by, "target_f": target,
                "reached_at": None if reach is None else at(ago - reach), "reach_min": reach,
                "held_min": held, "max_drift_f": drift, "ended_by": ended, "status": status}

    return {"available": True, "night": night,
            "summary": {"asked": 3, "reached": 2, "missed": 1,
                        "text": "Bed: 2 of 3 temperatures reached"},
            "asks": [ask(600, "you", 86.0, 12, 60, 0.4, "time_up", "ok"),
                     ask(500, "auto", 74.0, 41, 30, 1.2, "you", "slow"),
                     ask(400, "you", 90.0, None, None, None, "session_end", "missed")],
            "alerts": [{"at": at(380), "text": "The bed did not reach 90°F (simulated)."}]}


async def _json_of(resp):
    """A passed-through reply's JSON, with the reply to send on in its place."""
    from fastapi.responses import Response
    raw = b"".join([chunk async for chunk in resp.body_iterator])
    headers = {k: v for k, v in resp.headers.items() if k.lower() != "content-length"}
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    return data, Response(content=raw, status_code=resp.status_code, headers=headers)


def build_app(dirpath: str):
    _env(dirpath)
    from fastapi import Request
    from fastapi.responses import HTMLResponse, JSONResponse
    from app import bridge
    from app.db import get_repo, init_schema
    from app.main import app

    init_schema()
    r = get_repo()
    _seed(r)
    r.conn.close()

    log: list = []
    lock = threading.Lock()
    # states the daemon can't be put in quickly, answered here instead of by the API
    force = {"checkin": False, "alert": False, "bed_report": False,
             "sides_setup": False,
             # an alarm the app never set (made in the Eight Sleep app): None | "armed" |
             # "ringing" | "off"
             "foreign": None,
             # you are away from home (GET /status and /watch/today `away`)
             "away": False,
             "off_pending": False,
             # a box without preheat: GET /status has no `bed_prep`
             "prep_old": False}
    # Preheat / pre-cool (POST /bed/prep, /bed/prep/stop, GET /status `bed_prep`), answered here
    # ONLY while the API itself has no such route (404) / field.
    prep = {"dial": None, "until": None, "reached": False}

    def prep_start(dial: int, reached: bool = False) -> None:
        until = datetime.now().astimezone() + timedelta(minutes=90)
        prep.update(dial=dial, until=until.isoformat(timespec="seconds"), reached=reached)

    def prep_stop() -> None:
        prep.update(dial=None, until=None, reached=False)

    def prep_state() -> dict:
        on = prep["dial"] is not None
        return {"available": True, "active": on, "dial": prep["dial"],
                "target_f": None if not on else (88.0 if prep["dial"] > 0 else 70.0),
                "until": prep["until"], "reached": prep["reached"], "state": "on" if on else None}

    def prep_standin(method: str, path: str, body: bytes):
        if method == "POST" and path == "/bed/prep":
            try:
                dial = int(json.loads(body)["dial"])
            except (ValueError, KeyError, TypeError):
                return JSONResponse({"ok": False, "error": "dial"}, 422)
            prep_start(dial)
            return JSONResponse({"ok": True, "dial": dial})
        if method == "POST" and path == "/bed/prep/stop":
            prep_stop()
            return JSONResponse({"ok": True})
        return None
    # "Never warmer than", kept here ONLY while the API doesn't know `auto_max_f` (422)
    limit = {"f": 78.0}

    # The Bed tab's hero and insight feed (GET /insights/now, GET /insights/feed, POST
    # /insights/feed/{id}/dismiss). Answered here ONLY while the API itself has no such route
    # (404): the app's rows and buttons are then pressed against this stand-in, in the shape of
    # the contract; once the box has the endpoints, its own answers are used and this is idle.
    insight_feed = [
        {"id": "ui-winddown", "kind": "action", "title": "Start winding down by 21:45",
         "body": "Your last three nights began late. Dim the lights and put the screens away.",
         "why": "Nights that began before 23:00 had 18 min more deep sleep.",
         "priority": 0.9, "confidence": 0.8, "source": "uitest",
         "action": {"type": "open", "label": "Wind down", "target": "wind_down"},
         "evidence": {"n": 14, "sentence": "14 nights compared."}},
        {"id": "ui-hrv", "kind": "finding", "title": "Your HRV is above your usual range",
         "body": "Three nights in a row above your own baseline.",
         "why": "HRV is compared with your last 28 nights.",
         "priority": 0.6, "confidence": "high", "source": "uitest", "metric_key": "hrv",
         "action": {"type": "open", "label": "See the trend", "target": "data/trends"}},
        {"id": "ui-info", "kind": "info", "title": "The simulated bed is running",
         "body": "This row has no button: it only says something.", "priority": 0.1},
    ]
    insight_dismissed: set = set()

    def insight_standin(method: str, path: str, body: bytes):
        if method == "GET" and path == "/insights/now":
            return JSONResponse({"phase": "day", "headline": "The simulated bed is on track",
                                 "detail": "A stand-in for the box's \"now\" (UI tests).",
                                 "primary_action": {"type": "none", "label": "", "target": None}})
        if method == "GET" and path == "/insights/feed":
            items = [i for i in insight_feed if i["id"] not in insight_dismissed]
            return JSONResponse({"generated": datetime.now().isoformat(timespec="seconds"),
                                 "items": items[:3], "more": False})
        parts = path.strip("/").split("/")
        if method == "POST" and len(parts) == 4 and parts[:2] == ["insights", "feed"] \
                and parts[3] == "dismiss":
            insight_dismissed.add(parts[2])
            return JSONResponse({"ok": True, "id": parts[2]})
        return None

    # "Your week" and "Tonight's check" (GET /scorecard, GET /evening-check): answered here ONLY
    # while the API itself has no such route (404), in the shape of the contract.
    def week_standin(method: str, path: str):
        if method != "GET":
            return None
        today = datetime.now().date()
        if path == "/scorecard":
            return JSONResponse({
                "available": True, "headline": "Fewer hand changes than usual.",
                "week": {"from": (today - timedelta(days=6)).isoformat(),
                         "to": today.isoformat(), "nights": 6},
                "items": [{"key": "bed_obeyed", "label": "Bed did what you asked", "value": 92.0,
                           "unit": "%", "text": "11 of 12 changes", "before": 85.0,
                           "change": "better", "nights": 6},
                          {"key": "rested", "label": "How rested", "value": None, "unit": "/10",
                           "text": "", "before": None, "change": "new", "nights": 0}],
                "weeks": [{"from": (today - timedelta(days=7 * k)).isoformat(),
                           "values": {"bed_obeyed": 80.0 + k}} for k in range(8, 0, -1)],
                "freeze": None,
                "changes": [{"date": today.isoformat(), "text": "Bed software updated"}]})
        if path == "/evening-check":
            return JSONResponse({"checked_at": None, "ok": None, "next": "21:00", "items": [
                {"key": "watch", "title": "Watch", "state": "unknown",
                 "detail": "Not checked yet.", "fix": None}]})
        return None

    @app.middleware("http")
    async def record(request: Request, call_next):
        body = await request.body()
        path = request.url.path
        if request.method == "GET" and path == "/":
            # the web dashboard lives on the real box's :3000; here, a stand-in page
            resp = HTMLResponse("<html><body><h1>Dashboard</h1><p>simulated box</p></body></html>")
        elif path == "/health" and force["away"]:
            # away, something else answers at the home address (the apps ask it to tell home)
            resp = HTMLResponse("<html><body>Router</body></html>")
        elif request.method == "GET" and path == "/checkin/status" and force["checkin"]:
            resp = JSONResponse({"due": True, "date": datetime.now().date().isoformat()})
        elif request.method == "GET" and path == "/alerts/active" and force["alert"]:
            resp = JSONResponse({"active": [{"key": "uitest", "title": "Water tank low",
                                             "message": "Bed alert: water tank low (test)",
                                             "severity": "warn"}]})
        else:
            resp = await call_next(request)
            if resp.status_code == 404 and path.startswith("/insights/"):
                stand = insight_standin(request.method, path, body)
                if stand is not None:
                    resp = stand
            if resp.status_code == 404 and path in ("/scorecard", "/evening-check"):
                stand = week_standin(request.method, path)
                if stand is not None:
                    resp = stand
            if resp.status_code == 404 and path.startswith("/bed/prep"):
                stand = prep_standin(request.method, path, body)
                if stand is not None:
                    resp = stand
            if path == "/bed/sides" and force["sides_setup"] and resp.status_code == 200:
                # the real account's state on 2026-12-26: both sides in one person's name
                data, resp = await _json_of(resp)
                data.update(state="needs_person", assigned_side="both", separate=False)
                resp = JSONResponse(data)
            if request.method == "GET" and path == "/bed/report":
                # a simulated night has no report of its own: the contract's shape stands in (always,
                # after scenario "bed_report": other tests' temperatures make a report of their own)
                if resp.status_code == 404 or force["bed_report"]:
                    resp = JSONResponse(_bed_report_standin())
                elif resp.status_code == 200:
                    data, resp = await _json_of(resp)
                    if not (data or {}).get("available"):
                        resp = JSONResponse(_bed_report_standin())
            if request.method == "PUT" and path == "/settings" and resp.status_code == 422:
                try:
                    values = json.loads(body)["values"]
                except (ValueError, KeyError, TypeError):
                    values = {}
                if list(values) == ["auto_max_f"]:
                    limit["f"] = float(values["auto_max_f"])
                    resp = JSONResponse({"ok": True})
            if force["foreign"] and 200 <= resp.status_code < 300:
                # the app turned it off (either way), or set one of its own
                if path == "/tonight/alarm-off" and request.method == "POST":
                    force["foreign"] = "off"
                elif path == "/tonight/wake" and request.method == "DELETE" \
                        and force["foreign"] == "armed":
                    force["foreign"] = "off"
                elif path == "/tonight/wake" and request.method == "POST":
                    force["foreign"] = None
            if request.method == "GET" and path == "/watch/today" and force["away"] \
                    and resp.status_code == 200:
                data, resp = await _json_of(resp)
                if isinstance(data, dict):
                    data["away"] = True
                    resp = JSONResponse(data)
            if request.method == "GET" and path == "/status" and resp.status_code == 200:
                # nor a measured surface temperature: 50 minutes old, as the real one is late
                data, resp = await _json_of(resp)
                if isinstance(data, dict) and "auto_limit" not in data:
                    data["auto_limit"] = {"max_f": limit["f"], "on": limit["f"] > 0, "limiting": False}
                    resp = JSONResponse(data)
                if isinstance(data, dict) and not data.get("bed_surface"):
                    then = datetime.now().astimezone() - timedelta(minutes=50)
                    data["bed_surface"] = {"f": 85.0, "at": then.isoformat(timespec="seconds"),
                                           "age_min": 50.0}
                    resp = JSONResponse(data)
                if isinstance(data, dict) and force["foreign"]:
                    alert = dict(data.get("wake_alert") or {})
                    alert["ringing"] = force["foreign"] == "ringing"
                    alert["snoozed_until"] = None
                    alert["bed"] = {"state": "off_tonight" if force["foreign"] == "off" else "armed",
                                    "time": "07:36", "source": "eight_sleep_app", "repeats": True}
                    data["wake_alert"] = alert
                    data["wake"] = None
                    resp = JSONResponse(data)
                if isinstance(data, dict):
                    if force["prep_old"]:
                        data.pop("bed_prep", None)
                    elif not data.get("bed_prep"):
                        data["bed_prep"] = prep_state()
                    if force["off_pending"] and data.get("power_on") is False:
                        data["off_pending"] = {"kind": "power_off",
                                               "since": datetime.now().astimezone().isoformat()}
                    if force["away"]:
                        data["away"] = True
                        data["owner_home"] = False
                    resp = JSONResponse(data)
        if path == "/checkin" and request.method == "POST" and 200 <= resp.status_code < 300:
            force["checkin"] = False
        if not request.url.path.startswith("/__test__"):
            try:
                parsed = json.loads(body) if body else None
            except Exception:
                parsed = "<%d bytes>" % len(body)
            with lock:
                log.append({"i": len(log), "t": time.time(), "method": request.method,
                            "path": request.url.path, "query": str(request.url.query),
                            "status": resp.status_code, "body": parsed})
        return resp

    def _rows(sql: str, args=()):
        repo = get_repo()
        try:
            cur = repo.conn.execute(sql, args)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        finally:
            repo.conn.close()

    @app.get("/__test__/health")
    def t_health():
        rt = _rows("SELECT updated FROM runtime_state WHERE id = 1")
        age = None
        try:
            u = datetime.fromisoformat(rt[0]["updated"])
            age = (datetime.now(u.tzinfo) - u).total_seconds()
        except Exception:
            pass
        exits = ""
        p = os.path.join(dirpath, "daemon_exits.log")
        if os.path.exists(p):
            exits = open(p).read()[-500:]
        # the night seeded minute by minute (its cold-wake step marks it): past midnight the
        # daemon's own evening becomes "last night", so tests that need the seeded markers ask
        # for this date (BoxDataFlowTests failed at 00:17 UTC, 2026-12-19)
        seeded = _rows("SELECT night_date FROM interventions WHERE reason = 'cold wake' "
                       "ORDER BY id LIMIT 1")
        return {"ok": True, "daemon_tick_age_s": age, "daemon_exits": exits,
                "seeded_night": seeded[0]["night_date"] if seeded else None}

    @app.get("/__test__/requests")
    def t_requests(since: int = 0):
        with lock:
            return {"next": len(log), "items": log[since:]}

    @app.get("/__test__/commands")
    def t_commands(since: int = 0):
        rows = _rows("SELECT id, ts, type, payload, status, applied_ts FROM commands "
                     "WHERE id > ? ORDER BY id", (since,))
        for x in rows:
            try:
                x["payload"] = json.loads(x["payload"]) if x["payload"] else None
            except Exception:
                pass
        # the newest id in the table (a mark), whatever `since` was
        top = _rows("SELECT COALESCE(MAX(id), 0) AS m FROM commands")[0]["m"]
        return {"items": rows, "last": top}

    @app.get("/__test__/events")
    def t_events(since: int = 0):
        try:
            rows = _rows("SELECT * FROM events WHERE id > ? ORDER BY id DESC LIMIT 400", (since,))
        except Exception as e:
            return {"items": [], "error": str(e)}
        return {"items": list(reversed(rows))}

    @app.post("/__test__/scenario")
    async def t_scenario(request: Request):
        b = await request.json()
        name = b.get("name")
        repo = get_repo()
        try:
            c = repo.conn
            now = datetime.now()
            if name == "idle":
                bridge.enqueue_command(c, "end_session")
                bridge.enqueue_command(c, "clear_wake")
                bridge.enqueue_command(c, "power_on")
                bridge.enqueue_command(c, "set_mode", {"mode": "auto"})
                prep_stop()
                force["away"] = force["prep_old"] = force["off_pending"] = False
            elif name == "off_pending":
                force["off_pending"] = True
                bridge.enqueue_command(c, "power_off")
            elif name == "away":
                force["away"] = True
            elif name == "prep_on":
                prep_start(3)
            elif name == "prep_reached":
                prep_start(3, reached=True)
            elif name == "prep_old":
                force["prep_old"] = True
            elif name == "manual":
                bridge.enqueue_command(c, "set_mode", {"mode": "manual"})
            elif name == "night":
                # a night running, the alarm two hours away
                w = (now + timedelta(hours=2)).strftime("%H:%M")
                bridge.enqueue_command(c, "set_wake", {"wake_time": w, "window_min": 30})
                bridge.enqueue_command(c, "induce_sleep")
            elif name == "ringing":
                # the alarm due now: the smart window has opened and it rings
                w = (now + timedelta(minutes=1)).strftime("%H:%M")
                bridge.enqueue_command(c, "set_wake", {"wake_time": w, "window_min": 10})
                bridge.enqueue_command(c, "induce_sleep")
            elif name == "checkin_due":
                force["checkin"] = True
            elif name == "alert":
                force["alert"] = True
            elif name == "bed_report":
                force["bed_report"] = True
            elif name == "sides_setup":
                force["sides_setup"] = True
            elif name == "foreign_alarm":
                force["foreign"] = "armed"
            elif name == "foreign_ringing":
                force["foreign"] = "ringing"
            elif name == "clear":
                force["checkin"] = force["alert"] = force["bed_report"] = False
                force["sides_setup"] = False
                force["foreign"] = None
                force["away"] = force["prep_old"] = False
                prep_stop()
                insight_dismissed.clear()
                limit["f"] = 78.0
                # the real setting too: "switched off" was left on the box for the tests after it
                try:
                    c.execute("DELETE FROM settings_kv WHERE key IN "
                              "('auto_max_f', 'auto_morning_max_f')")
                except Exception:
                    pass
                try:                          # "How was the bed?" unanswered again
                    c.execute("UPDATE wake_review SET temperature = NULL")
                except Exception:
                    pass
            else:
                return JSONResponse({"ok": False, "error": f"unknown scenario {name}"}, 400)
            c.commit()
        finally:
            repo.conn.close()
        return {"ok": True, "name": name}

    perf: dict = {}

    @app.post("/__test__/perf")
    async def t_perf_post(request: Request):
        """The app's own measurements (debug builds): main-thread stalls, view re-renders."""
        perf.clear()
        perf.update(await request.json())
        return {"ok": True}

    @app.get("/__test__/perf")
    def t_perf_get():
        return dict(perf)

    @app.post("/__test__/report")
    async def t_report(request: Request):
        """The UI tests' results, one row per button (written next to the database)."""
        rows = await request.json()
        with open(os.path.join(dirpath, "results.jsonl"), "a") as f:
            for r in rows if isinstance(rows, list) else [rows]:
                f.write(json.dumps(r) + "\n")
        return {"ok": True}

    return app


def run_api(dirpath: str, port: int) -> None:
    import uvicorn
    app = build_app(dirpath)
    # as on the box (scripts/windows-watchdog.ps1); uvicorn's own 5 s is the app's poll interval
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning", timeout_keep_alive=75)


# --------------------------------------------------------------------------- up / selftest

def _get(url: str, timeout: float = 5.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def _send(method: str, url: str, body=None, timeout: float = 10.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:300]


def up(dirpath: str, port: int, wait: bool = True, history: int = 0) -> list:
    os.makedirs(dirpath, exist_ok=True)
    me = os.path.abspath(__file__)
    logs = [open(os.path.join(dirpath, n), "w") for n in ("api.log", "daemon.log")]
    api = subprocess.Popen([sys.executable, me, "_api", "--dir", dirpath, "--port", str(port)],
                           stdout=logs[0], stderr=subprocess.STDOUT, cwd=ROOT)
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            _get(f"http://127.0.0.1:{port}/__test__/health")
            break
        except Exception:
            if api.poll() is not None:
                raise SystemExit(f"API exited: see {dirpath}/api.log")
            time.sleep(1)
    if history:
        # a synthetic history (ios/scripts/seed_history.py), so the Data tab has every section
        import seed_history
        print("seeded " + json.dumps(seed_history.seed(os.path.join(dirpath, "box.db"), history)),
              flush=True)

    def start_daemon():
        return subprocess.Popen([sys.executable, "-u", me, "_daemon", "--dir", dirpath],
                                stdout=logs[1], stderr=subprocess.STDOUT, cwd=ROOT)

    daemon = start_daemon()
    # the daemon is up once it has applied a command
    _send("POST", f"http://127.0.0.1:{port}/tonight/mode", {"mode": "auto"})
    deadline = time.time() + 180
    while time.time() < deadline:
        items = _get(f"http://127.0.0.1:{port}/__test__/commands")["items"]
        if items and all(x["status"] != "pending" for x in items):
            break
        if daemon.poll() is not None:
            raise SystemExit(f"daemon exited: see {dirpath}/daemon.log")
        time.sleep(1)
    else:
        raise SystemExit("the daemon never applied a command")
    print(f"fake box up on :{port} (api pid {api.pid}, daemon pid {daemon.pid})", flush=True)
    with open(os.path.join(dirpath, "pids"), "w") as f:
        f.write(f"{api.pid} {daemon.pid}\n")
    if wait:
        def stop(*_):
            for p in (api, daemon):
                p.terminate()
            sys.exit(0)
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        restarts = 0
        while api.poll() is None:
            if daemon.poll() is not None:
                # the daemon died: say so (the tests report it) and start it again
                restarts += 1
                with open(os.path.join(dirpath, "daemon_exits.log"), "a") as f:
                    f.write(f"{datetime.now().isoformat()} daemon exited {daemon.returncode}; "
                            f"restart {restarts}\n")
                logs[1].write(f"\n===== daemon exited {daemon.returncode}; restart {restarts} =====\n")
                logs[1].flush()
                if restarts > 30:
                    break
                daemon = start_daemon()
            time.sleep(2)
        stop()
    return [api, daemon]


# Every request a button in the app sends (method, path, body), what the daemon must do with
# it (the command type it queues), and what /status must show afterwards. The same table is
# the button catalog's "intended job" column (docs/ios/BUTTONS.md).
BUTTON_CALLS = [
    ("+/- dial (batched)", "POST", "/tonight/temp/nudge", {"delta_f": 2.0}, "nudge_temp", None),
    ("Manual", "POST", "/tonight/mode", {"mode": "manual"}, "set_mode",
     lambda s: s.get("mode") == "manual"),
    # Apply shows only in Manual; there it sets the bed's temperature as asked
    ("Manual Apply", "POST", "/tonight/temp", {"target_f": 80.0}, "set_temp",
     lambda s: s.get("mode") == "manual" and abs((s.get("target_temp_f") or 0) - 80.0) < 0.6),
    ("Auto", "POST", "/tonight/mode", {"mode": "auto"}, "set_mode", lambda s: s.get("mode") == "auto"),
    ("View", "POST", "/tonight/mode", {"mode": "view"}, "set_mode", lambda s: s.get("mode") == "view"),
    ("Auto again", "POST", "/tonight/mode", {"mode": "auto"}, "set_mode", lambda s: s.get("mode") == "auto"),
    ("Never warmer than", "PUT", "/settings", {"values": {"auto_max_f": 78}}, None,
     lambda s: (s.get("auto_limit") or {}).get("on") is True),
    ("Toward morning", "PUT", "/settings", {"values": {"auto_morning_max_f": 86}}, None,
     lambda s: (s.get("auto_limit") or {}).get("morning_max_f") == 86),
    # Preheat / pre-cool before getting in
    ("Preheat +3", "POST", "/bed/prep", {"dial": 3}, None,
     lambda s: (s.get("bed_prep") or {}).get("dial") == 3),
    ("Pre-cool -3", "POST", "/bed/prep", {"dial": -3}, None,
     lambda s: (s.get("bed_prep") or {}).get("dial") == -3),
    ("Preheat stop", "POST", "/bed/prep/stop", None, None,
     lambda s: (s.get("bed_prep") or {}).get("active") is False),
    ("Bed off", "POST", "/control/power-off", None, "power_off", lambda s: s.get("power_on") is False),
    ("Bed on", "POST", "/control/power-on", None, "power_on", lambda s: s.get("power_on") is True),
    ("Set alarm", "POST", "/tonight/wake", {"wake_time": "07:15", "window_min": 30,
                                            "vibration_power": 50}, "set_wake",
     lambda s: (s.get("wake") or {}).get("wake_time") == "07:15"),
    # Split sides. The simulated Pod has ONE side (LiveDashboardDaemon on SimulatedLiveClient):
    # the other side's state stays needs_person / waiting, but its settings are stored and read back.
    ("Split sides on", "PUT", "/bed/sides", {"split": True, "temp_f": 76.0}, "set_sides", None),
    ("Split sides off", "PUT", "/bed/sides", {"split": False}, "set_sides", None),
    ("Going to sleep", "POST", "/tonight/induce", None, "induce_sleep", None),
    ("Night: why awake (noise)", "POST", "/night/awake", {"reason": "noise"}, "declared_awake", None),
    ("Snooze", "POST", "/tonight/snooze", {"minutes": 9}, "snooze", None),
    ("Lights off", "POST", "/wake/light", {"on": False}, "light_off", None),
    ("Alarm off", "POST", "/tonight/alarm-off", None, "alarm_off", None),
    ("I'm awake", "POST", "/tonight/wake-up", None, "woke_up", None),
    ("End session", "POST", "/tonight/session/end", None, "end_session", None),
    ("Clear alarm", "DELETE", "/tonight/wake", None, "clear_wake",
     lambda s: not (s.get("wake") or {}).get("wake_time")),
    ("Check-in Save", "POST", "/checkin", {"rested": 8, "grogginess": 4.0, "awakenings_felt": 1,
                                         "onset_feel": "normal", "factors": {"stress": True}},
     None, None),
    ("I just ate", "POST", "/meal", {"kind": "meal"}, None, None),
    ("Breathe (logged)", "POST", "/breathing", {"minutes": 5.0, "rate_bpm": 6}, None, None),
    ("Make my plan", "POST", "/circadian/shift-plan", {"shift_h": 6, "depart":
        (datetime.now() + timedelta(days=4)).date().isoformat(), "save": True}, None, None),
    ("Clear plan", "DELETE", "/circadian/shift-plan", None, None, None),
    ("Watch: heart rate upload", "POST", "/watch/ingest",
     {"samples": [{"hr": 58.0}], "battery_pct": 0.8}, None, None),
    ("Presence home", "POST", "/presence", {"at_home": True, "source": "uitest"}, None, None),
]


def selftest(dirpath: str, port: int) -> int:
    """Every button's request against the live fake box: accepted, queued, applied, visible."""
    base = f"http://127.0.0.1:{port}"
    procs = []
    try:
        _get(base + "/__test__/health")
    except Exception:
        procs = up(dirpath, port, wait=False)
    fails = 0
    for name, method, path, body, cmd, check in BUTTON_CALLS:
        since = _get(base + "/__test__/commands")["last"]
        code, out = _send(method, base + path, body)
        ok = 200 <= code < 300
        note = ""
        if ok and cmd:
            deadline = time.time() + 15
            applied = False
            while time.time() < deadline and not applied:
                items = [x for x in _get(base + f"/__test__/commands?since={since}")["items"]
                         if x["type"] == cmd]
                applied = bool(items) and all(x["status"] != "pending" for x in items)
                if not applied:
                    time.sleep(0.5)
            if not applied:
                ok, note = False, f"command {cmd} not applied by the daemon in 15 s"
        if ok and check:
            deadline = time.time() + 10
            st = _get(base + "/status")
            while not check(st) and time.time() < deadline:
                time.sleep(0.5)
                st = _get(base + "/status")
            if not check(st):
                ok, note = False, "status did not show the change: " + json.dumps(
                    {k: st.get(k) for k in ("mode", "power_on", "wake", "state")})[:300]
        if not ok and not note:
            note = f"HTTP {code}: {out}"
        line = ("PASS " if ok else "FAIL ") + name + (f" -- {note}" if note else "")
        # in CI a failure is an annotation (the UI tests still run: they say more)
        print(("::warning::box selftest " if not ok and os.environ.get("GITHUB_ACTIONS") else "") + line,
              flush=True)
        fails += 0 if ok else 1
    for p in procs:
        p.terminate()
    print(f"{len(BUTTON_CALLS) - fails}/{len(BUTTON_CALLS)} button requests did their job")
    return 1 if fails else 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["up", "selftest", "_api", "_daemon"])
    ap.add_argument("--dir", default="/tmp/fakebox")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--history", type=int, default=0,
                    help="up: seed this many synthetic nights first (0: an empty box)")
    a = ap.parse_args()
    if a.cmd == "_api":
        run_api(a.dir, a.port)
    elif a.cmd == "_daemon":
        run_daemon(a.dir)
    elif a.cmd == "up":
        up(a.dir, a.port, history=a.history)
    else:
        sys.exit(selftest(a.dir, a.port))


if __name__ == "__main__":
    main()
