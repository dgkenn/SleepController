"""GET /datacenter/night-timeline and GET /datacenter/system (app/datacenter.py,
docs/DATA_CENTER.md sections 7 and 8): the shapes the iOS app's night timeline and System
screen consume, on synthetic nights only."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from app.db import get_repo

from test_datacenter_api import _eight_only_night, _night

SERIES = ("stage", "hr", "hrv", "resp", "bed_f", "room_f", "target_f", "movement")


def _seed(nd: str):
    """The synthetic controller night, plus what you logged around it: a meal 2 h before bed,
    a coffee at 16:00, a drink at 21:30 and a snore at 01:00."""
    d = date.fromisoformat(nd)
    t0 = datetime(d.year, d.month, d.day, 23, 0)
    repo = get_repo()
    try:
        _night(repo, nd)
        repo.conn.execute("INSERT INTO events (ts, category, severity, code, message, data) "
                          "VALUES (?,?,?,?,?,?)",
                          ((t0 - timedelta(hours=2)).isoformat(), "wellness", "info", "meal",
                           "meal logged", '{"kind": "meal"}'))
        for when, metric, value in ((t0 - timedelta(hours=7), "dietary_caffeine", 95.0),
                                    (t0 - timedelta(minutes=90), "alcoholic_beverages", 1.0),
                                    (t0 - timedelta(hours=30), "dietary_caffeine", 200.0)):
            repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                              "VALUES (?,?,?,?,?)",
                              (when.astimezone(timezone.utc).isoformat(), metric, value, None,
                               "test"))
        from sleepctl.learning import night_events
        night_events.record(repo.conn, [{"t": (t0 + timedelta(hours=2)).timestamp(),
                                         "kind": "snore", "conf": 0.9}],
                            now=(t0 + timedelta(hours=3)).astimezone(timezone.utc))
        repo.conn.commit()
    finally:
        repo.close()
    return t0


def test_night_timeline_is_one_aligned_minute_grid(auth_client):
    nd = (date.today() - timedelta(days=2)).isoformat()
    t0 = _seed(nd)
    r = auth_client.get(f"/datacenter/night-timeline?date={nd}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["date"] == nd and d["source"] == "timeline" and d["epoch_s"] == 60
    assert d["start_unix"] == int(t0.timestamp()) and 470 <= d["n"] <= 481
    assert d["end_unix"] == d["start_unix"] + 60 * d["n"]
    # every series is on the same grid
    assert set(d["series"]) == set(SERIES), sorted(d["series"])
    assert all(len(d["series"][k]) == d["n"] for k in SERIES)
    st = d["series"]["stage"]
    assert st[0] == "awake" and st[180] == "awake" and st[60] in ("light", "deep", "rem")
    assert 50 < d["series"]["hr"][100] < 70 and 79 < d["series"]["bed_f"][10] < 81
    assert d["series"]["room_f"][5] == 68.0 and d["series"]["movement"][5] == 0.1
    assert 55 <= d["series"]["target_f"][5] <= 110          # the commanded level, as °F
    assert d["sources"]["hr"] == "ours" and d["sources"]["target_f"] == "commanded"
    # the same hypnogram /datacenter/last-night publishes
    hyp = auth_client.get(f"/datacenter/last-night?date={nd}").json()["stages"]["hypnogram"]
    assert [s for s in st if s] == [s for _, s in hyp]


def test_night_timeline_markers(auth_client):
    nd = (date.today() - timedelta(days=2)).isoformat()
    t0 = _seed(nd)
    d = auth_client.get(f"/datacenter/night-timeline?date={nd}").json()
    ms = d["markers"]
    assert ms == sorted(ms, key=lambda m: m["t_unix"])
    assert all({"t_unix", "t", "kind", "type", "label", "before_bed_min"} <= set(m) for m in ms)
    wakes = [m for m in ms if m["kind"] == "awakening"]
    assert {m["type"] for m in wakes} == {"cold", "bathroom"}
    assert all(m["detail"] and m["label"].startswith("Awake") for m in wakes)
    bed = [m for m in ms if m["kind"] == "bed"]
    assert len(bed) == 1 and bed[0]["type"] == "warm" and bed[0]["label"] == "Warmer 1.0°F"
    assert bed[0]["t_unix"] == int((t0 + timedelta(minutes=183)).timestamp())
    assert bed[0]["detail"] == "cold wake"
    ev = {m["type"]: m for m in ms if m["kind"] == "event"}
    assert set(ev) == {"meal", "caffeine", "alcohol", "sound"}, sorted(ev)
    assert ev["meal"]["label"] == "Late meal" and ev["meal"]["before_bed_min"] == 120
    assert ev["caffeine"]["label"] == "Caffeine 95 mg" and ev["caffeine"]["before_bed_min"] == 420
    assert ev["alcohol"]["label"] == "1 drink" and ev["sound"]["label"] == "Snoring"
    assert ev["sound"]["before_bed_min"] is None            # during the night
    # the coffee the day before is not this night's
    assert sum(1 for m in ms if m["type"] == "caffeine") == 1


def test_night_timeline_collapses_runs_of_the_same_bed_action(auth_client):
    nd = (date.today() - timedelta(days=3)).isoformat()
    d0 = date.fromisoformat(nd)
    t0 = datetime(d0.year, d0.month, d0.day, 23, 0)
    repo = get_repo()
    try:
        _night(repo, nd)
        for k in range(6):                               # six holds, 2 min apart
            repo.conn.execute(
                "INSERT INTO interventions (ts, night_date, controller_state, action, "
                "magnitude_f, reason, held, reverted) VALUES (?,?,?,?,?,?,?,?)",
                ((t0 + timedelta(minutes=30 + 2 * k)).isoformat(), nd, "maintenance", "hold",
                 0.0, "in band", 1, 0))
        repo.conn.commit()
    finally:
        repo.close()
    bed = [m for m in auth_client.get(f"/datacenter/night-timeline?date={nd}").json()["markers"]
           if m["kind"] == "bed"]
    assert [(m["type"], m["count"]) for m in bed] == [("hold", 6), ("warm", 1)]
    assert bed[0]["label"] == "Held (x6)"


def test_night_timeline_shows_the_steady_holds_corrections(auth_client):
    import json
    nd = (date.today() - timedelta(days=3)).isoformat()
    d0 = date.fromisoformat(nd)
    t0 = datetime(d0.year, d0.month, d0.day, 23, 0)
    repo = get_repo()
    try:
        _night(repo, nd)
        for minute, delta in ((60, 1), (64, 1), (200, -1)):
            repo.conn.execute(
                "INSERT INTO events (ts, category, severity, code, message, data) VALUES "
                "(?,?,?,?,?,?)",
                ((t0 + timedelta(minutes=minute)).isoformat(), "thermal", "info",
                 "steady_hold_correction", "steady hold",
                 json.dumps({"reference_f": 85.0, "measured_f": 84.2, "level_delta": delta})))
        repo.conn.commit()
    finally:
        repo.close()
    bed = [m for m in auth_client.get(f"/datacenter/night-timeline?date={nd}").json()["markers"]
           if m["kind"] == "bed" and m["type"].startswith("hold_")]
    assert [(m["type"], m["count"]) for m in bed] == [("hold_warmer", 2), ("hold_cooler", 1)]
    assert bed[0]["label"] == "Held steady: a touch warmer (x2)"
    assert bed[0]["detail"] == "surface 84.2°F against your 85.0°F"
    assert bed[0]["t_unix"] == int((t0 + timedelta(minutes=60)).timestamp())


def test_system_carries_the_steady_hold(auth_client):
    import json
    repo = get_repo()
    try:
        row = repo.conn.execute("SELECT extra FROM runtime_state WHERE id = 1").fetchone()
        extra = json.loads(row[0]) if row and row[0] else {}
        extra["hold"] = {"live": True, "status": "holding", "owner_level": 20,
                         "reference_f": 85.2, "measured_f": 84.9, "error_f": -0.3,
                         "correcting": False, "level": 21}
        repo.conn.execute("UPDATE runtime_state SET extra = ? WHERE id = 1", (json.dumps(extra),))
        repo.conn.commit()
    finally:
        repo.close()
    hold = auth_client.get("/datacenter/system").json()["device"]["hold"]
    assert hold == {"live": True, "status": "holding", "reference_f": 85.2, "measured_f": 84.9,
                    "error_f": -0.3, "correcting": False}


def test_records_list_says_which_way_is_better(auth_client):
    base = auth_client.get("/datacenter/records").json()["baselines"]
    by = {b["key"]: b for b in base}
    assert by and all("better" in b for b in base)
    if "sleep_min" in by:
        assert by["sleep_min"]["better"] == 1


def test_night_timeline_from_eight_sleep_history_only(auth_client):
    nd = (date.today() - timedelta(days=40)).isoformat()
    repo = get_repo()
    try:
        _eight_only_night(repo, nd)
    finally:
        repo.close()
    d = auth_client.get(f"/datacenter/night-timeline?date={nd}").json()
    assert d["n"] > 300 and all(len(v) == d["n"] for v in d["series"].values())
    assert {"stage", "hr", "hrv", "resp", "bed_f", "room_f"} <= set(d["series"])
    assert "target_f" not in d["series"]                   # nothing was commanded
    assert d["sources"]["hr"] == "eightsleep" and d["sources"]["stage"] == "eightsleep"
    hr = [v for v in d["series"]["hr"] if v is not None]
    assert 60 <= len(hr) <= 90 and all(50 < v < 60 for v in hr)     # 5-minute points
    assert 80 < next(v for v in d["series"]["bed_f"] if v is not None) < 85


def test_night_timeline_without_a_timeline_and_bad_dates(auth_client):
    r = auth_client.get("/datacenter/night-timeline")      # the seeded nights: rollups only
    assert r.status_code == 200
    d = r.json()
    assert d["date"] and d["n"] == 0 and d["series"] == {} and d["markers"] == []
    old = auth_client.get("/datacenter/night-timeline?date=2001-01-01").json()
    assert old["n"] == 0 and old["start_unix"] is None
    assert auth_client.get("/datacenter/night-timeline?date=12-01-2026").status_code == 400


def test_system_summary_shape(auth_client):
    r = auth_client.get("/datacenter/system")
    assert r.status_code == 200, r.text
    d = r.json()
    assert set(d) >= {"generated", "health", "daemon", "device", "wearable", "learning",
                      "alerts", "nights"}
    h = d["health"]
    assert h["verdict"] in ("HEALTHY", "DEGRADED", "DOWN") and h["headline"]
    assert h["checks"] and all(set(c) == {"id", "title", "status", "detail", "remedy"}
                               for c in h["checks"])
    order = {"fail": 0, "warn": 1, "ok": 2, "info": 3}
    ranks = [order.get(c["status"], 9) for c in h["checks"]]
    assert ranks == sorted(ranks)                           # what needs attention comes first
    assert sum(h["counts"].values()) == len(h["checks"])
    assert set(d["daemon"]) >= {"alive", "stale", "state", "mode", "in_session"}
    assert set(d["device"]) >= {"online", "has_water", "priming", "firmware_version",
                                "power_on", "bed_now_f", "reported"}
    assert d["device"]["power_on"] is True and d["device"]["reported"] is False
    learn = d["learning"]
    assert set(learn) == {"autopilot", "comfort_band", "staging_trust", "personal_stager",
                          "model", "biomarkers", "thermal_strategy"}
    ts = learn["thermal_strategy"]
    assert ts["surface_loop"]["actuates"] is False and "pct_within_05" in ts["steady_hold"]
    assert d["device"]["hold"] is None                      # nothing is being held
    assert isinstance(learn["autopilot"]["enabled"], bool)
    assert learn["staging_trust"]["trusted"] is False and learn["staging_trust"]["reason"]
    assert learn["personal_stager"]["enabled"] is False and learn["personal_stager"]["min_nights"]
    assert learn["model"]["clean_nights"] >= 1
    assert learn["biomarkers"]["total"] > 10 and learn["biomarkers"]["with_value"] >= 0
    assert isinstance(d["alerts"], list) and d["nights"]["last_30_days"] >= 1


def test_system_reports_the_pod_and_the_band_in_force(auth_client):
    import json
    repo = get_repo()
    try:
        row = repo.conn.execute("SELECT extra FROM runtime_state WHERE id = 1").fetchone()
        extra = json.loads(row[0]) if row and row[0] else {}
        extra["device"] = {"online": True, "has_water": False, "priming": False,
                           "needs_priming": True, "sensor_connected": True,
                           "firmware_version": "9.9.9", "serial": "never-sent"}
        repo.conn.execute("UPDATE runtime_state SET extra = ? WHERE id = 1", (json.dumps(extra),))
        from sleepctl.learning import comfort_in_force
        comfort_in_force.record(repo.conn, {"cool_edge_f": 76.0, "neutral_f": 80.0,
                                            "warm_edge_f": 84.0, "source": "revealed",
                                            "revealed": True})
        repo.conn.commit()
    finally:
        repo.close()
    d = auth_client.get("/datacenter/system").json()
    dev = d["device"]
    assert dev["reported"] is True and dev["online"] is True and dev["has_water"] is False
    assert dev["needs_priming"] is True and dev["firmware_version"] == "9.9.9"
    assert "serial" not in dev
    band = d["learning"]["comfort_band"]
    assert (band["cool_edge_f"], band["warm_edge_f"]) == (76.0, 84.0)
    assert band["user_chosen"] is True and band["recorded"] is True


def test_timeline_and_system_require_login(client):
    client.cookies.clear()
    for ep in ("/datacenter/night-timeline", "/datacenter/system"):
        assert client.get(ep).status_code in (401, 403), ep
