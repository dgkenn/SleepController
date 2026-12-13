import ActivityKit
import Foundation

/// The night on the lock screen, the Dynamic Island and StandBy (ios/Widgets/NightLiveActivity).
/// The app starts it when a session is running; the box keeps it current overnight with
/// "liveactivity" pushes whose `content-state` uses exactly these keys
/// (dashboard/api/app/services.py `live_activity_state`), and ends it in the morning.
/// All optional, plain strings and numbers: a missing key from the box is not an error.
struct NightActivityAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable {
        var dial: Double?          // the bed now, Eight Sleep dial (-10...+10)
        var headingDial: Double?   // where it is heading
        var bedF: Double?
        var stage: String?         // awake | light | deep | rem
        var phase: String?         // "Falling asleep", "Asleep", "Wake window", ...
        var alarm: String?         // "HH:MM"
        var snoozedUntil: String?  // "HH:MM"
    }

    var startedAt: Date
}

extension NightActivityAttributes.ContentState {
    init(status s: BedStatus) {
        dial = s.deviceLevel.map { Dial.dial(level: $0) }
        headingDial = s.headingLevel.map { Dial.dial(level: $0) }
        bedF = s.bedNow?.nowF ?? s.bedTempF
        stage = (s.stage == "unknown") ? nil : s.stage
        switch (s.state ?? "").lowercased() {
        case "induction": phase = "Falling asleep"
        case "maintenance": phase = "Asleep"
        case "wake_recovery": phase = "Back to sleep"
        case "wake_window": phase = "Wake window"
        default: phase = nil
        }
        alarm = s.wake?.wakeTime.map { String($0.prefix(5)) }
        if let u = s.wakeAlert?.snoozedUntil, u.count >= 16 {
            let i = u.index(u.startIndex, offsetBy: 11)
            snoozedUntil = String(u[i..<u.index(i, offsetBy: 5)])
        } else {
            snoozedUntil = nil
        }
    }

    var dialText: String { dial.map(Dial.format) ?? "–" }
}
