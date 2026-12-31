"""Power off, Emergency stop and Away reach the bed, however long that takes.

The write used to be tried once. With the internet down at that moment the bed stayed on, the app
said "off", and nothing ever tried again (found by simulation, 2026-12-31).

Now "off" is owed until the bed itself has read off once: sent again every
:data:`OffOwedMixin.OFF_RETRY_S` seconds, over a restart too. Once it has read off it is settled,
so switching the side on in the Eight Sleep app afterwards is left alone. Switching the bed on
here, or anything else that does, ends it. ``/status`` → ``off_pending`` while the bed is still on.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Optional


class OffOwedMixin:
    OFF_KV_KEY = "off_owed"
    OFF_RETRY_S = 10.0

    def _off_rec(self) -> Optional[dict]:
        if "_off_owed" not in self.__dict__:
            rec = None
            try:
                row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                             (self.OFF_KV_KEY,)).fetchone()
                rec = json.loads(row[0]) if row and row[0] else None
            except Exception:
                rec = None
            self.__dict__["_off_owed"] = rec if isinstance(rec, dict) else None
        return self.__dict__["_off_owed"]

    def _set_off_rec(self, rec: Optional[dict]) -> None:
        if rec is None and self._off_rec() is None:
            return
        self.__dict__["_off_owed"] = rec
        try:
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.OFF_KV_KEY, json.dumps(rec) if rec else ""))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("save the switch-off", exc)

    def _owe_off(self, kind: str) -> None:
        """``kind``: "stop" (always, dry run or not), "power_off" or "away_on"."""
        if self.dry_run and kind != "stop":
            return
        self.__dict__["_off_tried_mono"] = time.monotonic()
        self._set_off_rec({"kind": kind, "at": datetime.now().isoformat(), "sent": False,
                           "other": kind == "stop"})

    def _off_sent(self) -> None:
        rec = self._off_rec()
        if rec:
            self._set_off_rec({**rec, "sent": True})

    def _off_other_done(self) -> None:
        rec = self._off_rec()
        if rec:
            self._set_off_rec({**rec, "other": False})

    def _off_look_due(self) -> bool:
        return (self._off_rec() is not None
                and time.monotonic() - self.__dict__.get("_off_tried_mono", -1e9)
                >= self.OFF_RETRY_S)

    async def _tend_off_owed(self) -> None:
        rec = self._off_rec()
        if rec is None:
            return
        if (self.power_on and not self.away) or (rec["kind"] == "away_on" and not self.away):
            self._set_off_rec(None)                      # it was switched on again
            return
        try:
            if rec.get("other") and await self._stop_other_side():
                rec = {**rec, "other": False}
                self._set_off_rec(rec)
            off = self._side_is_off(self._safe_device_status())
            away = rec["kind"] == "away_on"
            # Away has its own switch on the bed, and an unknown reading can never confirm:
            # there a write that went through is all there is to go by.
            if not rec.get("other") and (off is True or (rec["sent"] and (away or off is None))):
                self._set_off_rec(None)
                self._log("the bed is off, as you asked")
                return
            if not self._off_look_due():
                return
            self.__dict__["_off_tried_mono"] = time.monotonic()
            if off is not True:
                await (self.client.set_away_mode(True) if away else self.client.turn_off_side())
                self._off_sent()
                self._log("switching the bed off again: it still read on")
        except Exception as exc:
            self._skip("switch the bed off", exc, note="retrying in 10 s")

    async def off_tick(self) -> None:
        """Between the ordinary ticks: read just the bed and try again."""
        fn = getattr(self.client, "update_device", None)
        try:
            await (fn() if fn is not None else self.client.update())
        except Exception as exc:
            self._skip("read the bed", exc, note="switching it off regardless")
        await self._tend_off_owed()

    def _off_pending(self) -> Optional[dict]:
        rec = self._off_rec()
        return {"kind": rec["kind"], "since": rec["at"]} if rec else None
