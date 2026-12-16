# "I'm in bed": one action starts the night

Every trigger below runs the same bedtime routine:

- the Watch's heart rate and movement stream (`ios/Watch/HeartStreamer.swift`)
- the iPhone nightstand monitor for sound, noise and pickups (`ios/App/NightstandMonitor.swift`)
- the bed's fall-asleep program (`POST /tonight/induce`), unless a session is already running

You only need one of these triggers.

| Trigger | Set up once |
|---|---|
| **Bed tab → "Going to sleep"** (iPhone: the hero's button in the hour before bed, or More → Going to sleep) | Nothing. |
| **Watch app → "Going to sleep"** | Nothing. |
| **Siri**: "SleepCtl bedtime" or "Going to sleep with SleepCtl" | Nothing: the app's App Shortcuts are registered when it installs. Works on the iPhone and on the Watch. |
| **Apple Watch Ultra Action button** | On the Watch: Settings → Action Button → Shortcut → **Going to sleep** (the SleepCtl Watch shortcut). |
| **NFC sticker on the nightstand** | iPhone Shortcuts app → Automation → **+** → NFC → scan the sticker → "Run Immediately" → action **Going to sleep** (SleepCtl). |
| **Back Tap** | iPhone Settings → Accessibility → Touch → Back Tap → Double Tap → **Going to sleep**. |
| **A Sleep Focus or bedtime schedule** | Shortcuts → Automation → Sleep → "When Wind Down starts" or "When Bedtime starts" → **Going to sleep**. |
| **Control Center / Lock Screen / iPhone Action button** (iOS 18+) | Control Center → **+** → SleepCtl → **Going to sleep**. See `LIVE_ACTIVITY.md`. |

## What else happens

- **Lights out.** The box fades the Hue room lights off over a minute and switches the wake lamp's plug off. You can turn this off with the Hue setting `lights_out` (`PUT /wake/light/config`). It happens only on the "Going to sleep" action, never on a schedule. The evening wind-down an hour before bed is unchanged.
- **Sleep Focus.** Apps can't switch Focus on themselves. Add **Set Focus → Sleep → On** as a second step in a Shortcut that runs **Going to sleep**, and use that Shortcut for the NFC sticker, Back Tap or Action button. Or run it the other way round: Shortcuts → Automation → **When Sleep Focus turns on** → **Going to sleep**.
- **The Live Activity** starts on the lock screen, the Dynamic Island and StandBy (`LIVE_ACTIVITY.md`).

In the morning, "I'm awake" works the same ways, by Siri ("SleepCtl good morning"), the Watch or the phone. It turns the alarm off, returns the bed to day mode, and stops the Watch stream and the nightstand monitor.

## Notes

- The phone's "Going to sleep" opens the app. iOS only lets the microphone start from the foreground, and the Watch can only be launched into its workout session from the phone with the app open.
- The Watch's "Going to sleep" also opens the Watch app, because a workout session has to start in front.
- If the bed is already running a session (for example, the 20:00 bedtime curve hold turned into a session when you got in), the trigger only adds the sensors. It does not restart the night.
