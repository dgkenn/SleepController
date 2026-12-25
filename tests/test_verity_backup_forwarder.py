"""A band that is only a backup and is not being worn must never escalate to a Bluetooth adapter
reset (which drops every Bluetooth device on the box)."""
from __future__ import annotations

import importlib.util
from pathlib import Path


def _forwarder():
    path = Path(__file__).resolve().parent.parent / "scripts" / "verity_forwarder.py"
    spec = importlib.util.spec_from_file_location("verity_forwarder_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_backup_only_never_asks_for_an_adapter_reset(tmp_path, monkeypatch):
    vf = _forwarder()
    (tmp_path / ".run").mkdir()
    (tmp_path / ".run" / "verity.auto").write_text("auto")
    monkeypatch.delenv("SLEEPCTL_VERITY", raising=False)
    vf._request_adapter_reset(tmp_path, 9)
    assert not (tmp_path / ".run" / "bt-reset.request").exists()


def test_a_band_switched_on_by_the_owner_still_may(tmp_path, monkeypatch):
    vf = _forwarder()
    (tmp_path / ".run").mkdir()
    monkeypatch.setenv("SLEEPCTL_VERITY", "1")
    vf._request_adapter_reset(tmp_path, 9)
    assert (tmp_path / ".run" / "bt-reset.request").exists()
