"""The insight spine over HTTP (app/insights_api.py, docs/INSIGHT_SPINE.md): the contract shapes
the iOS app relies on (/insights/feed, /insights/feed/{id}/dismiss, /insights/now,
/tonight/context), the evidence gate on the box's nudges, the advice / attention fields in
/watch/today and the sleep audit, and the public snapshot's counts. Synthetic nights only; the
shared test database is put back after every test."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app import insights_api, services
from app.db import get_repo

TODAY = date(2026, 6, 1)                 # a Monday, well before the seeded nights
NOW = datetime(2026, 6, 1, 12, 0)
ITEM_KEYS = {"id", "kind", "title", "body", "why", "priority", "confidence", "source"}
ITEM_OPTIONAL = {"metric_key", "action", "evidence"}


@pytest.fixture()
def repo():
    from sleepctl.learning import drivers
    drivers._cache.clear()               # the drivers cache is keyed by row counts, not content
    r = get_repo()
    yield r
    r.close()
    drivers._cache.clear()


def _fill(repo, today=TODAY, **kw):
    from sleepctl.insight import synthetic
    synthetic.fill(repo.conn, today, **kw)


def _check_item(it):
    assert ITEM_KEYS <= set(it) <= ITEM_KEYS | ITEM_OPTIONAL, set(it)
    assert it["kind"] in ("action", "finding", "alert", "info")
    assert it["confidence"] in ("high", "medium", "low")
    assert isinstance(it["priority"], (int, float)) and 0.0 <= it["priority"] <= 1.0
    assert all(isinstance(it[k], str) for k in ("id", "title", "body", "why", "source"))
    if "action" in it:
        assert set(it["action"]) == {"type", "label", "target"}
        assert it["action"]["type"] in ("open", "start_experiment", "log", "none")
    if "evidence" in it:
        assert set(it["evidence"]) == {"n", "sentence"} and isinstance(it["evidence"]["n"], int)


# ------------------------------------------------------------------ the contract
def test_feed_contract_over_http(auth_client):
    r = auth_client.get("/insights/feed")
    assert r.status_code == 200, r.text
    d = r.json()
    assert set(d) == {"generated", "items", "more"}
    assert isinstance(d["more"], int) and d["more"] >= 0 and len(d["items"]) <= 3   # limit=3
    datetime.fromisoformat(d["generated"])
    for it in d["items"]:
        _check_item(it)
    assert auth_client.get("/insights/feed?limit=0").json()["items"] == []
    full = auth_client.get("/insights/feed?limit=50").json()
    assert len(full["items"]) == len(d["items"]) + d["more"] and full["more"] == 0
    assert auth_client.get("/insights/feed?limit=-1").status_code == 422


def test_dismiss_contract_over_http(auth_client):
    r = auth_client.post("/insights/feed/setup.checkin/dismiss", json={"snooze_days": 3})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert auth_client.post("/insights/feed/never.listed/dismiss").json() == {"ok": True}  # no body
    assert auth_client.post("/insights/feed/x/dismiss", json={"snooze_days": 0}).status_code == 422
    assert auth_client.post("/insights/feed/x/dismiss", json={"snooze_days": "NaN"}).status_code == 422


def test_now_contract_over_http(auth_client):
    r = auth_client.get("/insights/now")
    assert r.status_code == 200, r.text
    d = r.json()
    assert set(d) == {"phase", "headline", "detail", "primary_action"}
    assert d["phase"] in ("morning", "day", "evening", "night")
    if d["primary_action"] is not None:
        assert set(d["primary_action"]) == {"type", "label", "target"}
    if d["phase"] == "night":
        assert d["headline"] is None and d["primary_action"] is None


def test_tonight_context_contract_over_http(auth_client):
    r = auth_client.get("/tonight/context")
    assert r.status_code == 200, r.text
    d = r.json()
    assert set(d) == {"generated", "night", "advisory", "factors", "adjustments"}
    assert d["advisory"] is True and isinstance(d["adjustments"], dict)
    assert [f["factor"] for f in d["factors"]] == [
        "alcohol", "late_caffeine", "late_meal", "hard_evening_workout", "short_sleep",
        "illness_watch"]
    for f in d["factors"]:
        assert set(f) == {"factor", "label", "active_tonight", "detail", "confirmed_effect",
                          "evidence_status", "suggestion"}
        assert isinstance(f["active_tonight"], bool)
        assert f["evidence_status"] in ("confirmed", "refuted", "unknown")
        assert (f["suggestion"] is None) == (f["confirmed_effect"] is None)
        if f["confirmed_effect"] is not None:
            assert {"effect", "ci", "n"} <= set(f["confirmed_effect"])


def test_the_spine_is_login_gated():
    from app.main import app
    from fastapi.testclient import TestClient
    anon = TestClient(app)
    for path in ("/insights/feed", "/insights/now", "/tonight/context", "/insights/outcomes",
                 "/insights/evidence", "/insights/gates", "/insights/config",
                 "/insights/autopilot-reward"):
        assert anon.get(path).status_code in (401, 403), path
    assert anon.post("/insights/feed/x/dismiss").status_code in (401, 403)
    assert anon.put("/insights/config", json={"feed_cap": 3}).status_code in (401, 403)


# ------------------------------------------------------------------ the feed, with data
def test_feed_proposes_an_experiment_for_a_confirmed_driver_and_dismissal_sticks(repo):
    _fill(repo, nights=70, seed=3, effect={"deep": 35})
    out = insights_api.feed_view(repo, NOW, limit=20, inputs={}, use_cache=False)
    for it in out["items"]:
        _check_item(it)
    by = {i["id"]: i for i in out["items"]}
    prop = by["loop.propose.alcohol"]
    assert prop["kind"] == "action" and prop["action"]["type"] == "start_experiment"
    assert prop["action"]["target"] == "change_alcohol" and prop["evidence"]["n"] == 70
    pr = [i["priority"] for i in out["items"]]
    assert pr == sorted(pr, reverse=True)
    # the top three are what Home gets
    top3 = insights_api.feed_view(repo, NOW, limit=3, inputs={}, use_cache=False)
    assert [i["id"] for i in top3["items"]] == [i["id"] for i in out["items"][:3]]
    assert top3["more"] == len(out["items"]) - 3
    # snooze, then dismiss
    from sleepctl.insight import feed
    feed.dismiss(repo.conn, "loop.propose.alcohol", snooze_days=5, now=NOW)
    ids = lambda when: [i["id"] for i in insights_api.feed_view(                 # noqa: E731
        repo, when, limit=20, inputs={}, use_cache=False)["items"]]
    # snoozed: the whole subject is quiet (not re-told by the drivers finding either) ...
    assert not {"loop.propose.alcohol", "drivers.alcohol.deep_min"} & set(ids(NOW + timedelta(days=4)))
    # ... and back once the snooze ends
    assert {"loop.propose.alcohol", "drivers.alcohol.deep_min"} & set(ids(NOW + timedelta(days=6)))


def test_the_proposals_target_starts_through_the_existing_endpoint(auth_client, repo):
    from sleepctl.learning import drivers
    today = datetime.now().date()
    _fill(repo, today=today, nights=70, seed=3, effect={"deep": 35})
    drivers._cache.clear()
    items = auth_client.get("/insights/feed?limit=50").json()["items"]
    prop = next(i for i in items if i["id"] == "loop.propose.alcohol")
    r = auth_client.post("/experiments/from-template", json={"key": prop["action"]["target"]})
    assert r.status_code == 200, r.text
    exp = r.json()
    assert exp["metric"] == "night_score" and exp["variable"] == "factor:alcohol"
    drivers._cache.clear()
    items = auth_client.get("/insights/feed?limit=50").json()["items"]
    ids = [i["id"] for i in items]
    assert f"experiment.running.{exp['id']}" in ids and "loop.propose.alcohol" not in ids
    assert auth_client.post("/experiments/from-template",
                            json={"key": "change_bed_temp_f"}).status_code in (409, 422)


def test_now_uses_the_day_and_the_feed(repo):
    from sleepctl.insight import feed
    r = {"call": "Easy day", "score": 48, "advice": "keep training light", "reasons": ["HRV down"]}
    plan = {"call": "RECOVER", "headline": "Recover: go easy today and get to bed early.",
            "actions": ["In bed by 22:15."], "bedtime": {"target": "22:15", "wind_down": "21:15"}}
    items = feed.from_readiness(r, TODAY) + feed.from_day_plan(plan, TODAY)
    ranked = [feed.public(i) for i in feed.rank(items, {}, NOW, 10)]
    assert len(ranked) == 1 and ranked[0]["source"] == "day_plan"       # one call, said once
    v = feed.now_view(datetime(2026, 6, 1, 8, 30), readiness=r, plan=plan, feed_items=ranked)
    assert v["phase"] == "morning" and v["headline"] == "Easy day · readiness 48"
    v = feed.now_view(datetime(2026, 6, 1, 15, 0), readiness=r, plan=plan, feed_items=ranked)
    assert v["headline"] == plan["headline"] and v["primary_action"]["target"] == "day_plan"
    assert insights_api.now_view(repo, datetime(2026, 6, 1, 2, 0)) == {
        "phase": "night", "headline": None, "detail": None, "primary_action": None}


# ------------------------------------------------------------------ tonight's context
def test_tonight_context_adjusts_only_for_a_confirmed_and_active_factor(repo):
    _fill(repo, nights=70, seed=3, effect={"deep": 35})
    evening = datetime(2026, 6, 1, 21, 30)
    quiet = insights_api.tonight_context(repo, evening, audit={}, use_cache=False)
    alc = quiet["factors"][0]
    assert alc["evidence_status"] == "confirmed" and alc["confirmed_effect"]["n"] == 70
    assert alc["suggestion"] == {"protect_second_half": True, "no_explore": True}
    assert not alc["active_tonight"] and quiet["adjustments"] == {}
    repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) VALUES (?,?,?,?,?)",
                      (datetime(2026, 6, 1, 19, 0).astimezone(timezone.utc).isoformat(),
                       "alcoholic_beverages", 1.0, "{}", ""))
    repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) VALUES (?,?,?,?,?)",
                      (datetime(2026, 6, 1, 16, 0).astimezone(timezone.utc).isoformat(),
                       "dietary_caffeine", 120.0, "{}", ""))
    repo.conn.commit()
    busy = insights_api.tonight_context(repo, evening, audit={"debt_h": 3.0}, use_cache=False)
    f = {x["factor"]: x for x in busy["factors"]}
    assert f["alcohol"]["active_tonight"] and f["late_caffeine"]["active_tonight"]
    assert f["short_sleep"]["active_tonight"] and "sleep debt" in f["short_sleep"]["detail"]
    # caffeine is active but NOT confirmed: it contributes nothing
    assert f["late_caffeine"]["suggestion"] is None and f["late_caffeine"]["confirmed_effect"] is None
    assert busy["adjustments"] == {"protect_second_half": True, "no_explore": True}
    assert json.loads(json.dumps(busy)) == busy


# ------------------------------------------------------------------ the gate on the nudges
def _live_health(repo, now):
    iso = datetime.now(timezone.utc).isoformat()
    repo.conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
                      "VALUES (?,?,?,?,?)", (iso, "step_count", 500, "{}", iso))
    repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('nudges_config', 'nudges_sent')")
    repo.conn.commit()


def _daylight(repo, when):
    return [n for n in services.due_nudges(repo, when) if n["kind"] == "daylight"]


def test_daylight_nudge_is_suppressed_when_your_data_says_no_effect(repo):
    from sleepctl.insight import evidence
    late_morning = datetime.now().replace(hour=11, minute=0, second=0, microsecond=0)
    _fill(repo, today=late_morning.date(), nights=64, alcohol="none", noise=False)
    _live_health(repo, late_morning)
    assert evidence.confirmed(repo.conn, "daylight_min", today=late_morning.date(),
                              use_cache=False)["status"] == "refuted"
    assert _daylight(repo, late_morning) == []                    # it used to be sent
    assert services.wellness_nudges(repo, late_morning) == []
    assert evidence.snapshot(repo.conn)["by_decision"] == {"refuted": 1}
    # the phone's own daylight reminder is told the same
    g = services.nudge_gate(repo, "daylight", late_morning, record=False)
    assert g["allowed"] is False and "No effect for you" in g["why"]
    # the stale-air nudge is safety / logistics: never gated
    assert services.nudge_gate(repo, "air", late_morning)["decision"] == "exempt"


def test_daylight_nudge_while_still_learning_is_gentle_and_rate_limited(repo):
    from sleepctl.insight import evidence
    late_morning = datetime.now().replace(hour=11, minute=0, second=0, microsecond=0)
    _live_health(repo, late_morning)
    due = _daylight(repo, late_morning)
    assert len(due) == 1 and due[0]["gentle"] is True and "Still learning" in due[0]["why"]
    assert [n["kind"] for n in services.wellness_nudges(repo, late_morning)
            if n["kind"] == "daylight"] == ["daylight"]
    # not tomorrow or the day after (one gentle default in three days), then again
    assert _daylight(repo, late_morning + timedelta(days=1)) == []
    assert _daylight(repo, late_morning + timedelta(days=2)) == []
    assert len(_daylight(repo, late_morning + timedelta(days=3, minutes=1))) == 1
    # a confirmed effect lifts the limit and carries its finding as the why
    evidence.record_experiment(repo.conn, "daylight_min", status="confirmed", effect=6.0,
                               ci=[2.0, 10.0], n=14,
                               sentence="Days with 30 min outside scored 6 points higher.")
    due = _daylight(repo, late_morning + timedelta(days=1))
    assert len(due) == 1 and not due[0]["gentle"]
    assert due[0]["why"] == "Days with 30 min outside scored 6 points higher."


def _drink_setup(repo, monkeypatch, evening):
    from app import day_coach
    from sleepctl.learning import alcohol_impact
    sent = []
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    monkeypatch.setattr(services, "_phone_push",
                        lambda repo, title, body, tag, level="active": sent.append(tag))
    monkeypatch.setattr(day_coach, "_audit", lambda repo: {})
    monkeypatch.setattr(alcohol_impact, "drink_estimate", lambda conn, drinks=1.0: {
        "text": "Heads up: a drink usually costs you about 18 min of deep sleep."})
    repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('day_nudges_config', 'day_nudges_sent')")
    day_coach.config_update(repo, {"nap": False, "shower": False, "monthly": False})
    for k in range(4):
        when = evening + timedelta(days=k, minutes=-5)
        repo.conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, received) "
                          "VALUES (?,?,?,?)", (when.isoformat(), "alcoholic_beverages", 1.0, ""))
    repo.conn.commit()
    return day_coach, sent


def test_drink_nudge_gentle_once_then_rate_limited_and_never_when_refuted(repo, monkeypatch):
    evening = datetime(2026, 6, 1, 18, 40)
    day_coach, sent = _drink_setup(repo, monkeypatch, evening)
    due = day_coach.send_day_nudges(repo, evening)
    assert [n["kind"] for n in due] == ["alcohol"] and due[0]["gentle"] and due[0]["why"]
    assert day_coach.send_day_nudges(repo, evening + timedelta(days=1)) == []      # rate limit
    assert [n["kind"] for n in day_coach.send_day_nudges(repo, evening + timedelta(days=3))] == \
        ["alcohol"]
    assert len(sent) == 2


def test_drink_nudge_is_never_sent_when_alcohol_makes_no_difference_for_you(repo, monkeypatch):
    from sleepctl.insight import evidence
    evening = datetime(2026, 6, 1, 18, 40)
    _fill(repo, nights=64, alcohol="alternate", noise=False)
    day_coach, sent = _drink_setup(repo, monkeypatch, evening)
    assert evidence.confirmed(repo.conn, "alcohol", today=TODAY)["status"] == "refuted"
    assert day_coach.send_day_nudges(repo, evening) == []
    assert day_coach.send_day_nudges(repo, evening + timedelta(minutes=1)) == [] and sent == []
    # ... and with a confirmed effect it is sent every evening, with the finding as the why
    evidence.record_experiment(repo.conn, "alcohol", status="confirmed", effect=-8.0,
                               ci=[-12.0, -4.0], n=16, sentence="Nights with a drink scored 8 lower.")
    for k in (1, 2):
        due = day_coach.send_day_nudges(repo, evening + timedelta(days=k))
        assert [n["kind"] for n in due] == ["alcohol"]
        assert due[0]["why"] == "Nights with a drink scored 8 lower." and not due[0]["gentle"]
    assert len(sent) == 2


def test_day_endpoints_tell_the_phone_whether_to_nudge(auth_client):
    for path in ("/day/caffeine", "/day/light", "/day/meals", "/day/movement"):
        r = auth_client.get(path)
        assert r.status_code == 200, (path, r.text)
        n = r.json()["nudge"]
        assert set(n) == {"allowed", "status", "why", "gentle", "next_gentle"}, path
        assert isinstance(n["allowed"], bool) and n["why"]
    g = auth_client.get("/insights/gates").json()
    assert {"daylight", "alcohol", "caffeine", "meal", "movement"} <= set(g["gates"])
    assert "air" in g["exempt"] and "illness" in g["exempt"]


# ------------------------------------------------------------------ module wiring over HTTP
def test_watch_today_gains_attention_drivers_and_tonight_advice(auth_client, repo):
    d = auth_client.get("/watch/today").json()
    assert "attention" in d and d["attention"] is None                 # nothing out of range
    now = datetime(2026, 6, 1, 9, 0)
    from sleepctl.biomarkers import engine
    engine.ensure_schema(repo.conn)
    vals = [14.0 + 0.05 * (i % 3) for i in range(14)] + [17.4]
    for i, v in enumerate(vals):
        day = (TODAY - timedelta(days=len(vals) - i)).isoformat()
        repo.conn.execute("INSERT OR REPLACE INTO biomarkers (date, key, value, quality, n, meta, "
                          "computed) VALUES (?,?,?,?,?,?,?)",
                          (day, "resp_rate_night", v, "good", 8, json.dumps({"src": "apple"}), ""))
    repo.conn.commit()
    audit = {"tonight": {"in_bed_by": "21:30", "asleep_by": "21:45", "lights_down_by": "20:30",
                         "wake": "06:30"}, "onset_mean": "23:15", "latency_min": 15,
             "need_h": 8.0, "sri": 60.0}
    adv = insights_api.tonight_advice(repo, audit, now)
    assert adv["suggested_bed"] == "22:30" and "Regularity 60/100" in adv["regularity_note"]
    audit["tonight"].update({k: adv[k] for k in ("suggested_bed", "suggested_wake_window",
                                                 "regularity_note")})
    out = services.watch_today(repo, audit, now=now)
    assert out["tonight"]["in_bed_by"] == "21:30"                      # the plan is untouched
    assert out["tonight"]["suggested_bed"] == "22:30" and out["tonight"]["regularity_note"]
    assert out["tonight"]["suggested_wake_window"] == {"from": "06:10", "to": "06:30"}
    a = out["attention"]
    assert {"key", "title", "value", "status"} <= set(a)
    assert a["key"] == "resp_rate_night" and a["status"] == "high" and a["value"] == 17.4
    assert isinstance((out.get("readiness") or {}).get("drivers", []), list)
    assert isinstance(out["day_plan"]["drivers"], list)


def test_sleep_audit_carries_the_advice_fields(auth_client, monkeypatch):
    from sleepctl.learning import schedule_audit
    monkeypatch.setattr(schedule_audit, "audit", lambda conn, **kw: {
        "nights": 10, "need_h": 8.0, "onset_mean": "23:15", "latency_min": 15, "sri": 88.0,
        "tonight": {"wake": "06:30", "asleep_by": "22:30", "in_bed_by": "22:15",
                    "lights_down_by": "21:15", "wake_is_usual": True}})
    d = auth_client.get("/sleep/audit").json()
    t = d["tonight"]
    assert t["in_bed_by"] == "22:15" and t["suggested_bed"] == "22:15"
    assert "steady schedule" in t["regularity_note"] and t["suggested_wake_window"]["to"] == "06:30"
    assert d["tonight_advice"]["advisory"] is True
    w = auth_client.get("/watch/today").json()
    assert w["tonight"]["suggested_bed"] == "22:15" and w["tonight"]["regularity_note"]


def test_day_plan_and_reports_keep_their_shape_and_gain_the_spine_keys(auth_client):
    p = auth_client.get("/day/plan").json()
    assert p["call"] in ("PUSH", "MAINTAIN", "RECOVER") and isinstance(p["drivers"], list)
    assert len(p["markers"]) == 6 and {"key", "name", "status", "moved"} <= set(p["markers"][0])
    m = auth_client.get("/morning").json()["readiness"]
    assert m is None or (isinstance(m["drivers"], list) and "illness_supporting" in m)
    doc = auth_client.get("/report/doctor").json()
    assert isinstance(doc["markers"], list) and "resp_rate_trend" in doc
    assert {m_["key"] for m_ in doc["markers"]} <= {"breathing_disturbances", "spo2_min",
                                                    "spo2_below90", "resp_rate_night"}
    assert "night_score" in auth_client.get("/review/weekly").json() or \
        auth_client.get("/review/weekly").json().get("nights") == 0
    assert "night_score" in auth_client.get("/reports/monthly").json() or \
        auth_client.get("/reports/monthly").json().get("focus") is None
    rec = auth_client.get("/datacenter/records").json()
    assert rec["ranked_by"] in ("night_score", "composite_z")
    pw = auth_client.get("/perfect-weights").json()
    assert "night_score" in pw and "modes" in pw
    assert "waso_min" in {o["key"] for o in auth_client.get("/datacenter/drivers").json()["outcomes"]}


# ------------------------------------------------------------------ the pieces over HTTP
def test_outcomes_evidence_config_and_reward_endpoints(auth_client):
    o = auth_client.get("/insights/outcomes").json()
    assert set(o) == {"night", "definition"}
    assert {"date", "vector", "components", "score", "coverage", "usable"} <= set(o["night"])
    assert {d["key"] for d in o["definition"]} >= {"awakenings_per_h", "waso_min", "efficiency",
                                                   "stable_sleep_frac", "hr_nadir", "hrv",
                                                   "comfort_band_frac", "onset_latency_min",
                                                   "rating"}
    assert auth_client.get("/insights/outcomes?date=nope").status_code == 400
    e = auth_client.get("/insights/evidence?factor=alcohol").json()
    assert {"confirmed", "effect", "ci", "n", "reason", "status"} <= set(e)
    assert auth_client.get("/insights/evidence?factor=nope").status_code == 404
    assert len(auth_client.get("/insights/evidence").json()["factors"]) >= 15
    cfg = {t["name"]: t for t in auth_client.get("/insights/config").json()["tunables"]}
    assert cfg["outcomes_for_autopilot"]["value"] is True          # on by default
    assert cfg["outcomes_for_experiments"]["value"] is True and cfg["coverage_min"]["value"] == 0.5
    r = auth_client.put("/insights/config", json={"outcomes_for_autopilot": False, "feed_cap": 4})
    assert r.status_code == 200
    cfg = {t["name"]: t["value"] for t in r.json()["tunables"]}
    assert cfg["outcomes_for_autopilot"] is False and cfg["feed_cap"] == 4
    assert auth_client.put("/insights/config", json={"coverage_min": 3}).status_code == 422
    assert auth_client.put("/insights/config", json={"coverage_min": "NaN"}).status_code == 422
    rw = auth_client.get("/insights/autopilot-reward").json()
    assert rw["enabled"] is False and rw["nights"] == [] and "by_reward" in rw


def test_coverage_comes_from_night_coverage_in_the_api_process(repo):
    """In the API process ``app.night_coverage`` is importable: a night scored from our own
    stager is trusted by the share of it the Watch or the phone covered."""
    from sleepctl.insight import outcomes
    nd = "2026-05-31"
    repo.conn.execute("INSERT OR REPLACE INTO nightly_summaries (date, total_sleep_min, "
                      "sleep_efficiency, wake_events, waso_min, avg_hrv) VALUES (?,?,?,?,?,?)",
                      (nd, 420.0, 0.9, 3, 25.0, 50.0))
    t0 = datetime(2026, 5, 31, 23, 0)
    for m in range(0, 480, 5):                       # an 8 h session the controller ran
        repo.conn.execute("INSERT INTO raw_samples (ts, night_date, controller_state) "
                          "VALUES (?,?,?)", ((t0 + timedelta(minutes=m)).isoformat(), nd,
                                             "maintenance"))
    repo.conn.commit()
    assert outcomes.signal_coverage(repo.conn, nd) == 0.0        # no Watch, no phone
    o = outcomes.night_outcomes(repo.conn, nd)
    assert o["coverage"]["core_source"] == "ours" and o["coverage"]["signal"] == 0.0
    assert o["score"] is not None and o["usable"] is False and o["coverage"]["quality"] == "low"
    # the feed says so, and the night is left out of the records' ranking
    ids = [i["id"] for i in insights_api.feed_view(repo, NOW, limit=50, inputs={},
                                                   use_cache=False)["items"]]
    assert f"coverage.{nd}" in ids


# ------------------------------------------------------------------ the public snapshot
def test_health_snapshot_insight_block_is_counts_only(auth_client, repo):
    from app import health_snapshot
    _fill(repo, nights=70, seed=3, effect={"deep": 35})
    insights_api.feed_view(repo, NOW, limit=3, inputs={}, use_cache=False)
    services.nudge_gate(repo, "alcohol", NOW)
    block = health_snapshot._insight_block(repo)
    assert set(block) == {"feed", "gate", "autopilot_reward", "loop"}
    assert block["feed"]["items"] >= 1 and sum(block["feed"]["by_kind"].values()) == block["feed"]["items"]
    assert block["gate"]["decisions"] == 1
    flat = json.dumps(block)
    for word in ("alcohol", "deep", "2026", "sleep", "sentence", "effect"):
        assert word not in flat, word

    def numbers(x):
        if isinstance(x, dict):
            for v in x.values():
                yield from numbers(v)
        elif isinstance(x, bool):
            return
        elif isinstance(x, (int, float)):
            yield x
    assert all(isinstance(n, int) for n in numbers(block))        # counts: never a measurement
    snap = health_snapshot.build_health_snapshot(repo)
    assert snap["insight"] == health_snapshot.scrub(block)
