"""GET /bed/report: what was asked of the bed on a night, and what it did about it."""
import json
import time
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from sleepctl.controller.calibration import level_to_fahrenheit

from app import bed_report
from app.db import get_repo

NIGHT = "2020-03-10"                      # far from anything another test writes
T0 = datetime(2020, 3, 10, 22, 0)


def _at(minutes):
    return T0 + timedelta(minutes=minutes)


def _clean(repo):
    for t in ("state_history", "events"):
        repo.conn.execute(f"DELETE FROM {t} WHERE ts >= '2020-03-01' AND ts < '2020-04-01'")
    repo.conn.commit()


def _row(repo, minute, device, commanded, state="maintenance", hold=None, side_on=True):
    extra = {"device_level": device, "driving": hold is None, "app_hold": hold,
             "pod_guard": {"commanded_level": commanded}, "device": {"side_on": side_on}}
    repo.conn.execute(
        "INSERT INTO state_history (ts, state, mode, target_level, daemon_alive, extra) "
        "VALUES (?,?,?,?,1,?)",
        (_at(minute).isoformat(), state, "auto", commanded, json.dumps(extra)))


def _event(repo, minute, code, data, category="device"):
    repo.conn.execute(
        "INSERT INTO events (ts, category, severity, code, message, data) VALUES (?,?,?,?,?,?)",
        (_at(minute).isoformat(), category, "info", code, data.get("text", code),
         json.dumps(data)))


def _hold_events(repo, minute, level, minutes=60):
    _event(repo, minute, "app_hold_start",
           {"level": level, "target_f": round(float(level_to_fahrenheit(level)), 1),
            "at": _at(minute).isoformat(), "until": _at(minute + minutes).isoformat()})


def _night(repo):
    _clean(repo)
    # the controller's own temperature, -20, already on the bed
    for m in range(0, 30):
        _row(repo, m, -20, -20)
    # you ask for -38 at 22:30: there in 8 minutes, then held
    _hold_events(repo, 30, -38)
    for m in range(30, 90):
        dev = max(-38, -20 - (m - 30) * 3)
        _row(repo, m, dev, -38, hold={"level": -38, "at": _at(30).isoformat()})
    _event(repo, 90, "app_hold_end", {"at": _at(30).isoformat(), "why": "its time is up"})
    # auto: a 2-level wobble (not listed), then a settled -30 the bed never gets to
    for m in range(90, 110):
        _row(repo, m, -38, -38 + (2 if m % 7 == 0 else 0))
    for m in range(110, 180):
        _row(repo, m, -38, -20)
    # you ask for -58 and change your mind after a minute, then -50
    _hold_events(repo, 180, -58)
    _row(repo, 180, -38, -58, hold={"level": -58, "at": _at(180).isoformat()})
    _hold_events(repo, 181, -50)
    for m in range(181, 200):
        dev = max(-50, -38 - (m - 181) // 3)        # 1 level every 3 minutes: far too slow
        _row(repo, m, dev, -50, hold={"level": -50, "at": _at(181).isoformat()})
    _event(repo, 190, "bed_temp_alert",
           {"text": "The bed is slow to get there.", "kind": "slow"}, category="alert")
    repo.conn.commit()


def test_the_night(monkeypatch):
    repo = get_repo()
    _night(repo)
    r = bed_report.report(repo, NIGHT, now=datetime(2020, 3, 11, 9, 0))
    assert set(r) == {"available", "night", "summary", "asks", "alerts"}
    assert set(r["summary"]) == {"asked", "reached", "missed", "text"}
    for a in r["asks"]:
        assert set(a) == {"at", "by", "target_f", "reached_at", "reach_min", "held_min",
                          "max_drift_f", "ended_by", "status"}
        assert datetime.fromisoformat(a["at"]).utcoffset() is not None
    got = [(a["by"], a["target_f"], a["status"], a["ended_by"]) for a in r["asks"]]
    f = lambda lv: round(float(level_to_fahrenheit(lv)), 1)
    assert got == [("auto", f(-20), "ok", "you"),
                   ("you", f(-38), "ok", "time_up"),
                   ("auto", f(-20), "missed", "you"),
                   ("you", f(-58), "replaced", "you"),
                   ("you", f(-50), "slow" if r["asks"][-1]["reached_at"] else "missed",
                    "time_up")]
    mine = r["asks"][1]
    assert mine["reach_min"] == 6.0 and 50 <= mine["held_min"] <= 55
    assert mine["max_drift_f"] < 1.0
    assert r["alerts"] == [{"at": r["alerts"][0]["at"], "text": "The bed is slow to get there."}]
    assert r["summary"]["asked"] == 5 and r["summary"]["reached"] == 2
    assert r["available"] and r["night"] == NIGHT and "of 5" in r["summary"]["text"]
    _clean(repo)
    repo.close()


def test_running_and_empty(monkeypatch):
    repo = get_repo()
    _clean(repo)
    _hold_events(repo, 0, -38)
    _row(repo, 0, -20, -38, hold={"level": -38, "at": _at(0).isoformat()})
    repo.conn.commit()
    a = bed_report.report(repo, NIGHT, now=_at(2))["asks"][0]
    assert a["status"] == "running" and a["ended_by"] is None and a["reached_at"] is None
    empty = bed_report.report(repo, "2019-01-01")
    assert empty["available"] is False and empty["asks"] == [] and empty["summary"]["asked"] == 0
    _clean(repo)
    repo.close()


def test_a_full_night_is_read_quickly():
    repo = get_repo()
    _clean(repo)
    blob = {"eight_sensors": {"keys": ["x" * 20] * 120}, "recent_errors": ["y" * 100] * 10}
    for m in range(0, 1200):
        extra = dict(blob, device_level=-20, pod_guard={"commanded_level": -20}, driving=True)
        repo.conn.execute("INSERT INTO state_history (ts, state, extra) VALUES (?,?,?)",
                          (_at(m / 2).isoformat(), "maintenance", json.dumps(extra)))
    repo.conn.commit()
    t = time.perf_counter()
    bed_report.report(repo, NIGHT, now=datetime(2020, 3, 11, 12, 0))
    assert time.perf_counter() - t < 0.2
    assert not repo.conn.in_transaction
    _clean(repo)
    repo.close()


def test_the_endpoint_and_the_health_summary(monkeypatch):
    from app.main import app
    repo = get_repo()
    _night(repo)
    c = TestClient(app)
    assert c.get(f"/bed/report?night={NIGHT}").status_code in (200, 401)
    from app.security import current_user
    app.dependency_overrides[current_user] = lambda: "test"
    try:
        r = c.get(f"/bed/report?night={NIGHT}")
        assert r.status_code == 200 and r.json()["summary"]["asked"] == 5
        assert c.get("/bed/report?night=yesterday").status_code == 422
        assert c.get("/bed/report").status_code == 200
    finally:
        app.dependency_overrides.pop(current_user, None)
    public = bed_report.public_summary(repo, night=NIGHT)
    assert public["asked"] == 5 and public["alerts"] == ["slow"]
    assert "°" not in json.dumps(public) and "target_f" not in json.dumps(public)
    _clean(repo)
    repo.close()
