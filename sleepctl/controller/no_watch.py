"""No-Watch mode: sleep onset and awakenings from the bed's own live feed (docs/NO_WATCH.md).

On a night with no heart rate from any source the controller follows the learned curve with the
sleep onset ASSUMED (bed entry + your median latency: ``SleepController._curve_tick``). The Pod's
own live feed (``sleepctl/adapters/eight_live.py``: movement, presence and breathing every few
seconds, whatever the Watch does) can replace that guess with evidence, conservatively:

* ONSET: ``SUSTAIN_MIN`` unbroken minutes of stillness, the bed occupied, and steady breathing
  that is not faster than where it began. Never earlier than ``MIN_AFTER_ENTRY_MIN`` after bed
  entry; the controller never waits past the assumed time + ``LATE_MARGIN_MIN`` (and "clearly
  awake" at the assumed time delays it by at most that margin).
* AWAKENINGS: a SUSTAINED burst of movement (``BURST_MOVING`` of the last ``BURST_WINDOW``
  minutes, after real sleep), or leaving the bed for ``PRESENCE_GONE_MIN`` and coming back. A
  single roll is nothing. At most one per ``REFRACTORY_MIN``.
* Quiet, short or stale feed: no call at all, and the night is exactly today's curve.
* A shared bed (the other side has its own person): the movement covers the whole bed, so no
  awakening is ever reported from it and "clearly awake" never delays onset.

This module is PURE: it is fed one :class:`Epoch` a minute and answers questions about them. The
controller and the replay report (``sleepctl/eval/no_watch_replay.py``) use the same code, so what
the replay measures is what the live night would have done. NO sleep staging comes from this.

Whether the controller ACTS on it is a separate decision (:func:`acting`): the config switch
``no_watch_mode`` is ``auto`` (shadow, logging only, until the replay on the box's own nights has
beaten the assumed-onset baseline by the stated margin), ``on`` or ``off``.
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional

#: an epoch needs this many seconds of live feed to count (else it is a gap)
MIN_EPOCH_S = 40
#: a second with a sample this high is real movement (eight_live.MOVE_SECOND); this many of them
#: in an epoch make it a MOVING epoch
MOVING_SECONDS = 3
#: below this mean activity (0..1) an epoch with no moving second is STILL (a sleeper reads
#: 0.002-0.004; breathing alone never reaches this)
STILL_MEAN = 0.04

MIN_AFTER_ENTRY_MIN = 5
SUSTAIN_MIN = 10
LATE_MARGIN_MIN = 10
#: the feed's newest epoch must be this fresh for any call
STALE_S = 180.0
#: epochs further apart than this are not one unbroken run
MAX_GAP_S = 100.0
#: breathing evidence for onset
BREATH_MIN_ESTIMATES = 5
BREATH_MIN_REGULARITY = 0.25
BREATH_MAX_STD = 1.5
BREATH_MAX_ABOVE_START = 1.0
BREATH_MAX_RATE = 20.0
#: "clearly awake" at the assumed time: this many moving epochs among the last 6
AWAKE_MOVING_OF_6 = 3

BURST_WINDOW = 4
BURST_MOVING = 3
#: ...preceded by real sleep: this many still/minor epochs among the 10 before the window
BURST_PRIOR_QUIET = 5
REFRACTORY_MIN = 20
PRESENCE_GONE_MIN = 4

_KEEP = 720                     # twelve hours of epochs


@dataclass
class Epoch:
    """One minute of the bed's live feed (``eight_live.LiveState.epoch`` + presence + breathing)."""
    ts: datetime                # END of the minute, naive local
    n_s: int                    # seconds of feed in it
    moving_s: int               # seconds with a real movement sample
    active_s: int
    mean: float                 # mean activity, 0..1
    present: Optional[bool]
    breath_rate: Optional[float] = None
    breath_reg: Optional[float] = None


@dataclass
class OnsetCall:
    status: str                 # "asleep" | "awake" | "unknown"
    at: Optional[datetime] = None            # when sleep began (asleep only)
    confirmed_at: Optional[datetime] = None  # when the evidence was complete
    reason: str = ""


@dataclass
class Awakening:
    ts: datetime                # when it began (the first moving minute / the return)
    detected_at: datetime       # when the evidence was complete
    kind: str                   # "movement" | "presence"


def classify(e: Epoch) -> str:
    if e.n_s < MIN_EPOCH_S:
        return "gap"
    if e.present is False:
        return "empty"
    if e.moving_s >= MOVING_SECONDS:
        return "moving"
    if e.moving_s == 0 and e.mean < STILL_MEAN:
        return "still"
    return "minor"


class NoWatchDetector:
    def __init__(self) -> None:
        self._eps: deque = deque(maxlen=_KEEP)

    def reset(self) -> None:
        self._eps.clear()

    def add(self, ep: Epoch) -> None:
        if self._eps and ep.ts <= self._eps[-1].ts:
            return
        self._eps.append(ep)

    @property
    def last_ts(self) -> Optional[datetime]:
        return self._eps[-1].ts if self._eps else None

    def fresh(self, now: datetime) -> bool:
        last = self.last_ts
        return last is not None and 0.0 <= (now - last).total_seconds() <= STALE_S

    # ------------------------------------------------------------------ onset
    def _since(self, entry: datetime) -> List[Epoch]:
        return [e for e in self._eps if e.ts > entry]

    def _onset_window(self, entry: datetime) -> Optional[tuple]:
        eps = self._since(entry)
        starts = [e for e in eps if e.breath_rate is not None][:5]
        baseline = (statistics.median(e.breath_rate for e in starts)
                    if len(starts) >= 3 else None)
        n = SUSTAIN_MIN
        for i in range(0, len(eps) - n + 1):
            w = eps[i:i + n]
            if any((b.ts - a.ts).total_seconds() > MAX_GAP_S for a, b in zip(w, w[1:])):
                continue
            kinds = [classify(e) for e in w]
            if any(k in ("gap", "empty", "moving") for k in kinds) or kinds.count("minor") > 1:
                continue
            if all(e.present is None for e in w):
                continue
            rates = [e.breath_rate for e in w if e.breath_rate is not None]
            regs = [e.breath_reg for e in w if e.breath_rate is not None and e.breath_reg is not None]
            if len(rates) < BREATH_MIN_ESTIMATES or not regs:
                continue
            if statistics.median(regs) < BREATH_MIN_REGULARITY:
                continue
            if statistics.pstdev(rates) > BREATH_MAX_STD:
                continue
            med = statistics.median(rates)
            cap = BREATH_MAX_RATE if baseline is None else min(BREATH_MAX_RATE,
                                                               baseline + BREATH_MAX_ABOVE_START)
            if med > cap:
                continue
            start = w[0].ts - timedelta(seconds=60)
            return start, w[-1].ts
        return None

    def onset_call(self, entry: datetime, assumed_at: datetime, now: datetime,
                   shared: bool = False) -> OnsetCall:
        """What the feed says about falling asleep. ``asleep`` carries when it began (never
        before ``entry + MIN_AFTER_ENTRY_MIN``); ``awake`` is only said at or after the assumed
        time and only inside its margin; everything else is ``unknown`` (the assumed time stands)."""
        margin = timedelta(minutes=LATE_MARGIN_MIN)
        if now > assumed_at + margin:
            return OnsetCall("unknown", reason="past the margin: the assumed time stands")
        if not self.fresh(now):
            return OnsetCall("unknown", reason="the bed's live feed is stale or absent")
        found = self._onset_window(entry)
        if found is not None:
            start, confirmed = found
            at = max(start, entry + timedelta(minutes=MIN_AFTER_ENTRY_MIN))
            at = min(at, assumed_at + margin)
            return OnsetCall("asleep", at=at, confirmed_at=confirmed,
                             reason=f"still, breathing steady since {at:%H:%M}")
        if now >= assumed_at and not shared:
            last = [classify(e) for e in list(self._eps)[-6:]]
            present = list(self._eps)[-1].present
            if last.count("moving") >= AWAKE_MOVING_OF_6 and present is not False:
                return OnsetCall("awake", reason="still moving at the assumed time")
        return OnsetCall("unknown", reason="no clear evidence yet")

    # ------------------------------------------------------------------ awakenings
    def awakenings(self, onset: Optional[datetime], shared: bool = False) -> List[Awakening]:
        """Every awakening the feed shows after ``onset``, oldest first. Idempotent (recomputed
        from the epochs), so the controller asks for the active one each tick."""
        if shared or onset is None:
            return []
        eps = list(self._eps)
        out: List[Awakening] = []
        last_detected: Optional[datetime] = None
        gone = 0
        kinds = [classify(e) for e in eps]
        for i, e in enumerate(eps):
            if e.ts <= onset:
                continue
            detected = None
            kind = None
            ts = e.ts
            # presence: away for a while, then back
            if kinds[i] == "empty":
                gone += 1
            else:
                if gone >= PRESENCE_GONE_MIN and e.present is True and kinds[i] != "gap":
                    detected, kind, ts = e.ts, "presence", e.ts
                gone = 0
            # a sustained burst of movement after real sleep
            if detected is None and i >= BURST_WINDOW - 1:
                w = range(i - BURST_WINDOW + 1, i + 1)
                if (all(eps[j].ts > onset for j in w)
                        and all((eps[j + 1].ts - eps[j].ts).total_seconds() <= MAX_GAP_S
                                for j in list(w)[:-1])
                        and sum(1 for j in w if kinds[j] == "moving") >= BURST_MOVING):
                    prior = [kinds[j] for j in range(max(0, i - BURST_WINDOW + 1 - 10),
                                                     i - BURST_WINDOW + 1)
                             if eps[j].ts > onset]
                    if sum(1 for k in prior if k in ("still", "minor")) >= BURST_PRIOR_QUIET:
                        first = next(j for j in w if kinds[j] == "moving")
                        detected, kind, ts = e.ts, "movement", eps[first].ts
            if detected is None:
                continue
            if (last_detected is not None
                    and detected - last_detected < timedelta(minutes=REFRACTORY_MIN)):
                continue
            last_detected = detected
            out.append(Awakening(ts=ts, detected_at=detected, kind=kind))
        return out


def onset_decision(call: "OnsetCall", assumed_at: datetime, now: datetime,
                   delayed: bool = False) -> tuple:
    """What the controller does about falling asleep when it may act on the feed:
    ``(leave_induction, onset_stamp, seen_by_bed, delayed)``. The one rule, shared with the replay
    report. ``asleep``: leave now, onset where the stillness began (never after the assumed time);
    ``awake`` at the assumed time: wait, and once the margin has passed leave with the onset
    where it actually was; anything else: the assumed time, as today."""
    margin = timedelta(minutes=LATE_MARGIN_MIN)
    if call.status == "asleep":
        return True, min(call.at, assumed_at), True, delayed
    if call.status == "awake":
        return False, assumed_at, False, True
    if delayed:
        return now >= assumed_at + margin, min(now, assumed_at + margin), False, True
    return now >= assumed_at, assumed_at, False, False


def acting(mode: str, gate: Optional[dict]) -> dict:
    """Which parts of the controller's behaviour may follow this module: ``{"onset", "awake"}``.
    ``off``: neither; ``on``: both; ``auto``: each only once the replay report on the box's own
    nights has passed for it (``gate``: ``{"onset": {"passed", "why"}, "awake": {...}}``)."""
    if mode == "on":
        return {"onset": True, "awake": True}
    if mode != "auto" or not isinstance(gate, dict):
        return {"onset": False, "awake": False}
    return {k: bool((gate.get(k) or {}).get("passed")) for k in ("onset", "awake")}


def epoch_from_live(live, ts: datetime, now: Optional[float] = None,
                    window_s: float = 60.0) -> Optional[Epoch]:
    """One :class:`Epoch` from an ``eight_live.LiveState`` (the daemon, every tick, and the replay
    report, once per simulated minute: the SAME function, so replay measures live behaviour).
    ``ts`` is the naive local end of the window; ``now`` the LiveState's clock (monotonic seconds
    live, receive time in a replay). None when the stream is not live."""
    try:
        e = live.epoch(now=now, window_s=window_s)
        if e is None:
            return None
        b = live.breathing(now=now)
        return Epoch(ts=ts, n_s=int(e["n_s"]), moving_s=int(e["moving_s"]),
                     active_s=int(e["active_s"]), mean=float(e["mean"]),
                     present=live.presence(now=now),
                     breath_rate=(float(b["rate"]) if b else None),
                     breath_reg=(float(b["regularity"]) if b else None))
    except Exception:
        return None
