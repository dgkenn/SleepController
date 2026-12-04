"""Generic Wi-Fi smart plug -> wake-therapy lamp.

The wake orchestrator already drives a "therapy plug": a bright lamp that snaps ON at the wake
moment (see ``adapters/hue.py``'s ``HueDawnDriver.set_therapy``). That path assumes a **Hue** plug
on a Hue bridge, so it cannot drive an ordinary Wi-Fi plug. This module provides the same
``set_therapy(on)`` interface for one that isn't Hue, so both plug into the identical daemon call
site and the orchestrator's wake logic stays the single source of truth for WHEN to fire.

Three backends, because the label on a no-name plug does not reliably tell you its protocol:

  * ``wiz``   -- Philips WiZ plugs (e.g. 9290033641, "Connected by WiZ"). Local LAN control with
    WiZ's own UDP protocol on port 38899: no key, no library, no cloud. Found by broadcast
    (:func:`wiz_discover`) and re-found by its MAC if the router moves it.

  * ``tuya``  -- local LAN control via ``tinytuya``. Most generic plugs (SmartLife / Tuya app)
    speak this. Local, so it keeps working when the internet or the vendor cloud is down --
    which matters for something whose only job is to fire at 05:30.
  * ``http``  -- an on-URL and an off-URL. The universal escape hatch: Home Assistant, Tasmota,
    ESPHome, Shelly, or any plug fronted by something that can expose two URLs. Use this when
    the plug turns out not to be Tuya.

SAFETY -- this is deliberately not a general-purpose switch:

  * **Hard maximum on-time.** The driver turns the plug OFF once ``max_on_min`` has elapsed since
    it turned it on, no matter what the caller says. A therapy lamp is a high-output device
    (and if it is genuinely a UV source, an exposure hazard); a stuck ``should_wake``, a daemon
    that wedges, or a missed state change must not leave it energised all day.
  * **Fail-safe toward OFF.** Every failure path leaves the driver believing the plug may be on,
    so the next tick retries the OFF. Turning a lamp off is always safe; leaving it on is not.
  * **Never fires on its own.** It only reflects what the wake orchestrator asks for, so the
    lamp can never come on mid-sleep -- the one behaviour that would actively harm the thing
    this whole system exists to protect.

Best-effort throughout, in the same spirit as every other adapter here: a missing dependency, an
unreachable plug or a malformed config degrades to "the lamp did not fire", never to an exception
that could take the control loop down.
"""

from __future__ import annotations

import json
import math
import socket
import time
import urllib.request
from typing import List, Optional

#: Default ceiling on how long the lamp may stay energised in one go. Comfortably longer than the
#: orchestrator's post-wake bright-light dose (``post_wake_light_min``, 20 min) so it never cuts a
#: legitimate dose short, but far short of "all day" if something upstream gets stuck on.
DEFAULT_MAX_ON_MIN = 45.0

#: Network timeout. Short on purpose: this runs on the control tick, and a plug that is slow to
#: answer must not stall the loop that is steering the bed.
_TIMEOUT_S = 4.0


def _http_switch(url: str) -> bool:
    """Fire one on/off URL. True on any 2xx."""
    if not url:
        return False
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:  # noqa: S310
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except Exception:
        return False


#: WiZ devices listen for JSON commands over UDP on this port (local control on by default; the
#: WiZ app can turn it off under Settings -> Security -> "Allow local communication").
WIZ_PORT = 38899


def _wiz_call(ip: str, method: str, params: Optional[dict] = None,
              tries: int = 3, timeout_s: float = 1.3) -> Optional[dict]:
    """One request/reply to a WiZ device. UDP can drop a packet, so it is retried."""
    msg = json.dumps({"id": 1, "method": method, "params": params or {}}).encode()
    for _ in range(max(1, tries)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(timeout_s)
                sock.sendto(msg, (ip, WIZ_PORT))
                data, _addr = sock.recvfrom(4096)
            reply = json.loads(data.decode(errors="replace"))
            if isinstance(reply, dict):
                return reply
        except Exception:
            continue
    return None


def _wiz_switch(cfg: dict, on: bool) -> bool:
    """Switch a WiZ plug over the LAN. True only when the plug answered ``success``."""
    ip = (cfg or {}).get("ip")
    if not ip:
        return False
    reply = _wiz_call(str(ip), "setPilot", {"state": bool(on)})
    return bool(reply and (reply.get("result") or {}).get("success"))


def wiz_discover(timeout_s: float = 3.0, broadcast: str = "255.255.255.255") -> List[dict]:
    """Ask every WiZ device on the LAN to identify itself. Returns ``[{ip, mac, module,
    is_plug}]``; plugs report a module name containing ``SOCKET``. Never raises."""
    found: dict = {}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.5)
            msg = json.dumps({"method": "getSystemConfig", "params": {}}).encode()
            end = time.monotonic() + timeout_s
            next_send = 0.0
            while time.monotonic() < end:
                if time.monotonic() >= next_send:
                    sock.sendto(msg, (broadcast, WIZ_PORT))
                    next_send = time.monotonic() + 1.0
                try:
                    data, (ip, _port) = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                try:
                    res = (json.loads(data.decode(errors="replace")) or {}).get("result") or {}
                except Exception:
                    continue
                if not isinstance(res, dict) or not res.get("mac"):
                    continue
                module = str(res.get("moduleName") or "")
                found[ip] = {"ip": ip, "mac": str(res["mac"]), "module": module,
                             "is_plug": "SOCKET" in module.upper()}
    except Exception:
        pass
    return list(found.values())


def _tuya_switch(cfg: dict, on: bool) -> bool:
    """Switch a Tuya plug over the LAN via tinytuya. False if unavailable or it refuses."""
    device_id = (cfg or {}).get("device_id")
    ip = (cfg or {}).get("ip")
    local_key = (cfg or {}).get("local_key")
    if not (device_id and ip and local_key):
        return False
    try:
        import tinytuya  # lazy: only needed when this backend is actually configured
    except Exception:
        return False
    try:
        d = tinytuya.OutletDevice(device_id, ip, local_key)
        d.set_version(float((cfg or {}).get("version") or 3.3))
        d.set_socketTimeout(_TIMEOUT_S)
        switch_dp = int((cfg or {}).get("switch_dp") or 1)
        res = d.set_status(bool(on), switch_dp)
        # tinytuya returns a dict; an "Error" key means the device refused or did not answer.
        return not (isinstance(res, dict) and res.get("Error"))
    except Exception:
        return False


def switch(backend: str, cfg: dict, on: bool) -> bool:
    """Turn the configured plug on/off. Returns True only if the plug confirmed the command."""
    backend = (backend or "").strip().lower()
    if backend == "tuya":
        return _tuya_switch(cfg or {}, on)
    if backend == "wiz":
        return _wiz_switch(cfg or {}, on)
    if backend == "http":
        c = cfg or {}
        return _http_switch(c.get("on_url") if on else c.get("off_url"))
    return False


def _safe_max_on_min(value) -> float:
    """The on-time cap the driver enforces: at most DEFAULT_MAX_ON_MIN. Zero, negative, NaN,
    Infinity or garbage mean DEFAULT_MAX_ON_MIN -- the cap is never disabled (a stored -5 or NaN
    used to leave the lamp on for as long as should_wake stayed true)."""
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_MAX_ON_MIN
    if not math.isfinite(f) or f <= 0:
        return DEFAULT_MAX_ON_MIN
    return min(f, DEFAULT_MAX_ON_MIN)


class SmartPlugTherapyDriver:
    """Same ``set_therapy(on)`` contract as ``HueDawnDriver``, for a non-Hue Wi-Fi plug.

    Only acts on a CHANGE of state, so a plug that is already on is not re-commanded every tick
    -- except for the safety paths below, which deliberately retry.
    """

    def __init__(self, backend: str, cfg: dict, max_on_min: float = DEFAULT_MAX_ON_MIN,
                 clock=time.monotonic) -> None:
        self.backend = backend
        self.cfg = cfg or {}
        self.max_on_min = _safe_max_on_min(max_on_min)
        self._clock = clock
        self._on: Optional[bool] = None      # None = unknown (startup): first command always sent
        self._on_since: Optional[float] = None

    # -- internals ---------------------------------------------------------------------------
    def _command(self, on: bool) -> bool:
        ok = switch(self.backend, self.cfg, on)
        if ok:
            self._on = on
            self._on_since = self._clock() if on else None
            # Whether WE energised the lamp (as opposed to "possibly on", the fail-safe belief
            # after an OFF that did not land).
            self._energised_by_us = bool(on)
        elif on:
            # Failed to turn ON: nothing is energised, so record OFF and let the caller retry.
            self._on = False
            self._on_since = None
        else:
            # Failed to turn OFF -- the dangerous direction. Leave the state as "possibly on" so
            # the next tick tries again rather than concluding the job is done. But back off:
            # every attempt blocks the control tick for the full network timeout, and a plug
            # that is simply unreachable (never known to be on) was retried on every tick
            # forever. A lamp WE switched on is retried within 30 s; an unknown one backs off
            # to 10 minutes.
            known_on = bool(getattr(self, "_energised_by_us", False))
            prev = getattr(self, "_off_backoff_s", 0.0) or 0.0
            self._off_backoff_s = 30.0 if known_on else min(600.0, max(30.0, prev * 2))
            self._off_retry_at = self._clock() + self._off_backoff_s
            self._on = True
        if ok:
            self._off_backoff_s = 0.0
            self._off_retry_at = None
        return ok

    # -- public ------------------------------------------------------------------------------
    def set_therapy(self, on: bool) -> None:
        """Reflect the orchestrator's wake decision onto the plug, with the on-time cap applied."""
        try:
            on = bool(on)
            if on and self.max_on_min > 0 and self._on and self._on_since is not None:
                elapsed_min = (self._clock() - self._on_since) / 60.0
                if elapsed_min >= self.max_on_min:
                    # Cap reached. Force OFF and STAY off for the rest of this wake -- do not let
                    # the next tick's still-true should_wake immediately re-energise it.
                    self._command(False)
                    self._on_since = None
                    self._capped = True
                    return
            if on and getattr(self, "_capped", False):
                return                      # cap latched; cleared when the caller asks for OFF
            if not on:
                self._capped = False
                retry_at = getattr(self, "_off_retry_at", None)
                if retry_at is not None and self._clock() < retry_at:
                    return                  # a failed OFF is being backed off
            if on == self._on:
                return
            self._command(on)
        except Exception:
            pass                            # never raise into the control loop

    def off(self) -> None:
        """Explicit fail-safe used on shutdown/session end."""
        self.set_therapy(False)
