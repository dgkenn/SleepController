import Foundation

// The box's JSON, as decoded here. Every field is optional: the API grows, and a missing or
// null field must never stop the app from showing the rest. Decoded with
// `.convertFromSnakeCase`, so `bed_now` -> `bedNow`.

public struct BedNow: Codable, Equatable, Sendable {
    public var nowF: Double?
    public var nowLevel: Double?
    public var nowMeasured: Bool?
    public var headingF: Double?
    public var headingLevel: Double?
    public var trend: String?          // warming | cooling | steady
    /// Minutes until the water is there, when the box says (else the app estimates: BedReadout).
    public var etaMin: Double?
}

/// `hold` in GET /status: the bed holding a set temperature steady (Manual). Decoded field by
/// field and never throwing: an unexpected shape must not cost the whole status.
public struct HoldInfo: Codable, Equatable, Sendable {
    public var referenceF: Double?
    public var measuredF: Double?
    public var errorF: Double?
    public var correcting: Bool?

    enum CodingKeys: String, CodingKey {
        case referenceF, measuredF, errorF, correcting
    }

    public init(referenceF: Double? = nil, measuredF: Double? = nil, errorF: Double? = nil,
                correcting: Bool? = nil) {
        self.referenceF = referenceF
        self.measuredF = measuredF
        self.errorF = errorF
        self.correcting = correcting
    }

    public init(from decoder: Decoder) throws {
        referenceF = nil
        measuredF = nil
        errorF = nil
        correcting = nil
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        referenceF = try? c.decodeIfPresent(Double.self, forKey: .referenceF)
        measuredF = try? c.decodeIfPresent(Double.self, forKey: .measuredF)
        errorF = try? c.decodeIfPresent(Double.self, forKey: .errorF)
        correcting = try? c.decodeIfPresent(Bool.self, forKey: .correcting)
    }
}

public struct RoomInfo: Codable, Equatable, Sendable {
    public var f: Double?
    public var usualF: Double?
    public var biasF: Double?
    public var ageMin: Double?
    public var source: String?
    public var reason: String?
}

public struct WakeInfo: Codable, Equatable, Sendable {
    public var wakeTime: String?       // "HH:MM"
    public var windowMin: Int?
    public var vibrationPower: Int?
    public var source: String?
}

public struct WakeAlert: Codable, Equatable, Sendable {
    public var ringing: Bool?
    public var snoozedUntil: String?
    public var snoozeCount: Int?
    public var snoozeMin: Int?
}

public struct LastNight: Codable, Equatable, Sendable {
    public var date: String?
    public var totalSleepMin: Double?
    public var wakeEvents: Double?
}

/// GET /status: everything the Home screen, the widget and the Watch show.
public struct BedStatus: Codable, Equatable, Sendable {
    public var state: String?
    public var objective: String?
    public var mode: String?           // auto | manual | view
    public var targetTempF: Double?
    public var bedTempF: Double?
    public var roomTempF: Double?
    public var stage: String?
    public var powerOn: Bool?
    public var away: Bool?
    public var wake: WakeInfo?
    public var targetLevel: Double?
    public var deviceLevel: Double?
    public var deviceTargetLevel: Double?
    public var bedPresence: Bool?
    public var sessionMode: String?
    public var live: Bool?
    public var daemonAlive: Bool?
    public var stale: Bool?
    public var updated: String?
    public var bedNow: BedNow?
    public var room: RoomInfo?
    public var wakeAlert: WakeAlert?
    /// Is the Watch's overnight stream arriving at the box (GET /status `watch_stream`)?
    public var watchStream: WatchStream?
    /// The bed holding a set temperature steady (when the box sends it).
    public var hold: HoldInfo?

    public init() {}

    /// A night is running but no heart rate / movement is coming from the Watch: the phone and
    /// the Watch start the stream themselves (a night begun on the box, the Pod or the web
    /// never told the Watch). Not while the Watch says it is off the wrist: its stream is
    /// running, relaunching it changes nothing (the nightstand phone covers instead).
    public var needsWatchStream: Bool {
        isSessionRunning && watchStream?.live == false && watchStream?.worn != false
    }

    /// The level the bed is heading to (what the dial shows), best source first.
    public var headingLevel: Double? {
        bedNow?.headingLevel ?? deviceTargetLevel ?? targetLevel
    }

    public var isSessionRunning: Bool {
        guard let s = state?.lowercased() else { return false }
        return !["idle", "off", "stopped", ""].contains(s)
    }

    public var isAsleep: Bool {
        guard let s = state?.lowercased() else { return false }
        return ["maintenance", "wake_window", "wake_recovery"].contains(s)
    }

    /// The armed alarm as today's or tomorrow's Date (local time).
    public func wakeDate(now: Date = Date(), calendar: Calendar = .current) -> Date? {
        guard let hhmm = wake?.wakeTime else { return nil }
        let parts = hhmm.split(separator: ":").compactMap { Int($0) }
        guard parts.count >= 2 else { return nil }
        var c = calendar.dateComponents([.year, .month, .day], from: now)
        c.hour = parts[0]
        c.minute = parts[1]
        guard let today = calendar.date(from: c) else { return nil }
        // An alarm more than an hour behind us is tomorrow's.
        return today < now.addingTimeInterval(-3600)
            ? calendar.date(byAdding: .day, value: 1, to: today) : today
    }
}

public struct CommandResponse: Codable, Sendable {
    public var queued: String?
    public var commandId: Int?
}

public struct LoginResponse: Codable, Sendable {
    public var token: String
    public var user: String?
}

public struct IngestResult: Codable, Sendable {
    public var stored: Int?
    public var skipped: Int?
}

public enum JSON {
    public static let decoder: JSONDecoder = {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return d
    }()

    public static let encoder: JSONEncoder = {
        let e = JSONEncoder()
        e.keyEncodingStrategy = .convertToSnakeCase
        return e
    }()
}

public struct WatchStream: Codable, Equatable, Sendable {
    public var live: Bool?
    public var ageS: Double?
    /// The Watch's own word (`WristCheck`): false while it says it is off the wrist.
    public var worn: Bool?
}
