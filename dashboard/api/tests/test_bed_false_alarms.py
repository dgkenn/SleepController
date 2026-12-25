"""Warnings that told the user to fix something that was not broken."""
import os

import pytest

import app.diagnostics as diag


class _Repo:
    conn = None


@pytest.fixture(autouse=True)
def _watch_is_the_sensor(monkeypatch):
    monkeypatch.delenv("SLEEPCTL_VERITY", raising=False)


def test_a_missing_night_says_watch_not_armband(monkeypatch, tmp_path):
    monkeypatch.setattr("app.bridge.read_cardiac_sample",
                        lambda conn: {"age_seconds": 50 * 3600})
    r = diag._check_wearable_reachable(_Repo(), str(tmp_path))
    assert r["status"] == "fail"
    assert "Watch" in r["remedy"] and "Going to sleep" in r["remedy"]
    assert "Verity" not in r["remedy"] and "band" not in r["remedy"]


def test_an_old_band_battery_asks_for_nothing(monkeypatch):
    monkeypatch.setattr("app.services.wearable_battery",
                        lambda repo: {"pct": 25, "age_h": 48.8, "low": True})
    r = diag._check_wearable_battery(_Repo())
    assert r["status"] == "info" and r["remedy"] is None
    assert "Apple Watch" in r["detail"]


def test_a_settle_timeout_is_not_a_cloud_error(tmp_path):
    with open(os.path.join(tmp_path, "daemon.log"), "w") as fh:
        fh.write("steady hold: reference 84.8F captured (settle timeout)\n")
    assert diag._check_cloud_errors(str(tmp_path))["status"] == "ok"
    with open(os.path.join(tmp_path, "daemon.log"), "a") as fh:
        fh.write("tick error #1: ReadTimeout(); holding\n")
    assert diag._check_cloud_errors(str(tmp_path))["status"] == "warn"


def test_our_own_parked_level_is_not_counted_as_another_writer():
    extra = {"device": {}, "pod_guard": {"enabled": True, "reasserts_24h": 4,
                                         "parked_reasserts_24h": 4, "last_was_parked": True,
                                         "last_observed_level": 30, "last_commanded_level": 12}}
    r = diag._check_external_conflict(None, extra, history=[])
    assert r["status"] != "warn"
    assert "parked" in r["detail"]
