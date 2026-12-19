"""The notification centre (app/notification_prefs.py): GET/PUT /notifications/prefs, and the
gate every push passes (the kind's switch, quiet hours, the coaching cap, the digest)."""
from __future__ import annotations

from datetime import datetime

import pytest


def _repo():
    from app.db import get_repo
    return get_repo()


@pytest.fixture()
def sent(monkeypatch):
    """Every push that really leaves the box, as (title, body, tag, level)."""
    from app import services
    out: list = []

    def fake(repo, title, body, tag, level="active", subscriptions=None):
        out.append((title, body, tag, level))
        from app import push_sender
        return push_sender.PushResult(ok=True, sent=1)

    monkeypatch.setattr(services, "_phone_push_now", fake)
    return out


def _at(h: int, m: int = 0) -> datetime:
    return datetime(2026, 12, 16, h, m)


# ------------------------------------------------------------------ pure rules
def test_quiet_hours_run_over_midnight():
    from app.notification_prefs import in_quiet
    q = {"enabled": True, "start": "22:00", "end": "07:00"}
    assert in_quiet(q, _at(23)) and in_quiet(q, _at(2)) and in_quiet(q, _at(6, 59))
    assert not in_quiet(q, _at(7)) and not in_quiet(q, _at(21, 59)) and not in_quiet(q, _at(12))
    assert not in_quiet({**q, "enabled": False}, _at(23))
    assert not in_quiet({"enabled": True, "start": "08:00", "end": "08:00"}, _at(8))
    day = {"enabled": True, "start": "13:00", "end": "15:00"}
    assert in_quiet(day, _at(14)) and not in_quiet(day, _at(15)) and not in_quiet(day, _at(12))


def test_every_push_tag_the_box_uses_is_in_the_catalog():
    from app.notification_prefs import kind_for
    cases = {"sleepctl-wake": "wake", "sleepctl-night-pod_offline": "night_failure",
             "sleepctl-night-test": "night_failure", "sleepctl-prebed": "prebed",
             "sleepctl-nudge-air": "air", "sleepctl-nudge-daylight": "daylight",
             "sleepctl-nudge-weekly": "weekly", "sleepctl-day-nap": "nap",
             "sleepctl-day-shower": "shower", "sleepctl-day-alcohol": "alcohol",
             "sleepctl-day-monthly": "monthly", "sleepctl-illness": "illness",
             "sleepctl-wearable-lost": "wearable", "sleepctl-remote-access": "remote_access",
             "sleepctl-morning-report": "morning_report"}
    for tag, key in cases.items():
        assert kind_for(tag)["key"] == key, tag
    # the report's "system needs attention" form is an alarm, not a report
    assert kind_for("sleepctl-morning-report", "time-sensitive")["key"] == "system_down"
    assert kind_for("something-else") is None


def test_decide_rules():
    from app.notification_prefs import BY_KEY, DEFAULTS, decide
    base = {**DEFAULTS, "quiet": {"enabled": True, "start": "22:00", "end": "07:00"}}
    nap, wake, report = BY_KEY["nap"], BY_KEY["wake"], BY_KEY["morning_report"]
    assert decide(base, True, None, "active", _at(23), 0)[0] == "send"        # not in the catalog
    assert decide(base, False, nap, "active", _at(13), 0) == ("drop", "switched off")
    assert decide(base, False, wake, "time-sensitive", _at(6), 0)[0] == "drop"  # its switch still works
    assert decide(base, True, wake, "time-sensitive", _at(3), 0)[0] == "send"   # never held
    assert decide(base, True, nap, "active", _at(13), 0)[0] == "send"
    assert decide(base, True, nap, "active", _at(23), 0) == ("drop", "quiet hours")
    assert decide(base, True, report, "active", _at(6), 0)[0] == "hold"
    assert decide(base, True, report, "active", _at(8), 0)[0] == "send"
    capped = {**base, "coaching_cap": 2}
    assert decide(capped, True, nap, "active", _at(13), 1)[0] == "send"
    assert decide(capped, True, nap, "active", _at(13), 2) == ("drop", "daily cap reached")
    assert decide(capped, True, report, "active", _at(13), 9)[0] == "send"    # the cap is coaching's
    digest = {**base, "digest": {"enabled": True, "morning": "08:00", "evening": "18:30"}}
    assert decide(digest, True, nap, "active", _at(13), 0)[0] == "digest"
    assert decide(digest, True, nap, "active", _at(23), 0)[0] == "digest"
    assert decide(digest, True, report, "active", _at(13), 0)[0] == "send"


def test_digest_due_once_per_slot():
    from app.notification_prefs import digest_due
    p = {"quiet": {"enabled": True, "start": "22:00", "end": "07:00"},
         "digest": {"enabled": True, "morning": "08:00", "evening": "18:30"}}
    assert digest_due(p, {}, _at(7, 59)) is None
    assert digest_due(p, {}, _at(8)) == "morning"
    assert digest_due(p, {"digest": {"morning": "2026-12-16"}}, _at(9)) is None
    assert digest_due(p, {"digest": {"morning": "2026-12-15"}}, _at(9)) == "morning"
    assert digest_due(p, {}, _at(13)) is None                  # the morning's window has passed
    assert digest_due(p, {}, _at(18, 30)) == "evening"
    assert digest_due({**p, "digest": {**p["digest"], "enabled": False}}, {}, _at(8)) is None
    late = {**p, "digest": {"enabled": True, "morning": "06:30", "evening": "21:30"}}
    assert digest_due(late, {}, _at(6, 45)) is None            # still quiet hours
    assert digest_due(late, {}, _at(7, 5)) == "morning"        # sent once they end


def test_digest_text_is_one_line_per_nudge():
    from app.notification_prefs import digest_text
    title, body = digest_text("evening", [
        {"title": "Warm shower time", "body": "A warm shower now helps. You're in bed by 22:30."},
        {"title": "Stale bedroom air", "body": "CO2 is 1450 ppm in the bedroom. Open a window."}])
    assert title == "Your evening summary"
    assert body.splitlines() == ["Warm shower time: A warm shower now helps.",
                                 "Stale bedroom air: CO2 is 1450 ppm in the bedroom."]
    many = [{"title": f"n{i}", "body": "x"} for i in range(9)]
    assert digest_text("morning", many)[1].splitlines()[-1] == "…and 3 more."


# ------------------------------------------------------------------ endpoints
def test_prefs_need_login(client):
    client.cookies.clear()
    assert client.get("/notifications/prefs").status_code == 401
    assert client.put("/notifications/prefs", json={"coaching_cap": 2}).status_code == 401


def test_defaults_change_nothing_and_list_everything(auth_client):
    d = auth_client.get("/notifications/prefs").json()
    assert d["quiet"] == {"enabled": False, "start": "22:00", "end": "07:00"}
    assert d["coaching_cap"] == 0 and d["digest"]["enabled"] is False
    assert [g["key"] for g in d["groups"]] == ["bed", "coaching", "health", "reports"]
    keys = {c["key"] for c in d["catalog"]}
    assert {"wake", "night_failure", "prebed", "air", "daylight", "nap", "shower", "alcohol",
            "illness", "wearable", "remote_access", "morning_report", "weekly", "monthly"} <= keys
    for c in d["catalog"]:
        assert c["on"] is True and c["why"] and c["title"]
        assert c["group"] in {"bed", "coaching", "health", "reports"}
    assert d["today"] == {"coaching_sent": 0, "waiting": 0, "quiet_now": False}


def test_put_changes_only_what_is_sent(auth_client):
    r = auth_client.put("/notifications/prefs", json={"quiet": {"enabled": True, "end": "06:30"}})
    assert r.status_code == 200, r.text
    assert r.json()["quiet"] == {"enabled": True, "start": "22:00", "end": "06:30"}
    r = auth_client.put("/notifications/prefs",
                        json={"coaching_cap": 3, "digest": {"enabled": True}})
    d = r.json()
    assert d["coaching_cap"] == 3 and d["digest"] == {"enabled": True, "morning": "08:00",
                                                      "evening": "18:30"}
    assert d["quiet"]["enabled"] is True and d["quiet"]["end"] == "06:30"      # kept
    assert auth_client.get("/notifications/prefs").json()["coaching_cap"] == 3


@pytest.mark.parametrize("body", [
    {"quiet": {"start": "25:00"}}, {"quiet": {"end": "7:00"}}, {"digest": {"morning": "noon"}},
    {"coaching_cap": -1}, {"coaching_cap": 99}, {"coaching_cap": 2.5},
])
def test_put_refuses_nonsense(auth_client, body):
    assert auth_client.put("/notifications/prefs", json=body).status_code == 422


def test_switches_share_the_existing_configs(auth_client):
    """air / daylight / weekly live in /nudges/config and nap / shower / monthly / alcohol in
    /day/nudges/config: one switch, whichever screen flips it."""
    r = auth_client.put("/notifications/prefs", json={"kinds": {"air": False, "nap": False,
                                                                 "illness": False,
                                                                 "no_such_kind": False}})
    assert r.status_code == 200, r.text
    on = {c["key"]: c["on"] for c in r.json()["catalog"]}
    assert on["air"] is False and on["nap"] is False and on["illness"] is False
    assert on["daylight"] is True and on["shower"] is True
    assert auth_client.get("/nudges/config").json() == {"air": False, "daylight": True,
                                                        "weekly": True, "caffeine_cutoff": True,
                                                        "wind_down": True, "easy_day": True}
    assert auth_client.get("/day/nudges/config").json()["nap"] is False
    # ...and the other way round
    auth_client.put("/nudges/config", json={"weekly": False})
    on = {c["key"]: c["on"] for c in auth_client.get("/notifications/prefs").json()["catalog"]}
    assert on["weekly"] is False and on["air"] is False


# ------------------------------------------------------------------ the gate
def test_default_settings_let_every_push_through(auth_client, sent):
    from app import services
    repo = _repo()
    try:
        for tag, level in (("sleepctl-day-nap", "active"), ("sleepctl-morning-report", "active"),
                           ("sleepctl-wake", "time-sensitive"), ("anything", "active")):
            assert services._phone_push(repo, "t", "b", tag=tag, level=level).ok
    finally:
        repo.close()
    assert [s[2] for s in sent] == ["sleepctl-day-nap", "sleepctl-morning-report",
                                    "sleepctl-wake", "anything"]


def test_a_switched_off_kind_is_not_sent(auth_client, sent):
    from app import notification_prefs as np, services
    repo = _repo()
    try:
        np.update(repo, {"kinds": {"illness": False, "shower": False, "wake": False}})
        res = services._phone_push(repo, "Take it easy today", "b", tag="sleepctl-illness")
        assert not res.ok and "switched off" in res.reason
        assert not services._phone_push(repo, "t", "b", tag="sleepctl-day-shower").ok
        assert not services._phone_push(repo, "t", "b", tag="sleepctl-wake",
                                        level="time-sensitive").ok
        assert services._phone_push(repo, "t", "b", tag="sleepctl-day-nap").ok
    finally:
        repo.close()
    assert [s[2] for s in sent] == ["sleepctl-day-nap"]


def test_quiet_hours_drop_coaching_hold_reports_and_pass_alarms(auth_client, sent):
    from app import notification_prefs as np
    repo = _repo()
    try:
        np.update(repo, {"quiet": {"enabled": True, "start": "22:00", "end": "07:00"}})
        night = _at(23, 30)
        assert np.gate(repo, "Stale bedroom air", "b", "sleepctl-nudge-air", "active", night) \
            == "quiet hours"
        assert np.gate(repo, "Report", "ready", "sleepctl-morning-report", "active", _at(6)) \
            == "held until quiet hours end"
        assert np.gate(repo, "Pod offline", "b", "sleepctl-night-pod_offline",
                       "time-sensitive", night) is None
        assert np.gate(repo, "Wake", "b", "sleepctl-wake", "time-sensitive", _at(6)) is None
        assert np.prefs(repo, _at(6, 30))["today"]["waiting"] == 1
        assert np.flush(repo, _at(6, 59)) == [] and sent == []          # still quiet
        assert np.flush(repo, _at(7, 0)) == ["sleepctl-morning-report"]
        assert sent == [("Report", "ready", "sleepctl-morning-report", "active")]
        assert np.flush(repo, _at(7, 1)) == [] and len(sent) == 1       # once
    finally:
        repo.close()


def test_daily_cap_counts_coaching_only(auth_client, sent):
    from app import notification_prefs as np
    repo = _repo()
    try:
        np.update(repo, {"coaching_cap": 2})
        day = _at(13)
        assert np.gate(repo, "t", "b", "sleepctl-day-nap", "active", day) is None
        assert np.gate(repo, "t", "b", "sleepctl-nudge-daylight", "active", day) is None
        assert np.gate(repo, "t", "b", "sleepctl-day-shower", "active", day) == "daily cap reached"
        assert np.gate(repo, "t", "b", "sleepctl-illness", "active", day) is None
        assert np.prefs(repo, day)["today"]["coaching_sent"] == 2
        # a new day starts a new count
        assert np.gate(repo, "t", "b", "sleepctl-day-shower", "active",
                       datetime(2026, 12, 17, 18, 0)) is None
    finally:
        repo.close()


def test_digest_bundles_coaching_into_one_summary(auth_client, sent):
    from app import notification_prefs as np
    repo = _repo()
    try:
        np.update(repo, {"digest": {"enabled": True, "morning": "08:00", "evening": "18:30"}})
        assert np.gate(repo, "Warm shower time", "A warm shower now helps. More.",
                       "sleepctl-day-shower", "active", _at(17, 40)) == "kept for the next summary"
        assert np.gate(repo, "Stale bedroom air", "CO2 is 1450 ppm. Open a window.",
                       "sleepctl-nudge-air", "active", _at(18, 10)) == "kept for the next summary"
        # the same nudge again replaces itself (a caller that retries every minute)
        np.gate(repo, "Stale bedroom air", "CO2 is 1500 ppm. Open a window.",
                "sleepctl-nudge-air", "active", _at(18, 20))
        # ...and one whose moment has passed by the summary is left out of it
        np.gate(repo, "A 20-minute nap?", "Best before 15:00.", "sleepctl-day-nap", "active",
                _at(12, 30))
        assert np.flush(repo, _at(18, 29)) == [] and sent == []
        assert np.flush(repo, _at(18, 30)) == ["sleepctl-digest-evening"]
        assert len(sent) == 1
        title, body, tag, _ = sent[0]
        assert title == "Your evening summary" and tag == "sleepctl-digest-evening"
        assert body.splitlines() == ["Warm shower time: A warm shower now helps.",
                                     "Stale bedroom air: CO2 is 1500 ppm."]
        assert np.flush(repo, _at(18, 31)) == [] and len(sent) == 1
        assert np.prefs(repo, _at(18, 31))["today"]["waiting"] == 0
        # health warnings and alarms are never bundled
        assert np.gate(repo, "t", "b", "sleepctl-illness", "active", _at(19)) is None
    finally:
        repo.close()


def test_turning_the_digest_off_sends_what_waited(auth_client, sent):
    from app import notification_prefs as np
    repo = _repo()
    try:
        np.update(repo, {"digest": {"enabled": True}})
        np.gate(repo, "Get some daylight", "No outdoor light yet today.",
                "sleepctl-nudge-daylight", "active", _at(11))
        np.update(repo, {"digest": {"enabled": False}})
        assert np.flush(repo, _at(11, 5)) == ["sleepctl-digest-morning"]
        assert sent[0][1] == "Get some daylight: No outdoor light yet today."
    finally:
        repo.close()


def test_the_nudge_senders_go_through_the_gate(auth_client, sent, monkeypatch):
    """services.wellness_nudges and day_coach.send_day_nudges call _phone_push: with air
    switched off in the notification centre nothing is due at all, and a nudge in quiet hours
    is counted as dealt with (not retried every minute)."""
    from app import notification_prefs as np, services
    from sleepctl.learning import room_climate
    repo = _repo()
    try:
        room_climate.record(repo.conn, 68.0, 45.0, co2_ppm=1450)
        evening = datetime.now().replace(hour=21, minute=0)
        np.update(repo, {"kinds": {"air": False}})
        assert not [n for n in services.due_nudges(repo, evening) if n["kind"] == "air"]
        np.update(repo, {"kinds": {"air": True}})
        monkeypatch.setattr(np, "in_quiet", lambda quiet, now: True)
        np.update(repo, {"quiet": {"enabled": True}})
        due = services.wellness_nudges(repo, evening)
        assert [n["kind"] for n in due] == ["air"] and sent == []
        assert not [n for n in services.due_nudges(repo, evening) if n["kind"] == "air"]
    finally:
        repo.close()
