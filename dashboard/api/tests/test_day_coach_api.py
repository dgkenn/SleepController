"""The day: nap coach, shower timing, work-room air, monthly report (app/day_coach.py)."""
from __future__ import annotations

import json
from datetime import datetime


def _repo():
    from app.db import get_repo
    return get_repo()


def _clear(repo):
    for sql in ("DELETE FROM settings_kv WHERE key IN ('day_nudges_config', 'day_nudges_sent')",
                "DELETE FROM room_air", "DELETE FROM room_air_prompts"):
        try:
            repo.conn.execute(sql)
        except Exception:
            pass
    repo.conn.commit()


def test_nap_coach_endpoint_shape(auth_client):
    r = auth_client.get("/day/nap-coach")
    assert r.status_code == 200
    d = r.json()
    for k in ("suggest", "why_not", "duration_min", "cutoff", "can_arm", "wake", "bed"):
        assert k in d
    assert d["duration_min"] == 20 and d["cutoff"] == "15:00"


def test_nap_coach_arm_queues_the_existing_nap(auth_client, monkeypatch):
    from app import day_coach, services
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    r = auth_client.post("/day/nap-coach/arm", json={"override": True})
    assert r.status_code == 200, r.text
    assert r.json()["queued"] == "start_nap"
    repo = _repo()
    try:
        row = repo.conn.execute("SELECT type, payload FROM commands WHERE id=?",
                                (r.json()["command_id"],)).fetchone()
        assert row[0] == "start_nap" and json.loads(row[1])["duration_min"] == 20
        assert day_coach._sent(repo).get("nap_armed") == datetime.now().date().isoformat()
    finally:
        _clear(repo)
        repo.close()
    # longer than a power nap is refused by validation (grogginess zone)
    assert auth_client.post("/day/nap-coach/arm", json={"duration_min": 30}).status_code == 422


def test_nap_coach_arm_refused_after_15_without_override(auth_client, monkeypatch):
    from app import day_coach, services

    class Late(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 15, 16, 0)

    monkeypatch.setattr(day_coach, "datetime", Late)
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    r = auth_client.post("/day/nap-coach/arm", json={})
    assert r.status_code == 409 and "15:00" in r.json()["detail"]


def test_room_climate_work_room_air_kept_apart_from_bedroom(auth_client):
    repo = _repo()
    try:
        _clear(repo)
        from sleepctl.learning import room_climate
        before = room_climate.latest(repo.conn, max_age_min=10_000)
        r = auth_client.post("/room/climate", json={"room": "work", "temp_f": 66.0,
                                                    "humidity": 40, "co2_ppm": 1300})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["room"] == "work" and d["co2"] == "stuffy" and d["available"]
        assert room_climate.latest(repo.conn, max_age_min=10_000) == before   # bed untouched
        air = auth_client.get("/day/air").json()
        assert air["latest"]["co2_ppm"] == 1300 and air["latest"]["room"] == "work"
        # the bedroom path is unchanged
        assert auth_client.post("/room/climate", json={"temp_f": 68.0}).json() == {"ok": True}
    finally:
        _clear(repo)
        repo.close()


def test_work_air_prompt_is_claimed_once(auth_client, monkeypatch):
    from app import day_coach, services
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    repo = _repo()
    try:
        _clear(repo)
        from sleepctl.learning import work_air
        work_air.record(repo.conn, "work", 70.0, 45.0, co2_ppm=1500)
        t = datetime.now().replace(hour=10, minute=0)
        first = day_coach.day_air(repo, now=t, claim=True)
        assert first["prompt"] and first["prompt"]["ppm"] == 1500
        assert day_coach.day_air(repo, now=t, claim=True)["prompt"] is None
    finally:
        _clear(repo)
        repo.close()


def test_shower_endpoint_shape(auth_client):
    d = auth_client.get("/day/shower").json()
    assert "status" in d and d["water_f"] == [104.0, 108.5]
    assert d["bed_warmup"]["supported"] is False


def test_monthly_report_endpoint(auth_client):
    r = auth_client.get("/reports/monthly")
    assert r.status_code == 200
    d = r.json()
    for k in ("metrics", "headline", "focus", "missing", "from", "to"):
        assert k in d
    if d["focus"] and d["focus"].get("template"):
        assert "cool" not in d["focus"]["template"]


def test_breathing_daytime_context(auth_client):
    r = auth_client.post("/breathing", json={"minutes": 2, "rate_bpm": 6, "context": "daytime",
                                             "trigger": "stress_prompt"})
    assert r.status_code == 200


def test_day_nudges_once_each_and_switchable(auth_client, monkeypatch):
    from app import day_coach, services
    sent = []
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    monkeypatch.setattr(services, "_phone_push",
                        lambda repo, title, body, tag, level="active": sent.append(tag))
    monkeypatch.setattr(day_coach, "_audit",
                        lambda repo: {"debt_h": 5.0, "tonight": {"in_bed_by": "23:00"}})
    monkeypatch.setattr(day_coach, "monthly",
                        lambda repo, today=None: {"nights": 20, "metrics": [{}],
                                                  "headline": "Last 30 days.",
                                                  "focus": {"title": "More sleep"}})
    repo = _repo()
    try:
        _clear(repo)
        noon = datetime(2026, 12, 15, 13, 0)
        assert [n["kind"] for n in day_coach.send_day_nudges(repo, noon)] == ["nap"]
        assert day_coach.send_day_nudges(repo, noon) == []
        evening = datetime(2026, 12, 15, 21, 25)
        assert [n["kind"] for n in day_coach.send_day_nudges(repo, evening)] == ["shower"]
        first = datetime(2027, 1, 1, 10, 0)
        assert "monthly" in [n["kind"] for n in day_coach.due_day_nudges(repo, first)]
        assert sent == ["sleepctl-day-nap", "sleepctl-day-shower"]
        # off switch
        r = auth_client.put("/day/nudges/config", json={"monthly": False})
        assert r.json() == {"nap": True, "shower": True, "monthly": False, "alcohol": True,
                            "recap": True}
        assert "monthly" not in [n["kind"] for n in day_coach.due_day_nudges(repo, first)]
        # never during a sleep session
        monkeypatch.setattr(services, "_in_session", lambda repo: True)
        _clear(repo)
        assert day_coach.due_day_nudges(repo, noon) == []
    finally:
        _clear(repo)
        repo.close()


# ------------------------------------------------------------------ the evening drink nudge
def _drink(repo, when, value=1.0):
    repo.conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, received) "
                      "VALUES (?,?,?,?)", (when.isoformat(), "alcoholic_beverages", value,
                                           when.isoformat()))
    repo.conn.commit()


def _no_drinks(repo):
    repo.conn.execute("DELETE FROM apple_health WHERE metric = 'alcoholic_beverages'")
    repo.conn.commit()


def _alcohol_setup(monkeypatch, estimate):
    """Pushes captured; the estimate stubbed (its own data rules: tests/test_alcohol_nudge.py)."""
    from app import day_coach, services
    from sleepctl.learning import alcohol_impact
    sent, asked = [], []
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    monkeypatch.setattr(services, "_phone_push",
                        lambda repo, title, body, tag, level="active": sent.append((tag, title, body)))
    monkeypatch.setattr(day_coach, "_audit", lambda repo: {})
    # The evidence gate has its own tests (test_insights_spine_api.py): here alcohol is a
    # confirmed personal effect, so the nudge is not a rate-limited gentle default.
    monkeypatch.setattr(services, "nudge_gate", lambda repo, kind, now=None, record=True: {
        "allowed": True, "decision": "confirmed", "status": "confirmed", "gentle": False,
        "why": "On nights you drank, your deep sleep was 18 min lower.", "kind": kind})

    def est(conn, drinks=1.0):
        asked.append(drinks)
        return estimate(drinks) if estimate else None
    monkeypatch.setattr(alcohol_impact, "drink_estimate", est)
    return sent, asked


def _line(drinks):
    word = "2 drinks" if drinks >= 2 else "a drink"
    return {"drinks": drinks, "outcome": "deep_min", "cost": 18.0, "unit": "min", "n": 7,
            "text": f"Heads up: {word} usually costs you about 18 min of deep sleep "
                    "(from 7 of your nights)."}


def test_a_drink_logged_in_the_evening_sends_one_push_with_the_estimate(auth_client, monkeypatch):
    from app import day_coach
    sent, asked = _alcohol_setup(monkeypatch, _line)
    repo = _repo()
    try:
        _clear(repo)
        _no_drinks(repo)
        day_coach.config_update(repo, {"nap": False, "shower": False, "monthly": False})
        evening = datetime(2026, 12, 15, 18, 40)
        assert day_coach.send_day_nudges(repo, evening) == []          # nothing logged
        _drink(repo, datetime(2026, 12, 15, 18, 35))
        due = day_coach.send_day_nudges(repo, evening)
        assert [n["kind"] for n in due] == ["alcohol"]
        assert sent == [("sleepctl-day-alcohol", "Tonight's drink and your sleep",
                         "Heads up: a drink usually costs you about 18 min of deep sleep "
                         "(from 7 of your nights).")]
        # one an evening: not again a minute later, nor for a second drink
        assert day_coach.send_day_nudges(repo, datetime(2026, 12, 15, 18, 41)) == []
        _drink(repo, datetime(2026, 12, 15, 20, 0))
        assert day_coach.send_day_nudges(repo, datetime(2026, 12, 15, 20, 1)) == []
        assert len(sent) == 1
        # the next evening it may speak again (two drinks: the 2-drink line)
        _drink(repo, datetime(2026, 12, 16, 19, 0), 2.0)
        due = day_coach.send_day_nudges(repo, datetime(2026, 12, 16, 19, 1))
        assert [n["kind"] for n in due] == ["alcohol"] and "2 drinks" in sent[-1][2]
    finally:
        _no_drinks(repo)
        _clear(repo)
        repo.close()


def test_the_drink_nudge_keeps_to_the_evening_the_switch_and_the_night(auth_client, monkeypatch):
    from app import day_coach, services
    sent, asked = _alcohol_setup(monkeypatch, _line)
    repo = _repo()
    try:
        _clear(repo)
        _no_drinks(repo)
        day_coach.config_update(repo, {"nap": False, "shower": False, "monthly": False})
        # a lunch drink is not an evening drink; an evening drink is not nudged after 23:00
        _drink(repo, datetime(2026, 12, 15, 13, 0))
        assert day_coach.due_day_nudges(repo, datetime(2026, 12, 15, 18, 0)) == []
        _drink(repo, datetime(2026, 12, 15, 22, 50))
        assert day_coach.due_day_nudges(repo, datetime(2026, 12, 15, 23, 0)) == []
        assert day_coach.due_day_nudges(repo, datetime(2026, 12, 16, 0, 30)) == []
        assert day_coach.due_day_nudges(repo, datetime(2026, 12, 16, 9, 0)) == []
        at = datetime(2026, 12, 15, 22, 55)
        assert [n["kind"] for n in day_coach.due_day_nudges(repo, at)] == ["alcohol"]
        # never during a sleep session
        monkeypatch.setattr(services, "_in_session", lambda repo: True)
        assert day_coach.send_day_nudges(repo, at) == []
        monkeypatch.setattr(services, "_in_session", lambda repo: False)
        # the switch (default on) in the same config as the other day nudges
        assert auth_client.get("/day/nudges/config").json()["alcohol"] is True
        r = auth_client.put("/day/nudges/config", json={"alcohol": False})
        assert r.status_code == 200 and r.json()["alcohol"] is False
        assert day_coach.send_day_nudges(repo, at) == []
        assert sent == []
        auth_client.put("/day/nudges/config", json={"alcohol": True})
        assert [n["kind"] for n in day_coach.send_day_nudges(repo, at)] == ["alcohol"]
        assert len(sent) == 1
    finally:
        _no_drinks(repo)
        _clear(repo)
        repo.close()


def test_without_enough_nights_the_drink_nudge_stays_silent(auth_client, monkeypatch):
    from app import day_coach
    sent, asked = _alcohol_setup(monkeypatch, None)                    # no honest estimate
    repo = _repo()
    try:
        _clear(repo)
        _no_drinks(repo)
        day_coach.config_update(repo, {"nap": False, "shower": False, "monthly": False})
        _drink(repo, datetime(2026, 12, 15, 19, 0))
        for minute in range(1, 6):
            assert day_coach.send_day_nudges(repo, datetime(2026, 12, 15, 19, minute)) == []
        assert sent == [] and asked == [1.0]            # asked once for this dose, not every minute
        _drink(repo, datetime(2026, 12, 15, 20, 0))     # a second drink: the other bucket, once
        for minute in range(1, 4):
            assert day_coach.send_day_nudges(repo, datetime(2026, 12, 15, 20, minute)) == []
        assert sent == [] and asked == [1.0, 2.0]
        # a broken estimate is silence too, never an error in the minute loop
        from sleepctl.learning import alcohol_impact

        def boom(conn, drinks=1.0):
            raise RuntimeError("x")
        monkeypatch.setattr(alcohol_impact, "drink_estimate", boom)
        _clear(repo)
        day_coach.config_update(repo, {"nap": False, "shower": False, "monthly": False})
        assert day_coach.send_day_nudges(repo, datetime(2026, 12, 15, 21, 0)) == []
    finally:
        _no_drinks(repo)
        _clear(repo)
        repo.close()


def test_the_real_estimate_runs_against_the_box_database(auth_client, monkeypatch):
    """Unstubbed: whatever the database holds, a logged drink ends in a push or in silence."""
    from app import day_coach, services
    sent = []
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    monkeypatch.setattr(services, "_phone_push",
                        lambda repo, title, body, tag, level="active": sent.append(tag))
    monkeypatch.setattr(day_coach, "_audit", lambda repo: {})
    repo = _repo()
    try:
        _clear(repo)
        _no_drinks(repo)
        day_coach.config_update(repo, {"nap": False, "shower": False, "monthly": False})
        _drink(repo, datetime(2026, 12, 15, 19, 0))
        due = day_coach.send_day_nudges(repo, datetime(2026, 12, 15, 19, 1))
        assert [n["kind"] for n in due] in ([], ["alcohol"])
        assert sent == ["sleepctl-day-alcohol"] * len(due)
    finally:
        _no_drinks(repo)
        _clear(repo)
        repo.close()


def test_the_evening_line_is_pushed_once_and_only_when_something_matters(auth_client, monkeypatch):
    from app import day_coach, day_features, services
    monkeypatch.setattr(services, "_in_session", lambda repo: False)
    monkeypatch.setattr(services, "_phone_push", lambda *a, **k: None)
    monkeypatch.setattr(day_coach, "_audit",
                        lambda repo: {"debt_h": 0.0, "tonight": {"in_bed_by": "23:00"}})
    monkeypatch.setattr(day_features, "illness_view", lambda *a, **k: {"level": "clear"})
    line = {"text": "Nothing today gets in the way of tonight.", "quiet": True}
    monkeypatch.setattr(day_features, "recap", lambda *a, **k: line)

    def kinds(at):
        return [n["kind"] for n in day_coach.send_day_nudges(repo, at)]
    repo = _repo()
    try:
        _clear(repo)
        at = datetime(2026, 12, 15, 20, 0)
        assert "recap" not in kinds(at)
        line.update(text="Late caffeine today, so aim for bed at 23:30, not 23:00.", quiet=False)
        assert "recap" not in kinds(at.replace(hour=18))        # too early
        assert "recap" in kinds(at)
        assert "recap" not in kinds(at.replace(minute=20))      # once an evening
        from app import notification_prefs
        assert notification_prefs.kind_for("sleepctl-day-recap")["key"] == "recap"
    finally:
        _clear(repo)


def test_the_watchs_day_has_what_the_right_now_card_needs(auth_client, monkeypatch):
    from app import day_features
    repo = _repo()
    try:
        audit = {"debt_h": 5.0, "tonight": {"in_bed_by": "22:30"}}
        noon, eve = {}, {}
        day_features.add_to_watch_today(repo, noon, audit, datetime(2026, 12, 15, 13, 0))
        assert "suggest" in noon["nap"] and "recap" not in noon and "load" in noon["day_plan"]
        day_features.add_to_watch_today(repo, eve, audit, datetime(2026, 12, 15, 19, 0))
        assert "short on sleep" in eve["recap"]["text"] and "nap" not in eve
    finally:
        _clear(repo)
