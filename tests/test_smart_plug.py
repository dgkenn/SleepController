"""Tests for the generic Wi-Fi smart-plug wake-therapy driver.

The behaviour worth pinning is the safety envelope: a high-output lamp must never be left
energised by a stuck caller, and every failure must fall toward OFF.
"""

from __future__ import annotations

import pytest

from sleepctl.adapters import smart_plug


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance_min(self, m: float) -> None:
        self.t += m * 60.0


def _driver(monkeypatch, *, max_on_min=45.0, fail_on=False, fail_off=False):
    clock = _Clock()
    calls: list = []

    def fake_switch(backend, cfg, on):
        calls.append(on)
        if on and fail_on:
            return False
        if (not on) and fail_off:
            return False
        return True

    monkeypatch.setattr(smart_plug, "switch", fake_switch)
    d = smart_plug.SmartPlugTherapyDriver("tuya", {"device_id": "x", "ip": "1.2.3.4",
                                                   "local_key": "k"},
                                          max_on_min=max_on_min, clock=clock)
    return d, calls, clock


# ------------------------------------------------------------------ basic contract
def test_it_fires_the_lamp_at_wake_and_only_on_a_state_change(monkeypatch):
    d, calls, _ = _driver(monkeypatch)
    d.set_therapy(True)
    d.set_therapy(True)
    d.set_therapy(True)
    assert calls == [True], "an already-on plug must not be re-commanded every tick"


def test_it_turns_the_lamp_off_again(monkeypatch):
    d, calls, _ = _driver(monkeypatch)
    d.set_therapy(True)
    d.set_therapy(False)
    assert calls == [True, False]


# ------------------------------------------------------------------ the safety envelope
def test_a_stuck_caller_cannot_leave_the_lamp_on_all_day(monkeypatch):
    """THE safety property. A high-output therapy lamp -- and especially a UV source -- must not
    stay energised because should_wake got stuck, the daemon wedged, or an OFF was missed."""
    d, calls, clock = _driver(monkeypatch, max_on_min=45.0)
    d.set_therapy(True)
    assert calls == [True]
    clock.advance_min(50)
    d.set_therapy(True)                      # caller still insisting
    assert calls == [True, False], "the cap must force it off"


def test_the_cap_latches_so_it_cannot_immediately_re_energise(monkeypatch):
    """Without a latch, the very next tick's still-true should_wake would switch it straight back
    on and the cap would just produce a flicker."""
    d, calls, clock = _driver(monkeypatch, max_on_min=45.0)
    d.set_therapy(True)
    clock.advance_min(50)
    d.set_therapy(True)                      # trips the cap -> OFF
    for _ in range(5):
        d.set_therapy(True)                  # caller keeps insisting
    assert calls == [True, False]


def test_the_cap_clears_once_the_caller_asks_for_off(monkeypatch):
    """A new night must get a fresh dose -- the latch is per-wake, not permanent."""
    d, calls, clock = _driver(monkeypatch, max_on_min=45.0)
    d.set_therapy(True)
    clock.advance_min(50)
    d.set_therapy(True)                      # capped off
    d.set_therapy(False)                     # end of the wake window -> clears the latch
    d.set_therapy(True)                      # next morning
    assert calls[-1] is True


def test_a_failed_off_is_retried_because_off_is_the_safe_direction(monkeypatch):
    """Failing to turn a lamp OFF is the dangerous failure. The driver must keep believing it may
    still be energised so the next tick tries again, rather than concluding it is done."""
    d, calls, clock = _driver(monkeypatch, fail_off=True)
    d.set_therapy(True)
    d.set_therapy(False)
    d.set_therapy(False)                 # the next tick: backing off, not blocking the loop
    assert calls == [True, False]
    clock.advance_min(0.6)               # a lamp we switched on is retried within 30 s
    d.set_therapy(False)
    assert calls == [True, False, False], "a failed OFF must be retried"


def test_an_unreachable_plug_of_unknown_state_backs_off(monkeypatch):
    """At startup the state is unknown; an unreachable plug used to be retried (a 4 s blocking
    call) on every control tick forever."""
    d, calls, clock = _driver(monkeypatch, fail_off=True)
    for _ in range(10):
        d.set_therapy(False)
    assert calls == [False]
    clock.advance_min(1)
    d.set_therapy(False)                 # after the first 30 s backoff: retried
    clock.advance_min(0.5)
    d.set_therapy(False)                 # doubled to 60 s: not yet
    assert calls == [False, False]


def test_a_failed_on_does_not_start_the_on_timer(monkeypatch):
    """If the ON never landed nothing is energised, so the driver must not think it is on."""
    d, calls, _ = _driver(monkeypatch, fail_on=True)
    d.set_therapy(True)
    assert d._on is False and d._on_since is None


@pytest.mark.parametrize("bad", [0.0, -5, float("nan"), float("inf"), 1e9, None, "x"])
def test_the_on_time_cap_cannot_be_disabled_or_defeated(monkeypatch, bad):
    """0 / negative / NaN / Infinity / huge / garbage all mean the 45-min default cap: a
    therapy lamp must never stay on for as long as should_wake happens to stay true."""
    d, calls, clock = _driver(monkeypatch, max_on_min=bad)
    assert d.max_on_min == smart_plug.DEFAULT_MAX_ON_MIN
    d.set_therapy(True)
    clock.advance_min(600)
    d.set_therapy(True)
    assert calls == [True, False]


def test_the_driver_never_raises_into_the_control_loop(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("plug exploded")
    monkeypatch.setattr(smart_plug, "switch", boom)
    d = smart_plug.SmartPlugTherapyDriver("tuya", {})
    d.set_therapy(True)          # must not raise
    d.off()


# ------------------------------------------------------------------ backends
def test_an_unknown_backend_is_a_clean_no_op():
    assert smart_plug.switch("nonsense", {}, True) is False
    assert smart_plug.switch("", {}, True) is False


def test_tuya_without_credentials_does_not_attempt_anything():
    assert smart_plug._tuya_switch({}, True) is False
    assert smart_plug._tuya_switch({"device_id": "x"}, True) is False


def test_http_backend_uses_the_right_url(monkeypatch):
    seen: list = []
    monkeypatch.setattr(smart_plug, "_http_switch", lambda u: seen.append(u) or True)
    smart_plug.switch("http", {"on_url": "http://x/on", "off_url": "http://x/off"}, True)
    smart_plug.switch("http", {"on_url": "http://x/on", "off_url": "http://x/off"}, False)
    assert seen == ["http://x/on", "http://x/off"]


def test_http_backend_with_no_url_configured_is_a_no_op():
    assert smart_plug._http_switch("") is False
    assert smart_plug._http_switch(None) is False


# ------------------------------------------------------------------ WiZ (Philips "Connected by WiZ")
def _fake_wiz(replies):
    """A UDP server on localhost answering like a WiZ plug; records what it was sent."""
    import json as _json
    import socket as _socket
    import threading as _threading
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(3.0)
    got = []

    def serve():
        try:
            while True:
                data, addr = sock.recvfrom(4096)
                msg = _json.loads(data)
                got.append(msg)
                reply = replies(msg)
                if reply is not None:
                    sock.sendto(_json.dumps(reply).encode(), addr)
        except Exception:
            pass

    _threading.Thread(target=serve, daemon=True).start()
    return sock, got


def test_wiz_plug_is_switched_over_the_lan(monkeypatch):
    import sleepctl.adapters.smart_plug as sp
    sock, got = _fake_wiz(lambda m: {"method": m["method"], "id": 1, "result": {"success": True}})
    monkeypatch.setattr(sp, "WIZ_PORT", sock.getsockname()[1])
    assert sp.switch("wiz", {"ip": "127.0.0.1"}, True)
    assert sp.switch("wiz", {"ip": "127.0.0.1"}, False)
    assert [(m["method"], m["params"]["state"]) for m in got] == [("setPilot", True),
                                                                   ("setPilot", False)]
    sock.close()


def test_wiz_plug_that_refuses_or_is_silent_is_a_failure(monkeypatch):
    import sleepctl.adapters.smart_plug as sp
    sock, _ = _fake_wiz(lambda m: {"method": m["method"], "id": 1, "error": {"code": -32600}})
    monkeypatch.setattr(sp, "WIZ_PORT", sock.getsockname()[1])
    assert not sp.switch("wiz", {"ip": "127.0.0.1"}, True)
    sock.close()
    silent, _ = _fake_wiz(lambda m: None)
    monkeypatch.setattr(sp, "WIZ_PORT", silent.getsockname()[1])
    assert sp._wiz_call("127.0.0.1", "setPilot", {"state": True}, tries=2, timeout_s=0.2) is None
    assert not sp.switch("wiz", {}, True)                    # no address: nothing to switch
    silent.close()


def test_wiz_discovery_lists_plugs_and_bulbs(monkeypatch):
    import sleepctl.adapters.smart_plug as sp
    sock, _ = _fake_wiz(lambda m: {"method": "getSystemConfig", "id": 1, "result": {
        "mac": "a8bb50aabbcc", "moduleName": "ESP25_SOCKET_01", "fwVersion": "1.31.0"}})
    monkeypatch.setattr(sp, "WIZ_PORT", sock.getsockname()[1])
    found = sp.wiz_discover(timeout_s=1.0, broadcast="127.0.0.1")
    assert found == [{"ip": "127.0.0.1", "mac": "a8bb50aabbcc", "module": "ESP25_SOCKET_01",
                      "is_plug": True}]
    sock.close()
