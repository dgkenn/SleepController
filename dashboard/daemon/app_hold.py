"""A temperature you set in our app: it goes on the bed, and it stays there for its window.

One lock above everything else that can move the bed. Before 2026-12-23 a change from the app
was one record among many, and any of these could end or alter it: the bed reading back an older
level, an outside change, the side reading "off", the night's cold limit, "Going to sleep", the
night being judged over, the steady hold's small corrections. Now, while the lock is on:

* the bed is read every few seconds until it shows your temperature, then every 20 s;
* whatever else it shows -- the Eight Sleep app, its schedule, its phases, a side switched off,
  a lost write -- your temperature is sent again, for the whole window, without giving up;
* nothing in this controller writes any other level.

Only you end it early: another change in our app, Auto/Manual, power off, pause, away, stop, or
ending the night. It survives a restart.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta


class AppHoldMixin:
    APP_HOLD_KV_KEY = "app_hold"
    #: Seconds after a write before it is sent again (the last value repeats).
    HOLD_RESEND_S = (10.0, 15.0, 20.0, 30.0)
    #: Tries without the bed taking it before we say so (it keeps trying).
    HOLD_SAY_AFTER = 5
    #: Seconds between looks at the bed: until it shows your temperature, and after.
    HOLD_LOOK_S = 5.0
    HOLD_WATCH_S = 20.0
    HOLD_DELTA = 3
    #: The bed (its water) has reached your level within this many levels...
    REACHED_DELTA = 2
    #: ...and has left it again when more than this away (about 2F), for this long. The water
    #: overshoots on its own: asked for -58 on 2026-12-23 it ran to -65 and took 20 min to come
    #: back. That is the bed working, and never worth a push at night.
    DRIFT_DELTA = 8
    DRIFT_S = 600.0
    #: "Not reached in the expected time": this many times the bed's usual, and this much more.
    SLOW_FACTOR = 1.5
    SLOW_GRACE_MIN = 3.0

    # -- the record -------------------------------------------------------------------
    @property
    def _app_hold(self):
        return self.__dict__.get("_app_hold_rec")

    def _save_app_hold(self, rec) -> None:
        self.__dict__["_app_hold_rec"] = rec
        try:
            blob = json.dumps({k: (v.isoformat() if hasattr(v, "isoformat") else v)
                               for k, v in rec.items()}) if rec else ""
            self.repo.conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.APP_HOLD_KV_KEY, blob))
            self.repo.conn.commit()
        except Exception as exc:
            self._skip("save your temperature", exc)      # held anyway, just not over a restart

    def _app_hold_active(self, now=None) -> bool:
        h = self._app_hold
        return bool(h and (now or datetime.now()) < h["until"])

    def _start_app_hold(self, level: int, target_f: float, now, minutes: float) -> None:
        until = now + timedelta(minutes=float(minutes))
        self._save_app_hold({"level": int(level), "target_f": round(float(target_f), 1),
                             "at": now, "until": until,
                             "state": "sending", "tries": 0, "sent_at": None, "taken_s": None,
                             "defended": 0, "expected_min": None, "reached_at": None,
                             "off_since": None, "problem": None, "bed_level": None})
        self._note_hold("app_hold_start", f"you set {float(target_f):.1f}F",
                        {"level": int(level), "target_f": round(float(target_f), 1),
                         "at": now.isoformat(), "until": until.isoformat()})

    def _note_hold(self, code: str, message: str, data: dict) -> None:
        """On record for the morning's bed report (app/bed_report.py)."""
        try:
            self._emit_event("device", "info", code, message, data)
        except Exception as exc:
            self._skip("temperature record", exc)

    def _end_app_hold(self, why: str = "") -> None:
        h = self._app_hold
        if h is None:
            return
        self._save_app_hold(None)
        self._note_hold("app_hold_end", f"your {h['target_f']:.1f}F ended",
                        {"at": h["at"].isoformat(), "why": why})
        if why:
            self._log(f"your {h['target_f']:.1f}F is released ({why})")

    def _restore_app_hold(self) -> None:
        """A restart in the middle of the window: the lock goes straight back on."""
        try:
            row = self.repo.conn.execute("SELECT value FROM settings_kv WHERE key=?",
                                         (self.APP_HOLD_KV_KEY,)).fetchone()
            h = json.loads(row[0]) if row and row[0] else None
            if not isinstance(h, dict):
                return
            for k in ("at", "until"):
                h[k] = datetime.fromisoformat(str(h[k]))
            for k in ("reached_at", "off_since"):
                h[k] = datetime.fromisoformat(str(h[k])) if h.get(k) else None
            if datetime.now() >= h["until"] or not self.power_on or self.away:
                return
            h.update(state="sending", tries=0, sent_at=None)
            self._save_app_hold(h)
            self._last_commanded_level = int(h["level"])
            if self.mode == "auto" and not self._user_override_active(datetime.now()):
                self._user_override = {
                    "level": int(h["level"]), "prior_level": int(h["level"]),
                    "prior_f": h["target_f"], "warmer": False, "at": h["at"], "side_off": False,
                    "until": h["until"], "target_f": h["target_f"]}
            self._log(f"restored your {h['target_f']:.1f}F until {h['until']:%H:%M}")
        except Exception as exc:
            self._skip("restore your temperature", exc)

    def _app_hold_summary(self) -> "dict | None":
        h = self._app_hold
        if h is None or not self._app_hold_active():
            return None
        # With this computer's UTC offset: a phone in another time zone read a bare local time as
        # its own, took the window for over and said nothing about the held temperature.
        def zoned(t):
            return t.astimezone().isoformat()
        bed_f = None
        if h.get("bed_level") is not None:
            from sleepctl.controller.calibration import level_to_fahrenheit
            bed_f = round(float(level_to_fahrenheit(int(h["bed_level"]))), 1)
        return {"level": h["level"], "target_f": h["target_f"], "state": h["state"],
                # not_taken | slow | drift | null, and where the water is (services pushes once)
                "problem": h.get("problem"), "bed_f": bed_f,
                "at": zoned(h["at"]), "until": zoned(h["until"]),
                "tries": h["tries"], "defended": h["defended"], "taken_s": h["taken_s"]}

    # -- did it get there, and stay -----------------------------------------------------
    def _expected_reach_min(self, from_level: float, to_level: float) -> float:
        from sleepctl.controller.thermal_latency import ThermalLatencyModel
        cached = self.__dict__.get("_latency")
        if cached is None or time.monotonic() - cached[0] > 3600.0:
            cached = self.__dict__["_latency"] = (time.monotonic(),
                                                  ThermalLatencyModel.from_repo(self.repo))
        return cached[1].minutes_to_reach(from_level, to_level)

    def _watch_hold(self, h, frame, now) -> None:
        """Note (never act on) a temperature of yours that is not reached in its time, or that
        the bed leaves again. ``problem`` stays until the next one: it is said once."""
        try:
            dev = getattr(frame, "device_level", None) if frame is not None else None
            level = int(h["level"])
            if not isinstance(dev, (int, float)) or (dev <= -100 and level > -100):
                dev = None                        # -100 is the Pod's "no reading"
            changed, problem = False, h.get("problem")
            if h["state"] == "not_following":
                problem = "not_taken"
            if dev is not None:
                h["bed_level"] = int(dev)
                if h.get("expected_min") is None:
                    h["expected_min"] = round(self._expected_reach_min(dev, level), 1)
                    changed = True
                if h.get("reached_at") is None:
                    if abs(dev - level) <= self.REACHED_DELTA:
                        h["reached_at"], changed = now, True
                    elif (now - h["at"]).total_seconds() / 60.0 > (
                            self.SLOW_FACTOR * h["expected_min"] + self.SLOW_GRACE_MIN):
                        problem = problem or "slow"
                elif abs(dev - level) > self.DRIFT_DELTA:
                    if h.get("off_since") is None:
                        h["off_since"], changed = now, True
                    elif (now - h["off_since"]).total_seconds() >= self.DRIFT_S:
                        problem = problem or "drift"
                elif h.get("off_since") is not None:
                    h["off_since"], changed = None, True
            if problem != h.get("problem"):
                h["problem"], changed = problem, True
                self._log(f"your {h['target_f']:.1f}F: {problem.replace('_', ' ')} "
                          f"(the bed reads {h.get('bed_level')}, asked {level})")
            if changed:
                self._save_app_hold(h)
        except Exception as exc:
            self._skip("your temperature watch", exc)

    # -- on the bed -------------------------------------------------------------------
    async def _send_app_hold(self, h, now) -> None:
        h["sent_at"] = now
        h["tries"] += 1
        try:
            await self._set_level(int(h["level"]), retry=h["tries"] > 1)
        except Exception as exc:
            self._log(f"your {h['target_f']:.1f}F did not reach Eight Sleep "
                      f"({str(exc)[:120]}) -- sending again in a few seconds")

    async def _defend_app_hold(self, frame) -> bool:
        """One look. Returns True while the lock is on (nothing else may write)."""
        h = self._app_hold
        if h is None:
            return False
        now = datetime.now()
        if now >= h["until"]:
            self._end_app_hold("its time is up")
            return False
        if (self.dry_run or not self.power_on or self.paused or self.away
                or (getattr(self, "comfort", None) is not None and not self.comfort.done)):
            return True
        st = self._safe_device_status()
        off = self._side_is_off(st) is True
        target = getattr(frame, "target_level", None) if frame is not None else None
        level = int(h["level"])
        near = isinstance(target, (int, float)) and abs(int(target) - level) < self.HOLD_DELTA
        self.__dict__["_hold_seen_mono"] = time.monotonic()
        self._watch_hold(h, frame, now)
        if near and (not off or abs(level) < self.HOLD_DELTA):
            if h["state"] != "on":
                first = h["taken_s"] is None
                h.update(state="on", tries=0)
                if first:
                    h["taken_s"] = round((now - h["at"]).total_seconds(), 1)
                    self._log(f"the bed took your {h['target_f']:.1f}F after {h['taken_s']:.0f} s"
                              f"; held until {h['until']:%H:%M}")
                self._save_app_hold(h)
                if first:
                    # The Pod's own phase changes then move the bed to where it already is.
                    await self._park_phase_levels("your temperature")
            dur = float(getattr(self.cfg.tunables, "pod_write_duration_s", 7200) or 7200)
            if h["sent_at"] is not None and (now - h["sent_at"]).total_seconds() >= dur / 2.0:
                await self._send_app_hold(h, now)
                h["tries"] = 0
            return True
        if h["sent_at"] is not None:
            wait = self.HOLD_RESEND_S[min(max(h["tries"] - 1, 0), len(self.HOLD_RESEND_S) - 1)]
            if h["state"] != "on" and (now - h["sent_at"]).total_seconds() < wait:
                return True
        reads = "off" if off else target
        if (not off and isinstance(target, (int, float))
                and (st.get("external_schedule") or {}).get("activity") == "schedule"
                and self._is_our_parked_level(target)):
            reads = f"{target}, the level we had parked on the Pod earlier"
        if h["state"] == "on":
            h["state"], h["tries"] = "sending", 0
            h["defended"] += 1
            self._log(f"something moved the bed to {reads} during your {h['target_f']:.1f}F -- "
                      f"putting it back ({h['defended']})")
            self._emit_event("device", "info", "app_hold_defended",
                             f"your {h['target_f']:.1f}F was put back",
                             {"observed": reads, "level": level,
                              "pod": (st.get("external_schedule") or {})})
        elif h["tries"] == self.HOLD_SAY_AFTER:
            h["state"] = "not_following"
            self._log(f"WARNING: the bed has not taken your {h['target_f']:.1f}F after "
                      f"{h['tries']} tries (it reads {reads}) -- still trying")
            self._emit_event("device", "warn", "bed_not_following",
                             f"the bed is not taking your {h['target_f']:.1f}F",
                             {"observed": reads, "level": level})
        await self._send_app_hold(h, now)
        self._save_app_hold(h)
        return True

    def _hold_look_due(self) -> bool:
        h = self._app_hold
        if h is None:
            return False
        every = self.HOLD_WATCH_S if h["state"] == "on" else self.HOLD_LOOK_S
        return time.monotonic() - self.__dict__.get("_hold_seen_mono", -1e9) >= every

    async def hold_tick(self) -> None:
        """Between the ordinary ticks: read just the bed, keep your temperature on it, and
        publish what it did so the app can say "on the bed" within seconds."""
        self.__dict__["_hold_seen_mono"] = time.monotonic()
        fn = getattr(self.client, "update_device", None)
        await (fn() if fn is not None else self.client.update())
        frame = self._read_frame()
        await self._defend_app_hold(frame)
        from app import bridge
        bridge.write_runtime_state(self.repo.conn, self._snapshot(self._last_decision, frame))
