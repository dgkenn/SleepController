"""A temperature of its own for the other side of the bed.

Your side stays with the controller. The other side holds one temperature someone picked, with an
optional nightly on time and off time. Eight Sleep sets temperatures per PERSON, so this needs a
second person on that side; without one the same write would move your own side.

``mode``: ``split`` (its own temperature), ``match`` (the switch was turned off again: the other
side follows yours) or None (never used: the other side is never written). Pure logic; the
daemon does the I/O.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from typing import Optional

KV_KEY = "split_sides"
KV_SLEEP_SIDE = "sleep_side"
MODES = ("split", "match")
DEFAULT = {"mode": None, "temp_f": 80.0, "on": True, "on_at": None, "off_at": None,
           "set_at": None}


def _kv(conn, key):
    try:
        row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None


def _put(conn, key, value) -> None:
    conn.execute("INSERT INTO settings_kv (key, value) VALUES (?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
    conn.commit()


def load(conn) -> dict:
    rec = _kv(conn, KV_KEY)
    return {**DEFAULT, **{k: v for k, v in (rec or {}).items() if k in DEFAULT}} \
        if isinstance(rec, dict) else dict(DEFAULT)


def save(conn, cfg: dict, now: Optional[datetime] = None) -> dict:
    out = {k: cfg.get(k, DEFAULT[k]) for k in DEFAULT}
    out["set_at"] = (now or datetime.now()).isoformat(timespec="seconds")
    _put(conn, KV_KEY, out)
    return out


def sleep_side(conn) -> Optional[str]:
    v = _kv(conn, KV_SLEEP_SIDE)
    return v if v in ("left", "right") else None


def set_sleep_side(conn, side: Optional[str]) -> None:
    _put(conn, KV_SLEEP_SIDE, side if side in ("left", "right") else None)


def parse_clock(v) -> Optional[time]:
    try:
        h, m = str(v).split(":")
        return time(int(h), int(m))
    except Exception:
        return None


def _latest(at: time, now: datetime) -> datetime:
    """The most recent moment the clock read ``at``."""
    t = datetime.combine(now.date(), at)
    return t if t <= now else t - timedelta(days=1)


def wanted_on(cfg: dict, now: datetime) -> bool:
    """On or off right now: the newest of the switch itself, the on time and the off time."""
    try:
        when = datetime.fromisoformat(str(cfg.get("set_at")))
    except Exception:
        when = datetime.min
    on = bool(cfg.get("on", True))
    for key, value in (("on_at", True), ("off_at", False)):
        at = parse_clock(cfg.get(key)) if cfg.get(key) else None
        if at is None:
            continue
        t = _latest(at, now)
        if t > when:
            when, on = t, value
    return on


#: Seconds between tries once Eight Sleep has refused, and between ordinary repeats.
REFUSED_RETRY_S = 600.0
REPEAT_S = 45.0
OFF_TRIES = 4
DELTA = 3


class OtherSide:
    """What to send the other side, given what is wanted and what it reads.

    ``want`` is a level, or None for off. A change of ``sig`` (the setting itself) always sends.
    After the side has once shown what we asked, anything else on it was set there by hand and
    is left alone until the setting changes again."""

    def __init__(self) -> None:
        self.sig = None
        self.state = "waiting"
        self.detail: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self.sent_at: Optional[datetime] = None
        self.tries = 0
        self.taken = False
        self.by_hand = False
        self.refused_at: Optional[datetime] = None
        self.detail = None

    def forget(self) -> None:
        """Nobody to write for: the next chance to write is a fresh start."""
        self.sig = None
        self._reset()

    def step(self, sig, want: Optional[int], target, is_off: Optional[bool], now: datetime,
             keepalive_s: float = 3600.0) -> bool:
        """Take in one read; True when ``want`` should be sent now (then call ``sent``)."""
        if sig != self.sig:
            self.sig = sig
            self._reset()
            self.state = "sending"
            return True
        since = (now - self.sent_at).total_seconds() if self.sent_at else None
        if self.refused_at is not None:
            self.state = "refused"
            return (now - self.refused_at).total_seconds() >= REFUSED_RETRY_S
        num = isinstance(target, (int, float)) and not isinstance(target, bool)
        matches = (is_off is True) if want is None else (
            num and abs(int(target) - int(want)) < DELTA and (not is_off or abs(int(want)) < DELTA))
        if matches:
            self.taken, self.by_hand, self.tries = True, False, 0
            self.state = "off" if want is None else "ok"
            # our timed level lapses after a while: renew it at half-life
            return want is not None and (since is None or since >= keepalive_s)
        if self.taken:
            # It lapses to its own schedule only after keepalive_s; before that it was a person.
            self.by_hand = True
        if self.by_hand:
            self.state = "by_hand"
            return False
        self.state = "sending" if self.tries < OFF_TRIES else "not_following"
        if since is None:
            return True
        return since >= (REPEAT_S if self.tries < OFF_TRIES else REFUSED_RETRY_S)

    def sent(self, now: datetime) -> None:
        self.sent_at, self.refused_at, self.detail = now, None, None
        self.tries += 1

    def failed(self, exc: Exception, now: datetime) -> None:
        msg = str(exc)
        if any(c in msg for c in ("401", "402", "403", "404")):
            self.refused_at, self.state = now, "refused"
            self.detail = "Eight Sleep did not allow this account to set that side."
        else:
            self.state = "sending"
            self.detail = "Eight Sleep could not be reached; trying again."
