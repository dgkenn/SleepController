"""Did the bed take the temperature we sent it?

Every write goes to Eight Sleep's cloud, which answers "ok" before (and whether or not) the bed
follows. Until 2026-12-22 nobody checked: a tap whose effect was slow to show was read as "the
bed is back at the old level, so the change has ended" and cancelled, and a write that landed on
the other side of the bed was read as a hand switching the bed off, for an hour at a time.

This keeps one record per write -- what was asked, what the bed read just before -- and answers
two questions each tick: send it again? and is this disagreement just the bed not having heard
us (``unheard``), as opposed to a person changing it? Pure logic, no I/O.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

#: Levels of disagreement still counted as "taken" (the pod guard's own tolerance).
DELTA = 3
#: Seconds a write gets before it is sent again, and how many quick repeats it gets.
RETRY_AFTER_S = 45.0
QUICK_RETRIES = 3
#: After those, the bed is "not following": keep trying, but only this often.
SLOW_RETRY_S = 600.0


def _num(v) -> Optional[int]:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class BedDelivery:
    def __init__(self) -> None:
        self.level: Optional[int] = None      # what we asked for; None = nothing outstanding
        self.state = "idle"                   # idle | pending | ok | failed
        self.since: Optional[datetime] = None
        self.last_sent: Optional[datetime] = None
        self.retries = 0
        self.before = (None, None)            # (target, side off) read just before the write
        self.seen = (None, None)              # the newest read

    def clear(self) -> None:
        self.level, self.state, self.since, self.last_sent = None, "idle", None, None
        self.retries, self.before = 0, (None, None)

    def sent(self, level: int, now: datetime, retry: bool = False) -> None:
        level = int(level)
        if retry and self.level == level:
            self.last_sent = now
            self.retries += 1
            return
        open_ = self.state in ("pending", "failed")
        if not open_:
            self.before = self.seen
        if not (open_ and self.level == level):
            # a new level starts its own count; a bed already known not to follow stays known
            self.since = now if self.state != "failed" else self.since
            self.retries = 0 if self.state != "failed" else self.retries
        if self.state != "failed":
            self.state = "pending"
        self.level, self.last_sent = level, now

    def resync(self, level: Optional[int], now: datetime) -> None:
        """The side we read has changed: what it holds now is nobody's instruction to us."""
        if level is None:
            self.clear()
            return
        self.level, self.state, self.since = int(level), "pending", now
        self.before, self.retries, self.last_sent = self.seen, 0, None

    def see(self, target, side_off: Optional[bool], now: datetime) -> Optional[str]:
        """Take in one read. Returns "confirmed", "retry", "failed" (once) or None."""
        t = _num(target)
        self.seen = (t, side_off)
        if self.level is None or self.state not in ("pending", "failed"):
            return None
        if t is not None and abs(t - self.level) < DELTA and (not side_off or abs(self.level) < DELTA):
            was, self.state = self.state, "ok"
            self.retries = 0
            return "recovered" if was == "failed" else "confirmed"
        if not self.unheard(t, side_off):
            # neither ours nor what was there before: a person. The pod guard decides.
            if self.before != (None, None) and self.before[1] is not None:
                self.clear()
            return None
        waited = (now - self.last_sent).total_seconds() if self.last_sent else RETRY_AFTER_S
        if self.state == "pending" and self.retries >= QUICK_RETRIES and waited >= RETRY_AFTER_S:
            self.state = "failed"
            return "failed"
        every = SLOW_RETRY_S if self.state == "failed" else RETRY_AFTER_S
        return "retry" if waited >= every else None

    def unheard(self, target, side_off: Optional[bool]) -> bool:
        """The bed still reads what it read BEFORE our write: it has not heard us yet."""
        if self.level is None or self.state not in ("pending", "failed"):
            return False
        was_target, was_off = self.before
        if side_off:
            return was_off is True
        t = _num(target)
        return (t is not None and was_target is not None and abs(t - was_target) < DELTA
                and abs(t - self.level) >= DELTA)

    def summary(self) -> dict:
        return {"state": self.state, "asked_level": self.level,
                "bed_target_level": self.seen[0], "side_off": self.seen[1],
                "since": self.since.isoformat() if self.since else None,
                "retries": self.retries}
