# Steering on where the night is heading

The bed needs several minutes to reach a temperature and the skin about twelve more to feel it; a
sleep stage often lasts 10-30 minutes. A move that answers the current stage mostly lands in the
next one. So the bed acts on what is expected when it arrives.

| Move | What it does | May act when |
|---|---|---|
| `anticipate` | Starts the change you usually make by hand early enough to be felt first | The pattern, learned from earlier nights only, came true on half of at least 4 nights |
| `ahead_deep`, `ahead_rem` | Up to 1 °F cooler for expected deep sleep, warmer for expected REM: nothing at 30%, half at 60%, all at 90% | That question's detection is trusted AND the forecast beats "the stage stays what it is" |
| `protect` | A planned change waits while you are confidently in deep sleep (30 min at most) | Deep detection is trusted |

**Status** (`learning/steer_skill.py: policy`): `watch` (logged, bed untouched) -> `trial` (on the
nights this experiment owns, a coin per episode) -> `on` (it helped) or `off` (it woke you, or did
nothing). All start at `watch`. Only tossed episodes count as evidence, each in the arm its coin
chose, however far the water got. The statuses are read again before every night.

**Always above it:** your hand (nothing for 90 minutes after a change, never against your latest
one tonight, and a change of yours is measured from the temperature without the look-ahead), a
predicted or detected awakening, the wake-up, tonight's floor and ceiling, the comfort clamp, the
slew limit. Manual and simple mode: it does nothing and logs nothing.

**Trust per question** (`steer_skill.trust`): awake / deep / REM each need kappa 0.4 on 3 of the
last 7 nights and on average. Until a question has 3 nights the older all-or-nothing gate decides.
A trusted "awake" that holds for a second tick counts as two witnesses (never the only one).

**Honest percentages** (`steer_skill.calibration`): when the stager says 70%, how often was it
right? The answer replaces the number wherever it sizes a move.

**Deepen**: the control arm is now a coin per episode on its own nights, not one night in four, and
a cool that would land in REM or awake is withheld.

Where to look: `controller.look_ahead` in the health report (status and why, per move), the
`look_ahead` block of every decision's `log_payload`, `steer_events` (maneuver, applied,
randomised, outcome), `steer_skill` (one row a night), `hand_change_log`. Code:
`sleepctl/controller/look_ahead.py`, `sleepctl/learning/steer_skill.py`,
`sleepctl/learning/hand_pattern.py`. Tests: `tests/test_look_ahead.py`.
