import Foundation

// Tonight's alarm in words, and what counts as "it's off" (pure, tested). The bed can hold an
// alarm this app never set (one made in the Eight Sleep app), so `wake` alone is not the truth:
// GET /status `wake_alert.bed` is. An older box sends none, and `wake` is all there is.

/// GET /status `wake_alert.bed`. Read field by field and never throwing: an unexpected shape
/// must not cost the whole status.
public struct BedAlarm: Codable, Equatable, Sendable {
    public var state: String?          // none | armed | off_tonight | still_on | unknown
    public var time: String?           // "HH:MM"
    public var source: String?         // eight_sleep_app | app
    public var repeats: Bool?

    enum CodingKeys: String, CodingKey { case state, time, source, repeats }

    public init(state: String? = nil, time: String? = nil, source: String? = nil, repeats: Bool? = nil) {
        self.state = state
        self.time = time
        self.source = source
        self.repeats = repeats
    }

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        state = try? c.decodeIfPresent(String.self, forKey: .state)
        time = try? c.decodeIfPresent(String.self, forKey: .time)
        source = try? c.decodeIfPresent(String.self, forKey: .source)
        repeats = try? c.decodeIfPresent(Bool.self, forKey: .repeats)
    }
}

public enum BedAlarmState: String, Sendable {
    case noAlarm = "none"
    case armed
    case offTonight = "off_tonight"
    case stillOn = "still_on"
    case unknown
}

/// What the user asked for.
public enum AlarmGoal: Equatable, Sendable {
    case turnOff    // tonight's alarm (DELETE /tonight/wake)
    case stop       // a ringing one, and the rest of tonight (POST /tonight/alarm-off)
    case turnOn     // set it again (POST /tonight/wake)
}

public enum AlarmLine {
    public static let failed = "Didn't reach the bed. Try again"

    public static func state(_ s: BedStatus?) -> BedAlarmState {
        guard let s else { return .unknown }
        let wake: String? = s.wake?.wakeTime
        guard let raw = s.wakeAlert?.bed?.state else { return wake == nil ? .noAlarm : .armed }
        let st = BedAlarmState(rawValue: raw) ?? .unknown
        // an alarm this app armed (lights, phone) still counts when the bed itself has none
        if st == .noAlarm && wake != nil { return .armed }
        return st
    }

    /// The alarm's "HH:MM": the app's own time for its own alarm, else what the bed says.
    public static func time(_ s: BedStatus?) -> String? {
        let bed = s?.wakeAlert?.bed
        let wake: String? = s?.wake?.wakeTime
        if bed?.source == "eight_sleep_app" || bed?.state == "still_on" { return bed?.time ?? wake }
        return wake ?? bed?.time
    }

    /// The one line about tonight's alarm.
    public static func text(_ s: BedStatus?, clock: (String) -> String = AlarmLine.clock12) -> String {
        let t: String? = time(s).map(clock)
        switch state(s) {
        case .armed: return t.map { "Alarm \($0)" } ?? "An alarm is set for tonight"
        case .offTonight: return "Alarm off tonight ✓"
        case .stillOn:
            return "The bed still has an alarm" + (t.map { " at \($0)" } ?? "") + ". Trying again."
        case .noAlarm: return "No alarm tonight"
        case .unknown: return "Can't tell if the bed has an alarm"
        }
    }

    /// Where the alarm came from (nil when there is nothing to say).
    public static func sourceLine(_ s: BedStatus?) -> String? {
        guard let bed = s?.wakeAlert?.bed else { return nil }
        let st = state(s)
        guard st == .armed || st == .stillOn else { return nil }
        switch bed.source {
        case "eight_sleep_app":
            return bed.repeats == true ? "From the Eight Sleep app, repeats" : "From the Eight Sleep app"
        case "app": return "Set in this app"
        default: return nil
        }
    }

    /// Is there (or might there be) an alarm to turn off?
    public static func canTurnOff(_ s: BedStatus?) -> Bool {
        switch state(s) {
        case .armed, .stillOn, .unknown: return true
        case .noAlarm, .offTonight: return false
        }
    }

    /// Does this status show that what was asked for happened?
    public static func isDone(_ goal: AlarmGoal, _ s: BedStatus) -> Bool {
        let bed: BedAlarmState? = s.wakeAlert?.bed?.state.map { BedAlarmState(rawValue: $0) ?? .unknown }
        let wake: String? = s.wake?.wakeTime
        switch goal {
        case .turnOff:
            guard let b = bed else { return wake == nil }
            return b == .offTonight || (b == .noAlarm && wake == nil)
        case .stop:
            if s.wakeAlert?.ringing == true || s.wakeAlert?.snoozedUntil != nil { return false }
            guard let b = bed else { return true }
            return b == .offTonight || b == .noAlarm
        case .turnOn:
            guard let b = bed else { return wake != nil }
            return b == .armed || (b == .noAlarm && wake != nil)
        }
    }

    /// Is the alarm in `s` a different one from the `before` that was turned off?
    public static func isNewAlarm(_ s: BedStatus, before: String?) -> Bool {
        guard let b = before, let now = s.wake?.wakeTime else { return false }
        return now.prefix(5) != b.prefix(5)
    }

    /// "Turn off the alarm" from Siri or a control: stop it if it is ringing (or the bed's
    /// computer can't say), else turn tonight's off.
    public static func goal(for s: BedStatus?) -> AlarmGoal {
        guard let s else { return .stop }
        if s.wakeAlert?.ringing == true || s.wakeAlert?.snoozedUntil != nil { return .stop }
        return .turnOff
    }

    /// "07:36" -> "7:36 AM".
    public static func clock12(_ hhmm: String) -> String {
        let p = hhmm.split(separator: ":").compactMap { Int($0) }
        guard p.count >= 2, (0..<24).contains(p[0]), (0..<60).contains(p[1]) else { return hhmm }
        let h: Int = p[0] % 12 == 0 ? 12 : p[0] % 12
        let m: String = p[1] < 10 ? "0\(p[1])" : "\(p[1])"
        return "\(h):\(m) \(p[0] < 12 ? "AM" : "PM")"
    }
}
