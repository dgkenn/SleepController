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
}

/// `hold` in GET /status (sleepctl/controller/steady_hold.py): a level you chose is held steady
/// on the MEASURED bed surface -- in Manual, and in Auto while a change of yours is held.
/// `referenceF` / `measuredF` are surface °F (not the water the dial shows). Decoded field by
/// field and never throwing: an unexpected shape must not cost the whole status.
public struct HoldInfo: Codable, Equatable, Sendable {
    /// The steady hold is switched on at the box.
    public var live: Bool?
    /// holding | settling | bed empty | presence unknown | no owner setting | ...
    public var status: String?
    public var ownerLevel: Double?
    public var referenceF: Double?
    public var measuredF: Double?
    public var errorF: Double?
    public var correcting: Bool?
    public var level: Double?
    public var correctionLevels: Double?
    public var surfaceAgeMin: Double?

    enum CodingKeys: String, CodingKey {
        case live, status, ownerLevel, referenceF, measuredF, errorF, correcting, level
        case correctionLevels, surfaceAgeMin
    }

    public init(live: Bool? = nil, status: String? = nil, ownerLevel: Double? = nil,
                referenceF: Double? = nil, measuredF: Double? = nil, errorF: Double? = nil,
                correcting: Bool? = nil) {
        self.live = live
        self.status = status
        self.ownerLevel = ownerLevel
        self.referenceF = referenceF
        self.measuredF = measuredF
        self.errorF = errorF
        self.correcting = correcting
    }

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        live = try? c.decodeIfPresent(Bool.self, forKey: .live)
        status = try? c.decodeIfPresent(String.self, forKey: .status)
        ownerLevel = try? c.decodeIfPresent(Double.self, forKey: .ownerLevel)
        referenceF = try? c.decodeIfPresent(Double.self, forKey: .referenceF)
        measuredF = try? c.decodeIfPresent(Double.self, forKey: .measuredF)
        errorF = try? c.decodeIfPresent(Double.self, forKey: .errorF)
        correcting = try? c.decodeIfPresent(Bool.self, forKey: .correcting)
        level = try? c.decodeIfPresent(Double.self, forKey: .level)
        correctionLevels = try? c.decodeIfPresent(Double.self, forKey: .correctionLevels)
        surfaceAgeMin = try? c.decodeIfPresent(Double.self, forKey: .surfaceAgeMin)
    }

    /// The surface the bed is being kept at, once it has one (nil while settling or off).
    public var holdingF: Double? {
        guard live != false, let r = referenceF, r.isFinite else { return nil }
        return r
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
    /// The bed's own alarm tonight (nil on an older box). Words: AlarmLine.
    public var bed: BedAlarm?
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
    /// The window a change of yours is locked for (nil: none running, or an older box).
    public var appHold: AppHold?
    /// Did the bed take the last level the controller sent it (nil on an older box).
    public var bedDelivery: BedDelivery?
    /// The measured surface under you (nil: none recent, nobody in bed, or an older box).
    public var bedSurface: BedSurface?
    /// Auto's warm limit (nil on an older box).
    public var autoLimit: AutoLimit?
    /// Preheat / pre-cool before bed (nil on an older box). Words: BedPrep.
    public var bedPrep: BedPrepInfo?
    /// Switched off by you, but the bed still reads on: the box keeps trying (nil: settled).
    public var offPending: OffPending?
    /// The phone's geofence, as the box last heard it (nil: not set up, or an older box).
    public var ownerHome: Bool?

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
