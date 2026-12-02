# The night's temperature schedule (2026-12 review)

Offsets are in °F of **water** from the personal neutral N. N is measured (comfort sweep +
`comfort_neutral_offset_f`), currently about 70 °F.

## Schedule

| Phase | What the bed does | Evidence | Where |
|---|---|---|---|
| Lights-out → onset | Warm opener (N+4, user's request), then a short dip; never below the night floor − 2 °F | Skin warming shortens onset (Raymann 2005/2008), moderate | `induction.py`; floor in `controller._apply_session_bounds` |
| Cycles 1–2 | Neutral. No early cooling for this user (see below) | Population: cooler first half → more N3 in men (Moyen 2024; Herberger 2024), moderate | — |
| Whole night | Floor 69 °F (`maintenance_floor_f`); comfort clamp | This user's record: awakenings 3× more frequent at 69 °F than at 70 °F | config |
| Last 3 h | +1 °F, ramped over 30 min (`late_phase_warm_f`) | Warmth cuts early-morning waking (Raymann 2008); clearly warm late adds awakenings (Moyen 2024) → N..N+2 | `controller._phase_offset_f` |
| Cold awakening | +2 °F (`wake_recovery_warm_f`); tonight's floor rises to N | Skin warming re-initiates sleep (Raymann 2008); cold disrupts the REM-rich late night (Okamoto-Mizuno 2012). He rescued himself at 80 °F twice | COLD RESCUE in `controller.decide`, `_note_cold_awakening` |
| Hot awakening | Hold (cooling as prevention is off for this user) | Weak | `settle_cooling_allowed=False` |
| Pre-wake | Ramp to N+4 water by the alarm | Mainly prevents cold waking; little effect on inertia (Campanella 2024) | wake orchestrator |
| Stacking | Rescue and late warmth do not add up: the larger applies, ≤ N+2 | As above | `ThermalController.target_for` |

## Why no early-night cooling here

The literature's strongest thermal lever (cooler in the first half) runs against this user's own
data: cold awakenings, a 3× awakening rate one degree below 70 °F, and two nights of
self-rescue to 80 °F.

Personal evidence beats the population average, so the early night stays at neutral. Early
cooling is left to the n=1 program: the "Cooler baseline" crossover is judged on Apple's recovery
score, with awakenings counted.

## Three bugs the hypothetical-night replay found (2026-12-02)

1. **The closed loop read the cover under the body (~84 °F) as if it were the water (~70 °F).**
   The error was always "too warm", so every tick walked the water to the nearest floor. The
   late-night warmth and the cold rescue never reached the bed. Now
   `composite_feedback_enabled=False`: targets go straight to the water, still bounded by slew,
   variability, comfort clamp and floors.
2. **Induction had no floor.** With onset never confirmed, the same loop drove the water to the
   55 °F device minimum and held it there until the alarm. Induction is now floored at
   `maintenance_floor_f − induction_floor_drop_f` (67 °F).
3. **The live stager's cache survived a backwards clock step** (DST, a replay), so it repeated a
   stale label. It now re-runs whenever time goes backwards.

## Not wired, and why

- **Room-temperature gain (bed change per °C of room):** no published value. The existing
  ambient bias stands, and the gain is to be learned per person.
- **Rate limit of ≤ 1 °F per 10 min:** expert opinion only. The Pod's own water slew is slower
  than the command slew, so commanded steps are already smoothed.
