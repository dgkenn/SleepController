"""Slow reads are recorded for the health snapshot (app/slow_reads.py): path, seconds, the
steps' timings; never a query string or a value."""
import asyncio
import json

from app import slow_reads
from app.read_queue import OneReadAtATime
from sleepctl.timing import timed


def _fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(slow_reads, "_path", lambda: str(tmp_path / slow_reads.FILE))
    monkeypatch.setattr(slow_reads, "_reads", slow_reads.deque(maxlen=25))
    monkeypatch.setattr(slow_reads, "_notes", slow_reads.deque(maxlen=12))


def test_only_slow_reads_are_kept_without_their_query(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    slow_reads.read_done("/datacenter/summary", 0.4, 0.0, 200)
    slow_reads.read_done("/datacenter/profiles?days=30", 3.5, 1.25, 200, {"load.x": 3.0})
    slow_reads.note("index built in 3.0 s")
    d = slow_reads.load(str(tmp_path))
    assert [r["path"] for r in d["reads"]] == ["/datacenter/profiles"]
    r = d["reads"][0]
    assert r["s"] == 3.5 and r["queued_s"] == 1.25 and r["status"] == 200
    assert r["parts"] == {"load.x": 3.0}
    assert d["notes"][0]["note"] == "index built in 3.0 s"
    assert "days=30" not in json.dumps(d)


def test_the_read_queue_records_a_slow_read_with_its_steps(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(slow_reads, "SLOW_S", 0.0)

    async def app(scope, receive, send):
        with timed("load.trends"):
            await asyncio.sleep(0.02)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def nothing():
        return {"type": "http.request"}

    async def sink(_):
        return None
    q = OneReadAtATime(app, turn_s=5)
    asyncio.run(q({"type": "http", "method": "GET", "path": "/datacenter/summary"}, nothing, sink))
    d = slow_reads.load(str(tmp_path))
    r = d["reads"][-1]
    assert r["path"] == "/datacenter/summary" and r["status"] == 200
    assert r["parts"]["load.trends"] >= 0.01


def test_no_file_is_an_empty_block(tmp_path):
    assert slow_reads.load(str(tmp_path)) == {}
    assert slow_reads.load(None) == {}


def test_timed_outside_a_request_only_runs_the_block():
    with timed("x"):
        pass


def test_every_data_tab_read_is_listed_with_how_it_came_in(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(slow_reads, "_recent", slow_reads.deque(maxlen=30))
    slow_reads.read_done("/datacenter/summary", 0.3, 0.0, 200, None, "lan")
    slow_reads.read_done("/status", 0.01, 0.0, 200, None, "lan")
    d = slow_reads.load(str(tmp_path))
    assert [(r["path"], r["via"]) for r in d["recent"]] == [("/datacenter/summary", "lan")]
    assert d["reads"] == []


def test_via_names_the_road_not_the_address():
    assert slow_reads.via("192.168.1.50:8000", False) == "lan"
    assert slow_reads.via("localhost:8000", True) == "local+proxy"
    assert slow_reads.via("box.example.ts.net", True) == "remote+proxy"
    assert slow_reads.via("10.0.0.2", False) == "lan"
