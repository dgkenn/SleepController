"""Pod 3/4/5 run locally with free-sleep: the controller talks to the Pod on the home network.

free-sleep (github.com/throwaway31265/free-sleep, MIT) replaces Eight Sleep's cloud on a jailbroken
Pod 3 or later with a small server on the Pod itself (``http://<pod>:3000``). This client gives the
daemon the same interface as :class:`~sleepctl.adapters.eightsleep_direct.EightSleepDirectClient`
(``connect``/``update``/``read_frame``/``set_heating_level``/``set_wake_alarm``/...), so the
controller, pod guard, wake logic and learners run unchanged on either backend.

What it reads, all on the LAN, none of it session-gated or minutes late:

* ``GET /api/deviceStatus`` every tick: per side the water's current level, the target, on/off,
  seconds remaining, whether the alarm is vibrating, tap-gesture counters; water level, priming.
* ``GET /api/metrics/presence``: free-sleep's own in-bed flag per side (capacitance + piezo).
* ``GET /api/metrics/vitals``: heart rate, HRV and breathing rate from the cover's piezo sensors,
  one row a minute (heart rate validated by free-sleep against Apple Watches; HRV and breathing
  not yet).
* Optionally the RAW sensor stream, forwarded by ``scripts/pod_raw_forwarder.py`` and processed by
  ``sleepctl.adapters.pod_raw``: second-by-second movement, the bed SURFACE temperature (the
  closed-loop feedback signal the cloud only gives during a session), water and ambient
  temperatures. Supplied through ``raw_reader`` (a callable returning the latest processed state).

Writes: the exact device level (``/api/execute TEMP_LEVEL_<SIDE>``, so our calibration table is
used, not free-sleep's rounded linear °F), the side's on-time (``<SIDE>_TEMP_DURATION``), priming,
away mode, and the vibration alarm (``POST /api/alarm``: intensity 1-100, pattern, duration).
free-sleep's alarm fires when posted, so the wake alarm is held here and fired at its time by
:meth:`update`. A ``vibration_power`` of 0 never buzzes (thermal-only wake).
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from sleepctl.models import NightSummary, SensorFrame, SleepStage

_LOGGER = logging.getLogger(__name__)

#: Vitals older than this are not used live (free-sleep writes one row a minute).
VITALS_FRESH_S = 180.0
VITALS_EVERY_S = 30.0
#: The alarm fires within this long after its time (a missed tick still wakes you).
ALARM_GRACE_S = 600.0


def fs_level_to_f(level: float) -> int:
    """free-sleep's own level -> °F (its ``calculateTempInF``: linear, rounded, 0 -> 83)."""
    lvl = float(level)
    if lvl == 0:
        return 83
    return int(round(82.5 + lvl / 100.0 * 27.5)) if lvl > 0 else \
        int(round(82.5 - (-lvl / 100.0) * 27.5))


def fs_f_to_level(temp_f: float) -> int:
    """Inverse of free-sleep's linear scale (55 F = -100, 82.5 F = 0, 110 F = +100)."""
    return max(-100, min(100, int(round((float(temp_f) - 82.5) / 27.5 * 100.0))))


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return datetime.fromtimestamp(float(value), timezone.utc)
    try:
        v = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


class FreeSleepClient:
    """Async client for a free-sleep Pod on the LAN, interface-compatible with the cloud client."""

    def __init__(self, base_url: str, side: str = "right", timezone_name: str = "UTC", *,
                 raw_reader: Optional[Callable[[], Optional[dict]]] = None,
                 timeout_s: float = 5.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.side = side if side in ("left", "right") else "right"
        self.timezone = timezone_name
        self.raw_reader = raw_reader
        self.timeout_s = timeout_s
        self._session = None
        self._status: dict = {}
        self._status_ts: Optional[datetime] = None
        self._presence: Optional[bool] = None
        self._vitals: dict = {}
        self._vitals_checked: Optional[datetime] = None
        self._our_level: Optional[int] = None
        self._alarm: Optional[dict] = None
        self._alarm_fired_for: Optional[str] = None
        self._taps_seen: Optional[dict] = None
        self.gesture_events: list = []          # ("doubleTap"|"tripleTap"|"quadTap", at)
        self.sensor_inventory: dict = {"backend": "free-sleep", "checked": None,
                                       "trends_keys": [], "stages": False, "presence": False,
                                       "trends_error": None, "reading_side": self.side}
        self.pod_hypnogram: list = []

    # ------------------------------------------------------------------ transport
    async def _http(self, method: str, path: str, body: Optional[dict] = None,
                    params: Optional[dict] = None):           # pragma: no cover - live network
        if self._session is None:
            import aiohttp
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout_s))
        async with self._session.request(method, self.base_url + path, json=body,
                                         params=params) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"free-sleep {method} {path}: HTTP {resp.status}")
            ctype = resp.headers.get("Content-Type", "")
            return await (resp.json() if "json" in ctype else resp.text())

    async def _get(self, path: str, params: Optional[dict] = None):
        return await self._http("GET", path, params=params)

    async def _post(self, path: str, body: dict):
        return await self._http("POST", path, body=body)

    async def _execute(self, command: str, arg: str = "empty"):
        return await self._post("/api/execute", {"command": command, "arg": str(arg)})

    # ------------------------------------------------------------------ lifecycle
    async def connect(self) -> None:
        await self.update_device()
        if not self._status:
            raise RuntimeError(f"free-sleep at {self.base_url} did not answer /api/deviceStatus")

    async def close(self) -> None:                             # pragma: no cover
        if self._session is not None:
            await self._session.close()
            self._session = None

    def now(self) -> datetime:
        return datetime.now()

    # ------------------------------------------------------------------ reads
    def _side_status(self) -> dict:
        return (self._status or {}).get(self.side) or {}

    async def update_device(self) -> None:
        try:
            st = await self._get("/api/deviceStatus")
        except Exception as exc:
            _LOGGER.warning("free-sleep deviceStatus failed, using stale data: %r", exc)
            return
        if isinstance(st, dict) and st.get(self.side):
            self._status = st
            self._status_ts = datetime.now()
            self._note_taps()

    def _note_taps(self) -> None:
        taps = self._side_status().get("taps") or {}
        if not isinstance(taps, dict):
            return
        prev = self._taps_seen
        self._taps_seen = dict(taps)
        if prev is None:
            return                                 # first look: counters, not events
        for g in ("doubleTap", "tripleTap", "quadTap"):
            a, b = _num(prev.get(g)), _num(taps.get(g))
            if a is not None and b is not None and b > a:
                self.gesture_events.append((g, datetime.now()))
        self.gesture_events = self.gesture_events[-20:]

    def take_gestures(self) -> list:
        out, self.gesture_events = self.gesture_events, []
        return out

    async def _update_presence(self) -> None:
        try:
            p = await self._get("/api/metrics/presence")
            side = (p or {}).get(self.side) or {}
            self._presence = bool(side.get("present")) if "present" in side else None
            self.sensor_inventory["presence"] = self._presence is not None
        except Exception as exc:
            _LOGGER.debug("free-sleep presence failed: %r", exc)

    async def _update_vitals(self, force: bool = False) -> None:
        now = datetime.now(timezone.utc)
        if (not force and self._vitals_checked is not None
                and (now - self._vitals_checked).total_seconds() < VITALS_EVERY_S):
            return
        self._vitals_checked = now
        try:
            rows = await self._get("/api/metrics/vitals", params={
                "side": self.side,
                "startTime": (now - timedelta(minutes=10)).isoformat(),
                "endTime": now.isoformat()})
        except Exception as exc:
            self.sensor_inventory["trends_error"] = str(exc)[:160]
            return
        rows = rows if isinstance(rows, list) else (rows or {}).get("vitals") or []
        latest = None
        for r in rows:
            ts = _parse_ts((r or {}).get("timestamp") or (r or {}).get("period_start"))
            if ts is not None and (latest is None or ts > latest[0]):
                latest = (ts, r)
        if latest:
            ts, r = latest
            self._vitals = {"ts": ts, "heart_rate": _num(r.get("heart_rate")),
                            "hrv": _num(r.get("hrv")),
                            "respiratory_rate": _num(r.get("breathing_rate"))}
        keys = [k for k in ("heart_rate", "hrv", "breathing_rate")
                if any(_num((r or {}).get(k)) for r in rows)]
        self.sensor_inventory.update(trends_keys=keys, trends_error=None,
                                     checked=now.isoformat())

    async def update(self, user: bool = True, device: bool = True) -> None:
        if device:
            await self.update_device()
        if user:
            await self._update_presence()
            await self._update_vitals()
        await self._maybe_fire_alarm()

    def _raw(self) -> dict:
        if self.raw_reader is None:
            return {}
        try:
            got = self.raw_reader() or {}
        except Exception:
            return {}
        return got if isinstance(got, dict) else {}

    def bed_movement_live(self) -> bool:
        raw = self._raw()
        return _num(raw.get("age_s")) is not None and raw["age_s"] <= 30.0 \
            and _num(raw.get("movement")) is not None

    def _target_level(self) -> Optional[int]:
        """The side's target as a level. free-sleep reports it only as rounded °F, so when that
        is exactly what our last write rounds to, report our exact level (no false 'someone
        changed it' from rounding); otherwise the reported °F on the linear scale."""
        s = self._side_status()
        if not s.get("isOn"):
            return 0
        tf = _num(s.get("targetTemperatureF"))
        if tf is None:
            return None
        if self._our_level is not None and fs_level_to_f(self._our_level) == int(round(tf)):
            return self._our_level
        return fs_f_to_level(tf)

    def read_frame(self) -> SensorFrame:
        now = datetime.now()
        s = self._side_status()
        v = self._vitals
        fresh = bool(v.get("ts")) and (datetime.now(timezone.utc) - v["ts"]).total_seconds() \
            <= VITALS_FRESH_S
        raw = self._raw()
        raw_fresh = (_num(raw.get("age_s")) is not None and raw["age_s"] <= 30.0)
        presence = self._presence
        if raw_fresh and raw.get("present") is not None:
            presence = bool(raw["present"])
        age = (now - self._status_ts).total_seconds() if self._status_ts else None
        return SensorFrame(
            timestamp=now,
            stage=SleepStage.UNKNOWN,
            heart_rate=v.get("heart_rate") if fresh else None,
            hrv=v.get("hrv") if fresh else None,
            respiratory_rate=v.get("respiratory_rate") if fresh else None,
            movement=_num(raw.get("movement")) if raw_fresh else None,
            presence=presence,
            bed_temp_f=_num(raw.get("bed_temp_f")) if raw_fresh else None,
            room_temp_f=_num(raw.get("ambient_f")) if raw_fresh else None,
            commanded_level=_num(s.get("currentTemperatureLevel")),
            device_level=_num(s.get("currentTemperatureLevel")),
            target_level=self._target_level(),
            data_age_seconds=age,
            hr_source="pod" if fresh and v.get("heart_rate") else None,
        )

    def device_status(self) -> dict:
        st = self._status or {}
        s = self._side_status()
        tgt = self._target_level()
        on = bool(s.get("isOn"))
        return {
            "online": bool(st) and self._status_ts is not None
            and (datetime.now() - self._status_ts).total_seconds() < 120,
            "has_water": str(st.get("waterLevel")).lower() == "true" if st else None,
            "priming": st.get("isPriming"),
            "needs_priming": None,
            "device_level": s.get("currentTemperatureLevel"),
            "device_target_level": tgt,
            "now_heating": on and tgt is not None and tgt > 0,
            "now_cooling": on and tgt is not None and tgt < 0,
            "side_on": on if s else None,
            # free-sleep's own schedules are switched off for this side (see docs); there is no
            # cloud schedule engine to fight, so report none.
            "external_schedule": {"activity": None, "target_level": None, "active": False},
            "sensor_connected": bool(st.get("coverVersion")),
            "firmware_version": st.get("hubVersion"),
            "free_sleep_version": (st.get("freeSleep") or {}).get("version"),
            "alarm_vibrating": s.get("isAlarmVibrating"),
            "alarm": dict(self._alarm) if self._alarm else None,
            "simulated": False,
        }

    def get_current_level(self) -> int:
        return int(_num(self._side_status().get("currentTemperatureLevel")) or 0)

    # ------------------------------------------------------------------ writes
    @staticmethod
    def _clamp(level: int) -> int:
        return max(-100, min(100, int(level)))

    def _cmd(self, what: str) -> str:
        return {"level": f"TEMP_LEVEL_{self.side.upper()}",
                "duration": f"{self.side.upper()}_TEMP_DURATION",
                "alarm": f"ALARM_{self.side.upper()}"}[what]

    async def set_heating_level(self, level: int, duration_s: int = 0) -> None:
        level = self._clamp(level)
        # on for the write's duration (at least 12 h when none is given, like the app's "on")
        await self._execute(self._cmd("duration"), str(int(duration_s) if duration_s else 43200))
        await self._execute(self._cmd("level"), str(level))
        self._our_level = level

    async def turn_on_side(self) -> None:
        await self._post("/api/deviceStatus", {self.side: {"isOn": True}})

    async def turn_off_side(self) -> None:
        await self._post("/api/deviceStatus", {self.side: {"isOn": False}})

    async def prime_pod(self) -> None:
        await self._execute("PRIME")

    async def is_away(self) -> Optional[bool]:
        try:
            st = await self._get("/api/settings")
            return bool(((st or {}).get(self.side) or {}).get("awayMode"))
        except Exception:
            return None

    async def set_away_mode(self, enabled: bool) -> None:
        await self._post("/api/settings", {self.side: {"awayMode": bool(enabled)}})

    async def set_autopilot(self, enabled: bool) -> None:
        return None                     # no Autopilot without the cloud

    async def set_schedule_enabled(self, enabled: bool) -> dict:
        # free-sleep's schedules live on the Pod; the setup turns them off for this side, so
        # nothing competes with the controller. Nothing to switch here.
        return {"ok": True, "note": "free-sleep: schedules are managed on the Pod"}

    async def probe_alarm_capability(self) -> dict:
        return {"writable": True, "vibration": True, "reason": "free-sleep local alarm"}

    async def set_wake_alarm(self, spec) -> None:
        """Hold the alarm and fire it at its time from :meth:`update` (free-sleep's
        ``POST /api/alarm`` vibrates immediately). ``vibration_power`` 0 = thermal-only."""
        t = spec.time
        if not isinstance(t, datetime):
            hh, mm = str(t)[:5].split(":")
            now = datetime.now()
            t = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            if t <= now - timedelta(seconds=ALARM_GRACE_S):
                t += timedelta(days=1)
        self._alarm = {"at": t.isoformat(),
                       "intensity": max(0, min(100, int(getattr(spec, "vibration_power", 0)))),
                       "pattern": "rise", "duration_s": 60}

    async def _maybe_fire_alarm(self) -> None:
        a = self._alarm
        if not a or a["intensity"] <= 0 or self._alarm_fired_for == a["at"]:
            return
        at = datetime.fromisoformat(a["at"])
        late = (datetime.now() - at).total_seconds()
        if 0 <= late <= ALARM_GRACE_S:
            self._alarm_fired_for = a["at"]
            try:
                await self._post("/api/alarm", {"side": self.side,
                                                "vibrationIntensity": a["intensity"],
                                                "vibrationPattern": a["pattern"],
                                                "duration": a["duration_s"], "force": True})
            except Exception as exc:
                _LOGGER.warning("free-sleep alarm failed: %r", exc)
                self._alarm_fired_for = None      # retry next tick

    #: The deadline alarm is held here and never moved by a ring, so it needs no put-back in
    #: time for the deadline (the daemon does not re-ring for a late put-back).
    moves_alarm_to_ring = False

    async def ring_now(self, vibration_power: int, lead_s: int = 45) -> dict:
        """The smart-wake buzz, now (the cloud client moves its alarm a minute ahead; here the
        Pod vibrates on request). The deadline alarm stays held as the backstop."""
        power = max(1, min(100, int(vibration_power)))
        await self._post("/api/alarm", {"side": self.side, "vibrationIntensity": power,
                                        "vibrationPattern": "rise", "duration": 120,
                                        "force": True})
        now = datetime.now()
        return {"fire": now.isoformat(timespec="seconds"), "fire_unix": now.timestamp(),
                "orig": dict(self._alarm or {})}

    async def stop_ringing(self) -> bool:
        """Stop the vibration now (snooze). free-sleep clears a running alarm with its
        ``ALARM_CLEAR`` command (not yet tried on a real Pod)."""
        await self._execute("ALARM_CLEAR")
        return True

    async def cancel_wake_alarm(self, deadline_unix: Optional[float] = None,
                                ours: bool = False) -> dict:
        """The armed wake was cleared (or the sleeper is up): drop the held alarm. It lives only
        in this process and fires from :meth:`update`, so a clear that left it here still
        vibrated the bed at the deadline."""
        had = self._alarm is not None
        self._alarm = None
        return {"cancelled": had}

    async def restore_alarm(self, skip_today: bool = True, orig: Optional[dict] = None,
                            deadline_unix: Optional[float] = None) -> dict:
        """After a smart-wake buzz: when the sleeper is up, today's deadline ring is skipped;
        still asleep, it stays armed as the backstop. (``deadline_unix`` is accepted for
        parity with the cloud client: the held alarm already carries its real moment.)"""
        a = self._alarm or (dict(orig) if orig and orig.get("at") else None)
        if a and not self._alarm:
            self._alarm = a
        skip = False
        if a and skip_today:
            try:
                ahead = datetime.fromisoformat(a["at"]) > datetime.now()
            except Exception:
                ahead = False
            if ahead:
                self._alarm_fired_for = a["at"]
                skip = True
        return {"time": (a or {}).get("at", "")[11:16] or None, "skip_next": skip}

    async def fetch_night_summary(self, date: str) -> NightSummary:    # pragma: no cover
        return NightSummary(date=date)

    def capabilities(self) -> dict:
        return {"backend": "free-sleep", "is_pod_with_cooling": True, "local": True,
                "live_vitals": "per minute", "raw_stream": self.raw_reader is not None,
                "vibration_alarm": True}


def from_env(side: str, timezone_name: str = "UTC", raw_reader=None) -> Optional[FreeSleepClient]:
    """A client when ``FREESLEEP_URL`` is set (e.g. ``http://192.168.1.50:3000``), else None."""
    url = (os.environ.get("FREESLEEP_URL") or "").strip()
    if not url:
        return None
    return FreeSleepClient(url, side=side, timezone_name=timezone_name, raw_reader=raw_reader)


__all__ = ["FreeSleepClient", "from_env", "fs_level_to_f", "fs_f_to_level"]
