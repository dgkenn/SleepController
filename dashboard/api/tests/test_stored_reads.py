"""The app's reads are answered from a stored copy and rebuilt out of the way
(app/stored_reads.py, app/read_worker.py). 2026-12-24: on the box Nights compared took 46 s,
Records 27 s and /watch/today up to 53 s, because every read recomputed months of history while
the others queued behind it.

No timings here: what is asserted is that a read does NOT compute when a copy is stored.
"""

from __future__ import annotations

import pytest

from app import read_queue, read_worker, ready_reply, stored_reads

#: what the app asks for on opening Home, Watch and Data (ios/Shared, ios/App)
APP_READS = ("/watch/today", "/insights/now", "/insights/feed?limit=3", "/day/caffeine",
             "/day/light", "/day/meals", "/day/movement", "/day/energy", "/day/nap-coach",
             "/day/shower", "/review/weekly", "/outcomes/disruptors", "/reports/monthly",
             "/datacenter/today", "/datacenter/night-timeline", "/datacenter/records",
             "/datacenter/profiles?days=30", "/datacenter/profiles?days=14",
             "/datacenter/deviations?days=30", "/datacenter/nights-stacked?days=14",
             "/datacenter/weeks")


@pytest.fixture
def repo():
    from app.db import get_repo
    r = get_repo()
    yield r
    r.close()


@pytest.fixture
def stored(monkeypatch):
    """Treat every read as slow, as on the box: stored copies are used."""
    monkeypatch.setenv("SLEEPCTL_LIVE_UNDER_S", "0")
    monkeypatch.setattr(stored_reads, "_specs", {})


def _no_building(monkeypatch):
    def refuse(repo):
        raise AssertionError("a stored read was computed on the request")
    for spec in stored_reads._specs.values():
        monkeypatch.setattr(spec, "build", refuse)


def _without_stamp(body: dict) -> dict:
    return {k: v for k, v in body.items() if k != "computed_at"}


@pytest.mark.parametrize("path", APP_READS)
def test_the_second_read_is_the_stored_one(auth_client, stored, monkeypatch, path):
    first = auth_client.get(path)
    assert first.status_code == 200
    _no_building(monkeypatch)
    again = auth_client.get(path)
    assert again.status_code == 200
    assert _without_stamp(again.json()) == _without_stamp(first.json())
    assert again.json()["computed_at"]


@pytest.mark.parametrize("path", APP_READS)
def test_no_app_read_waits_behind_a_live_one(path):
    # "stored": no turn at all; /watch/today keeps the control lane it shares with /status
    assert read_queue.lane_of(path.split("?")[0]) in ("stored", "control")


def test_what_you_just_did_is_rebuilt_on_the_next_read(auth_client, stored, monkeypatch):
    auth_client.get("/day/meals")
    spec = stored_reads.spec("day_meals")
    built = []
    real = spec.build
    monkeypatch.setattr(spec, "build", lambda r: built.append(1) or real(r))
    auth_client.get("/day/meals")
    assert not built
    assert auth_client.post("/meal", json={"kind": "snack"}).status_code == 200
    auth_client.get("/day/meals")
    assert built == [1]


def test_a_sensor_upload_is_not_something_you_did(auth_client, repo):
    before = ready_reply.owner_mark(repo.conn)
    auth_client.post("/room/climate", json={"temp_f": 68.0})
    assert ready_reply.owner_mark(repo.conn) == before
    auth_client.post("/meal", json={"kind": "snack"})
    assert ready_reply.owner_mark(repo.conn) != before


def test_a_quick_read_writes_nothing(auth_client, repo):
    auth_client.get("/day/meals")
    auth_client.get("/day/meals")
    assert not repo.conn.execute(
        "SELECT 1 FROM settings_kv WHERE key LIKE 'ready_reply:day_meals:%'").fetchone()


def test_the_rebuild_runs_in_a_process_of_its_own(repo, stored, monkeypatch):
    import os
    monkeypatch.setenv("SLEEPCTL_READ_WORKER", "1")
    try:
        job = ready_reply.build_background(stored_reads.spec("records"), "", repo.path,
                                           force=True)
        assert isinstance(job, read_worker.Job)
        child = read_worker._proc
        assert child.pid != os.getpid()
        job.join(120)
        assert not job.is_alive()
        assert ready_reply._load(repo, stored_reads.spec("records"), "")["body"]["baselines"] is not None
    finally:
        read_worker.stop()
    assert child.poll() is not None              # its stdin closed: it ended


class _Child:
    """Stands in for the process: takes jobs, answers when told to, can be killed."""

    def __init__(self):
        import queue
        self.lines, self.killed, self.got = queue.Queue(), False, []
        self.stdin = self
        self.stdout = iter(self.lines.get, None)

    def write(self, text):
        import json
        self.got.append(json.loads(text)["id"])

    def flush(self):
        pass

    def answer(self, job_id):
        self.lines.put('{"id": %d, "ok": true}' % job_id)

    def poll(self):
        return 1 if self.killed else None

    def kill(self):
        self.killed = True
        self.lines.put(None)

    def wait(self, timeout=None):
        return 1


@pytest.fixture
def children(monkeypatch):
    import threading
    made = []

    def start():
        c = _Child()
        made.append(c)
        threading.Thread(target=read_worker._read_answers, args=(c,), daemon=True).start()
        return c
    monkeypatch.setenv("SLEEPCTL_READ_WORKER", "1")
    monkeypatch.setattr(read_worker, "_start", start)
    for name, value in (("_proc", None), ("_pending", {}), ("_deaths", [0]), ("_answered", [0.0])):
        monkeypatch.setattr(read_worker, name, value)
    yield made
    for c in made:
        c.kill()


def test_a_stuck_child_is_replaced_and_its_jobs_are_given_up(children, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(read_worker.time, "monotonic", lambda: clock[0])
    said = []
    first = read_worker.submit({"job": "a"}, lambda ok: said.append(ok))
    clock[0] += read_worker.JOB_LIMIT_S + 1
    second = read_worker.submit({"job": "b"}, lambda ok: said.append(ok))
    assert children[0].killed and len(children) == 2
    first.join(5)
    assert said == [False] and not first.is_alive() and second.is_alive()
    read_worker.submit({"job": "c"}, lambda ok: None)
    assert len(children) == 2 and not children[1].killed       # the new one is left to work


def test_a_long_line_of_jobs_is_not_a_stuck_child(children, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(read_worker.time, "monotonic", lambda: clock[0])
    jobs = [read_worker.submit({"job": str(i)}, lambda ok: None) for i in range(4)]
    for i in range(3):                               # ten minutes each: the last waits thirty
        clock[0] += 600.0
        children[0].answer(children[0].got[i])
        jobs[i].join(5)
    read_worker.submit({"job": "next"}, lambda ok: None)
    assert len(children) == 1 and not children[0].killed


def test_noting_a_change_never_holds_its_reply(monkeypatch):
    import asyncio
    import threading
    monkeypatch.setattr(read_queue, "OWNER_NOTE_S", 0.05)
    busy, sent = threading.Event(), []
    monkeypatch.setattr(read_queue, "_owner_wrote", lambda: busy.wait(20))   # a locked database

    async def send(message):
        sent.append((message["type"], busy.is_set()))

    async def go():
        wrapped = read_queue.OneReadAtATime(None)._noting_writes(
            {"type": "http", "method": "POST", "path": "/tonight/temp"}, send)
        await wrapped({"type": "http.response.start", "status": 200})
        busy.set()
    asyncio.run(go())
    assert sent == [("http.response.start", False)]
