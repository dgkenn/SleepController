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

    q = OneReadAtATime(app, max_wait_s=5)

    async def go():
        async def sink(_):
            return None
        await asyncio.gather(q({**_scope(), "path": "/a"}, _nothing, sink),
                             q({**_scope(), "path": "/b"}, _nothing, sink))

    _run(go())
    assert order == ["in /a", "out /a", "in /b", "out /b"]
    assert q.queued == 2 and q.gave_up == 0


def test_writes_are_not_queued():
    running = []
    most = []

    async def app(scope, receive, send):
        running.append(1)
        most.append(len(running))
        await asyncio.sleep(0.05)
        running.pop()
        await send({"type": "http.response.start", "status": 200, "headers": []})

    q = OneReadAtATime(app, max_wait_s=5)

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

    q = OneReadAtATime(app, max_wait_s=5)

    async def go():
        async def sink(_):
            return None
        s = asyncio.create_task(q({**_scope(), "path": "/stream"}, _nothing, sink))
        await asyncio.sleep(0.02)
        await q({**_scope(), "path": "/read"}, _nothing, sink)
        await s

    _run(go())
    assert order == ["stream started", "read ran", "stream ended"]


def test_a_read_never_waits_longer_than_the_cap():
    order = []

    async def app(scope, receive, send):
        order.append("in " + scope["path"])
        if scope["path"] == "/stuck":
            await asyncio.sleep(0.4)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        order.append("out " + scope["path"])

    q = OneReadAtATime(app, max_wait_s=0.1)

    async def go():
        async def sink(_):
            return None
        s = asyncio.create_task(q({**_scope(), "path": "/stuck"}, _nothing, sink))
        await asyncio.sleep(0.02)
        await q({**_scope(), "path": "/quick"}, _nothing, sink)
        await s

    _run(go())
    assert order == ["in /stuck", "in /quick", "out /quick", "out /stuck"]
    assert q.gave_up == 1


def test_a_read_that_raises_gives_its_turn_back():
    async def app(scope, receive, send):
        if scope["path"] == "/boom":
            raise RuntimeError("boom")
        await send({"type": "http.response.start", "status": 200, "headers": []})

    q = OneReadAtATime(app, max_wait_s=5)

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

    q = OneReadAtATime(app, max_wait_s=0)

    async def go():
        async def sink(_):
            return None
        await asyncio.gather(q(_scope(), _nothing, sink), q(_scope(), _nothing, sink))

    _run(go())
    assert max(most) == 2


def test_the_api_has_the_queue():
    from app.main import app
    assert any(m.cls is OneReadAtATime for m in app.user_middleware)
