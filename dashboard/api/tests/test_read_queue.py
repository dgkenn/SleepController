"""One GET computes at a time (app/read_queue.py)."""

import asyncio

import pytest

from app.read_queue import OneReadAtATime


def _scope(method="GET"):
    return {"type": "http", "method": method, "path": "/x"}


async def _nothing():
    return {"type": "http.request"}


def _run(coro):
    return asyncio.run(coro)


def test_two_reads_take_turns():
    order = []

    async def app(scope, receive, send):
        order.append("in " + scope["path"])
        await asyncio.sleep(0.05)
        order.append("out " + scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    q = OneReadAtATime(app, turn_s=5)

    async def go():
        async def sink(_):
            return None
        await asyncio.gather(q({**_scope(), "path": "/a"}, _nothing, sink),
                             q({**_scope(), "path": "/b"}, _nothing, sink))

    _run(go())
    assert order == ["in /a", "out /a", "in /b", "out /b"]
    assert q.queued == 2 and q.outstayed == 0


def test_writes_are_not_queued():
    running = []
    most = []

    async def app(scope, receive, send):
        running.append(1)
        most.append(len(running))
        await asyncio.sleep(0.05)
        running.pop()
        await send({"type": "http.response.start", "status": 200, "headers": []})

    q = OneReadAtATime(app, turn_s=5)

    async def go():
        async def sink(_):
            return None
        await asyncio.gather(q(_scope("POST"), _nothing, sink), q(_scope("POST"), _nothing, sink))

    _run(go())
    assert max(most) == 2
    assert q.queued == 0


def test_a_stream_holds_its_turn_only_until_it_starts():
    order = []

    async def app(scope, receive, send):
        if scope["path"] == "/stream":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            order.append("stream started")
            await asyncio.sleep(0.2)                 # still sending
            order.append("stream ended")
        else:
            order.append("read ran")
            await send({"type": "http.response.start", "status": 200, "headers": []})

    q = OneReadAtATime(app, turn_s=5)

    async def go():
        async def sink(_):
            return None
        s = asyncio.create_task(q({**_scope(), "path": "/stream"}, _nothing, sink))
        await asyncio.sleep(0.02)
        await q({**_scope(), "path": "/read"}, _nothing, sink)
        await s

    _run(go())
    assert order == ["stream started", "read ran", "stream ended"]


def test_a_slow_read_gives_its_turn_away_and_keeps_going():
    order = []

    async def app(scope, receive, send):
        order.append("in " + scope["path"])
        if scope["path"] == "/stuck":
            await asyncio.sleep(0.4)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        order.append("out " + scope["path"])

    q = OneReadAtATime(app, turn_s=0.1)

    async def go():
        async def sink(_):
            return None
        s = asyncio.create_task(q({**_scope(), "path": "/stuck"}, _nothing, sink))
        await asyncio.sleep(0.02)
        await q({**_scope(), "path": "/quick"}, _nothing, sink)
        await s

    _run(go())
    assert order == ["in /stuck", "in /quick", "out /quick", "out /stuck"]
    assert q.outstayed == 1


def test_the_reads_behind_a_slow_one_still_take_turns():
    running = []
    most = []

    async def app(scope, receive, send):
        running.append(scope["path"])
        most.append(len(running))
        await asyncio.sleep(0.5 if scope["path"] == "/stuck" else 0.03)
        running.remove(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})

    q = OneReadAtATime(app, turn_s=0.1)

    async def go():
        async def sink(_):
            return None
        s = asyncio.create_task(q({**_scope(), "path": "/stuck"}, _nothing, sink))
        await asyncio.sleep(0.02)
        await asyncio.gather(*[q({**_scope(), "path": f"/r{i}"}, _nothing, sink) for i in range(6)])
        await s

    _run(go())
    assert max(most) == 2            # the slow one and ONE other at a time, never all six


def test_a_read_that_raises_gives_its_turn_back():
    async def app(scope, receive, send):
        if scope["path"] == "/boom":
            raise RuntimeError("boom")
        await send({"type": "http.response.start", "status": 200, "headers": []})

    q = OneReadAtATime(app, turn_s=5)

    async def go():
        async def sink(_):
            return None
        with pytest.raises(RuntimeError):
            await q({**_scope(), "path": "/boom"}, _nothing, sink)
        await asyncio.wait_for(q({**_scope(), "path": "/ok"}, _nothing, sink), timeout=1)

    _run(go())
    assert q.queued == 2


def test_zero_turns_the_queue_off():
    running = []
    most = []

    async def app(scope, receive, send):
        running.append(1)
        most.append(len(running))
        await asyncio.sleep(0.05)
        running.pop()

    q = OneReadAtATime(app, turn_s=0)

    async def go():
        async def sink(_):
            return None
        await asyncio.gather(q(_scope(), _nothing, sink), q(_scope(), _nothing, sink))

    _run(go())
    assert max(most) == 2


def test_the_api_has_the_queue():
    from app.main import app
    assert any(m.cls is OneReadAtATime for m in app.user_middleware)


# ---- the control lane (2026-12-23): /status waited 9.3 s behind a Data tab read

def test_status_is_not_held_up_by_a_slow_data_read():
    order = []

    async def app(scope, receive, send):
        order.append("in " + scope["path"])
        if scope["path"] == "/datacenter/summary":
            await asyncio.sleep(0.4)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        order.append("out " + scope["path"])

    q = OneReadAtATime(app, turn_s=5)

    async def go():
        async def sink(_):
            return None
        s = asyncio.create_task(q({**_scope(), "path": "/datacenter/summary"}, _nothing, sink))
        await asyncio.sleep(0.02)
        for p in ("/status", "/health", "/checkin/status", "/watch/today", "/tonight",
                  "/tonight/context"):
            await asyncio.wait_for(q({**_scope(), "path": p}, _nothing, sink), 0.3)
        await s

    _run(go())
    assert order.index("out /watch/today") < order.index("out /datacenter/summary")


def test_heavy_reads_still_take_turns_beside_the_control_lane():
    running, most = [], []

    async def app(scope, receive, send):
        running.append(scope["path"])
        most.append(sum(1 for p in running if p.startswith("/datacenter")))
        await asyncio.sleep(0.05)
        running.remove(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})

    q = OneReadAtATime(app, turn_s=5)

    async def go():
        async def sink(_):
            return None
        await asyncio.gather(*[q({**_scope(), "path": f"/datacenter/{i}"}, _nothing, sink)
                               for i in range(5)], q({**_scope(), "path": "/status"}, _nothing,
                                                     sink))

    _run(go())
    assert max(most) == 1


def test_a_served_read_is_marked_as_a_reader_for_the_analyses():
    from sleepctl.learning import drivers
    seen = []

    async def app(scope, receive, send):
        seen.append(drivers.READER.get())
        await send({"type": "http.response.start", "status": 200, "headers": []})

    q = OneReadAtATime(app, turn_s=5)

    async def go():
        async def sink(_):
            return None
        await q(_scope(), _nothing, sink)
        await q(_scope("POST"), _nothing, sink)

    _run(go())
    assert seen == [True, False] and drivers.READER.get() is False
