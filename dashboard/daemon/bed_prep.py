"""The bed ready before you get in, and no temperature left running on an empty bed.

* "Preheat +3" / "Pre-cool -3" (``bed_prep``, POST /bed/prep): the bed goes there at once and
  holds it for :data:`PREP_MIN` minutes. Get in and it stays until the time is up; then Auto.
* A temperature set in the app while no night is running is held for the usual window, then Auto.
  It used to switch the bed to Manual, which has no end: 2026-12-30 a change at 07:14, two
  minutes after the night ended, held an empty bed at 91 F all day and was still in force at
  bedtime. Manual is now only ever chosen (the Manual control, or ``{"manual": true}``).
* When such a time is up with nobody in bed and no bedtime wait, the side is switched off.
* After you get up, the bed is switched off once it has been empty for :data:`UP_EMPTY_MIN`
  minutes (2026-12-27 it ran three hours on an empty bed). Not while an alarm of the Pod's is
  still to come, inside the window of a temperature you set, or in the bedtime hours.
* Manual itself on an empty bed: back to Auto and off after :data:`MANUAL_EMPTY_H` hours outside
  the bedtime wait.

Only the bed's live sensor can say "empty" (as in bed_rest.py): no reading leaves the bed alone.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Optional

import command_spec as cs


class BedPrepMixin:
    PREP_KV_KEY = "bed_prep"
    PREP_MIN = 90.0
    PREP_DIAL_MAX = 5
    #: The bed counts as ready within this many levels (about 1 F).
    PREP_READY_DELTA = 3
    MANUAL_EMPTY_H = 3.0
    UP_KV_KEY = "bed_up_off"
    UP_EMPTY_MIN = 30.0

    # -- the record: {"kind": "prep"|"app", "dial", "until", "ending"} ------------------
    def _prep_state(self) -> Optional[dict]:
        if "_prep_rec" not in self.__dict__:
            rec = None
            try:
                row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                             (self.PREP_KV_KEY,)).fetchone()
                rec = json.loads(row[0]) if row and row[0] else None
                if rec:
                    rec["until"] = datetime.fromisoformat(str(rec["until"]))
            except Exception:
                rec = None
            self.__dict__["_prep_rec"] = rec
        return self.__dict__["_prep_rec"]

    def _save_prep(self, rec: Optional[dict]) -> None:
        self.__dict__["_prep_rec"] = rec
        try:
            blob = json.dumps({**rec, "until": rec["until"].isoformat()}) if rec else ""
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (self.PREP_KV_KEY, blob))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("save the bed's preparation", exc)

    # -- starting -----------------------------------------------------------------------
    def _app_change_while_idle(self, p: dict) -> bool:
        """An app temperature in Auto with no night running: a timed hold, never Manual."""
        return self.mode == "auto" and not self._session_running() and not p.get("manual")

    async def _idle_app_change(self, p: dict, kind: str) -> None:
        base = cs.nudge_from_f(p)
        if base is None:
            base = (float(self._app_hold["target_f"]) if self._app_hold_active()
                    else float(self.last_target_f if self.last_target_f is not None
                               else cs.NUDGE_FALLBACK_F))
        target = cs.clamp_temp(p.get("target_f") if kind == "set_temp"
                               else base + float(p.get("delta_f", 0) or 0.0))
        minutes = self._app_hold_minutes()
        await self._hold_while_idle(target, minutes, "app", None)
        self._log(f"app temperature change with no night running: {target:.1f}F held "
                  f"{minutes:.0f} min, then back to Auto")

    async def _start_prep(self, p: dict) -> None:
        from sleepctl.controller.calibration import level_to_fahrenheit
        dial = int(p.get("dial") or 0)
        if not 0 < abs(dial) <= self.PREP_DIAL_MAX:
            self._log(f"bed_prep ignored: bad dial {p.get('dial')!r}")
            return
        if self._session_running():
            self._log("bed_prep ignored: a night is running (change the temperature instead)")
            return
        self.mode = "auto"                      # what follows it, whatever was on before
        await self._hold_while_idle(float(level_to_fahrenheit(dial * 10)), self.PREP_MIN,
                                    "prep", dial)
        self._log(f"{'preheating' if dial > 0 else 'pre-cooling'} the bed to {dial:+d} "
                  f"for {self.PREP_MIN:.0f} min")

    async def _hold_while_idle(self, target_f: float, minutes: float, kind: str,
                               dial: Optional[int]) -> None:
        if self.away:
            cs.apply_away_off_state(self)
            if not self.dry_run:
                await self.client.set_away_mode(False)
        cs.apply_power_on_state(self)
        now = datetime.now()
        level = int(self.cycle.controller.thermal.to_level(float(target_f)))
        self._start_app_hold(level, target_f, now, minutes)
        h = self._app_hold
        # the same record a temperature of yours has in a night: nothing in Auto writes over it
        self._user_override = {"level": level, "prior_level": level, "prior_f": h["target_f"],
                               "warmer": False, "at": h["at"], "side_off": False,
                               "until": h["until"], "target_f": h["target_f"]}
        self._save_prep({"kind": kind, "dial": dial, "until": h["until"]})
        try:
            self._persist_power_state()
        except Exception as exc:
            self._skip("persist power state", exc)
        await self._send_app_hold(h, now)

    # -- ending -------------------------------------------------------------------------
    async def _stop_prep(self) -> None:
        """"Stop": the hold ends now, and an empty bed is switched off."""
        rec = self._prep_state()
        if not rec or rec.get("kind") != "prep":
            return
        self._end_app_hold("stopped")
        self._user_override = None
        self._save_prep({**rec, "ending": True})
        await self._tend_prep(self.client.now())

    async def _tend_prep(self, now) -> None:
        """Each control tick: has a hold set outside a night run out on an empty bed?"""
        try:
            if await self._tend_empty_manual(now):
                return
            rec = self._prep_state()
            if not rec:
                return
            if (self._session_running() or self.mode != "auto" or not self.power_on
                    or self.paused or self.away):
                if not self._app_hold_active():
                    self._save_prep(None)       # the night (or you) took over
                return
            if self._app_hold_active():
                return
            if not rec.get("ending") and datetime.now() < rec["until"]:
                self._save_prep(None)           # something of yours ended it early
                return
            if self._pre_bed_window(now):
                self._save_prep(None)           # the bedtime wait has the bed from here
                return
            if not rec.get("ending"):
                rec = {**rec, "ending": True}
                self._save_prep(rec)
            if self._live_bed_presence() is not False:
                return                          # someone may be on it: look again next tick
            await self._idle_off("the bed is off: its time was up and nobody is in it")
            self._save_prep(None)               # only once it is off: a failed write is retried
        except Exception as exc:
            self._skip("the bed's preparation", exc, note="retrying next tick")

    # -- after you get up ---------------------------------------------------------------
    def _set_up_pending(self, on: bool) -> None:
        if self.__dict__.get("_up_pending") == on:
            return
        self.__dict__["_up_pending"] = on
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.UP_KV_KEY, "1" if on else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("save the morning switch-off", exc)

    def _up_is_pending(self) -> bool:
        if "_up_pending" not in self.__dict__:
            try:
                row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                             (self.UP_KV_KEY,)).fetchone()
                self.__dict__["_up_pending"] = bool(row and row[0])
            except Exception:
                self.__dict__["_up_pending"] = False
        return self.__dict__["_up_pending"]

    def _pod_alarm_ahead(self, now) -> bool:
        """The Pod still has an alarm to ring this morning (switching the side off may lose it)."""
        try:
            bed = self._bed_alarm_status() or {}
            return (now.hour < 12 and bed.get("state") in ("armed", "still_on")
                    and str(bed.get("time") or "99") > now.strftime("%H:%M"))
        except Exception:
            return False

    async def _tend_after_getting_up(self, now) -> None:
        """Each control tick: it is morning and the bed has been empty for half an hour. The
        night itself may still be running: got up before the usual wake time and nothing
        pressed, it ends only after an hour, and the bed stayed warm for 90 minutes."""
        try:
            running = self._session_running()
            if running:
                self._set_up_pending(True)
                self.__dict__.pop("_up_back_level", None)
            elif not self._up_is_pending():
                await self._tend_back_to_bed(now)
                return
            if (self._bedtime_hours(now)
                    or (running and (now.hour >= 15 or self.session_mode == "nap"))):
                # up in the night: the bedtime wait keeps the bed ready (bed_rest.py)
                self.__dict__.pop("_up_empty_since", None)
                return
            if not running and self._side_is_off(self._safe_device_status()) is True:
                self._set_up_pending(False)
                return
            if (self.mode != "auto" or not self.power_on or self.paused or self.away
                    or self._app_hold_active() or self._live_bed_presence() is not False
                    or self._pod_alarm_ahead(now)):
                self.__dict__.pop("_up_empty_since", None)
                return
            since = self.__dict__.setdefault("_up_empty_since", now)
            if now - since < timedelta(minutes=self.UP_EMPTY_MIN):
                return
            level = self._last_commanded_level
            if running:
                self._end_session("you got up", by_you=False)
            await self._idle_off(f"the bed is off: you got up {self.UP_EMPTY_MIN:.0f} minutes ago")
            # only once it is off: with the internet down it was forgotten and the bed stayed on
            self.__dict__.pop("_up_empty_since", None)
            self._set_up_pending(False)
            self._user_override = None
            self.__dict__["_up_back_level"] = (level, now)
        except Exception as exc:
            self._skip("switch the bed off after getting up", exc, note="retrying next tick")

    #: Back in bed within this long after the morning switch-off: the bed comes back on.
    BACK_TO_BED_H = 3.0

    async def _tend_back_to_bed(self, now) -> None:
        level, at = self.__dict__.get("_up_back_level") or (None, None)
        if level is None:
            return
        if (now - at > timedelta(hours=self.BACK_TO_BED_H) or self._bedtime_hours(now)
                or self.mode != "auto" or not self.power_on or self.paused or self.away
                or self._app_hold_active()):
            self.__dict__.pop("_up_back_level", None)
            return
        if self._live_bed_presence() is not True:
            self.__dict__.pop("_up_back_since", None)
            return
        since = self.__dict__.setdefault("_up_back_since", now)
        if now - since < timedelta(minutes=2):               # sitting down to dress is not it
            return
        self._set_up_pending(True)          # the morning's limit; off again half an hour after
        await self._set_level(level)
        self.__dict__.pop("_up_back_since", None)
        self.__dict__.pop("_up_back_level", None)
        self._log("back in bed: the bed is on again where it was")

    async def _tend_empty_manual(self, now) -> bool:
        if (self.mode != "manual" or self._session_running() or self._app_hold_active()
                or not self.power_on or self.paused or self.away
                or self._live_bed_presence() is not False or self._bedtime_hours(now)):
            self.__dict__.pop("_manual_empty_since", None)
            return False
        since = self.__dict__.setdefault("_manual_empty_since", now)
        if now - since < timedelta(hours=self.MANUAL_EMPTY_H):
            return False
        await self._idle_off(f"Manual ended: nobody in bed for {self.MANUAL_EMPTY_H:.0f} h. "
                             f"The bed is off and back in Auto")
        self.__dict__.pop("_manual_empty_since", None)
        self.mode = "auto"
        self._persist_power_state()
        return True

    def _bedtime_hours(self, now) -> bool:
        start = int(getattr(self.cfg.tunables, "bedtime_ready_from_hour", 20) or 20)
        return now.hour >= start or now.hour < 5

    async def _idle_off(self, text: str) -> None:
        if not self.dry_run:
            await self.client.turn_off_side()        # raises when it fails: nothing is forgotten
        self._last_commanded_level = None
        self._pre_bed_written = None
        self._guard_streak = 0
        self._delivery.clear()
        self._log(text)
        self._emit_event("device", "info", "idle_bed_off", text, {})

    # -- /status ------------------------------------------------------------------------
    def _prep_status(self) -> dict:
        out = {"available": True, "active": False, "dial": None, "target_f": None,
               "until": None, "reached": False, "state": None}
        rec = self._prep_state()
        h = self._app_hold
        if (not rec or rec.get("kind") != "prep" or rec.get("ending") or h is None
                or not self._app_hold_active() or self._session_running()):
            return out
        bed = h.get("bed_level")
        reached = h.get("reached_at") is not None or (
            bed is not None and abs(int(bed) - int(h["level"])) <= self.PREP_READY_DELTA)
        out.update(active=True, dial=rec["dial"], target_f=h["target_f"], reached=bool(reached),
                   until=h["until"].astimezone().isoformat(), state=h["state"])
        return out
