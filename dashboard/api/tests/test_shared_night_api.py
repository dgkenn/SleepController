"""POST / GET /nights/{date}/shared, and the daemon noticing the other side's profile."""
import os
import sys
from datetime import datetime
from types import SimpleNamespace


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "dashboard", "daemon"))

from sleepctl.learning import shared_nights            # noqa: E402

import live_daemon                                      # noqa: E402


def test_mark_and_read(auth_client):
    client = auth_client
    assert client.get("/nights/2026-12-01/shared").json() == {
        "date": "2026-12-01", "shared": False, "why": None}
    assert client.post("/nights/2026-12-01/shared", json={"shared": True}).json()["why"] == "you"
    assert client.get("/nights/2026-12-01/shared").json()["shared"] is True
    assert client.post("/nights/2026-12-01/shared", json={"shared": False}).json()["shared"] is False
    assert client.post("/nights/soon/shared", json={"shared": True}).status_code == 422


def test_the_daemon_counts_only_a_separate_profile_during_a_night(tmp_path, monkeypatch):
    from sleepctl.storage.repository import Repository
    clock = [0.0]
    monkeypatch.setattr(live_daemon.time, "monotonic", lambda: clock[0])
    repo = Repository(str(tmp_path / "d.db"))
    d = SimpleNamespace(repo=repo, cycle=SimpleNamespace(night_date=lambda now: "2026-12-01"),
                        _session_running=lambda: True, _skip=lambda *a: (_ for _ in ()).throw(a[1]))

    def run(st, minutes):
        for _ in range(minutes):
            clock[0] += 60
            live_daemon.LiveDashboardDaemon._note_shared_night(d, st, datetime(2026, 12, 2, 1, 0))
    run({"separate": False, "on": True}, 180)          # one account on both sides: that is you
    run({"separate": True, "on": False}, 180)
    assert not shared_nights.nights(repo.conn)
    run({"separate": True, "on": True}, 75)
    assert shared_nights.nights(repo.conn) == {"2026-12-01"}
