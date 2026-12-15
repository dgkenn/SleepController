"""GET /comfort/correlates and its public health-snapshot reduction (synthetic data only)."""

from __future__ import annotations

import json
from datetime import date, timedelta


def test_comfort_correlates_requires_auth(client):
    from fastapi.testclient import TestClient
    from app.main import app
    assert TestClient(app).get("/comfort/correlates").status_code == 401


def test_comfort_correlates_endpoint_ranks_room(auth_client):
    from app.db import get_repo
    conn = get_repo().conn
    nights = [(date(2026, 10, 1) + timedelta(days=i)).isoformat() for i in range(14)]
    room = [62.0 + (i * 5) % 12 for i in range(14)]
    chosen = {n: {"all": 82.0 + 0.5 * (70.0 - r) + (0.1 if i % 2 else -0.1), "minutes": 300.0}
              for i, (n, r) in enumerate(zip(nights, room))}
    rooms = {n: {"n": 1, "pod_n": 0, "sum": r, "min": r, "max": r} for n, r in zip(nights, room)}
    saved = {k: conn.execute("SELECT value FROM settings_kv WHERE key = ?", (k,)).fetchone()
             for k in ("comfort_revealed", "room_by_night")}
    try:
        for k, v in (("comfort_revealed", chosen), ("room_by_night", rooms)):
            conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) ON CONFLICT(key) "
                         "DO UPDATE SET value = excluded.value", (k, json.dumps(v)))
        conn.commit()
        r = auth_client.get("/comfort/correlates")
        assert r.status_code == 200
        body = r.json()
        ct = body["chosen_temperature"]
        assert ct["best"] == "room"
        assert ct["ranking"][0]["metric"] == "room"
        assert {"comfort_error", "missing", "caveats", "nights"} <= set(body)
    finally:
        for k, row in saved.items():
            if row is None:
                conn.execute("DELETE FROM settings_kv WHERE key = ?", (k,))
            else:
                conn.execute("UPDATE settings_kv SET value = ? WHERE key = ?", (row[0], k))
        conn.commit()


def test_comfort_correlates_snapshot_block_is_aggregate_only(tmp_path):
    from sleepctl.learning import comfort_correlates as cc
    from sleepctl.storage.repository import Repository
    from app import db as app_db
    from app.health_snapshot import _learning_block

    repo = Repository(str(tmp_path / "cc.db"), check_same_thread=False)
    repo.conn.executescript(app_db._DASHBOARD_DDL)
    repo.conn.commit()
    assert _learning_block(repo)["comfort_correlates"] == {"status": "not run yet"}
    nights = [(date(2026, 10, 1) + timedelta(days=i)).isoformat() for i in range(10)]
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?)", (
        "comfort_revealed", json.dumps({n: {"all": 80.0 + i * 0.5, "minutes": 300.0}
                                        for i, n in enumerate(nights)})))
    repo.conn.commit()
    cc.refresh(repo.conn)
    block = _learning_block(repo)["comfort_correlates"]
    text = json.dumps(block)
    assert block["nights_chosen"] == 10
    assert "2026-10" not in text and "per_night" not in text and "_f" not in text


def test_diag_comfort_correlates_is_token_gated_and_has_no_per_night_table(client, monkeypatch):
    from app import main
    monkeypatch.setattr(main, "_diag_gate", lambda token: None)
    r = client.get("/diag/comfort-correlates?token=x")
    assert r.status_code == 200
    assert "per_night" not in r.json()
