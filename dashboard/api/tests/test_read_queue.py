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
