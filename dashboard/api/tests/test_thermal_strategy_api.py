"""GET /thermal/strategy, its token-gated aggregate and the public health-snapshot block."""
from __future__ import annotations

import json


def test_report_endpoint_requires_login_and_lists_the_shadow_record(auth_client):
    body = auth_client.get("/thermal/strategy").json()
    assert {"nights", "shadow", "shadow_aggregate", "switch_live_criteria", "bounds",
            "fever_nights", "personal_model"} <= set(body)
    assert body["shadow_aggregate"]["actuates"] is False


def test_report_endpoint_is_not_public(client):
    client.post("/auth/logout")
    assert client.get("/thermal/strategy").status_code == 401


def test_diag_aggregate_is_token_gated(client, monkeypatch):
    assert client.get("/diag/thermal-strategy?token=nope").status_code in (401, 403, 404, 503)
    from app import main
    monkeypatch.setattr(main, "_diag_gate", lambda token: None)
    agg = client.get("/diag/thermal-strategy?token=x").json()
    assert agg["surface_loop"]["actuates"] is False and "switch_live_criteria" in agg


def test_health_snapshot_block_is_aggregate_only():
    from app.db import get_repo
    from app.health_snapshot import _learning_block
    from sleepctl.learning import thermal_strategy as ts
    repo = get_repo()
    ts.record_night(repo.conn, "2026-11-30", wrist_offset_f=0.5, room_trend_f_h=-1.0,
                    wrist_dev_f=-0.8)
    block = _learning_block(repo)["thermal_strategy"]
    text = json.dumps(block)
    assert "bounds" in block and block["nights_wrist_term"] >= 1
    assert "2026-" not in text and "wrist_dev" not in text and "dev_c" not in text
