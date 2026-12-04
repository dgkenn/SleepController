"""What a restart must keep and must not leak (2026-12-04 break test): view-only mode, a nap
still ending as a nap, the weather hold staying with its own night."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from app.db import get_repo
from test_live_daemon import _daemon


def _kv(repo, key, value):
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?,?) ON CONFLICT(key) "
                      "DO UPDATE SET value=excluded.value", (key, value))
    repo.conn.commit()


def test_view_only_mode_survives_a_restart():
    d, client, repo = _daemon()
    _kv(repo, d._POWER_KV_KEY, json.dumps({"power_on": True, "paused": False, "away": False,
                                           "mode": "view"}))
    d2, _, _ = _daemon()
    d2._restore_power_state()
    assert d2.mode == "view"
    _kv(repo, d._POWER_KV_KEY, "")


def test_a_restored_nap_still_ends_as_a_nap():
    d, client, repo = _daemon()
    now = datetime.now()
    _kv(repo, d._SESSION_KV_KEY, json.dumps({
        "session_mode": "nap", "started": now.isoformat(),
        "nap_plan": {"strategy": "trap", "keep_light": True},
        "nap_deadline": (now + timedelta(minutes=20)).isoformat(),
        "nap_hard_deadline": None, "nap_start": now.isoformat(), "nap_replanned": True}))
    d2, _, _ = _daemon()
    d2.power_on, d2.paused = True, False
    d2._restore_session()
    assert d2._last_session_kind == "nap" and d2._nap_replanned is True
    _kv(repo, d._SESSION_KV_KEY, "")


def test_the_weather_hold_stays_with_its_own_night():
    d, client, repo = _daemon()
    night = datetime(2026, 12, 5, 2, 0)
    d._save_bias_floor(1.4, night)
    assert d._load_bias_floor(night + timedelta(hours=2)) == 1.4          # same night
    assert d._load_bias_floor(datetime(2026, 12, 5, 13, 0)) is None       # next day's date
    d.session_mode = "nap"
    assert d._load_bias_floor(night + timedelta(hours=1)) is None          # never into a nap
    d._save_bias_floor(None, night)


def test_a_restart_mid_induction_keeps_the_programs_place():
    """2026-12-03: a deploy 40 min into the fall-asleep program restarted it from the warm
    opener, so the user got a second warm start and a second cold settle."""
    d, client, repo = _daemon()
    started = datetime.now() - timedelta(minutes=40)
    _kv(repo, d._SESSION_KV_KEY, json.dumps({
        "session_mode": "induce", "started": started.isoformat(), "nap_plan": None,
        "nap_deadline": None, "nap_hard_deadline": None, "nap_start": None,
        "nap_replanned": False}))
    d2, _, _ = _daemon()
    d2.power_on, d2.paused = True, False
    d2._restore_session()
    ctl = d2.cycle.controller
    assert d2.session_mode == "induce"
    assert ctl._induction_restart is False
    assert abs((ctl._induction_entered_at - started).total_seconds()) < 1
    _kv(repo, d._SESSION_KV_KEY, "")
