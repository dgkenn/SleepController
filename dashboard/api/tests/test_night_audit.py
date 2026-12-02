"""The token-gated night audit, and the public snapshot keeping the night's sleep out."""
import os

from fastapi.testclient import TestClient


def test_night_audit_is_token_gated_and_returns_the_night(monkeypatch, tmp_path):
    monkeypatch.setenv("DIAG_TOKEN", "t0ken-for-tests")
    from app.main import app
    c = TestClient(app)
    assert c.get("/diag/night?date=2026-12-01").status_code == 404
    assert c.get("/diag/night?date=2026-12-01&token=wrong").status_code == 404
    r = c.get("/diag/night?date=2026-12-01", headers={"X-Diag-Token": "t0ken-for-tests"})
    assert r.status_code == 200
    body = r.json()
    for k in ("stage_minutes", "epochs", "timeline", "steer_events", "kappa"):
        assert k in body
    assert c.get("/diag/night?date=nope&token=t0ken-for-tests").status_code == 400


def test_public_snapshot_withholds_the_staging_plausibility_detail():
    from app.health_snapshot import _copy_checks
    out = _copy_checks([
        {"id": "staging_plausibility", "title": "Sleep staging plausibility", "status": "warn",
         "detail": "2026-12-01: deep: only 18.5 min called", "remedy": None},
        {"id": "version", "title": "Deployed version", "status": "info", "detail": "commit x",
         "remedy": None}])
    assert "18.5" not in str(out[0]) and out[0]["status"] == "warn"
    assert out[1]["detail"] == "commit x"


def test_staging_refit_is_token_gated(monkeypatch):
    monkeypatch.setenv("DIAG_TOKEN", "t0ken-for-tests")
    import app.apple_health as ah
    monkeypatch.setattr(ah, "kick_consensus", lambda force=False: "started")
    from app.main import app
    c = TestClient(app)
    assert c.post("/diag/action/staging-refit").status_code == 404
    r = c.post("/diag/action/staging-refit", headers={"X-Diag-Token": "t0ken-for-tests"})
    assert r.status_code == 200 and r.json()["consensus"] == "started"
