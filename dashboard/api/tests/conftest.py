"""Test config: set env + an isolated DB BEFORE the app is imported, then a client fixture."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile

import pytest

# Make sure `import sleepctl` resolves THIS checkout's package, not whatever `pip install -e`
# happens to point at (an editable install is a single global mapping; it isn't per-worktree,
# so a plain `sleepctl` import can otherwise silently pick up a stale/foreign copy that's
# missing modules only added here). Insert ahead of everything else on sys.path.
_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# Must run before any `app.*` import so module-level Settings() picks these up.
_TMP = tempfile.mkdtemp()
os.environ["SLEEPCTL_DB"] = os.path.join(_TMP, "test.db")
os.environ["DASHBOARD_USER"] = "owner"
os.environ["DASHBOARD_PASSWORD"] = "secret"
os.environ["JWT_SECRET"] = "test-secret"
# The box runs with no login at all (security.login_waived; the owner's choice). The suite
# exercises the login-ON mode, which is still supported behind SLEEPCTL_NO_LOGIN=0, so its auth
# tests keep guarding that path. tests/test_no_login.py covers the default.
os.environ["SLEEPCTL_NO_LOGIN"] = "0"
# A daemon under test polls the Health Auto Export drop folder like the real one. Without this
# it looks under the real home directory (Google Drive / iCloud Drive) and, on the box, reads
# the owner's actual exports into the test database.
_DROP = os.path.join(_TMP, "health-drop")
os.makedirs(_DROP, exist_ok=True)
os.environ["APPLE_HEALTH_DIR"] = _DROP
# Stored replies (app/stored_reads.py): under test every read is "quick", so it is computed live
# as before, and no rebuild process is started; tests/test_stored_reads.py turns both on.
os.environ["SLEEPCTL_LIVE_UNDER_S"] = "600"
os.environ["SLEEPCTL_READ_WORKER"] = "0"


@pytest.fixture(autouse=True)
def _nothing_on_this_lan(monkeypatch):
    """No test reaches the local network. A daemon's control tick looks for the wake-lamp plug
    in the background: a 3 s WiZ broadcast, and a ~20 s Tuya listen where tinytuya is installed
    (it is on the box). Left real, those threads outlive the test that started them and write
    whatever answered into the shared database; a real plug on the LAN would be set up as the
    wake lamp of every test after it. Tests about the scan put their own fakes over these."""
    import sleepctl.adapters.smart_plug as smart_plug
    monkeypatch.setattr(smart_plug, "wiz_discover", lambda *a, **k: [])
    monkeypatch.setitem(sys.modules, "tinytuya", None)       # `import tinytuya` -> ImportError


@pytest.fixture(scope="session", autouse=True)
def _baseline_db():
    """The one database every test shares, seeded once and photographed.

    The API, ``get_repo()`` and every daemon under test open the same file. It used to be seeded
    by whichever test first asked for ``client`` and then simply accumulated: a review, a paired
    Hue bridge, a push subscription or a comfort profile written in one file was still there for
    every file after it, so a test's result depended on which tests had run before it (and a file
    run alone saw an unseeded database the full run never did). ``_same_state_for_every_test``
    puts this photograph back after each test that wrote."""
    import sqlite3
    from app import db
    from app.config import settings
    from app.security import ensure_bootstrap_user  # startup event doesn't run unless
    from app.seed import seed                       # TestClient is a context manager

    db.init_schema()
    ensure_bootstrap_user()
    seed(nights=21)
    live = sqlite3.connect(settings.db_path)
    snap = sqlite3.connect(":memory:")
    live.backup(snap)
    yield live, snap
    live.close()
    snap.close()


def _restore(live, snap) -> None:
    import time
    give_up = time.monotonic() + 60.0

    def _still_locked(status, remaining, total):
        # sqlite3's backup() retries a locked destination for ever; a connection a test left
        # mid-transaction should fail that test's teardown, not hang the run.
        if time.monotonic() > give_up:
            raise RuntimeError("the shared test database is still locked by a connection the "
                               "test left mid-transaction; it cannot be put back")

    snap.backup(live, progress=_still_locked)


@pytest.fixture(autouse=True)
def _same_state_for_every_test(_baseline_db):
    import time
    from app import apple_health
    live, snap = _baseline_db
    # A Health upload starts a consensus pass on a background thread unless one "ran recently"
    # (a process-wide timer). So the first upload of a run started a real pass that was still
    # writing while the next tests ran, and no later upload did: which test that was depended
    # on the order. Here one always "ran recently"; a pass a test forces is waited for below.
    apple_health._consensus_last = time.monotonic()
    # what a ready reply / the drivers analysis keeps in memory (2026-12-23) belongs to the
    # database as it was when it was built: every test starts from none, as a fresh process
    from app import ready_reply
    from sleepctl.learning import drivers
    ready_reply.clear()
    drivers._cache.clear()
    drivers._flights.clear()
    drivers._last_kick.clear()
    before = live.execute("PRAGMA data_version").fetchone()[0]
    yield
    deadline = time.monotonic() + 30.0
    while apple_health._consensus_lock.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    # data_version moves when any OTHER connection commits; most tests never write here.
    if live.execute("PRAGMA data_version").fetchone()[0] != before:
        _restore(live, snap)
    ready_reply.clear()
    drivers._cache.clear()
    # ...and the same for the files next to it: .run/ (session.state, the black-box dumps, the
    # heartbeat) is where bridge.run_dir() points every daemon and /diag endpoint under test.
    shutil.rmtree(os.path.join(_TMP, ".run"), ignore_errors=True)


@pytest.fixture(scope="session")
def client():
    from app.main import app
    from fastapi.testclient import TestClient
    return TestClient(app)


@pytest.fixture()
def auth_client(client):
    client.post("/auth/login", json={"username": "owner", "password": "secret"})
    return client
