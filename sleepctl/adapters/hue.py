"""Philips Hue dawn-light adapter — sunrise simulation as the silent alarm's strongest cue.

Light is the most potent circadian / alerting signal, and it stays SILENT — perfect for a
"wake without noise" alarm. The wake orchestrator already emits a ``light_level`` (0..1) ramp
through the dawn window; this drives the user's Hue bulbs to match: a warm, dim amber at the
start that brightens and cools toward wake, then off once they're up.

Uses the **local** Hue Bridge REST API over the LAN (stdlib urllib only — no cloud account, no
deps, no paid services). Pairing is the standard press-the-link-button flow. Everything is
best-effort: if the bridge is unreachable the alarm's thermal + vibration channels are unaffected.
"""

from __future__ import annotations

import time
import json
import urllib.request
from typing import Optional

_DISCOVERY = "https://discovery.meethue.com"
_APP_NAME = "sleepctl#dawn"


def _req(method: str, url: str, body: Optional[dict] = None, timeout: float = 4.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def discover_bridges(timeout: float = 4.0) -> list:
    """LAN bridge IPs via Hue's discovery service (returns [{'id','internalipaddress'}, ...])."""
    try:
        return _req("GET", _DISCOVERY, timeout=timeout) or []
    except Exception:
        return []


def create_token(bridge_ip: str) -> str:
    """Create an API token after the user presses the bridge's link button. Raises a friendly
    error if the button hasn't been pressed yet."""
    res = _req("POST", f"http://{bridge_ip}/api", {"devicetype": _APP_NAME})
    if isinstance(res, list) and res:
        if "success" in res[0]:
            return res[0]["success"]["username"]
        if "error" in res[0] and res[0]["error"].get("type") == 101:
            raise RuntimeError("press the link button on the Hue bridge, then try again "
                               "(within 30 seconds)")
    raise RuntimeError(f"unexpected Hue pairing response: {res}")


def list_targets(bridge_ip: str, token: str) -> dict:
    """{'lights': {id: name}, 'groups': {id: name}} — what the dawn can target (a room/group is
    usually the right choice)."""
    out = {"lights": {}, "groups": {}}
    try:
        for i, l in (_req("GET", f"http://{bridge_ip}/api/{token}/lights") or {}).items():
            out["lights"][i] = l.get("name", f"light {i}")
        for i, g in (_req("GET", f"http://{bridge_ip}/api/{token}/groups") or {}).items():
            out["groups"][i] = g.get("name", f"group {i}")
    except Exception:
        pass
    return out


def room_temperatures(bridge_ip: str, token: str, timeout: float = 3.0) -> list:
    """Every temperature sensor on the bridge (each Hue motion sensor has one), newest first:
    ``[{"id", "name", "f", "updated"}]``. The Hue v1 API reports hundredths of a degree C and
    the time of the reading (UTC, no zone). Never raises; [] when none or unreachable."""
    from datetime import datetime, timezone
    out = []
    try:
        sensors = _req("GET", f"http://{bridge_ip}/api/{token}/sensors", timeout=timeout) or {}
    except Exception:
        return []
    if not isinstance(sensors, dict):
        return []
    for sid, s in sensors.items():
        try:
            if not isinstance(s, dict) or s.get("type") != "ZLLTemperature":
                continue
            if (s.get("config") or {}).get("reachable") is False:
                continue
            st = s.get("state") or {}
            c = st.get("temperature")
            if c is None:
                continue
            f = float(c) / 100.0 * 9.0 / 5.0 + 32.0
            if not 40.0 <= f <= 100.0:
                continue
            upd = st.get("lastupdated")
            when = None
            if upd and upd != "none":
                when = datetime.fromisoformat(str(upd)).replace(tzinfo=timezone.utc)
            out.append({"id": str(sid), "name": s.get("name") or f"sensor {sid}",
                        "f": round(f, 1), "updated": when})
        except Exception:
            continue
    out.sort(key=lambda r: r["updated"] or datetime.min.replace(tzinfo=timezone.utc),
             reverse=True)
    return out


def sunrise_state(level: float, transition_s: float = 8.0) -> dict:
    """Map a 0..1 dawn level to a Hue light state: warm+dim amber -> brighter+cooler toward wake.
    level <= 0 turns the light off (used once you're confirmed up)."""
    level = max(0.0, min(1.0, level))
    if level <= 0.0:
        return {"on": False, "transitiontime": int(transition_s * 10)}
    bri = max(1, round(level * 254))                 # 1..254 brightness ramp
    ct = round(454 - level * (454 - 250))            # mirek: 454 (~2200K warm) -> 250 (~4000K)
    return {"on": True, "bri": bri, "ct": ct, "transitiontime": int(transition_s * 10)}


def _as_list(targets) -> list:
    if targets is None:
        return []
    return list(targets) if isinstance(targets, (list, tuple)) else [targets]


def apply(bridge_ip: str, token: str, targets, level: float,
          kind: str = "group", transition_s: float = 8.0) -> bool:
    """Push a sunrise level to one or more lights, or a room/group (one call lights everything in
    it). ``targets`` is a single id or a list. Returns True if any push succeeded (best-effort)."""
    state = sunrise_state(level, transition_s)
    # Hue's transitiontime is in tenths of a second, at most 65535 (~109 min).
    state["transitiontime"] = max(0, min(65535, int(state.get("transitiontime", 0))))
    ok = False
    for tid in _as_list(targets):
        path = (f"http://{bridge_ip}/api/{token}/groups/{tid}/action" if kind == "group"
                else f"http://{bridge_ip}/api/{token}/lights/{tid}/state")
        try:
            _req("PUT", path, state)
            ok = True
        except Exception:
            continue
    return ok


def set_power(bridge_ip: str, token: str, ids, on: bool) -> bool:
    """Turn one or more lights/PLUGS on or off (just ``{"on": ...}`` — a smart plug can't dim, so
    a bright therapy lamp plugged into it is purely binary). Returns True if any succeeded."""
    ok = False
    for tid in _as_list(ids):
        try:
            _req("PUT", f"http://{bridge_ip}/api/{token}/lights/{tid}/state", {"on": bool(on)})
            ok = True
        except Exception:
            continue
    return ok


#: Evening wind-down: warm (~2200 K) and about 30 % brightness.
WIND_DOWN_STATE = {"bri": 76, "ct": 454}
#: Night path light: the dimmest warm light.
PATH_BRI = 1
PATH_CT = 454
#: A light still at or below this brightness is still the path light (not taken over by hand).
PATH_OWN_MAX_BRI = 3


def _put_state(bridge_ip: str, token: str, targets, kind: str, state: dict) -> bool:
    ok = False
    for tid in _as_list(targets):
        path = (f"http://{bridge_ip}/api/{token}/groups/{tid}/action" if kind == "group"
                else f"http://{bridge_ip}/api/{token}/lights/{tid}/state")
        try:
            _req("PUT", path, state)
            ok = True
        except Exception:
            continue
    return ok


def _light_state(bridge_ip: str, token: str, lid) -> Optional[dict]:
    try:
        return (_req("GET", f"http://{bridge_ip}/api/{token}/lights/{lid}") or {}).get("state")
    except Exception:
        return None


def any_on(bridge_ip: str, token: str, targets, kind: str = "group") -> Optional[bool]:
    """Is any of the targets on? None when the bridge cannot be read."""
    seen = False
    for tid in _as_list(targets):
        try:
            if kind == "group":
                st = (_req("GET", f"http://{bridge_ip}/api/{token}/groups/{tid}") or {}).get(
                    "state") or {}
                on = bool(st.get("any_on"))
            else:
                st = (_req("GET", f"http://{bridge_ip}/api/{token}/lights/{tid}") or {}).get(
                    "state") or {}
                on = bool(st.get("on"))
        except Exception:
            continue
        seen = True
        if on:
            return True
    return False if seen else None


def path_lights(bridge_ip: str, token: str, targets, kind: str, exclude=()) -> list:
    """The individual DIMMABLE bulbs behind the targets (a room's members), never the therapy
    lamp or any plug: an on/off plug ignores brightness and would come on full in the night."""
    ids: list = []
    for tid in _as_list(targets):
        if kind == "group":
            try:
                ids += [str(x) for x in ((_req("GET", f"http://{bridge_ip}/api/{token}/groups/"
                                                      f"{tid}") or {}).get("lights") or [])]
            except Exception:
                continue
        else:
            ids.append(str(tid))
    skip = {str(x) for x in _as_list(exclude)}
    out = []
    for lid in dict.fromkeys(ids):
        if lid in skip:
            continue
        st = _light_state(bridge_ip, token, lid)
        if st is not None and "bri" in st:
            out.append(lid)
    return out


class HueDawnDriver:
    """Throttled, best-effort driver the daemon calls each tick. Drives TWO roles:
      • the sunrise bulbs (room/group or individual) via a 0..1 ramp (``set_level``)
      • an optional therapy PLUG (a 10k-lux lamp) that snaps ON at the wake moment (``set_therapy``)
    Only pushes on a meaningful change so the bridge isn't spammed."""

    def __init__(self, bridge_ip: str, token: str, targets, kind: str = "group",
                 therapy_ids=None, min_delta: float = 0.05) -> None:
        self.bridge_ip = bridge_ip
        self.token = token
        self.targets = _as_list(targets)
        self.kind = kind
        self.therapy_ids = _as_list(therapy_ids)
        self.min_delta = min_delta
        self._last: Optional[float] = None
        self._therapy_on: Optional[bool] = None

    def set_level(self, level: float) -> None:
        if not self.targets:
            return
        if level <= 0.0 and not self._last:
            # Off only undoes a sunrise THIS driver raised: a restart (``_last`` None) or a
            # released wake must not switch off room lights someone turned on.
            self._last = 0.0 if self._last is not None else None
            return
        if self._last is not None and abs(level - self._last) < self.min_delta and not (
                level == 0.0 and self._last != 0.0):
            return
        if apply(self.bridge_ip, self.token, self.targets, level, self.kind):
            self._last = level

    #: The dimmest the bulbs go (Hue bri 1 of 254), warm.
    SUNRISE_START = 1.0 / 254.0

    def sunrise(self, duration_s: float = 600.0) -> bool:
        """The wake sunrise: snap to the dimmest warm light, then let the BRIDGE fade to full,
        cool-white daylight over ``duration_s``. The bridge runs the transition itself, so it
        is smooth and needs no ticking. Blocks ~0.5 s (two requests); call it off the loop."""
        if not self.targets:
            return False
        ok = apply(self.bridge_ip, self.token, self.targets, self.SUNRISE_START, self.kind,
                   transition_s=0.0)
        time.sleep(0.5)
        ok = apply(self.bridge_ip, self.token, self.targets, 1.0, self.kind,
                   transition_s=float(duration_s)) or ok
        if ok:
            self._last = 1.0
        return ok

    def release(self) -> None:
        """Stop owning the room lights (after the wake turned them on): later level-0 calls no
        longer switch them off."""
        self._last = None

    def wind_down(self, duration_s: float = 900.0) -> bool:
        """Dim and warm the room lights over ``duration_s``. Sends no ``on``: lights that are
        off stay off (the bridge refuses brightness for an off light)."""
        if not self.targets:
            return False
        st = dict(WIND_DOWN_STATE, transitiontime=max(0, min(65535, int(duration_s * 10))))
        return _put_state(self.bridge_ip, self.token, self.targets, self.kind, st)

    def lights_out(self, duration_s: float = 60.0) -> bool:
        """Bedtime: fade the room's lights off over ``duration_s`` (the bridge runs the fade).
        Only on the "Going to sleep" action -- an explicit request -- never on a schedule.
        The therapy lamp is left to its own off path."""
        if not self.targets:
            return False
        st = {"on": False, "transitiontime": max(0, min(65535, int(duration_s * 10)))}
        return _put_state(self.bridge_ip, self.token, self.targets, self.kind, st)

    def path_on(self) -> list:
        """Light the path: the dimmest warm light on the room's dimmable bulbs (never the
        therapy lamp), only when every one of them is off -- a light you put on is yours.
        Returns the bulbs it lit (as attempted: a reply lost after the bridge acted still
        counts, the off path checks each bulb before touching it)."""
        lights = path_lights(self.bridge_ip, self.token, self.targets, self.kind,
                             exclude=self.therapy_ids)
        if not lights:
            return []
        states = [_light_state(self.bridge_ip, self.token, lid) for lid in lights]
        if any(st is None or st.get("on") for st in states):
            return []
        lit = []
        for lid, st in zip(lights, states):
            body = {"on": True, "bri": PATH_BRI, "transitiontime": 10}
            if "ct" in st:
                body["ct"] = PATH_CT
            try:
                _req("PUT", f"http://{self.bridge_ip}/api/{self.token}/lights/{lid}/state", body)
            except Exception:
                pass
            lit.append(lid)
        return lit

    def path_off(self, lights) -> int:
        """Switch off the bulbs the path light lit, each only if it is still at the path
        light's brightness (a bulb you brightened since is yours)."""
        n = 0
        for lid in _as_list(lights):
            st = _light_state(self.bridge_ip, self.token, lid)
            if not st or not st.get("on") or int(st.get("bri") or 0) > PATH_OWN_MAX_BRI:
                continue
            try:
                _req("PUT", f"http://{self.bridge_ip}/api/{self.token}/lights/{lid}/state",
                     {"on": False, "transitiontime": 30})
                n += 1
            except Exception:
                continue
        return n

    def set_therapy(self, on: bool, force: bool = False) -> None:
        """Turn the bright therapy lamp on/off (only on a state change).

        Never switches off a lamp this driver did not turn on: after any restart the state is
        unknown (None), and "off" used to go out on the first tick -- switching off a lamp the
        user had turned on themselves. ``force``: an explicit "Light off" from the user, which
        is sent whatever the driver knows."""
        if not self.therapy_ids:
            return
        on = bool(on)
        if not on and not force and self._therapy_on is not True:
            return
        if on == self._therapy_on and not force:
            return
        if set_power(self.bridge_ip, self.token, self.therapy_ids, on):
            self._therapy_on = on

    def adopt_therapy_on(self) -> None:
        """The lamp was turned on by us before a restart (the daemon keeps a record), so this
        driver owns switching it off again."""
        if self._therapy_on is None:
            self._therapy_on = True
