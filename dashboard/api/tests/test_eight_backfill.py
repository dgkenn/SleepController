"""The Eight Sleep history backfill (sleepctl/learning/eight_backfill.py): paced, resumable,
idempotent, read-only, never during a session; plus its daemon hook and its token-gated diag
action. A fake Eight Sleep account with synthetic nights; nothing reaches the network."""
from __future__ import annotations

import asyncio
import sqlite3
import types
from datetime import date, datetime, timedelta, timezone

import pytest

from sleepctl.learning import eight_backfill as eb

TODAY = date(2026, 6, 1)
NOON = datetime(2026, 6, 1, 12, 0)


def _night(day: date) -> dict:
    start = datetime(day.year, day.month, day.day, 4, 0, tzinfo=timezone.utc)   # ~23:00 local US
    z = lambda t: t.isoformat().replace("+00:00", "Z")  # noqa: E731
    return {"day": day.isoformat(), "sessions": [{
        "id": f"s-{day.isoformat()}", "ts": z(start),
        "stages": [{"stage": "light", "duration": 3600}, {"stage": "deep", "duration": 1800},
                   {"stage": "rem", "duration": 1800}, {"stage": "awake", "duration": 300}],
        "timeseries": {"heartRate": [[z(start + timedelta(minutes=5 * k)), 55 + k % 4]
                                     for k in range(24)],
                       "rmssd": [[z(start + timedelta(minutes=5 * k)), 45] for k in range(24)]}}]}


class FakeEight:
    """An account with nights from 120 days ago to 10 days ago (every other day), and an
    intervals feed of three pages. Only GET-shaped methods exist: there is nothing to write."""

    def __init__(self, fail_first: int = 0):
        self.nights = {(TODAY - timedelta(days=k)).isoformat(): _night(TODAY - timedelta(days=k))
                       for k in range(10, 121, 2)}
        self.windows = []
        self.pages = []
        self.fail = fail_first

    async def fetch_trends_window(self, start, end):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("GET https://x/v1/users/SECRETID/trends -> HTTP 503")
        self.windows.append((start.isoformat(), end.isoformat()))
        return [n for d, n in self.nights.items() if start.isoformat() <= d < end.isoformat()]

    async def fetch_intervals_page(self, token):
        self.pages.append(token)
        page = {None: (["a", "b"], "p2"), "p2": (["c"], "p3"), "p3": (["d"], None)}[token]
        day = {"a": 130, "b": 131, "c": 132, "d": 11}
        ivs = [dict(_night(TODAY - timedelta(days=day[x]))["sessions"][0], id=f"iv-{x}")
               for x in page[0]]
        return ivs, page[1]


@pytest.fixture()
def conn(tmp_path):
    c = sqlite3.connect(str(tmp_path / "eight.db"))
    yield c
    c.close()


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _run(conn, src):
    return asyncio.run(eb.run_to_end(conn, src, now=NOON))


def test_backfill_walks_the_whole_history_then_the_intervals(conn):
    src = FakeEight()
    st = _run(conn, src)
    assert st["phase"] == "done" and st["finished"]
    # + the nights only the intervals feed had (labelled by their local wake date)
    only_iv = {eb._night_label(dict(_night(TODAY - timedelta(days=k))["sessions"][0]))
               for k in (130, 131, 132, 11)} - set(src.nights)
    assert len(only_iv) >= 3
    assert _count(conn, "eight_nights") == len(src.nights) + len(only_iv)
    assert _count(conn, "pod_sleep") >= 4 * len(src.nights)
    assert _count(conn, "eight_intervals") == 4
    assert src.pages == [None, "p2", "p3"]
    # windows are contiguous, newest first, never repeated, and stop after the empty stretch
    assert len(set(src.windows)) == len(src.windows)
    for (a1, _), (_, b2) in zip(src.windows, src.windows[1:]):
        assert b2 == a1
    assert src.windows[0][1] == (TODAY + timedelta(days=1)).isoformat()
    assert st["oldest_night"] <= (TODAY - timedelta(days=120)).isoformat()
    assert st["empty_streak"] == eb.EMPTY_WINDOWS_TO_STOP


def test_backfill_is_idempotent(conn):
    _run(conn, FakeEight())
    before = {t: _count(conn, t) for t in ("eight_nights", "pod_sleep", "eight_intervals")}
    blobs = conn.execute("SELECT day, fetched, data FROM eight_nights ORDER BY day").fetchall()
    eb.request(conn, now=NOON, restart=True)                 # walk it all again
    st = _run(conn, FakeEight())
    assert st["phase"] == "done"
    assert st["nights_kept"] == 0 and st["segments_added"] == 0 and st["intervals_kept"] == 0
    assert {t: _count(conn, t) for t in before} == before
    assert conn.execute("SELECT day, fetched, data FROM eight_nights ORDER BY day").fetchall() == blobs


def test_backfill_resumes_where_it_stopped(conn):
    first = FakeEight()
    for _ in range(3):
        asyncio.run(eb.step(conn, first, now=NOON, force=True))
    cursor = eb.state(conn)["cursor"]
    assert len(first.windows) == 3 and cursor == first.windows[-1][0]
    second = FakeEight()                           # a restart: a new client, same database
    asyncio.run(eb.step(conn, second, now=NOON, force=True))
    assert second.windows == [((date.fromisoformat(cursor) - timedelta(days=eb.WINDOW_DAYS))
                               .isoformat(), cursor)]


def test_a_failed_request_keeps_the_cursor_and_hides_the_account_id(conn):
    src = FakeEight(fail_first=1)
    res = asyncio.run(eb.step(conn, src, now=NOON, force=True))
    st = res["state"]
    assert res["ran"] and st["errors"] == 1 and st["windows"] == 0
    assert st["cursor"] == (TODAY + timedelta(days=1)).isoformat()
    assert "SECRETID" not in str(st["last_error"])
    asyncio.run(eb.step(conn, src, now=NOON, force=True))
    assert eb.state(conn)["windows"] == 1 and eb.state(conn)["consecutive_errors"] == 0


def test_never_during_a_session_and_paced_in_quiet_hours(conn):
    src = FakeEight()
    res = asyncio.run(eb.step(conn, src, now=NOON, session_running=True, force=True))
    assert not res["ran"] and src.windows == []
    night = datetime(2026, 6, 1, 23, 30)
    assert eb.due(conn, night, False) == (False, "outside the daytime quiet hours")
    assert eb.due(conn, NOON, True) == (False, "a sleep session is running")
    assert eb.due(conn, NOON, False)[0]
    asyncio.run(eb.step(conn, src, now=NOON))
    assert eb.due(conn, NOON + timedelta(seconds=30), False) == (False, "paced")
    assert eb.due(conn, NOON + timedelta(seconds=eb.PACE_S + 1), False)[0]
    # an operator's request lifts the quiet hours (never the session gate)
    eb.request(conn, now=night)
    assert eb.due(conn, night + timedelta(minutes=5), False)[0]
    assert not eb.due(conn, night + timedelta(minutes=5), True)[0]


def test_the_adapter_calls_are_gets_only():
    from sleepctl.adapters.eightsleep_direct import EightSleepDirectClient
    c = EightSleepDirectClient("u@example.com", "pw", timezone="America/New_York", side="right")
    c._user_id = "u"
    calls = []

    async def fake(method, url, params=None, **kw):
        calls.append((method, url.rsplit("/", 1)[-1], params))
        if url.endswith("/trends"):
            return {"days": [_night(TODAY)]}
        return {"intervals": [{"id": "x", "ts": "2026-05-01T04:00:00Z"}], "next": "tok"}

    c._request = fake
    days = asyncio.run(c.fetch_trends_window(TODAY - timedelta(days=14), TODAY))
    ivs, nxt = asyncio.run(c.fetch_intervals_page(None))
    asyncio.run(c.fetch_intervals_page("tok"))
    assert days and ivs and nxt == "tok"
    assert [m for m, _, _ in calls] == ["GET", "GET", "GET"]
    assert calls[0][2]["from"] == (TODAY - timedelta(days=14)).isoformat()
    assert calls[1][2] is None and calls[2][2] == {"next": "tok"}


def _daemon_stub(conn, src, running: bool):
    logs = []
    stub = types.SimpleNamespace(client=src, repo=types.SimpleNamespace(conn=conn),
                                 _session_running=lambda: running, nap_deadline=None,
                                 comfort=None, _log=logs.append,
                                 _skip=lambda what, exc: logs.append(f"skip {what}: {exc!r}"),
                                 EIGHT_BACKFILL_CHECK_S=60.0)
    return stub, logs


def test_daemon_hook(conn):
    import importlib
    import os
    import sys
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "daemon"))
    if root not in sys.path:
        sys.path.insert(0, root)
    live = importlib.import_module("live_daemon")
    src = FakeEight()
    eb.request(conn)                                # any hour: the operator asked
    stub, logs = _daemon_stub(conn, src, running=True)
    asyncio.run(live.LiveDashboardDaemon._eight_backfill(stub))
    assert src.windows == []                        # a session is running: nothing fetched
    stub2, logs2 = _daemon_stub(conn, src, running=False)
    asyncio.run(live.LiveDashboardDaemon._eight_backfill(stub2))
    assert len(src.windows) == 1
    asyncio.run(live.LiveDashboardDaemon._eight_backfill(stub2))
    assert len(src.windows) == 1                    # checked again only after a minute


def test_diag_action_is_token_gated(client, monkeypatch):
    from app.db import get_repo
    monkeypatch.delenv("DIAG_TOKEN", raising=False)
    assert client.post("/diag/action/eight-backfill").status_code == 404
    monkeypatch.setenv("DIAG_TOKEN", "t0ken")
    assert client.post("/diag/action/eight-backfill?token=nope").status_code == 404
    r = client.post("/diag/action/eight-backfill?token=t0ken")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] and d["status"]["requested"]["at"] and d["status"]["phase"] == "trends"
    s = client.get("/diag/eight-backfill", headers={"X-Diag-Token": "t0ken"})
    assert s.status_code == 200 and s.json()["requested"]
    assert client.get("/diag/eight-backfill").status_code == 404
    repo = get_repo()
    try:
        assert eb._requested(repo.conn, datetime.now())
    finally:
        repo.close()
