"""Ready replies (app/ready_reply.py, app/data_replies.py): the Data tab's summary, last night,
trends and the brief are answered from a stored copy at once; a request never computes the
analysis behind them; a restarted process serves the stored copy; what the owner just did shows
in the next /brief (2026-12-23)."""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta

import pytest

from app import data_replies, ready_reply
from app.db import get_repo
from sleepctl.learning import drivers


@pytest.fixture(autouse=True)
def _clean():
    ready_reply.clear()
    drivers._cache.clear()
    drivers._flights.clear()
    drivers._last_kick.clear()
    r = get_repo()
    r.conn.execute("DELETE FROM settings_kv WHERE key LIKE 'ready_reply:%' "
                   "OR key = 'drivers_analysis_v1'")
    r.conn.commit()
    r.close()
    yield
    ready_reply.clear()
    drivers._cache.clear()
    drivers._flights.clear()


@pytest.fixture()
def repo():
    r = get_repo()
    yield r
    r.close()


def _wait(cond, secs=10.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class Slow:
    """Replaces a spec's build: records the thread it ran on, takes a while."""

    def __init__(self, monkeypatch, spec, body, delay=0.6):
        self.threads, self.calls, self.delay, self.body = [], 0, delay, body
        monkeypatch.setattr(spec, "build", self)

    def __call__(self, repo):
        self.calls += 1
        self.threads.append(threading.current_thread().name)
        time.sleep(self.delay)
        return dict(self.body, n=self.calls)


def test_a_stale_summary_is_answered_at_once_and_rebuilt_behind(auth_client, monkeypatch):
    slow = Slow(monkeypatch, data_replies.SUMMARY, {"night": None}, delay=0.0)
    first = auth_client.get("/datacenter/summary")
    assert first.status_code == 200 and first.json()["n"] == 1 and first.json()["computed_at"]
    slow.delay = 1.0
    monkeypatch.setattr(data_replies.SUMMARY, "fingerprint", lambda conn: "something new")
    monkeypatch.setattr(ready_reply, "_last_start", {})
    t0 = time.monotonic()
    again = auth_client.get("/datacenter/summary")
    assert time.monotonic() - t0 < 0.5                     # did not wait for the 1 s build
    assert again.json()["n"] == 1                          # the stored copy
    assert _wait(lambda: slow.calls == 2)
    assert all(t.startswith("ready-") for t in slow.threads[1:])    # not the request's thread
    assert _wait(lambda: auth_client.get("/datacenter/summary").json()["n"] == 2)


def test_a_restarted_api_serves_the_stored_reply_without_building(auth_client, monkeypatch):
    slow = Slow(monkeypatch, data_replies.LAST_NIGHT, {"date": "2026-06-01"}, delay=0.0)
    first = auth_client.get("/datacenter/last-night").json()
    assert slow.calls == 1
    ready_reply.clear()                                    # "restart": memory is gone
    monkeypatch.setattr(data_replies.LAST_NIGHT, "fingerprint", lambda c: data_replies.bulk_fp(c))
    got = auth_client.get("/datacenter/last-night").json()
    assert got["computed_at"] == first["computed_at"] and got["n"] == 1 and slow.calls == 1


def test_nothing_stored_answers_collecting_instead_of_waiting(auth_client, monkeypatch):
    slow = Slow(monkeypatch, data_replies.TRENDS_SPECS[30], {"series": []}, delay=2.0)
    monkeypatch.setattr(ready_reply, "FIRST_WAIT_S", 0.1)
    t0 = time.monotonic()
    r = auth_client.get("/datacenter/trends?days=30")
    assert time.monotonic() - t0 < 1.5 and r.status_code == 200
    assert r.json().get("computing") is True
    assert _wait(lambda: slow.calls == 1)


def test_a_new_day_rebuilds_and_shows_the_age(auth_client, monkeypatch):
    slow = Slow(monkeypatch, data_replies.LAST_NIGHT, {"date": "x"}, delay=0.0)
    auth_client.get("/datacenter/last-night")
    r = get_repo()
    try:
        e = ready_reply._load(r, data_replies.LAST_NIGHT, "")
        e["day"] = (date.today() - timedelta(days=1)).isoformat()      # it was made yesterday
        ready_reply._save(r, data_replies.LAST_NIGHT, "", e)
    finally:
        r.close()
    monkeypatch.setattr(ready_reply, "_last_start", {})
    got = auth_client.get("/datacenter/last-night").json()
    assert got["computed_at"]                                          # its age is visible
    assert _wait(lambda: slow.calls == 2)                              # and a refresh is under way


def test_the_drivers_read_never_computes_on_the_request(auth_client, monkeypatch):
    seen = []
    real = drivers._analyse

    def spy(conn, today, days):
        seen.append(threading.current_thread().name)
        return real(conn, today, days)
    monkeypatch.setattr(drivers, "_analyse", spy)
    auth_client.get("/datacenter/drivers")                 # first ever: waits a little, or not
    assert _wait(lambda: len(seen) >= 1)
    n = len(seen)
    drivers._cache.clear()
    r = get_repo()
    r.conn.execute("DELETE FROM settings_kv WHERE key = 'drivers_analysis_v1'")
    r.conn.commit()
    r.close()
    # make the stored copy stale (a new finished night), keep it in memory
    drivers._cache.clear()
    monkeypatch.setattr(drivers, "FIRST_WAIT_S", 0.0)
    auth_client.get("/datacenter/drivers")
    assert _wait(lambda: len(seen) > n)
    assert all(t.startswith("drivers-refresh") for t in seen)


def _counting_brief(monkeypatch):
    real = data_replies.BRIEF.build
    seen = []

    def counted(repo):
        seen.append(threading.current_thread().name)
        return real(repo)
    monkeypatch.setattr(data_replies.BRIEF, "build", counted)
    return seen


def test_an_accepted_action_shows_in_the_next_brief(auth_client, repo, monkeypatch):
    from sleepctl.hub import actions
    seen = _counting_brief(monkeypatch)
    a = actions.action("caffeine-reminder-14", "reminder", "Remind me to stop caffeine by 2 pm",
                       "detail", {"reminder": "caffeine_cutoff", "time": "14:00",
                                  "outcome": "deep_min"})
    actions.choose(repo.conn, [a], date.today())
    auth_client.get("/brief")
    auth_client.get("/brief")
    assert len(seen) == 1                                  # the second read was the stored one
    assert auth_client.post(f"/brief/actions/{a['id']}/accept").status_code == 200
    after = auth_client.get("/brief").json()
    assert len(seen) == 2                                  # rebuilt for the read after the tap
    assert (after["action"] or {}).get("id") != a["id"]    # no longer offered: it is running
    assert [t["id"] for t in auth_client.get("/brief/actions").json()["tracked"]] == [a["id"]]
    auth_client.get("/brief")
    assert len(seen) == 2                                  # and stored again


def test_a_checkin_or_routine_change_shows_in_the_next_brief(auth_client, repo, monkeypatch):
    seen = _counting_brief(monkeypatch)
    auth_client.get("/brief")
    auth_client.get("/brief")
    assert len(seen) == 1
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES ('hub_routines', '[]') "
                      "ON CONFLICT(key) DO UPDATE SET value = '[{\"id\": \"r1\"}]'")
    repo.conn.commit()
    auth_client.get("/brief")
    assert len(seen) == 2


def test_a_decline_also_shows_at_once(auth_client, repo):
    from sleepctl.hub import actions
    a = actions.action("caffeine-reminder-14", "reminder", "Remind me to stop caffeine by 2 pm",
                       "detail", {"reminder": "caffeine_cutoff", "time": "14:00",
                                  "outcome": "deep_min"})
    actions.choose(repo.conn, [a], date.today())
    auth_client.get("/brief")
    assert auth_client.post(f"/brief/actions/{a['id']}/decline").status_code == 200
    ready_reply.clear()
    assert (auth_client.get("/brief").json()["action"] or {}).get("id") != a["id"]


def test_the_minute_loop_starts_one_rebuild_at_a_time(repo, monkeypatch):
    from app import hub_jobs
    calls = []
    for spec in (data_replies.BRIEF, data_replies.LAST_NIGHT, data_replies.SUMMARY,
                 data_replies.TRENDS_SPECS[30]):
        monkeypatch.setattr(spec, "build", lambda r, n=spec.name: calls.append(n) or {})
    monkeypatch.setattr(hub_jobs, "_night_running", lambda r: False)
    out = hub_jobs.tick(repo, datetime.now())
    assert out.get("ready") == ["brief"]                   # the first due one, not all four
    assert _wait(lambda: calls == ["brief"])


def test_every_collecting_shape_is_the_real_shape(repo):
    brief = data_replies.BRIEF.empty(repo)
    assert set(brief) == {"generated", "phase", "headline", "night", "cause", "today", "tonight",
                          "action", "counted", "verdicts", "freshness"}
    for spec in (data_replies.SUMMARY, data_replies.LAST_NIGHT,
                 *data_replies.TRENDS_SPECS.values()):
        e = spec.empty(repo)
        assert isinstance(e, dict) and e.get("computing") is True and e.get("computed_at") is None
    assert {"night", "verdict", "notable", "sections"} <= set(data_replies.SUMMARY.empty(repo))


def test_stored_replies_are_not_settings(auth_client):
    from app.db import get_repo
    repo = get_repo()
    for k in ("ready_reply:summary:", "drivers_analysis_v1"):
        repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, '{}') "
                          "ON CONFLICT(key) DO NOTHING", (k,))
    repo.conn.commit()
    stored = auth_client.get("/settings").json()["stored"]
    assert not [k for k in stored if k.startswith("ready_reply") or k.startswith("drivers_")]
