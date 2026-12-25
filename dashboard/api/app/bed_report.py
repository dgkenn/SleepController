"""The morning bed report: every temperature asked of the bed on one night, and what the bed
did about it. ``GET /bed/report?night=YYYY-MM-DD`` (docs/BED_CONTROL.md).

Built only from what is already stored: ``state_history`` (a row a minute, kept 7 days: what
was written, what the water read, your held temperature) and ``events`` (when you set one, how
it ended, what was said about it). Two plain indexed SELECTs, fetched at once; nothing is
written and no transaction is left open.

A night runs noon to noon, local time, like everywhere else.

* ``by: "you"`` -- a temperature you set (in the app, or by hand on the bed).
* ``by: "auto"`` -- the controller's own, only settled changes of 5 levels or more.
* reached: the water within 2 levels. ``slow``: more than 1.5x the bed's usual time for that
  distance (``ThermalLatencyModel``). ``missed``: never there although it had the time.
  ``replaced``: changed again before it could have got there.
"""

from __future__ import annotations

import json
import re
import statistics
import time
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from sleepctl.controller.calibration import level_to_fahrenheit
from sleepctl.controller.thermal_latency import ThermalLatencyModel
from sleepctl.learning.bed_faults import night_of

from app.db import get_repo
from app.security import AuthDep

router = APIRouter()

REACHED_DELTA = 2
HELD_DELTA = 8              # about 2F: the water overshoots by up to 7 and comes back
SLOW_FACTOR = 1.5
SAMPLE_GRACE_MIN = 1.0      # the record is a row a minute
AUTO_MIN_CHANGE = 5
AUTO_SETTLE_MIN = 5.0
_MAX_STEP_MIN = 2.0         # a gap in the record is not time held


def repo_dep():
    repo = get_repo()
    try:
        yield repo
    finally:
        repo.close()


# ------------------------------------------------------------------ what is stored
_FIELDS = {"device": "$.device_level", "commanded": "$.pod_guard.commanded_level",
           "hold": "$.app_hold", "driving": "$.driving", "side_on": "$.device.side_on"}


def _dt(v) -> Optional[datetime]:
    """Local, naive (the way the daemon stamps its records)."""
    try:
        d = datetime.fromisoformat(str(v))
    except Exception:
        return None
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def _window(night: str) -> tuple:
    start = datetime.combine(date.fromisoformat(night), datetime.min.time()) + timedelta(hours=12)
    return start, start + timedelta(days=1)


def _rows(repo, start: datetime, end: datetime) -> list:
    cols = ", ".join(f"json_extract(x, '{path}')" for path in _FIELDS.values())
    got = repo.conn.execute(
        f"SELECT ts, state, target_level, {cols} FROM "
        "(SELECT ts, state, target_level, CASE WHEN json_valid(extra) THEN extra END AS x "
        "FROM state_history WHERE ts >= ? AND ts < ? ORDER BY ts)",
        (start.isoformat(), end.isoformat())).fetchall()
    out = []
    for r in got:
        t = _dt(r[0])
        if t is None:
            continue
        row = {"t": t, "state": r[1], **dict(zip(_FIELDS, tuple(r)[3:]))}
        dev = row["device"]
        row["device"] = dev if isinstance(dev, (int, float)) and dev > -100 else None
        if not isinstance(row["commanded"], (int, float)):
            row["commanded"] = r[2]
        try:
            row["hold"] = json.loads(row["hold"]) if row["hold"] else None
        except Exception:
            row["hold"] = None
        out.append(row)
    return out


def _events(repo, start: datetime, end: datetime) -> list:
    got = repo.conn.execute(
        "SELECT ts, code, message, data FROM events WHERE ts >= ? AND ts < ? AND code IN "
        "('app_hold_start', 'app_hold_end', 'user_override_adopted', 'bed_temp_alert') "
        "ORDER BY ts, id", (start.isoformat(), end.isoformat())).fetchall()
    out = []
    for r in got:
        try:
            data = json.loads(r[3]) if r[3] else {}
        except Exception:
            data = {}
        out.append({"t": _dt(r[0]), "code": r[1], "message": r[2], "data": data})
    return out


# ------------------------------------------------------------------ what was asked
def _your_asks(rows: list, events: list) -> list:
    asks: list = []

    def add(at, level, target_f, until):
        if at is None or level is None:
            return
        if any(abs((a["at"] - at).total_seconds()) < 5 for a in asks):
            return
        asks.append({"at": at, "by": "you", "level": int(level), "until": until, "why": None,
                     "target_f": float(target_f if target_f is not None
                                       else level_to_fahrenheit(int(level)))})

    for e in events:
        if e["code"] == "app_hold_start":
            d = e["data"]
            add(_dt(d.get("at")), d.get("level"), d.get("target_f"), _dt(d.get("until")))
    for r in rows:                       # the record itself, where no event was written
        h = r["hold"]
        if h:
            add(_dt(h.get("at")), h.get("level"), h.get("target_f"), _dt(h.get("until")))
    for e in events:                     # by hand on the bed or in the Eight Sleep app
        level = e["data"].get("observed_level")
        if (e["code"] == "user_override_adopted" and level is not None and e["t"] is not None
                and not any(abs((a["at"] - e["t"]).total_seconds()) < 90 for a in asks)):
            add(e["t"], level, None, None)
    for e in events:
        if e["code"] == "app_hold_end":
            at = _dt(e["data"].get("at"))
            for a in asks:
                if at is not None and abs((a["at"] - at).total_seconds()) < 5:
                    a["why"], a["ended"] = str(e["data"].get("why") or ""), e["t"]
    return asks


def _held_by_you(t: datetime, yours: list) -> bool:
    return any(a["at"] <= t < (a.get("ended") or a.get("until") or a["at"]) for a in yours)


def _auto_asks(rows: list, yours: list) -> list:
    """The controller's own temperatures: only ones that settled, 5 levels or more apart."""
    out: list = []
    last = cand = since = None
    for r in rows:
        level = r["commanded"]
        if r["hold"] or _held_by_you(r["t"], yours):
            last, cand = (r["hold"] or {}).get("level", last), None
            continue
        if level is None or not r["driving"]:
            cand = None
            continue
        if cand is None or abs(level - cand) > REACHED_DELTA:
            cand, since = level, r["t"]
        if ((r["t"] - since).total_seconds() >= AUTO_SETTLE_MIN * 60
                and (last is None or abs(cand - last) >= AUTO_MIN_CHANGE)):
            last = cand
            out.append({"at": since, "by": "auto", "level": int(cand), "until": None,
                        "why": None, "target_f": float(level_to_fahrenheit(int(cand)))})
    return out


# ------------------------------------------------------------------ what the bed did
def _judge(a: dict, nxt: Optional[dict], rows: list, model: ThermalLatencyModel,
           now: datetime) -> dict:
    at, level = a["at"], a["level"]
    end, ended_by = None, None
    if a.get("ended") is not None:
        end, ended_by = a["ended"], "time_up" if a["why"] == "its time is up" else "you"
    if nxt is not None and (end is None or nxt["at"] < end):
        end, ended_by = nxt["at"], "you" if nxt["by"] == "you" else "auto"
    if end is None and a.get("until") is not None and a["until"] <= now:
        end, ended_by = a["until"], "time_up"
    if a["by"] == "auto":
        stopped = next((r["t"] for r in rows if r["t"] > at and not r["driving"]
                        and not r["hold"]), None)
        if stopped is not None and (end is None or stopped < end):
            end, ended_by = stopped, "session_end"
    if end is None and rows and (now - rows[-1]["t"]).total_seconds() > 1800:
        end, ended_by = rows[-1]["t"], "session_end"     # the record stopped

    window = [r for r in rows if r["t"] >= at and (end is None or r["t"] <= end)]
    if window and window[-1]["side_on"] in (0, False) and ended_by not in (None, "you"):
        ended_by = "bed"

    def there(r):
        return (r["device"] is not None and abs(r["device"] - level) <= REACHED_DELTA
                and (r["side_on"] not in (0, False) or abs(level) <= REACHED_DELTA))

    before = [r["device"] for r in rows if r["t"] <= at and r["device"] is not None]
    start = before[-1] if before else next(
        (r["device"] for r in window if r["device"] is not None), None)
    expected = model.minutes_to_reach(start, level) if start is not None else 0.0
    limit = SLOW_FACTOR * expected + SAMPLE_GRACE_MIN

    reached = next((i for i, r in enumerate(window) if there(r)), None)
    reach_min = held_min = drift = reached_at = None
    if reached is not None:
        reached_at = window[reached]["t"]
        reach_min = round((reached_at - at).total_seconds() / 60.0, 1)
        held, worst = 0.0, 0.0
        after = window[reached:]
        for r, following in zip(after, after[1:] + [None]):
            if r["device"] is None:
                continue
            worst = max(worst, abs(float(level_to_fahrenheit(int(r["device"]))) - a["target_f"]))
            upto = following["t"] if following else (end or r["t"])
            if abs(r["device"] - level) <= HELD_DELTA:
                held += min(_MAX_STEP_MIN, max(0.0, (upto - r["t"]).total_seconds() / 60.0))
        held_min, drift = round(held, 1), round(worst, 1)
        status = "slow" if reach_min > limit else "ok"
    elif ended_by is None:
        status = "running"
    else:
        status = "missed" if (end - at).total_seconds() / 60.0 >= limit else "replaced"
    return {"at": _zoned(at), "by": a["by"], "target_f": round(a["target_f"], 1),
            "reached_at": _zoned(reached_at), "reach_min": reach_min, "held_min": held_min,
            "max_drift_f": drift, "ended_by": ended_by, "status": status}


def _zoned(t: Optional[datetime]) -> Optional[str]:
    return t.astimezone().isoformat(timespec="seconds") if t else None


_model_cache: dict = {}


def _model(repo) -> ThermalLatencyModel:
    """The bed's own speed (reads every thermal sample: kept for 10 minutes)."""
    key = getattr(repo, "path", None)
    got = _model_cache.get(key)
    if got is None or time.monotonic() - got[0] > 600.0:
        got = _model_cache[key] = (time.monotonic(), ThermalLatencyModel.from_repo(repo))
    return got[1]


def latest_night(repo) -> Optional[str]:
    stamps = []
    for sql in ("SELECT ts FROM state_history WHERE state NOT IN ('IDLE', 'OFF', 'idle', 'off') "
                "ORDER BY ts DESC LIMIT 1",
                "SELECT ts FROM events WHERE code = 'app_hold_start' ORDER BY ts DESC LIMIT 1"):
        row = repo.conn.execute(sql).fetchone()
        if row and _dt(row[0]):
            stamps.append(_dt(row[0]))
    return night_of(max(stamps)) if stamps else None


def _text(asked: int, reached: int, missed: int, times: list) -> str:
    if not asked:
        return "No temperatures were set on this night."
    what = "temperature" if asked == 1 else "temperatures"
    text = (f"The bed reached {reached} of {asked} {what}" if reached < asked or asked == 1
            else f"The bed reached all {asked} {what}")
    if missed:
        text += f" and missed {missed}"
    text += "."
    if times:
        text += f" Usually there in {statistics.median(times):.0f} min."
    return text


def report(repo, night: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now()
    night = night or latest_night(repo)
    asks, alerts = [], []
    if night:
        start, end = _window(night)
        rows, events = _rows(repo, start, end), _events(repo, start, end)
        yours = _your_asks(rows, events)
        every = sorted(yours + _auto_asks(rows, yours), key=lambda a: a["at"])
        if every:
            model = _model(repo)
            asks = [_judge(a, every[i + 1] if i + 1 < len(every) else None, rows, model, now)
                    for i, a in enumerate(every)]
        alerts = [{"at": _zoned(e["t"]),
                   "text": e["data"].get("body") or e["data"].get("text") or e["message"],
                   "kind": e["data"].get("kind")}
                  for e in events if e["code"] == "bed_temp_alert" and e["t"] is not None]
    reached = sum(1 for a in asks if a["reached_at"])
    missed = sum(1 for a in asks if a["status"] == "missed")
    return {"available": bool(asks or alerts), "night": night,
            "summary": {"asked": len(asks), "reached": reached, "missed": missed,
                        "text": _text(len(asks), reached, missed,
                                      [a["reach_min"] for a in asks
                                       if a["reach_min"] is not None])},
            "asks": asks,
            "alerts": [{"at": a["at"], "text": a["text"]} for a in alerts]}


def public_summary(repo, night: Optional[str] = None) -> dict:
    """For the public health snapshot: counts, reach times and kinds of alert only."""
    r = report(repo, night)
    times = [a["reach_min"] for a in r["asks"] if a["reach_min"] is not None]
    kinds = []
    if r["night"]:
        kinds = [e["data"].get("kind") for e in _events(repo, *_window(r["night"]))
                 if e["code"] == "bed_temp_alert"]
    return {"night": r["night"], "asked": r["summary"]["asked"],
            "reached": r["summary"]["reached"], "missed": r["summary"]["missed"],
            "slow": sum(1 for a in r["asks"] if a["status"] == "slow"),
            "reach_min": ({"median": round(statistics.median(times), 1), "max": max(times)}
                          if times else None),
            "alerts": [k for k in kinds if k]}


@router.get("/bed/report")
def bed_report_get(night: Optional[str] = None, repo=Depends(repo_dep), user: str = AuthDep):
    if night is not None:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", night):
                raise ValueError(night)
            date.fromisoformat(night)
        except ValueError:
            raise HTTPException(status_code=422, detail="night must be YYYY-MM-DD")
    return report(repo, night)
