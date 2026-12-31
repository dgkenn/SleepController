"""One experiment varies per night (learning.night_arbiter); the daemon holds the rest."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from test_bedtime_curve_daemon import _daemon

from sleepctl import experiments as ex
from sleepctl.learning import night_arbiter


def _fresh():
    d, repo, _ = _daemon()
    repo.conn.execute("DELETE FROM settings_kv WHERE key = ?", (night_arbiter.KV_KEY,))
    repo.conn.execute("DELETE FROM experiments")
    repo.conn.commit()
    return d, repo


def test_only_the_chosen_experiment_varies():
    d, repo = _fresh()
    ctl = d.cycle.controller
    d._attach_profiles(ctl)
    d._apply_efficacy_micro_trial()
    d._apply_thermal_dose_trial()
    owner = d._night_experiment()["owner"]
    assert owner in night_arbiter.ALL
    assert ctl.preempt_withhold_on == (owner == "preempt_withhold")
    assert (ctl.preempt_dose_policy is not None) == (owner == "preempt_dose")
    assert (d.efficacy_trial_arm is not None) == (owner == "efficacy")
    assert (d.thermal_trial_arm is not None) == (owner == "overnight")
    kept = json.loads(repo.conn.execute("SELECT value FROM settings_kv WHERE key = ?",
                                        (night_arbiter.KV_KEY,)).fetchone()[0])
    assert kept["owner"] == owner and owner not in kept["held"]


def test_every_candidate_can_be_asked_about():
    """2026-12-25 on the box: one check imported a name that does not exist and was skipped."""
    d, repo = _fresh()
    skipped = []
    d._skip = lambda what, exc, **k: skipped.append((what, repr(exc)))
    names = d._experiment_candidates()
    assert skipped == [] and set(names) <= set(night_arbiter.ALL)
    from sleepctl.eval.efficacy import set_efficacy_config
    set_efficacy_config(repo, {"enabled": True})
    try:
        assert "efficacy_standing" in d._experiment_candidates()
    finally:
        set_efficacy_config(repo, {"enabled": False})


def test_what_the_look_ahead_may_do_is_read_again_every_night(monkeypatch):
    from sleepctl.learning import steer_skill
    d, repo = _fresh()
    ctl = d.cycle.controller
    now = {"status": "on"}
    monkeypatch.setattr(steer_skill, "policy", lambda repo: {
        "moves": {"protect": dict(now)}, "trust": {}, "calibration": {}, "forecast": {}})
    mine = {"yes": True}
    varies = d._varies
    monkeypatch.setattr(d, "_varies", lambda n: mine["yes"] if n == "look_ahead" else varies(n))
    d._attach_profiles(ctl)
    assert ctl.look_ahead.policy["protect"]["status"] == "on" and ctl.look_ahead.randomise
    now["status"], mine["yes"] = "off", False            # the next night, same process
    d._attach_profiles(ctl)
    assert ctl.look_ahead.policy["protect"]["status"] == "off" and not ctl.look_ahead.randomise


def test_an_experiment_you_start_takes_the_night():
    d, repo = _fresh()
    d._attach_profiles(d.cycle.controller)
    ex.create_experiment(repo, {"name": "mine", "arm_a": {"params": {}},
                                "arm_b": {"params": {"neutral_delta_f": -1.0}}})
    try:
        assert d._night_experiment()["owner"] == "user_experiment"
        d._attach_profiles(d.cycle.controller)
        assert d.active_experiment["name"] == "mine"
        assert d.cycle.controller.preempt_withhold_on is False
    finally:
        repo.conn.execute("DELETE FROM experiments")
        repo.conn.commit()


def test_the_daemon_tells_the_controller_how_the_hand_has_gone():
    d, repo = _fresh()
    repo.conn.execute("DELETE FROM events WHERE code = 'user_override_adopted'")
    now = datetime(2026, 12, 24, 21, 0)
    for days in (1, 3):
        repo.conn.execute(
            "INSERT INTO events (ts, category, severity, code, message, data) VALUES "
            "(?, 'device', 'info', 'user_override_adopted', 'x', ?)",
            ((now - timedelta(days=days)).isoformat(), json.dumps({"warmer": False})))
    repo.conn.commit()
    try:
        d._refresh_hand_history(now)
        assert d.cycle.controller.running_hot and d.cycle.controller.recent_cooler_hand
    finally:
        repo.conn.execute("DELETE FROM events WHERE code = 'user_override_adopted'")
        repo.conn.commit()
