"""POST /pod/raw: the Pod's raw records -> state for the daemon, movement fused, history kept."""

import importlib.util
import math
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _piezo(sec, fs=500):
    return {"type": "piezo-dual", "freq": fs, "ts": sec,
            "right1": [100000 + 2000 * math.exp(-((sec + i / fs) % 1.0 - 0.1) ** 2 / 0.002)
                       for i in range(fs)]}


def test_raw_batches_reach_the_daemon_state(auth_client):
    from app import services
    from app.db import get_repo
    for s in range(40):
        r = auth_client.post("/pod/raw", json={"side": "right", "records": [
            _piezo(s), {"type": "bedTemp", "amb": 2100, "right": {"out": 3000, "cen": 3000,
                                                                 "in": 3000}}]})
        assert r.status_code == 200 and r.json()["ok"]
    repo = get_repo()
    try:
        st = services.read_pod_raw_state(repo.conn)
        assert abs(st["bed_temp_f"] - 86.0) < 0.01 and st["age_s"] < 30
        assert "movement" in st
        n = repo.conn.execute("SELECT COUNT(*) FROM sensor_samples WHERE source='pod_piezo'"
                              ).fetchone()[0]
        assert n >= 1
    finally:
        repo.close()


def test_oversized_batch_is_refused(auth_client):
    r = auth_client.post("/pod/raw", json={"records": [{"type": "log"}] * 500})
    assert r.status_code == 422


def test_forwarder_keeps_only_this_side():
    spec = importlib.util.spec_from_file_location(
        "pod_raw_forwarder", os.path.join(ROOT, "scripts", "pod_raw_forwarder.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    rec = {"type": "piezo-dual", "freq": 500, "left1": [1], "left2": [2], "right1": [3],
           "right2": [4], "seq": 1}
    assert set(mod.slim(rec)) == {"type", "freq", "right1", "right2", "seq"}
    assert mod.slim({"type": "log", "msg": "x"}) is None
