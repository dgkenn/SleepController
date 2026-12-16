"""GET /datacenter/* (app/datacenter.py, docs/DATA_CENTER.md): the shapes the iOS app consumes,
on synthetic nights only. The shared test DB is put back after each test (conftest)."""
from __future__ import annotations

import json
import random
from datetime import date, datetime, timedelta, timezone

from app.db import get_repo

TAG = "datacenter-test"


def _night(repo, nd: str, seed: int = 1):
    """A synthetic controller night 23:00 -> 07:00 on a 30-s grid: stages cycling, a 3-min
    awakening at 02:00 the controller logged as cold, a 5-min one at 04:00 out of bed, plus
    Apple's stages for the comparison."""
    rnd = random.Random(seed)
    d = date.fromisoformat(nd)
    t0 = datetime(d.year, d.month, d.day, 23, 0)
    rows = []
    for i in range(8 * 120):
        t = t0 + timedelta(seconds=30 * i)
        m = i / 2.0                                   # minutes since 23:00
        if m < 12:
            st = "awake"
        elif 180 <= m < 183 or 300 <= m < 305:
            st = "awake"
        else:
            cyc = (m - 12) % 90
            st = "light" if cyc < 40 else "deep" if cyc < 65 else "rem"
        presence = 0 if 300 <= m < 305 else 1
        hr = 62 - 8 * min(1.0, m / 200.0) + rnd.uniform(-1, 1) + (6 if st == "awake" else 0)
        rows.append((t.isoformat(), nd, st, 0.8, hr, 45 + rnd.uniform(-5, 5) + (8 if st == "deep" else 0),
                     14.0 + rnd.uniform(-0.3, 0.3), 0.1, presence, 80.0 + rnd.uniform(-0.5, 0.5),
                     68.0, -10, "maintenance", 1 if st == "awake" and m >= 12 else 0,
                     t.isoformat()))
    repo.conn.executemany(
        "INSERT INTO raw_samples (ts, night_date, stage, stage_confidence, heart_rate, hrv, "
        "respiratory_rate, movement, presence, bed_temp_f, room_temp_f, commanded_level, "
        "controller_state, wake_event, sample_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    at = (t0 + timedelta(minutes=180)).isoformat()
    repo.conn.execute("INSERT INTO events (ts, category, severity, code, message, data) VALUES "
                      "(?,?,?,?,?,?)", (at, "sleep", "info", "awakening", "awakening (too_cold)",
                                        json.dumps({"at": at, "cause": "too_cold", "bed_f": 78.0})))
    repo.conn.execute("INSERT INTO interventions (ts, night_date, controller_state, action, "
                      "magnitude_f, reason, held, reverted) VALUES (?,?,?,?,?,?,?,?)",
                      ((t0 + timedelta(minutes=183)).isoformat(), nd, "wake_recovery", "warm",
                       1.0, "cold wake", 0, 0))
    # Apple's stages for the same night (UTC ISO, like Health uploads)
    segs = []
    cur = t0
    for m, st in ((12, "awake"), (168, "core"), (3, "awake"), (117, "deep"), (5, "awake"),
                  (175, "rem")):
        a = cur.astimezone(timezone.utc)
        cur = cur + timedelta(minutes=m)
        segs.append((a.isoformat(), cur.astimezone(timezone.utc).isoformat(), st, "Apple Watch",
                     TAG))
    repo.conn.executemany("INSERT OR IGNORE INTO health_sleep (start, end, stage, source, received) "
                          "VALUES (?,?,?,?,?)", segs)
    repo.conn.commit()


def _eight_only_night(repo, nd: str):
    """A night only Eight Sleep recorded (as the history backfill stores it)."""
    d = date.fromisoformat(nd)
    start = datetime(d.year, d.month, d.day, 23, 30).astimezone(timezone.utc)
    series = lambda v: [[(start + timedelta(minutes=5 * k)).isoformat().replace("+00:00", "Z"),  # noqa
                         v + (k % 3)] for k in range(90)]
    sess = {"ts": start.isoformat().replace("+00:00", "Z"),
            "stages": [{"stage": "awake", "duration": 900}, {"stage": "light", "duration": 7200},
                       {"stage": "deep", "duration": 3600}, {"stage": "awake", "duration": 300},
                       {"stage": "rem", "duration": 5400}, {"stage": "light", "duration": 7200},
                       {"stage": "out", "duration": 600}],
            "timeseries": {"heartRate": series(55), "rmssd": series(48),
                           "respiratoryRate": series(14), "tempBedC": series(27),
                           "tempRoomC": series(20)}}
    from sleepctl.learning.wearable_consensus import store_eight_nights
    store_eight_nights(repo.conn, [{"day": (d + timedelta(days=1)).isoformat(), "sessions": [sess]}])


def test_last_night_full_shape(auth_client):
    nd = (date.today() - timedelta(days=2)).isoformat()
    repo = get_repo()
    try:
        _night(repo, nd)
    finally:
        repo.close()
    r = auth_client.get(f"/datacenter/last-night?date={nd}")
    assert r.status_code == 200, r.text
    d = r.json()
    for k in ("date", "in_bed", "asleep_min", "in_bed_min", "efficiency", "onset_latency_min",
              "stages", "stage_source_mix", "awakenings", "hr", "hrv", "resp", "spo2", "temps",
              "bed_actions", "coverage", "comparisons", "notes"):
        assert k in d, k
    assert d["date"] == nd and d["in_bed"]["start"].startswith(nd)
    st = d["stages"]
    assert set(st) >= {"awake", "light", "deep", "rem", "hypnogram"}
    assert st["deep"] > 0 and st["rem"] > 0
    assert st["hypnogram"] and all(len(p) == 2 and isinstance(p[0], int) for p in st["hypnogram"])
    assert st["hypnogram"][0][1] in ("awake", "light", "deep", "rem")
    assert 400 <= d["asleep_min"] <= 470 and 0 < d["efficiency"] <= 100
    assert 10 <= d["onset_latency_min"] <= 14
    assert abs(sum(d["stage_source_mix"].values()) - 1.0) < 0.01
    causes = {round(w["min"]): w["cause"] for w in d["awakenings"]}
    assert causes.get(3) == "cold" and causes.get(5) == "bathroom", d["awakenings"]
    assert all(w["evidence"] for w in d["awakenings"])
    assert d["hr"]["nadir"] is not None and 0 <= d["hr"]["nadir_frac"] <= 1
    assert d["hrv"]["rmssd_night"] and d["hrv"]["rmssd_deep"] > d["hrv"]["rmssd_night"]
    assert 13 < d["resp"]["rate"] < 15
    assert d["temps"]["bed_mean_f"] and d["temps"]["room_mean_f"] == 68.0
    assert d["temps"]["adjustments"] == 1 and d["bed_actions"]
    assert d["comparisons"]["ours"]["deep_min"] > 0
    assert "ours_vs_apple" in d["comparisons"]["agreement"]
    assert set(d["coverage"]) >= {"watch_min", "phone_min", "neither_min"}
    assert d["notes"] and all(isinstance(n, str) for n in d["notes"])


def test_last_night_from_eight_sleep_history_only(auth_client):
    nd = (date.today() - timedelta(days=40)).isoformat()
    repo = get_repo()
    try:
        _eight_only_night(repo, nd)
    finally:
        repo.close()
    d = auth_client.get(f"/datacenter/last-night?date={nd}").json()
    assert d["in_bed"]["source"] == "eightsleep"
    assert d["stage_source_mix"] == {"eightsleep": 1.0}
    assert d["stages"]["deep"] == 60 and d["stages"]["rem"] == 90
    assert d["hr"]["nadir"] and d["hr"]["source"] == "eightsleep"
    assert d["hrv"]["source"] == "eightsleep" and d["resp"]["rate"]
    assert 80 < d["temps"]["bed_mean_f"] < 83 and len(d["awakenings"]) == 1


def test_last_night_defaults_and_rejects_bad_date(auth_client):
    r = auth_client.get("/datacenter/last-night")
    assert r.status_code == 200 and r.json()["date"]       # the seeded nights' latest
    assert r.json()["asleep_min"] is not None              # rolled up when no timeline
    assert auth_client.get("/datacenter/last-night?date=12-01-2026").status_code == 400
    old = auth_client.get("/datacenter/last-night?date=2001-01-01").json()
    assert old["asleep_min"] is None and old["notes"]


def test_datacenter_requires_login(client):
    client.cookies.clear()
    for ep in ("/datacenter/last-night", "/datacenter/today", "/datacenter/trends",
               "/datacenter/drivers", "/datacenter/records"):
        assert client.get(ep).status_code in (401, 403), ep


def test_today_shape(auth_client):
    r = auth_client.get("/datacenter/today")
    assert r.status_code == 200, r.text
    d = r.json()
    for k in ("readiness", "day_plan", "energy", "movement", "daylight", "caffeine",
              "last_meal", "stress", "air"):
        assert k in d, k
    assert d["readiness"]["call"] in ("Ready", "Normal day", "Easy day")
    assert d["day_plan"]["call"] in ("PUSH", "MAINTAIN", "RECOVER")
    assert "points" in d["energy"] or d["energy"] is None or isinstance(d["energy"], dict)
    assert "time" in d["last_meal"]


def test_today_stress_from_state_of_mind(auth_client):
    repo = get_repo()
    try:
        now = datetime.now().astimezone()
        for k, v in enumerate((-0.6, -0.5)):
            ts = (now - timedelta(minutes=5 + k)).isoformat()
            if ts[:10] != now.date().isoformat():
                continue
            repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                              "VALUES (?,?,?,?,?)", (ts, "state_of_mind", v, TAG, ""))
        repo.conn.commit()
    finally:
        repo.close()
    s = auth_client.get("/datacenter/today").json()["stress"]
    if s is not None:                       # (just after midnight both entries are yesterday's)
        assert s["level"] == "high" and s["mood_mean"] <= -0.3 and s["mood_today"]


def test_trends_shape_and_windows(auth_client):
    for days in (7, 30, 90):
        r = auth_client.get(f"/datacenter/trends?days={days}")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["days"] == days
        for key in ("sleep_min", "efficiency", "deep_min", "rem_min", "awakenings_per_h",
                    "hr_nadir", "hrv", "resp_rate", "bed_temp_f", "room_temp_f", "steps",
                    "daylight_min", "caffeine_mg", "alcohol_drinks", "mood", "readiness"):
            m = d["metrics_by_key"][key]
            assert set(m) >= {"series", "baseline", "slope_per_week", "direction", "n"}
        sm = d["metrics_by_key"]["sleep_min"]
        assert sm["n"] >= min(days, 7) - 1 and sm["baseline"]["low"] <= sm["baseline"]["median"]
        assert all(set(p) == {"date", "value", "src"} for p in sm["series"])
    assert auth_client.get("/datacenter/trends?days=12").status_code == 400
    assert auth_client.get("/datacenter/trends?days=365").status_code == 200


def test_trends_picks_up_biomarkers_when_present(auth_client, monkeypatch):
    import sys
    import types
    mod = types.ModuleType("sleepctl.biomarkers")
    today = date.today()
    mod.trend_series = lambda conn, days=30: {"vo2_proxy": {"label": "VO2 proxy", "unit": "",
        "series": [{"date": (today - timedelta(days=k)).isoformat(), "value": 40 + k % 3}
                   for k in range(1, 20)]}}
    monkeypatch.setitem(sys.modules, "sleepctl.biomarkers", mod)
    d = auth_client.get("/datacenter/trends?days=30").json()
    assert d["biomarkers_available"] and "bio_vo2_proxy" in d["metrics_by_key"]
    assert d["metrics_by_key"]["bio_vo2_proxy"]["n"] == 19


def test_trends_without_biomarker_module_degrades(auth_client, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "sleepctl.biomarkers", None)     # import -> ImportError
    d = auth_client.get("/datacenter/trends?days=7").json()
    assert d["biomarkers_available"] is False


def test_drivers_shape(auth_client):
    r = auth_client.get("/datacenter/drivers")
    assert r.status_code == 200, r.text
    d = r.json()
    assert set(d) >= {"nights", "min_n", "matrix", "findings", "summary", "outcomes"}
    keys = {e["factor"] for e in d["matrix"]}
    assert {"alcohol", "late_meal", "caffeine_mg", "caffeine_last_h", "late_workout",
            "workout_min", "daylight_min", "irregular_bedtime", "room_temp_f", "bed_temp_f",
            "stress", "mood", "screen_min", "noisy"} <= keys
    for e in d["matrix"]:
        assert e["status"] in ("ok", "not_enough")
        if e["status"] == "not_enough":
            assert "not enough data yet (n=" in e["sentence"].lower()
        for c in e["cells"]:
            assert set(c) >= {"outcome", "n_with", "n_without", "effect", "ci", "sentence"}


def test_records_shape(auth_client):
    r = auth_client.get("/datacenter/records")
    assert r.status_code == 200, r.text
    d = r.json()
    assert set(d) >= {"baselines", "best_nights", "worst_nights", "streaks", "monthly"}
    b = d["baselines_by_key"]["sleep_min"]
    assert b["low"] <= b["median"] <= b["high"] and len(b["typical"]) == 2
    assert d["best_nights"] and all(n["reasons"] for n in d["best_nights"])
    assert {"sleep_7h", "regular_bedtime", "alcohol_free"} <= set(d["streaks_by_key"])
    assert d["streaks_by_key"]["sleep_7h"]["best"] >= d["streaks_by_key"]["sleep_7h"]["current"]
    assert d["monthly"]["path"] == "/reports/monthly"


def test_health_snapshot_carries_data_center_counts_only():
    from app.health_snapshot import _data_center_block
    repo = get_repo()
    try:
        out = _data_center_block(repo)
    finally:
        repo.close()
    assert set(out) == {"nights", "eight_backfill", "drivers"}
    assert out["nights"]["ours"] >= 21
    flat = json.dumps(out)
    assert "sentence" not in flat and "series" not in flat and "deep" not in flat



def test_replies_carry_the_apps_list_shapes(auth_client):
    """ios/Shared/DataCenterModels.swift reads lists: metrics, waiting, baselines, best, worst."""
    t = auth_client.get("/datacenter/trends?days=30").json()
    assert isinstance(t["metrics"], list) and isinstance(t["metrics_by_key"], dict)
    for m in t["metrics"]:
        assert m["key"] in t["metrics_by_key"] and "trend" in m and "series" in m
    d = auth_client.get("/datacenter/drivers").json()
    assert isinstance(d["waiting"], list) and isinstance(d["findings"], list)
    for w in d["waiting"]:
        assert "n" in w and "needed" in w
    r = auth_client.get("/datacenter/records").json()
    for k in ("baselines", "best", "worst", "streaks"):
        assert isinstance(r[k], list), k
    for b in r["baselines"]:
        assert {"key", "name", "low", "high", "unit"} <= set(b)
