"""The bedtime card plans for the alarm the daemon has armed."""
from fastapi.testclient import TestClient

from app.main import app
from app.security import current_user


def test_the_armed_alarm_sets_tonights_plan(monkeypatch):
    from app import main
    from sleepctl.learning import schedule_audit
    seen = {}

    def audit(conn, wake_time=None, wake_is_usual=False, latency_fallback_min=None):
        seen["w"] = wake_time
        return {"nights": 0}
    monkeypatch.setattr(main.bridge, "read_runtime_state",
                        lambda conn, stale: {"extra": {"wake": {"wake_time": "07:00"}}})
    monkeypatch.setattr(schedule_audit, "audit", audit)
    app.dependency_overrides[current_user] = lambda: "test"
    try:
        r = TestClient(app).get("/sleep/audit")
    finally:
        app.dependency_overrides.pop(current_user, None)
    assert r.status_code == 200 and seen["w"] == "07:00"
