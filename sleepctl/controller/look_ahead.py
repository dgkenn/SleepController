"""Steer on where the night is heading, not on where it is.

The water takes minutes to move and the skin about twelve more to feel it, while a sleep stage
often lasts ten to thirty: a move that answers the CURRENT stage mostly lands in the next one.
Three bounded moves act on what is expected when the bed arrives (docs/LOOK_AHEAD.md):

* ``anticipate``  you usually turn the bed cooler (or warmer) around this time
  (``learning.hand_pattern``): it starts early enough to be felt first. Needs no sleep stages.
* ``ahead_deep`` / ``ahead_rem``  the forecast says deep (cool) or REM (warm) at arrival. The
  step grows with the forecast's probability: nothing at 30%, half at 60%, all of it at 90%.
* ``protect``  confidently in deep sleep: a planned change waits for lighter sleep, at most
  ``PROTECT_MAX_MIN``.

Every move earns its place (``learning.steer_skill.policy``). ``watch`` and ``off``: decided and
logged, the bed does not move. ``trial``: on the night this experiment owns
(``learning.night_arbiter``) each episode is acted on or withheld by the toss of a coin. ``on``:
shown to help on you; one in four is still withheld on its own nights so it stays measured.

Your hand outranks all of it: nothing for ``HAND_QUIET_MIN`` after a change of yours, and never
against the direction of your latest one tonight. So do a predicted awakening, the wake-up and
the night's bounds (the offset passes through the same floor, ceiling, clamp and slew as any
target). No device I/O, no database.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional

from sleepctl.controller.stage_prior import CLASSES, bout_minutes, cycle_prior, normalize

MOVES = ("anticipate", "ahead_deep", "ahead_rem", "protect")
STATUSES = ("watch", "trial", "on", "off")

HAND_QUIET_MIN = 90.0
ANTICIPATE_MAX_F = 1.5
AHEAD_MAX_F = 1.0
#: the bed keeps what you usually ask for this long after the usual time
ANTICIPATE_AFTER_MIN = 60.0
#: how fast an offset may build or fade, °F a minute
RAMP_F_PER_MIN = 0.15
PROTECT_P, PROTECT_MAX_MIN = 0.7, 30.0
#: protect has nothing to do for a change smaller than this, and lets a large one through
PROTECT_MIN_F, PROTECT_LARGE_F = 0.3, 2.0
#: a forecast must point the same way this long before it becomes a move, and has this long a rest
PERSIST_MIN, REST_MIN = 5.0, 20.0
TRIAL_WITHHELD, ON_WITHHELD = 0.5, 0.25


def step_share(p: float) -> float:
    """How much of a step a probability is worth: 0 at 30%, half at 60%, all at 90%."""
    return max(0.0, min(1.0, (float(p) - 0.3) / 0.6))


def forecast(p_now: Optional[Dict[str, float]], lead_min: float, minutes_from_anchor: float,
             cycle_index: int = 0, *, cycle_min: float = 90.0,
             shares: Optional[Dict[str, float]] = None, trans=None) -> Optional[Dict[str, float]]:
    """P(stage) ``lead_min`` from now: each stage lasts on with exp(-lead / its mean bout), and
    what has moved on by then is where the sleep cycle would be."""
    p = normalize(p_now)
    if p is None:
        return None
    import math
    lead = max(0.0, float(lead_min))
    now_in = cycle_index + int(max(0.0, minutes_from_anchor) // max(60.0, cycle_min))
    prior = cycle_prior(max(0.0, minutes_from_anchor) + lead, cycle_index0=cycle_index,
                        cycle_min=cycle_min, shares=shares)
    out = dict.fromkeys(CLASSES, 0.0)
    for c in CLASSES:
        stay = math.exp(-lead / bout_minutes(c, trans, now_in))
        out[c] += p[c] * stay
        for k in CLASSES:
            out[k] += p[c] * (1.0 - stay) * prior.get(k, 0.0)
    return normalize(out)


def noon_min(now: datetime) -> float:
    """Minutes since noon, so that a night never wraps."""
    return ((now.hour * 60 + now.minute + now.second / 60.0) - 720.0) % 1440.0


class LookAhead:
    """One night's look-ahead. ``step`` once a tick; ``offset_f`` is what the bed should add."""

    def __init__(self, draw: Optional[Callable[[datetime, str], float]] = None) -> None:
        #: ``{move: {"status", ...}}`` and, for anticipate, ``"windows"`` (steer_skill.policy)
        self.policy: Dict[str, dict] = {}
        #: does tonight's experiment belong to this layer (learning.night_arbiter)?
        self.randomise = False
        self._draw = draw or _draw
        self.reset()

    def reset(self) -> None:
        self.offset_f = 0.0
        self.forecast_p: Optional[Dict[str, float]] = None
        self.lead_min: Optional[float] = None
        self.why: Optional[str] = None
        self.pending: List[dict] = []         # ledger events, taken by the control cycle
        self._ep: Dict[str, dict] = {}        # move -> running episode
        self._since: Dict[str, datetime] = {}  # forecast move -> pointing that way since
        self._rest: Dict[str, datetime] = {}
        self._at: Optional[datetime] = None

    # ------------------------------------------------------------------ episodes
    def _status(self, move: str) -> str:
        s = (self.policy.get(move) or {}).get("status")
        return s if s in STATUSES else "watch"

    def _begin(self, move: str, now: datetime, dose: float, horizon: float, stage,
               suspended: bool) -> dict:
        status = self._status(move)
        tossed = self.randomise and status in ("trial", "on")
        withheld = {"trial": TRIAL_WITHHELD, "on": ON_WITHHELD}.get(status, 1.0)
        act = self._draw(now, move) >= withheld if tossed else status == "on"
        act = act and not suspended
        ep = self._ep[move] = {"act": act, "at": now, "dose": dose}
        if not suspended:                      # a bed that is not ours says nothing either way
            self.pending.append({
                "ts": now, "maneuver": move, "stage_before": stage, "applied": 1 if act else 0,
                "horizon_min": round(horizon, 1), "dose_f": round(abs(dose), 2),
                "direction": "warm" if dose > 0 else "cool" if dose < 0 else "hold",
                "randomised": 1 if tossed else 0})
        return ep

    def _end(self, move: str, now: datetime) -> None:
        if self._ep.pop(move, None) is not None:
            self._rest[move] = now + timedelta(minutes=REST_MIN)

    # ------------------------------------------------------------------ the tick
    def step(self, now: datetime, *, probs: Optional[Dict[str, float]] = None,
             stage: Optional[str] = None, anchor_min: float = 0.0, cycle_index: int = 0,
             cycle_min: float = 90.0, shares=None, trans=None, lead_min: float = 20.0,
             min_to_wake: Optional[float] = None, standoff_min: float = 75.0,
             hand_at: Optional[datetime] = None, hand_warmer: Optional[bool] = None,
             running_hot: bool = False, disturbed: bool = False, deepening: bool = False,
             suspended: bool = False) -> float:
        """The offset (°F) to add to tonight's temperature now."""
        dt = 0.0
        if self._at is not None and now > self._at:
            dt = min(5.0, (now - self._at).total_seconds() / 60.0)
        self._at = now
        self.lead_min = round(float(lead_min), 1)
        self.forecast_p = forecast(probs, lead_min, anchor_min, cycle_index, cycle_min=cycle_min,
                                   shares=shares, trans=trans) if probs else None
        quiet = hand_at is not None and timedelta(0) <= now - hand_at < timedelta(
            minutes=HAND_QUIET_MIN)
        near_wake = min_to_wake is not None and min_to_wake <= standoff_min

        def allowed(f: float) -> bool:
            if quiet or near_wake:
                return False
            if hand_warmer is not None and (f > 0) != bool(hand_warmer):
                return False                   # never against your latest change tonight
            return not (f > 0 and running_hot)

        want, why = 0.0, None
        # --- what you usually ask for around now
        w = self._window(now, lead_min, hand_at)
        if w is not None and allowed(w["f"]):
            ep = self._ep.get("anticipate") or self._begin(
                "anticipate", now, w["f"], lead_min + w["left_min"], stage, suspended)
            if ep["act"] and not disturbed:    # an awakening is answered first, by its own rules
                want, why = w["f"], "usual change by hand"
        elif "anticipate" in self._ep:
            self._end("anticipate", now)

        # --- the stage the bed will arrive in
        for move, key, sign in (("ahead_deep", "deep", -1.0), ("ahead_rem", "rem", 1.0)):
            p = (self.forecast_p or {}).get(key, 0.0)
            dose = sign * AHEAD_MAX_F * step_share(p)
            running = move in self._ep
            points = (abs(dose) >= (0.1 if running else 0.25) * AHEAD_MAX_F and allowed(dose)
                      and not disturbed and not deepening)
            if not points:
                self._since.pop(move, None)
                self._end(move, now)
                continue
            since = self._since.setdefault(move, now)
            if not running:
                if (now - since < timedelta(minutes=PERSIST_MIN)
                        or now < self._rest.get(move, now)):
                    continue
                self._begin(move, now, dose, lead_min + 10.0, stage, suspended)
            # your own pattern outranks a forecast that points the other way
            if self._ep[move]["act"] and want * dose >= 0 and abs(dose) > abs(want):
                want, why = dose, f"{key} sleep expected"

        if quiet or suspended:
            self.offset_f = 0.0
        else:
            room = RAMP_F_PER_MIN * dt
            self.offset_f += max(-room, min(room, want - self.offset_f))
            if abs(self.offset_f) < 1e-6:
                self.offset_f = 0.0
        self.why = why
        return round(self.offset_f, 3)

    def _window(self, now: datetime, lead_min: float, hand_at) -> Optional[dict]:
        t = noon_min(now)
        for w in (self.policy.get("anticipate") or {}).get("windows") or []:
            try:
                start, end, f = float(w["start_min"]), float(w["end_min"]), float(w["f"])
            except (KeyError, TypeError, ValueError):
                continue
            ramp = abs(f) / RAMP_F_PER_MIN
            if not start - lead_min - ramp <= t <= end + ANTICIPATE_AFTER_MIN:
                continue
            # you were quicker: this window is answered
            if hand_at is not None and noon_min(hand_at) >= start - 90.0 \
                    and now - hand_at < timedelta(hours=12):
                continue
            return {"f": max(-ANTICIPATE_MAX_F, min(ANTICIPATE_MAX_F, f)),
                    "left_min": max(0.0, end - t)}
        return None

    def hold(self, now: datetime, *, p_deep: float, stage: Optional[str], move_f: float,
             disturbed: bool = False, hand_at: Optional[datetime] = None,
             suspended: bool = False) -> bool:
        """Should this tick's planned change (``move_f``, °F) wait for lighter sleep?"""
        quiet = hand_at is not None and timedelta(0) <= now - hand_at < timedelta(
            minutes=HAND_QUIET_MIN)
        if stage != "deep" or p_deep < PROTECT_P or disturbed or quiet:
            self._ep.pop("protect", None)
            return False
        ep = self._ep.get("protect")
        if ep is None:
            if not PROTECT_MIN_F <= abs(move_f) <= PROTECT_LARGE_F:
                return False
            ep = self._begin("protect", now, 0.0, PROTECT_MAX_MIN, stage, suspended)
        return bool(ep["act"] and abs(move_f) <= PROTECT_LARGE_F
                    and now - ep["at"] < timedelta(minutes=PROTECT_MAX_MIN))

    def summary(self) -> dict:
        return {"offset_f": round(self.offset_f, 2), "why": self.why, "lead_min": self.lead_min,
                "forecast": ({k: round(v, 3) for k, v in self.forecast_p.items()}
                             if self.forecast_p else None),
                "status": {m: self._status(m) for m in MOVES}, "own_night": self.randomise,
                "running": {m: bool(e["act"]) for m, e in self._ep.items()}}


def _draw(now: datetime, move: str) -> float:
    """A coin that a replay of the same night tosses the same way."""
    import hashlib
    h = hashlib.sha256(f"{move}|{now:%Y-%m-%dT%H:%M}".encode()).digest()
    return int.from_bytes(h[:6], "big") / 2.0 ** 48


__all__ = ["LookAhead", "MOVES", "forecast", "noon_min", "step_share"]
