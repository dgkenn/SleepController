# The night on the lock screen, Dynamic Island and StandBy

When a session is running, the iPhone shows the night as a Live Activity:

- the bed's dial now, and where it is heading
- the phase (Falling asleep, Asleep, Wake window) and the stage
- the bed temperature
- the alarm time, or the end of the snooze

Charging on its side on the nightstand, the phone shows it in **StandBy**.

## How it stays current

- **The app starts it** the first time it sees a running session while it is open. iOS only lets an app start an activity from the foreground. The "Going to sleep" action opens the app, so that is the usual moment.
- **The box keeps it current overnight.** The activity gets its own push token, which the app sends to `POST /push/apns/live-activity`. From then on the daemon pushes the state (`services.update_live_activity`):
  - on a change, at most every 2 minutes, at low priority so it doesn't spend iOS's budget
  - at least every 15 minutes, so it never shows as stale while the night runs
- **The box ends it** once the session is over. It stays on screen for 15 minutes, then goes away.
- **Without push** (a sideloaded build, or no APNs key on the box), the activity updates only while the app is open, and the app ends it when it next sees the bed idle.

The push setup is in `PUSH.md`; the activity uses the same key.

Code:

| Piece | File |
|---|---|
| Activity data | `ios/LiveShared/NightActivityAttributes.swift` |
| Views | `ios/Widgets/NightLiveActivity.swift` |
| Start, update, end in the app | `ios/App/LiveNight.swift` |
| Box pushes | `dashboard/api/app/apns.py` (`send_live_activity`) and `services.py` (`live_activity_state`, `update_live_activity`) |

The content-state keys match the Swift `ContentState` exactly.

# Controls (iOS 18+)

Add these from **Control Center** → **+**, the **Lock Screen** controls, or the iPhone 15 Pro and later **Action button** (Settings → Action Button → Controls):

| Control | Does |
|---|---|
| Going to sleep | Opens the app and runs the whole bedtime routine: nightstand, Watch, bed, lights out |
| Snooze | Snoozes the bed's alarm: vibration, lights and phone |
| I'm awake | Ends the night |
| Bed warmer / Bed cooler | One dial step, like the Pod's buttons |

Code: `ios/Widgets/Controls.swift` and `ios/LiveShared/ControlIntents.swift`.

# Real alarms (iOS 26, AlarmKit)

On iOS 26 the wake alarm is a real alarm, like the Clock app's:

- It rings through Silent and Focus.
- It shows full-screen **I'm awake** and **Snooze** buttons, which go straight to the box.

The app asks permission the first time an alarm is armed. Until you allow it, and on older iOS, the time-sensitive notification is used as before.

Code: `ios/App/WakeAlarm.swift`; the switch between the two is in `AlarmNotifications.sync`.
