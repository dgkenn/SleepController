"""``night_source``: one calm answer to "what is the bed reading tonight?" -- Your Watch, Armband,
The bed's own sensors, or Your learned curve -- and the health checks that follow from it: a
night without a Watch is not "steering blind" while the fallback works; nothing working, or a
Watch that was worn and charged and stopped sending, still fails loudly."""
from datetime import datetime, timedelta

from app import night_source as ns

NOW = datetime(2026, 12, 20, 1, 0)


def _extra(feed_age_s=30, acting=True, curve=True):
    last = (NOW - timedelta(seconds=feed_age_s)).isoformat(timespec="seconds") if feed_age_s is not None else None
    return {"no_watch": {"last_epoch": last, "acting": {"onset": acting, "awake": acting}},
            "curve": {"active": curve}}


def _in(watch=None, armband=None, extra=None, in_session=True, fresh=True, battery=None):
    return {"watch": watch or {"live": False, "age_s": None, "worn": None},
            "armband": armband or {"state": "off", "seen_age_s": None},
            "extra": _extra() if extra is None else extra,
            "runtime_fresh": fresh, "in_session": in_session, "battery_pct": battery}


def test_the_watch_when_it_is_sending():
    d = ns.decide(_in(watch={"live": True, "age_s": 20, "worn": True}), NOW)
    assert d["source"] == "Your Watch" and d["missing"] == [] and "Heart rate" in d["works"]


def test_the_armband_when_it_is_standing_in():
    d = ns.decide(_in(armband={"state": "backup", "seen_age_s": 10}), NOW)
    assert d["source"] == "Armband" and "Sleep stages" in d["missing"]


def test_a_stale_armband_is_not_a_source():
    d = ns.decide(_in(armband={"state": "backup", "seen_age_s": 600}), NOW)
    assert d["source"] == "The bed's own sensors"


def test_the_bed_sensors_when_the_feed_is_fresh_and_trusted():
    d = ns.decide(_in(), NOW)
    assert d["source"] == "The bed's own sensors"
    assert "Falling asleep" in d["works"] and "Heart rate" in d["missing"]


def test_a_feed_still_in_shadow_is_not_steering_so_the_curve_is_the_source():
    d = ns.decide(_in(extra=_extra(acting=False)), NOW)
    assert d["source"] == "Your learned curve" and d["works"] == ["Temperature plan"]


def test_a_dead_feed_falls_back_to_the_curve():
    d = ns.decide(_in(extra=_extra(feed_age_s=900)), NOW)
    assert d["source"] == "Your learned curve"


def test_nothing_working_is_nothing():
    d = ns.decide(_in(extra=_extra(feed_age_s=900, curve=False)), NOW)
    assert d["source"] is None and d["works"] == [] and ns.health(_in(extra={}, fresh=True), NOW)["level"] == "fail"
    assert ns.health(_in(fresh=False), NOW)["level"] == "fail"       # a stale runtime: nothing is known


def test_health_is_calm_when_the_fallback_is_healthy_and_the_watch_is_simply_absent():
    h = ns.health(_in(), NOW)
    assert h["level"] == "info" and "steering blind" not in h["detail"].lower()
    assert "bed's own sensors" in h["detail"]
    h = ns.health(_in(extra=_extra(feed_age_s=900)), NOW)
    assert h["level"] == "info" and "learned curve" in h["detail"]


def test_a_watch_that_was_worn_and_charged_and_stopped_is_a_loud_failure_even_with_a_fallback():
    h = ns.health(_in(watch={"live": False, "age_s": 600, "worn": True}, battery=60), NOW)
    assert h["level"] == "fail" and "stopped sending" in h["detail"]
    assert ns.watch_dropped(_in(watch={"live": False, "age_s": 600, "worn": True}, battery=60))


def test_a_flat_or_off_wrist_watch_is_not_a_failure():
    assert ns.health(_in(watch={"live": False, "age_s": 600, "worn": True}, battery=4), NOW)["level"] == "info"
    assert ns.health(_in(watch={"live": False, "age_s": 600, "worn": False}, battery=60), NOW)["level"] == "info"
    assert not ns.watch_dropped(_in(watch={"live": False, "age_s": None, "worn": None}, battery=60))
    assert not ns.watch_dropped(_in(watch={"live": False, "age_s": 600, "worn": True}, battery=60,
                                    in_session=False))


def test_the_armband_covering_a_dropped_watch_is_not_a_failure():
    h = ns.health(_in(watch={"live": False, "age_s": 600, "worn": True}, battery=60,
                      armband={"state": "backup", "seen_age_s": 5}), NOW)
    assert h["level"] == "info"


def test_before_bed_the_line_says_what_tonight_will_use():
    d = ns.decide(_in(in_session=False), NOW)
    assert d["line"].startswith("No Watch") or "tonight" in d["line"].lower()
    assert ns.line(None, in_session=True).lower().startswith("nothing")


def test_since_changes_only_when_the_source_changes(tmp_path):
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
    repo = type("R", (), {"conn": conn})()
    a = ns.stamp(repo, "Your Watch", NOW)
    b = ns.stamp(repo, "Your Watch", NOW + timedelta(hours=1))
    c = ns.stamp(repo, "Your learned curve", NOW + timedelta(hours=2))
    assert a == b == NOW.isoformat(timespec="minutes") and c != a


def test_the_diagnostics_check_is_info_for_a_healthy_fallback_and_fail_for_nothing(monkeypatch):
    from app import bridge, diagnostics
    monkeypatch.setenv("SLEEPCTL_VERITY", "0")
    monkeypatch.setattr(bridge, "read_cardiac_sample", lambda c: None)
    import sqlite3
    from datetime import timezone
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for ddl in ("CREATE TABLE raw_samples (id INTEGER PRIMARY KEY, ts TEXT, heart_rate REAL)",
                "CREATE TABLE sensor_samples (ts TEXT, source TEXT)",
                "CREATE TABLE actigraphy (ts TEXT, source TEXT)",
                "CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)"):
        conn.execute(ddl)
    repo = type("R", (), {"conn": conn})()
    now = datetime.now()
    good = {"state": "maintenance", "stale": False, "extra": {
        "no_watch": {"last_epoch": (now - timedelta(seconds=20)).isoformat(timespec="seconds"),
                     "acting": {"onset": True, "awake": True}}, "curve": {"active": True}}}
    monkeypatch.setattr(bridge, "read_runtime_state", lambda c, *a, **k: good)
    c = diagnostics._check_cardiac_sensor(repo)
    assert c["status"] == "info" and "steering blind" not in c["detail"].lower()
    assert "bed's own sensors" in c["detail"]
    monkeypatch.setattr(bridge, "read_runtime_state", lambda c, *a, **k: {"state": "maintenance"})
    assert diagnostics._check_cardiac_sensor(repo)["status"] == "fail"
    # a Watch that was sending 10 min ago, on the wrist, charged, now silent: loud
    conn.execute("INSERT INTO sensor_samples VALUES (?, 'apple_watch')",
                 ((datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat(),))
    monkeypatch.setattr(bridge, "read_runtime_state", lambda c, *a, **k: good)
    assert diagnostics._check_cardiac_sensor(repo)["status"] == "fail"


def test_the_status_carries_one_compact_night_source_object(monkeypatch):
    from app import services
    from app.db import get_repo
    st = services.build_status(get_repo())
    n = st["night_source"]
    assert set(n) >= {"source", "since", "works", "missing", "line"}
    assert n["source"] in (None, "Your Watch", "Armband", "The bed's own sensors", "Your learned curve")


def test_the_cardiac_loss_alert_is_quiet_with_a_healthy_fallback_unless_the_watch_dropped():
    from app import health_monitor as hm
    base = {"daemon_alive": True, "stale": False, "state": "MAINTENANCE",
            "extra": {"cardiac_age_s": 7200.0, "hr_age_s": 9000.0}}
    assert any(i["code"] == "cardiac_sensor_lost" for i in hm.evaluate_health(base))
    ok = {**base, "extra": {**base["extra"], "night_fallback_ok": True}}
    assert not any(i["code"] == "cardiac_sensor_lost" for i in hm.evaluate_health(ok))
    dropped = {**base, "extra": {**base["extra"], "night_fallback_ok": True, "night_watch_dropped": True}}
    assert any(i["code"] == "cardiac_sensor_lost" for i in hm.evaluate_health(dropped))
