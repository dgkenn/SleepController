"""The GitHub command channel: whitelisted, once per id, recent only, replies without values."""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from app import control_channel as cc


@pytest.fixture()
def conn(tmp_path):
    from app import db as app_db
    c = app_db.connect(str(tmp_path / "cc.db"))
    yield c
    c.close()


def _req(i, cmd, payload=None, age_min=1):
    t = datetime.now(timezone.utc) - timedelta(minutes=age_min)
    return {"id": i, "cmd": cmd, "payload": payload or {}, "issued": t.isoformat()}


def test_dashboard_commands_are_queued_once(conn, tmp_path):
    reqs = [_req("a1", "set_wake", {"wake_time": "07:30", "window_min": 30}),
            _req("a2", "light_on", {"minutes": 2})]
    assert cc.handle_requests(conn, reqs, str(tmp_path)) == 2
    rows = conn.execute("SELECT type, payload FROM commands ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["set_wake", "light_on"]
    assert json.loads(rows[0][1])["wake_time"] == "07:30"
    assert cc.handle_requests(conn, reqs, str(tmp_path)) == 0          # never twice
    replies = cc.public_block(conn)["replies"]
    assert [r["ok"] for r in replies] == [True, True]
    assert "07:30" not in json.dumps(replies)                           # keys, not values


def test_unknown_old_or_undated_requests_are_refused(conn, tmp_path):
    reqs = [_req("b1", "rm_rf"), _req("b2", "set_temp", {"temp_f": 70}, age_min=90),
            {"id": "b3", "cmd": "ping"}]
    cc.handle_requests(conn, reqs, str(tmp_path))
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0
    r = {x["id"]: x for x in cc.public_block(conn)["replies"]}
    assert not r["b1"]["ok"] and "not an allowed" in r["b1"]["detail"]
    assert not r["b2"]["ok"] and "expired" in r["b2"]["detail"]
    assert not r["b3"]["ok"]


def test_restart_and_update_use_the_watchdog_flag_files(conn, tmp_path):
    cc.handle_requests(conn, [_req("c1", "restart", {"target": "daemon"}), _req("c2", "update"),
                              _req("c3", "restart", {"target": "everything"}), _req("c4", "ping")],
                       str(tmp_path))
    assert (tmp_path / "restart.request").read_text() == "daemon"
    assert (tmp_path / "update.request").exists()
    r = {x["id"]: x for x in cc.public_block(conn)["replies"]}
    assert not r["c3"]["ok"] and r["c4"]["detail"] == "pong"


def test_poll_reads_the_branch_without_touching_the_checkout(conn, tmp_path):
    import subprocess
    origin = tmp_path / "origin"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    g = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@x"]
    (work / "requests.json").write_text(json.dumps([_req("d1", "ping")]))
    subprocess.run(g + ["add", "requests.json"], check=True)
    subprocess.run(g + ["commit", "-q", "-m", "r"], check=True)
    subprocess.run(g + ["push", "-q", str(origin), "HEAD:refs/heads/control"], check=True)
    box = tmp_path / "box"
    subprocess.run(["git", "clone", "-q", str(origin), str(box)], check=True)
    st = cc.poll_once(conn, str(box), None)
    assert st["branch_found"] and st["ran"] == 1
    assert cc.public_block(conn)["state"]["branch_found"] is True
    assert cc.poll_once(conn, str(box), None)["ran"] == 0
