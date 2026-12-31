"""The bed goes off when nobody gets in (docs/BED_CONTROL.md).

2026-12-24: the bedtime wait held the bed from 20:00 to 05:00 with nobody in it. Now the wait is
given up for the night, and the side switched off, when it has run ``empty_bed_off_hours`` past
the planned bedtime (past its own start when there is none) with no session and the bed's live
sensor reading empty, or at once when your phone says you are away and the bed reads empty.

It never switches off a bed someone may be in: only a live "empty" counts. No reading, a heart
rate from the Pod, or any sign of a person leaves the bed on. It starts again when anyone gets
in, a session starts, or you touch the controls.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Optional


class BedRestMixin:
    BED_REST_KV_KEY = "bed_rest"
    #: Seconds between tries to switch the side off while it still reads on.
    REST_RETRY_S = 300.0
    #: Your own commands that mean someone wants the bed (off and stop do not).
    TOUCH_COMMANDS = frozenset({
        "set_temp", "nudge_temp", "set_mode", "power_on", "induce_sleep", "start_nap",
        "start", "resume", "away_off", "safe_default", "end_session", "woke_up", "bed_prep"})

    def _rest_state(self) -> dict:
        st = self.__dict__.get("_rest")
        if st is None:
            st = {}
            try:
                row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                             (self.BED_REST_KV_KEY,)).fetchone()
                st = dict(json.loads(row[0])) if row and row[0] else {}
            except Exception:
                st = {}
            self.__dict__["_rest"] = st
        return st

    def _save_rest(self) -> None:
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.BED_REST_KV_KEY, json.dumps(self._rest_state())))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("save the bed's rest", exc)

    def _bed_resting(self) -> bool:
        return bool(self._rest_state().get("resting"))

    def _live_bed_presence(self) -> Optional[bool]:
        """The bed's real-time sensor only: True, False (empty) or None (no reading). The
        processed feeds lag or drop a sleeper, so they can never say "empty" here."""
        live = getattr(self.client, "live", None)
        try:
            return live.presence() if live is not None else None
        except Exception:
            return None

    def _sign_of_someone(self, frame, now) -> Optional[str]:
        if self._live_bed_presence() is True or getattr(frame, "presence", None) is True:
            return "someone is in bed"
        if getattr(frame, "heart_rate", None) is not None and not getattr(self, "_phone_fused",
                                                                         False):
            return "the Pod reads a heart rate"
        if self._app_hold_active() or self._user_override_active(now):
            return "a temperature of yours is in force"
        return None

    def _phone_says_away(self) -> bool:
        try:
            from app import services
            return services.presence_state(self.repo).get("at_home") is False
        except Exception:
            return False

    def _planned_bedtime(self, now, evening) -> Optional[str]:
        try:
            from sleepctl.learning import schedule_audit
            hhmm = self._tonight_wake_hhmm(now)
            t = (schedule_audit.audit(self.repo.conn, wake_time=hhmm) or {}).get(
                "tonight") if hhmm else None
            hh, mm = (int(x) for x in t["in_bed_by"].split(":"))
            at = datetime.combine(evening, datetime.min.time()).replace(hour=hh, minute=mm)
            return (at + timedelta(days=1) if hh < 12 else at).isoformat()
        except Exception:
            return None

    async def _bed_rest(self, frame, now) -> bool:
        """One look during the bedtime wait. True = leave the bed off."""
        t = self.cfg.tunables
        hours = float(getattr(t, "empty_bed_off_hours", 3.0) or 0.0)
        if hours <= 0:
            return False
        if self._app_hold_active():
            return False                 # a temperature of yours (or a preheat) has its window
        evening = (now - timedelta(hours=12)).date()
        st = self._rest_state()
        if st.get("evening") != evening.isoformat():
            st.clear()
            st.update(evening=evening.isoformat(), started=now.isoformat(),
                      planned=self._planned_bedtime(now, evening))
            self._save_rest()
        sign = self._sign_of_someone(frame, now)
        live = self._live_bed_presence()
        if sign or live is not False:
            self.__dict__.pop("_rest_empty_since", None)
        empty_since = None if (sign or live is not False) else self.__dict__.setdefault(
            "_rest_empty_since", now)
        away = self._phone_says_away()
        if st.get("resting"):
            off = self._side_is_off(self._safe_device_status())
            if off:
                st["seen_off"] = True
            why = sign
            if why is None and off is False and st.get("seen_off"):
                why = "the bed was switched on"
            if why is None and st.get("why") == "away" and not away:
                why = "you are home"
            if why:
                self._lift_bed_rest(why)
                return False
            if off is False and (now - datetime.fromisoformat(st["off_at"])
                                 ).total_seconds() >= self.REST_RETRY_S:
                await self._switch_bed_off(now)
            return True
        if empty_since is None:
            return False
        if away and not st.get("touched") and not st.get("lifted"):
            reason, text = "away", "Your phone says you are away and the bed is empty"
        else:
            times = [st.get("planned") or st["started"], st.get("touched"), st.get("lifted")]
            last = getattr(self, "_last_session_seen_at", None)
            anchor = max([datetime.fromisoformat(x) for x in times if x]
                         + ([last] if last else []))
            confirm = float(getattr(t, "empty_bed_confirm_min", 30.0))
            if (now < anchor + timedelta(hours=hours)
                    or (now - empty_since).total_seconds() < confirm * 60.0):
                return False
            reason, text = "empty", "Nobody has got into bed"
        st.update(resting=True, why=reason, since=now.isoformat(), seen_off=False,
                  text=f"{text}: the bed is off for the night. It starts again when someone "
                       f"gets in, a session starts, or you use the controls.")
        self._save_rest()
        self._log(st["text"])
        self._emit_event("device", "info", "bed_rested", st["text"], {"why": reason})
        await self._switch_bed_off(now)
        return True

    async def _switch_bed_off(self, now) -> None:
        self._rest_state()["off_at"] = now.isoformat()
        self._save_rest()
        # Nothing of ours is on the bed now: the guard must not read "off" as your change,
        # and nothing is to be sent again.
        self._last_commanded_level = None
        self._pre_bed_written = None
        self._guard_streak = 0
        self._delivery.clear()
        try:
            await self.client.turn_off_side()
        except Exception as exc:
            self._skip("switch the empty bed off", exc, note="trying again shortly")

    def _lift_bed_rest(self, why: str) -> None:
        st = self._rest_state()
        if not st.get("resting"):
            return
        st.update(resting=False, lifted=self._clock_now().isoformat())  # the wait starts over
        self.__dict__.pop("_rest_empty_since", None)
        self._save_rest()
        # whatever was last sent is no longer on the bed: the next level is written afresh
        self._pre_bed_written = None
        self.cycle._last_action_level = None
        self._log(f"the bed is on again: {why}")
        self._emit_event("device", "info", "bed_rest_ended", f"the bed is on again: {why}",
                         {"why": why})

    def _bed_touched(self, command: str, payload: dict) -> None:
        """You used the controls: the wait starts over."""
        if command not in self.TOUCH_COMMANDS or (payload or {}).get("source") == "presence":
            return
        st = self._rest_state()
        st["touched"] = self._clock_now().isoformat()
        self._save_rest()
        self._lift_bed_rest("you used the controls")

    def _bed_rest_status(self) -> Optional[dict]:
        st = self._rest_state()
        if not st.get("resting"):
            return None
        return {"resting": True, "since": st.get("since"), "text": st.get("text")}
