"""Auto is never warmer than your limit (sleepctl/controller/warm_limit.py).

Every level the daemon sends goes through ``_set_level``, and every Pod phase level it parks
through ``_park_capped``: both are clamped here, so no Auto path can warm past the limit. The
controller's decision and the bedtime wait are limited too, so what is logged and shown is what
the bed is asked for.

What you set by hand is not limited: Manual, an app temperature for its whole window, and a
change made on the Pod or in the Eight Sleep app while it is being honoured. While one of those
is in force the ceiling is the higher of your level and the limit. When it ends, the next tick
brings the bed back (``_enforce_auto_limit``).
"""
from __future__ import annotations

import time
from dataclasses import replace
from datetime import timedelta
from typing import Optional

from sleepctl.controller import warm_limit


class AutoLimitMixin:
    #: Seconds the stored setting is cached: a change takes effect well within a minute.
    AUTO_LIMIT_READ_S = 20.0

    def _auto_max_f(self) -> float:
        """The limit in force now: the night's, or toward morning the higher one."""
        cached = self.__dict__.get("_auto_max_cache")
        mono = time.monotonic()
        if cached is None or not 0.0 <= mono - cached[1] < self.AUTO_LIMIT_READ_S:
            cached = self.__dict__["_auto_max_cache"] = (
                warm_limit.read(self.repo.conn), mono, warm_limit.read_morning(self.repo.conn))
        # (still the morning's while you lie in after the night was ended)
        now = self._clock_now()
        if warm_limit.is_morning(now) and (self._session_running() or self._up_is_pending()):
            return warm_limit.rising(cached[0], cached[2], now)
        return cached[0]

    def _auto_cap_level(self) -> Optional[int]:
        """The warmest level that may be sent now, or None when there is no limit (switched off,
        or Manual). A temperature of yours in force raises it to that temperature."""
        max_f = self._auto_max_f()
        if not max_f or self.mode == "manual":
            return None
        cap = warm_limit.cap_level(max_f)
        hand = []
        if self._app_hold_active():
            hand.append(int(self._app_hold["level"]))
        uo = getattr(self, "_user_override", None)
        if uo and not uo.get("side_off") and self._user_override_active(self._clock_now()):
            hand.append(int(uo["level"]))
        return max([cap] + hand)

    def _limit_level(self, level: int) -> int:
        cap = self._auto_cap_level()
        return int(level) if cap is None else min(int(level), cap)

    def _note_auto_limited(self, wanted_f: float) -> None:
        """Auto wanted warmer than the limit: remember it for /status, say it once a night."""
        self._auto_limiting = True
        max_f = self._auto_max_f()
        night = (self._clock_now() - timedelta(hours=12)).date().isoformat()
        floor = getattr(self.cycle.controller, "session_floor_f", None)
        if floor is not None and floor > max_f and self.__dict__.get("_auto_floor_said") != night:
            self._auto_floor_said = night
            self._log(f"you set the bed warmer earlier tonight ({floor:.1f}F or more wanted), "
                      f"but Auto is never warmer than your {max_f:g}F limit; change the "
                      f"temperature yourself to go above it")
        if self.__dict__.get("_auto_limit_said") != night:
            self._auto_limit_said = night
            text = (f"Auto wanted {wanted_f:.1f}F; held at your {max_f:g}F limit "
                    f"(Auto is never warmer than this)")
            self._log(text)
            self._emit_event("thermal", "info", "auto_limit_held", text,
                             {"wanted_f": round(float(wanted_f), 1), "max_f": max_f})

    def _limit_decision(self, decision):
        """The controller's decision, no warmer than the limit (Auto only)."""
        max_f = self._auto_max_f()
        if decision is None or not max_f or self.mode != "auto":
            return decision
        cap = warm_limit.cap_level(max_f)
        if decision.target_level <= cap and decision.target_temp_f <= max_f:
            return decision
        driving = self._session_running() or bool(getattr(self.cfg.tunables,
                                                          "idle_pod_writes", False))
        if driving and decision.target_level > cap and not (self._app_hold_active()
                                                or self._user_override_active(self._clock_now())):
            self._note_auto_limited(decision.target_temp_f)
        payload = dict(decision.log_payload or {})
        payload["auto_limit"] = {"wanted_f": round(float(decision.target_temp_f), 2),
                                 "max_f": max_f}
        return replace(decision, target_temp_f=min(float(decision.target_temp_f), max_f),
                       target_level=min(int(decision.target_level), cap), log_payload=payload,
                       reason=f"{decision.reason}; held at {max_f:g}F (your limit for Auto)")

    async def _park_capped(self, level: int) -> dict:
        """``park_phase_levels`` with the limit applied. The Pod applies these on its own at
        each phase change, so none may be left even slightly above it."""
        level = self._limit_level(level)
        res = await self.client.park_phase_levels(level)
        cap = self._auto_cap_level()
        if (cap is not None and not res.get("changed")
                and any(isinstance(v, (int, float)) and v > cap
                        for v in (res.get("before") or {}).values())):
            res = await self.client.park_phase_levels(level, tolerance=0)
        return res

    async def _enforce_auto_limit(self) -> None:
        """Brings down what is already on the bed: after a temperature of yours ends, or when
        the limit is lowered during the night."""
        try:
            if (self.dry_run or not self.power_on or self.paused or self.away
                    or (getattr(self, "comfort", None) is not None and not self.comfort.done)):
                return
            cap = self._auto_cap_level()
            if cap is None:
                return
            if any(v > cap for v in getattr(self, "_eight_phase_levels", None) or []):
                await self._park_phase_levels("your limit for Auto")
            cmd = getattr(self, "_last_commanded_level", None)
            if cmd is None or int(cmd) <= cap or self._side_is_off(self._safe_device_status()):
                return
            await self._set_level(cap)
            self._log(f"the bed was at level {cmd}; back to {cap}, your "
                      f"{self._auto_max_f():g}F limit for Auto")
        except Exception as exc:
            self._skip("limit for Auto", exc, note="retrying next tick")

    def _auto_limit_status(self) -> dict:
        max_f = self._auto_max_f()
        return {"max_f": max_f, "on": bool(max_f),
                "limiting": bool(max_f and self.mode == "auto" and self.power_on
                                 and not self.paused and not self.away
                                 and self.__dict__.get("_auto_limiting"))}
