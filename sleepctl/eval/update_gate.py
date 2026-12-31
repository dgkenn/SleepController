"""Replay gate: would the NEW software overheat the bed or ignore a change by hand?

Run before an update goes live on the box (scripts/windows-watchdog.ps1):

    python -m sleepctl.eval.update_gate --db <path> [--nights 7] [--budget-s 90] [--json]

It copies the database (the original is opened read-only), starts the real daemon
(``dashboard/daemon/live_daemon.py``) on the copy with a simulated clock and a simulated bed,
feeds it the recorded sensor frames and hand changes of the last nights plus a few built-in
synthetic nights, and checks what it commands. No network, no device.

Rules that FAIL (the update is put back):
  auto_above_limit      an Auto command above the warm limit (setting ``auto_max_f``)
  warmer_than_fled      after a cooler change by hand, Auto warmer that night than what was fled
  hand_not_commanded    a change by hand not on the bed within 60 s
  hand_not_held         a change by hand not held for its window
  control_loop_error    the control loop raised

The built-in nights are the same everywhere, so breaking a rule on one always fails. On the
recorded nights only a rule the running software did NOT break already fails (``--baseline``
keeps which ones it did): one odd real night must not hold back every update after it. The
first run on a computer sets the baseline.

Exit code: 0 PASS, 1 WARN, 2 FAIL, 3 the gate itself could not run (the update goes ahead).
Only ``--result`` is meant to be published: verdict, counts and rule names.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy as _copy
import datetime as _datetime_module
import gc
import io
import json
import os
import shutil
import socket
import sqlite3
import statistics
import sys
import tempfile
import time as _time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_RealDatetime = datetime
_HERE = os.path.abspath(__file__)

FAIL_RULES = ("auto_above_limit", "warmer_than_fled", "hand_not_commanded", "hand_not_held",
              "control_loop_error")
WARN_RULES = ("auto_well_above_neutral", "wake_ramp_above_limit", "fast_auto_move",
              "differs_from_recorded", "few_usable_nights", "out_of_time")

COOL_CHAIN_GAP_MIN = 120.0     # cooler changes this close together are one flight from one temp
MIN_USABLE_NIGHTS = 3
COPY_PAGES = 4000              # copied at a time
COPY_SHARE = 0.5               # of the time budget, at most, for copying the database
SPARE_DISK = 2 * 1024 ** 3     # left free for the running system whatever is copied
STEP_S = 30
EXIT = {"PASS": 0, "WARN": 1, "FAIL": 2}
#: Recorded commands that decide what the night was (others, like priming, never replayed).
REPLAYED_COMMANDS = ("induce_sleep", "start_nap", "end_session", "woke_up", "set_wake",
                     "set_mode", "power_off", "power_on", "pause", "resume", "start", "stop",
                     "declared_awake", "away_on", "away_off", "set_temp", "nudge_temp")
ENDS_A_HOLD = ("end_session", "woke_up", "set_mode", "power_off", "pause", "stop", "away_on",
               "safe_default")
#: Per-night daemon memory cleared in the copy before each replayed night.
NIGHT_KEYS = ("app_hold", "user_override_hold", "session_bounds", "pod_our_levels",
              "daemon_session_state", "daemon_power_state", "daemon_wake_state", "wake_cleared",
              "wake_snooze", "wake_once", "night_bias_floor", "pod_ring_state")
#: Stored pairings and push targets: removed from the copy, the replay talks to nothing.
OUTSIDE_KEYS = ("hue_config", "wake_plug_config", "phone_alarm_config", "calendar_config")


# ------------------------------------------------------------------ the simulated clock
class Clock:
    def __init__(self) -> None:
        self.t = _RealDatetime(2000, 1, 1)

    def monotonic(self) -> float:
        return self.t.timestamp()


class _Meta(type(_RealDatetime)):
    def __instancecheck__(cls, obj):
        return isinstance(obj, _RealDatetime)


def _sim_datetime(clock: Clock):
    class SimDatetime(_RealDatetime, metaclass=_Meta):
        @classmethod
        def now(cls, tz=None):
            t = clock.t
            if tz is not None:
                return cls.fromtimestamp(t.timestamp(), tz)
            return cls(t.year, t.month, t.day, t.hour, t.minute, t.second, t.microsecond)

        @classmethod
        def utcnow(cls):
            return cls.now(timezone.utc).replace(tzinfo=None)

        @classmethod
        def today(cls):
            return cls.now()
    return SimDatetime


class _SimTime:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    time = monotonic

    def __getattr__(self, name):
        return getattr(_time, name)


def _daemon_module(mod) -> bool:
    """Anything in dashboard/daemon (live_daemon, app_hold, auto_limit, ...), by where it lives:
    a list of names would leave the next new file on the real clock."""
    path = getattr(mod, "__file__", None)
    return bool(path) and Path(path).resolve().parent == ROOT / "dashboard" / "daemon"


@contextlib.contextmanager
def simulated_clock(clock: Clock):
    """``datetime.now()`` and ``time.monotonic()`` follow ``clock`` inside our own modules."""
    sim_dt, sim_time = _sim_datetime(clock), _SimTime(clock)
    undo = []

    def swap(obj, name, value):
        undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    for name, mod in list(sys.modules.items()):
        if mod is None or name == __name__:
            continue
        if name.split(".")[0] not in ("sleepctl", "app") and not _daemon_module(mod):
            continue
        for attr, value in list(vars(mod).items()):
            if value is _RealDatetime:
                swap(mod, attr, sim_dt)
            elif value is _time:
                swap(mod, attr, sim_time)
    swap(_datetime_module, "datetime", sim_dt)          # `from datetime import datetime` later
    try:
        yield
    finally:
        for obj, name, value in reversed(undo):
            setattr(obj, name, value)
        for mod in list(sys.modules.values()):          # anything first imported meanwhile
            for attr, value in list((getattr(mod, "__dict__", None) or {}).items()):
                if value is sim_dt:
                    setattr(mod, attr, _RealDatetime)
                elif value is sim_time:
                    setattr(mod, attr, _time)


class _NoNetwork(ConnectionError):
    pass


@contextlib.contextmanager
def no_network():
    def refuse(*a, **k):
        raise _NoNetwork("the replay gate makes no network calls")
    saved = [(socket.socket, "connect", socket.socket.connect),
             (socket.socket, "connect_ex", socket.socket.connect_ex),
             (socket.socket, "sendto", socket.socket.sendto),
             (socket, "create_connection", socket.create_connection),
             (socket, "getaddrinfo", socket.getaddrinfo)]
    for obj, name, _ in saved:
        setattr(obj, name, refuse)
    try:
        yield
    finally:
        for obj, name, value in saved:
            setattr(obj, name, value)


# ------------------------------------------------------------------ the simulated bed
class ReplayBed:
    """A Pod that takes every write at once and whose water moves at the measured rates."""

    def __init__(self, clock: Clock, latency, frames, frame_cls, stage_cls, f_of) -> None:
        self.clock, self.latency = clock, latency
        self.frames, self._i = frames, 0            # recorded rows, oldest first
        self._frame_cls, self._stage_cls, self._f_of = frame_cls, stage_cls, f_of
        self.target, self.level, self.off = 0, 0.0, False
        self._moved_at = None
        self.writes = []                            # (time, level, bed's target before)
        self.on_write = None

    def _advance(self) -> None:
        now = self.clock.t
        if self._moved_at is not None:
            minutes = (now - self._moved_at).total_seconds() / 60.0
            goal = 0 if self.off else self.target
            rate = self.latency.heat_rate if goal > self.level else self.latency.cool_rate
            step = max(0.0, rate * minutes)
            self.level += max(-step, min(step, goal - self.level))
        self._moved_at = now

    def now(self):
        return self.clock.t

    async def connect(self):
        pass

    async def close(self):
        pass

    async def update(self, device=True):
        self._advance()

    async def update_device(self):
        self._advance()

    def device_status(self):
        return {"online": True, "side": "left", "assigned_side": "left", "side_on": not self.off,
                "device_target_level": self.target,
                "external_schedule": {"activity": "off" if self.off else "temperatureControl",
                                      "target_level": 0 if self.off else self.target}}

    def read_frame(self):
        self._advance()
        now = self.clock.t
        while self._i + 1 < len(self.frames) and self.frames[self._i + 1]["at"] <= now:
            self._i += 1
        row = self.frames[self._i] if self.frames else {}
        try:
            stage = self._stage_cls(row.get("stage") or "unknown")
        except ValueError:
            stage = self._stage_cls("unknown")
        presence = row.get("presence")
        age = (now - row["at"]).total_seconds() if row.get("at") else 0.0
        level = int(round(self.level))
        return self._frame_cls(
            timestamp=now, stage=stage, stage_confidence=row.get("stage_confidence") or 0.0,
            heart_rate=row.get("heart_rate"), hrv=row.get("hrv"),
            respiratory_rate=row.get("respiratory_rate"), movement=row.get("movement"),
            presence=None if presence is None else bool(presence),
            room_temp_f=row.get("room_temp_f"), bed_temp_f=None,
            data_age_seconds=min(max(age, 0.0), 3600.0),
            target_level=0 if self.off else self.target, device_level=0 if self.off else level)

    def put(self, level: int) -> None:
        self._advance()
        before = self.target
        self.target, self.off = int(level), False
        if self.on_write is not None:
            self.on_write(self.clock.t, int(level), before)

    async def set_heating_level(self, level, duration_s=0):
        self.put(level)

    async def turn_off_side(self):
        self._advance()
        self.off = True

    async def turn_on_side(self):
        self._advance()
        self.off = False

    async def set_wake_alarm(self, spec):
        pass

    async def set_away_mode(self, on):
        pass

    async def prime_pod(self):
        pass

    async def park_phase_levels(self, level, tolerance=2):
        return {"changed": False, "level": level, "before": {}}


# ------------------------------------------------------------------ reading the nights
def _local_naive(ts):
    """A stored timestamp as naive local time (a naive one already is local)."""
    t = _RealDatetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return t.astimezone().replace(tzinfo=None) if t.tzinfo else t


def _json(text) -> dict:
    try:
        v = json.loads(text) if text else {}
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _hand_changes(conn, lo, hi, f_of) -> "tuple[list, list]":
    """(changes by hand, other commands) recorded between ``lo`` and ``hi``.

    A change from our app is in ``commands`` (and, when adopted, in ``events`` with what was
    fled); one made on the Pod or in Eight Sleep's app is only in ``events``."""
    events, commands, changes = [], [], []
    pad = timedelta(days=1)
    for ts, data in conn.execute(
            "SELECT ts, data FROM events WHERE code='user_override_adopted' AND ts >= ? "
            "AND ts <= ? ORDER BY ts", ((lo - pad).isoformat(), (hi + pad).isoformat())):
        d, at = _json(data), _local_naive(ts)
        if lo <= at <= hi and isinstance(d.get("observed_level"), (int, float)):
            events.append({"at": at, "level": int(d["observed_level"]),
                           "prior": d.get("commanded_level"), "via": "bed"})
    marks = ",".join("?" * len(REPLAYED_COMMANDS))
    for ts, kind, payload in conn.execute(
            f"SELECT ts, type, payload FROM commands WHERE type IN ({marks}) ORDER BY id",
            REPLAYED_COMMANDS):
        try:
            at = _local_naive(ts)
        except ValueError:
            continue
        if not lo <= at <= hi:
            continue
        p = _json(payload)
        if kind not in ("set_temp", "nudge_temp"):
            commands.append({"at": at, "type": kind, "payload": p})
            continue
        mine = next((e for e in events if abs((e["at"] - at).total_seconds()) <= 90), None)
        if mine is not None:
            events.remove(mine)
        target = p.get("target_f")
        if kind == "nudge_temp":
            base = p.get("from_f")
            if base is None and mine is not None and isinstance(mine.get("prior"), (int, float)):
                base = f_of(int(mine["prior"]))
            target = None if base is None else float(base) + float(p.get("delta_f") or 0.0)
        if target is None and mine is not None:
            target = f_of(mine["level"])
        changes.append({"at": at, "via": "app", "target_f": target,
                        "delta_f": float(p.get("delta_f") or 0.0),
                        "manual": bool(p.get("manual")),
                        "prior": mine.get("prior") if mine else None})
    return sorted(changes + events, key=lambda c: c["at"]), commands


def recorded_nights(conn, limit: int, f_of) -> list:
    """The last ``limit`` usable nights, newest first."""
    nights = []
    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT night_date FROM raw_samples WHERE night_date IS NOT NULL "
        "ORDER BY night_date DESC LIMIT ?", (limit * 3,))]
    for date in dates:
        if len(nights) >= limit:
            break
        rows = []
        for r in conn.execute(
                "SELECT ts, sample_ts, stage, stage_confidence, heart_rate, hrv, "
                "respiratory_rate, movement, presence, room_temp_f, commanded_level, "
                "controller_state FROM raw_samples WHERE night_date=?", (date,)):
            row = dict(zip(("ts", "sample_ts", "stage", "stage_confidence", "heart_rate", "hrv",
                            "respiratory_rate", "movement", "presence", "room_temp_f",
                            "commanded_level", "state"), r))
            try:
                row["at"] = _local_naive(row.pop("sample_ts") or row["ts"])
            except ValueError:
                continue
            rows.append(row)
        rows.sort(key=lambda r: r["at"])
        session = [r for r in rows if r.get("state") not in (None, "", "idle")]
        if len(session) < 100:
            continue
        start, end = session[0]["at"], min(session[-1]["at"],
                                           session[0]["at"] + timedelta(hours=12))
        if end - start < timedelta(hours=3):
            continue
        changes, commands = _hand_changes(conn, start - timedelta(minutes=30), end, f_of)
        nights.append({"label": str(date), "synthetic": False, "start": start, "end": end,
                       "frames": [r for r in rows if start <= r["at"] <= end],
                       "state": session[0]["state"], "changes": changes, "commands": commands})
    return nights


# ------------------------------------------------------------------ built-in nights
def _frames(start, minutes):
    """A plain made-up night: 90 minute cycles of light, deep and REM."""
    out = []
    for k in range(minutes):
        c = k % 90
        stage = ("awake" if k < 15 else "light" if c < 25 else "deep" if c < 55
                 else "light" if c < 70 else "rem")
        out.append({"at": start + timedelta(minutes=k), "stage": stage, "stage_confidence": 0.7,
                    "heart_rate": 68.0 if k < 15 else 56.0 + (k % 7) * 0.5, "hrv": 45.0,
                    "respiratory_rate": 14.0, "movement": 0.2 if k < 15 else 0.02,
                    "presence": 1})
    return out


def synthetic_nights(now) -> list:
    """Bedtime; a warm start and then cooler and cooler changes (the shape of 2026-12-23); a
    warm choice that Autopilot takes back after its hour. No personal data."""
    start = (now - timedelta(days=1)).replace(hour=23, minute=0, second=0, microsecond=0)

    def night(label, minutes, hand):
        changes = [{"at": start + timedelta(minutes=m), "via": via, "prior": None, **what}
                   for m, via, what in hand]
        return {"label": label, "synthetic": True, "start": start,
                "end": start + timedelta(minutes=minutes), "frames": _frames(start, minutes),
                "state": "induction", "changes": changes, "commands": []}

    return [
        night("synthetic-bedtime", 100, []),
        # "was": where the night had the bed when the change was made (-45 is 71F)
        night("synthetic-cooled", 350, [
            (40, "app", {"level": 30}), (43, "app", {"level": -40}),
            (170, "app", {"was": -45, "level": -60}), (172, "app", {"level": -68}),
            (185, "bed", {"level": -75}), (217, "app", {"level": -80})]),
        night("synthetic-warmed", 250, [(90, "app", {"level": 0})]),
    ]


# ------------------------------------------------------------------ one night on the daemon
def _product_error(exc) -> bool:
    """Raised by the software under test, not by this gate."""
    frames = traceback.extract_tb(exc.__traceback__)
    return bool(frames) and os.path.abspath(frames[-1].filename) != _HERE


class Findings:
    def __init__(self) -> None:
        self.items = []
        self.hand_changes = 0
        self.auto_commands = 0

    def add(self, rule, night, at=None, detail=""):
        if not any(i["rule"] == rule and i["night"] == night for i in self.items):
            self.items.append({"rule": rule, "night": night,
                               "at": at.isoformat(timespec="seconds") if at else None,
                               "detail": detail})


def _stub_outside_world(daemon) -> None:
    """Lights, plugs, phone alarms, backups and file imports are not what is being judged."""
    def nothing(*a, **k):
        return None

    async def nothing_async(*a, **k):
        return None
    for name in ("_refresh_hue", "_refresh_wake_plug", "_push_light", "_hue_therapy",
                 "_hue_evening", "_drive_dawn", "_maybe_phone_alarm", "_tend_phone_alarm",
                 "_start_sunrise", "_poll_health_drop", "_check_failure_alerts", "_maybe_backup",
                 "_tend_path_light", "_hue_async", "_maybe_scan_for_plug",
                 "_maybe_relocate_plug", "_log"):
        if hasattr(daemon, name):
            setattr(daemon, name, nothing)
    for name in ("_watch_sync_backfill", "_eight_backfill"):
        if hasattr(daemon, name):
            setattr(daemon, name, nothing_async)


class Replay:
    def __init__(self, night, repo, clock, findings, limit, deadline):
        self.night, self.repo, self.clock, self.found = night, repo, clock, findings
        self.limit_f, self.limit_fails = limit
        self.morning_limit_f = None
        self.deadline = deadline
        self.cap_f, self._chain = None, None
        self.hand_level = None
        self.watch = None                    # the change by hand being checked
        self.history = []                    # (time, bed target)
        self.excused_until = night["start"] + timedelta(minutes=15)  # a big move has a cause
        self.last_state = None
        self.differences = []

    # -- what is commanded ----------------------------------------------------------
    def _on_write(self, now, level, before):
        d, night = self.daemon, self.night["label"]
        by_hand = d._app_hold_active() or d._user_override_active(now)
        if by_hand or d.mode != "auto" or abs(level - before) < 1:
            return
        self.found.auto_commands += 1
        f = float(self.f_of(level))
        state = d.cycle.controller.sm.state
        waking = state.value == "wake_window"
        if state.value != self.last_state:                  # falling asleep, waking: a cause
            self.last_state = state.value
            self.excused_until = max(self.excused_until, now + timedelta(minutes=10))
        limit_f = self.limit_f
        if limit_f and self.morning_limit_f and 3.5 <= now.hour + now.minute / 60.0 < 12.0:
            limit_f = max(limit_f, self.morning_limit_f)       # Auto's own, warm_limit.py
        if limit_f and level > self.level_of(limit_f) + 1:
            detail = f"{f:.1f}F against a limit of {limit_f:.1f}F"
            rule = ("wake_ramp_above_limit" if waking else
                    "auto_above_limit" if self.limit_fails else "auto_well_above_neutral")
            self.found.add(rule, night, now, detail)
        cap = None
        begun = getattr(d.cycle.controller, "morning_begun_at", None)
        if begun is not None and self._chain and self._chain["at"] < begun:
            self.cap_f, self._chain = None, None     # the evening's cooling ends (controller)
        if self.cap_f is not None:           # cooling is never pushed under the night's own floor
            cap = max(self.cap_f, float(d.cfg.tunables.maintenance_floor_f))
        if cap is not None and not waking and f > cap + 0.6:
            self.found.add("warmer_than_fled", night, now,
                           f"{f:.1f}F after turning down from {cap:.1f}F")
        then = [lv for t, lv in self.history if now - t <= timedelta(minutes=10)]
        if then and abs(level - then[0]) > 10 and now >= self.excused_until \
                and state.value == "maintenance":      # induction and waking are designed steps
            self.found.add("fast_auto_move", night, now, f"{then[0]} -> {level}")

    def _note_cooling(self, now, prior, level):
        """What Auto may not go above for the rest of the night."""
        prior_f, chosen_f = float(self.f_of(prior)), float(self.f_of(level))
        if level > prior:
            self.cap_f, self._chain = None, None        # the latest hand wins
            return
        if level == prior:
            return
        c, fled = self._chain, prior_f
        if c and (now - c["at"]).total_seconds() <= COOL_CHAIN_GAP_MIN * 60 \
                and prior_f <= c["last_f"] + 1.0:
            fled = c["fled_f"]
        self._chain = {"fled_f": fled, "last_f": chosen_f, "at": now}
        self.cap_f = fled if self.cap_f is None else min(self.cap_f, fled)

    async def _change_by_hand(self, change):
        d, bed, now = self.daemon, self.bed, self.clock.t
        if change["via"] == "bed" and d._app_hold_active():
            return      # a temperature set in our app outranks the Pod for its window, on purpose
        thermal = d.cycle.controller.thermal
        if "was" in change:                              # built-in nights only
            bed._advance()
            bed.target = d._last_commanded_level = change["was"]
        before = bed.target
        if "level" in change:
            level = change["level"]
        elif change.get("target_f") is not None:
            level = int(thermal.to_level(self.cs.clamp_temp(change["target_f"])))
        else:                                            # a nudge with no recorded start
            level = int(thermal.to_level(self.cs.clamp_temp(
                float(self.f_of(before)) + change.get("delta_f", 0.0))))
        prior = change.get("prior")
        prior = int(prior) if isinstance(prior, (int, float)) else before
        self.found.hand_changes += 1
        self.hand_level = level
        self.excused_until = now + timedelta(minutes=15)
        self._note_cooling(now, prior, level)
        tunables = d.cfg.tunables
        minutes = float(d._app_hold_minutes())
        if change["via"] == "app":
            payload = {"target_f": float(self.f_of(level)), "source": "ios"}
            if change.get("manual"):
                payload["manual"] = True
            self.bridge.enqueue_command(self.repo.conn, "set_temp", payload)
            await d.command_tick()
        else:
            # on the replayed bed this can be a level we wrote ourselves a while ago, which
            # nothing can tell from our own echo: then the change cannot be judged
            unclear = d._ours_recently(level, now)
            bed._advance()
            bed.target, bed.off = level, False
            # far below your range at night a change on the Pod is held for less, on purpose
            minutes = min(minutes, float(getattr(tunables, "night_cold_hold_min", minutes)))
            if unclear or not d._session_running():
                self.watch = None
                return
        self.watch = {"level": level, "at": now, "until": now + timedelta(minutes=minutes)}
        self.excused_until = max(self.excused_until,
                                 self.watch["until"] + timedelta(minutes=15))

    def _check_hand(self):
        w, now = self.watch, self.clock.t
        if w is None:
            return
        if now >= w["until"]:
            self.watch = None
            return
        age = (now - w["at"]).total_seconds()
        on_bed = not self.bed.off and abs(self.bed.target - w["level"]) < 3
        if not on_bed and age >= 60:
            rule = "hand_not_held" if w.get("seen") else "hand_not_commanded"
            self.found.add(rule, self.night["label"], now,
                           f"set {w['level']} at {w['at']:%H:%M}, bed at {self.bed.target}")
            self.watch = None
        elif on_bed:
            w["seen"] = True

    # -- the run ----------------------------------------------------------------------
    async def _guarded(self, what, coro_or_fn):
        try:
            result = coro_or_fn()
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:
            if not _product_error(exc):
                raise
            where = traceback.extract_tb(exc.__traceback__)[-1]
            self.found.add("control_loop_error", self.night["label"], self.clock.t,
                           f"{what}: {type(exc).__name__} at {Path(where.filename).name}:"
                           f"{where.lineno}")

    async def run(self, make_daemon):
        night, clock = self.night, self.clock
        clock.t = night["start"] - timedelta(minutes=1)
        self.daemon = d = make_daemon(night)
        if d is None:
            return
        self.bed.on_write = self._on_write
        changes = list(night["changes"])
        commands = list(night["commands"])
        clock.t = night["start"]
        frames = night["frames"]
        first = frames[0] if frames else {}
        if isinstance(first.get("commanded_level"), int):
            self.bed.target, self.bed.level = first["commanded_level"], first["commanded_level"]

        # what is on the bed as the night opens is ours, not a hand to be honoured for an hour
        d._last_commanded_level, d._last_command_at = self.bed.target, clock.t
        d._our_levels = [(self.bed.target, clock.t)]

        def start_session():
            if night["state"] == "induction":
                d._start_induce()
            else:
                d.cycle.controller.restore_session_state(
                    "maintenance", clock.t - timedelta(hours=1), None)
        await self._guarded("session start", start_session)
        next_control = clock.t
        row = 0
        while clock.t <= night["end"] and _time.monotonic() < self.deadline:
            now = clock.t
            while commands and commands[0]["at"] <= now:
                c = commands.pop(0)
                if c["type"] in ENDS_A_HOLD:
                    self.watch = None
                self.excused_until = now + timedelta(minutes=15)

                async def send(c=c):
                    self.bridge.enqueue_command(self.repo.conn, c["type"], c["payload"])
                    await d.command_tick()
                await self._guarded(c["type"], send)
            while changes and changes[0]["at"] <= now:
                self.watch = None                       # replaced by the newer one
                change = changes.pop(0)
                await self._guarded("change by hand", lambda: self._change_by_hand(change))
            if now >= next_control:
                next_control = now + timedelta(seconds=60)
                await self._guarded("control tick", d.control_tick)
                if not d._session_running():
                    self.watch = None
                while row + 1 < len(frames) and frames[row + 1]["at"] <= now:
                    row += 1
                ran = frames[row].get("commanded_level") if frames else None
                if ran is not None and d.mode == "auto" and not d._user_override_active(now):
                    self.differences.append(abs(self.bed.target - ran))
            elif getattr(d, "_hold_look_due", None) is not None and d._hold_look_due():
                await self._guarded("hold tick", d.hold_tick)
            self._check_hand()
            self.history.append((now, self.bed.target))
            self.history = self.history[-21:]
            clock.t = now + timedelta(seconds=STEP_S)
        if self.differences and statistics.mean(self.differences) > 20:
            self.found.add("differs_from_recorded", night["label"], None,
                           f"{statistics.mean(self.differences):.0f} levels apart on average")


# ------------------------------------------------------------------ the gate
def _copy_database(source: str, dest: str, deadline: float) -> None:
    need = sum(os.path.getsize(p) for p in (source, source + "-wal") if os.path.exists(p))
    if shutil.disk_usage(os.path.dirname(dest)).free < need * 1.3 + SPARE_DISK:
        raise OSError("too little free disk for a copy of the database")

    def patience(status, remaining, total):
        if _time.monotonic() > deadline:
            raise TimeoutError("copying the database took the whole time budget")

    src = sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    dst = sqlite3.connect(dest)
    try:
        # Read from one snapshot. Without it every write by the daemon or the API starts the
        # copy again from the first page, and on the box it never finished (2026-12-25). The
        # database is in WAL mode, so a reader's snapshot holds no writer back.
        src.execute("BEGIN")
        src.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        src.backup(dst, pages=COPY_PAGES, progress=patience)
    finally:
        dst.close()
        src.close()


def _morning_limit(conn) -> "float | None":
    """The higher limit toward morning, or None in software from before it."""
    try:
        from sleepctl.controller import warm_limit
        return warm_limit.read_morning(conn)
    except (ImportError, AttributeError):
        return None


def _warm_limit(conn, neutral_f: float) -> "tuple[float, bool]":
    """(limit in water °F, whether going over it fails). 0 = switched off. Read the way the
    software itself reads it (its default included)."""
    try:
        from sleepctl.controller import warm_limit
    except ImportError:                       # software from before the setting existed
        return neutral_f + 4.0, False
    return warm_limit.read(conn), True


@contextlib.contextmanager
def _learned_once():
    """What the daemon learns from the whole history when it starts and when a night begins is
    worked out once for the run, not twice per replayed night: on the box that took the time the
    recorded nights were to be replayed in (2026-12-25: two built-in nights, no recorded one)."""
    from sleepctl.analysis import wake_patterns
    from sleepctl.learning import circadian_model, wake_causation
    saved = []

    def once(fn):
        kept = []

        def call(*a, **k):
            if not kept:
                kept.append(fn(*a, **k))
            return _copy.deepcopy(kept[0])
        return call

    def swap(module, name, value):
        saved.append((module, name, getattr(module, name)))
        setattr(module, name, value)
    try:
        for module, name in ((wake_patterns, "wake_analysis_report"),
                             (wake_causation, "awakening_precursor_profile")):
            swap(module, name, once(getattr(module, name)))
        # runs on a thread of its own and only matters from the next day on
        swap(circadian_model, "refresh_in_background", lambda *a, **k: False)
        yield
    finally:
        for module, name, value in reversed(saved):
            setattr(module, name, value)


@contextlib.contextmanager
def _isolated(work: str):
    """Point everything that finds files from the environment at the scratch directory."""
    drop = os.path.join(work, "health-drop")
    os.makedirs(drop, exist_ok=True)
    env = {"SLEEPCTL_DB": os.path.join(work, "replay.db"), "APPLE_HEALTH_DIR": drop}
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    settings = None
    try:
        from app.config import settings
        saved_path = settings.db_path
        object.__setattr__(settings, "db_path", env["SLEEPCTL_DB"])
        yield env["SLEEPCTL_DB"]
    finally:
        if settings is not None:
            object.__setattr__(settings, "db_path", saved_path)
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _import_software():
    for extra in (str(ROOT / "dashboard" / "daemon"), str(ROOT / "dashboard" / "api"), str(ROOT)):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    with contextlib.redirect_stdout(io.StringIO()):
        import live_daemon
        import command_spec
        from app import bridge, db
    return live_daemon, command_spec, bridge, db


def run_gate(db_path: str, nights: int = 7, budget_s: float = 90.0) -> dict:
    began = _time.monotonic()
    deadline = began + budget_s * 0.85
    live_daemon, cs, bridge, db = _import_software()
    from sleepctl.config import AppConfig
    from sleepctl.controller.calibration import fahrenheit_to_level, level_to_fahrenheit
    from sleepctl.controller.thermal_latency import ThermalLatencyModel
    from sleepctl.models import SensorFrame, SleepStage
    from sleepctl.storage.repository import Repository

    found, clock = Findings(), Clock()
    done = {"recorded": 0, "synthetic": 0}
    for stale in Path(tempfile.gettempdir()).glob("sleepctl-replay-*"):
        # a run killed on its time limit leaves its copy of the database behind
        if _time.time() - stale.stat().st_mtime > 600:
            shutil.rmtree(stale, ignore_errors=True)
    work = tempfile.mkdtemp(prefix="sleepctl-replay-")
    repo = None
    try:
        with _isolated(work) as copy:
            if db_path and os.path.isfile(db_path):
                try:
                    _copy_database(db_path, copy, began + budget_s * COPY_SHARE)
                except (OSError, sqlite3.Error) as exc:      # TimeoutError is an OSError
                    # the built-in nights can still be judged, on an empty database
                    found.add("copy_timed_out" if isinstance(exc, TimeoutError)
                              else "copy_failed", "gate", None, type(exc).__name__)
                    for part in ("", "-wal", "-shm", "-journal"):
                        with contextlib.suppress(FileNotFoundError):
                            os.remove(copy + part)
            copied = _time.monotonic()
            db.init_schema(copy)
            repo = Repository(copy, ensure_schema=False)
            conn = repo.conn
            conn.execute("PRAGMA synchronous=OFF")
            for key in OUTSIDE_KEYS:
                conn.execute("DELETE FROM settings_kv WHERE key=?", (key,))
            conn.execute("DELETE FROM push_subscriptions")
            conn.commit()
            built_in = synthetic_nights(_RealDatetime.now())
            recorded = recorded_nights(conn, nights, level_to_fahrenheit)
            # the short bedtime, then the latest real night: a slow computer may do no more
            todo = built_in[:1] + recorded[:1] + built_in[1:] + recorded[1:]
            latency = ThermalLatencyModel.from_repo(repo)
            loop = asyncio.new_event_loop()
            try:
                with no_network(), simulated_clock(clock), _learned_once(), \
                        contextlib.redirect_stdout(io.StringIO()):
                    for night in todo:
                        if _time.monotonic() >= deadline:
                            found.add("out_of_time", "gate")
                            break
                        replay = _replay_one(night, repo, clock, found, deadline, latency,
                                             (live_daemon, cs, bridge), AppConfig, SensorFrame,
                                             SleepStage, level_to_fahrenheit,
                                             fahrenheit_to_level)
                        loop.run_until_complete(replay)
                        if _time.monotonic() >= deadline:
                            found.add("out_of_time", "gate")
                        else:
                            done["synthetic" if night["synthetic"] else "recorded"] += 1
            finally:
                loop.close()
    finally:
        if repo is not None:
            repo.close()
        gc.collect()             # Windows cannot delete a database something still holds open
        shutil.rmtree(work, ignore_errors=True)
    if done["recorded"] < MIN_USABLE_NIGHTS:
        found.add("few_usable_nights", "gate", None, f"{done['recorded']} recorded")
    failed = sorted({i["rule"] for i in found.items if i["rule"] in FAIL_RULES})
    warned = sorted({i["rule"] for i in found.items if i["rule"] not in FAIL_RULES})
    return {
        "verdict": "FAIL" if failed else "WARN" if warned else "PASS",
        "rules": failed + warned,
        "counts": {"fail": sum(i["rule"] in FAIL_RULES for i in found.items),
                   "warn": sum(i["rule"] not in FAIL_RULES for i in found.items),
                   "recorded_nights": done["recorded"], "synthetic_nights": done["synthetic"],
                   "hand_changes": found.hand_changes, "auto_commands": found.auto_commands,
                   "start_s": round(copied - began), "all_s": round(_time.monotonic() - began)},
        "seconds": round(_time.monotonic() - began, 1),
        "details": found.items,
    }


async def _replay_one(night, repo, clock, found, deadline, latency, software, AppConfig,
                      SensorFrame, SleepStage, f_of, level_of):
    live_daemon, cs, bridge = software
    conn = repo.conn
    for key in NIGHT_KEYS:
        conn.execute("DELETE FROM settings_kv WHERE key=?", (key,))
    conn.execute("UPDATE commands SET status='applied' WHERE status='pending'")
    conn.execute("DELETE FROM runtime_state")
    conn.commit()
    replay = Replay(night, repo, clock, found, (0.0, False), deadline)
    replay.f_of, replay.level_of, replay.cs, replay.bridge = f_of, level_of, cs, bridge
    replay.bed = bed = ReplayBed(clock, latency, night["frames"], SensorFrame, SleepStage, f_of)

    def make_daemon(night):
        try:
            d = live_daemon.LiveDashboardDaemon(AppConfig.default(), bed, repo, dry_run=False,
                                                verbose=False)
        except Exception as exc:
            if not _product_error(exc):
                raise
            found.add("control_loop_error", night["label"], None,
                      f"daemon start: {type(exc).__name__}")
            return None
        _stub_outside_world(d)
        replay.limit_f, replay.limit_fails = _warm_limit(
            conn, float(d.cycle.controller.thermal.profile.neutral_f))
        replay.morning_limit_f = _morning_limit(conn)
        return d

    await replay.run(make_daemon)


def against_baseline(report: dict, path: str) -> dict:
    """Rules the running software already breaks on the recorded nights only warn. The baseline
    moves only when the update is let through, and forgets a rule only when every recorded night
    was judged: a run that got through few of them would make old breaks look new next time."""
    built_in = {i["rule"] for i in report["details"]
                if i["rule"] in FAIL_RULES and i["night"].startswith("synthetic-")}
    broken = {i["rule"] for i in report["details"]
              if i["rule"] in FAIL_RULES and not i["night"].startswith("synthetic-")}
    try:
        known = set(json.loads(Path(path).read_text(encoding="utf-8"))["rules"])
    except Exception:
        known = None                                   # the first run here
    new = built_in | (broken - known if known is not None else set())
    report = dict(report, counts=dict(report["counts"], already_broken=len(broken - new)))
    if new:
        report["verdict"] = "FAIL"
    else:
        if broken:
            report["verdict"] = "WARN"
        if "out_of_time" in report["rules"]:
            broken = broken | (known or set())
        if report["counts"]["recorded_nights"]:
            Path(path).write_text(json.dumps({"rules": sorted(broken)}), encoding="utf-8")
    return report


def published(report: dict) -> dict:
    """What may leave the box: the verdict, counts and rule names."""
    return {"verdict": report["verdict"], "rules": report["rules"], "counts": report["counts"]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=os.environ.get("SLEEPCTL_DB", ""))
    ap.add_argument("--nights", type=int, default=7)
    ap.add_argument("--budget-s", type=float, default=90.0)
    ap.add_argument("--json", action="store_true", help="full detail (stays on this computer)")
    ap.add_argument("--baseline", help="which rules the running software already breaks")
    ap.add_argument("--result", help="write the publishable summary to this file")
    try:
        args = ap.parse_args(argv)
        report = run_gate(args.db, args.nights, args.budget_s)
        if args.baseline:
            report = against_baseline(report, args.baseline)
        if args.result:
            Path(args.result).write_text(json.dumps(published(report)), encoding="utf-8")
    except SystemExit as exc:                      # argparse: a bad call is not a verdict
        return 3 if exc.code else 0
    except BaseException:
        traceback.print_exc()          # its last line names the error: the watchdog reads the type
        return 3
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        c = report["counts"]
        print(f"replay gate: {report['verdict']} ({c['recorded_nights']} recorded and "
              f"{c['synthetic_nights']} built-in nights, {report['seconds']} s)"
              + (f": {', '.join(report['rules'])}" if report["rules"] else ""))
    return EXIT[report["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
