import Foundation

// When the apps may come up by themselves, and when the Watch's overnight stream ends on its
// own (pure, tested). A running workout session makes watchOS bring the app up at every wrist
// raise, and a Live Activity is mirrored to the wrist: both only for the owner's own night.

public enum AutoOpen {
    /// Home, away or unknown, from what each device knows: the phone's geofence (nil: not set
    /// up, or on the Watch), the box's own away, and whether the home address answers.
    public static func presence(geofence: Bool?, place: Place, boxAway: Bool?) -> Place {
        if let inside = geofence { return inside ? .home : .away }
        if boxAway == true { return .away }
        return place
    }

    /// The same for what happens by itself: only the geofence or the box can say "away". The home
    /// address not answering may just be Wi-Fi, and must not cost a night's recording.
    public static func certain(geofence: Bool?, place: Place, boxAway: Bool?) -> Place {
        let p: Place = presence(geofence: geofence, place: place, boxAway: boxAway)
        if p == .away && geofence == nil && boxAway != true { return .unknown }
        return p
    }

    /// The geofence for a Watch, which has none: the phone's as the box last heard it, unless the
    /// home address answers the Watch itself (an old "away" must not outlive coming home).
    public static func watchGeofence(ownerHome: Bool?, place: Place) -> Bool? {
        place == .home ? true : ownerHome
    }

    /// May the phone launch the Watch or start the Live Activity, and may the Watch start its
    /// stream, without being asked? Only while a session runs and the owner is not away. Not
    /// knowing counts as home at night (a lost night of heart rate is worse than one launch),
    /// and as away from 10:00 to 18:00.
    public static func allowed(sessionRunning: Bool, presence: Place, now: Date,
                               calendar: Calendar = .current) -> Bool {
        guard sessionRunning else { return false }
        switch presence {
        case .home: return true
        case .away: return false
        case .unknown:
            let hour: Int = calendar.component(.hour, from: now)
            return !(10..<18).contains(hour)
        }
    }
}

/// When the Watch's stream stops by itself: the box has had no session for 10 minutes on end,
/// or 14 hours since it started. A stream started by "Track my sleep" while away has no
/// session on the bed to follow: only the 14 hours apply.
public struct StreamLimit: Equatable, Sendable {
    public static let noSessionS: Double = 600
    public static let maxS: Double = 14 * 3600
    /// Answers further apart than this are not "on end": the count starts again.
    public static let maxGapS: Double = 300

    public let startedAt: Date
    public let awayTracking: Bool
    private var noSince: Date?
    private var lastNo: Date?

    public init(startedAt: Date, awayTracking: Bool) {
        self.startedAt = startedAt
        self.awayTracking = awayTracking
    }

    /// One answer from the box's status. A poll that failed is simply not reported.
    public mutating func status(sessionRunning: Bool, at: Date) {
        if sessionRunning {
            noSince = nil
            lastNo = nil
            return
        }
        if let last = lastNo, at.timeIntervalSince(last) <= StreamLimit.maxGapS {
            lastNo = at
            return
        }
        noSince = at
        lastNo = at
    }

    public func shouldStop(now: Date) -> Bool {
        if now.timeIntervalSince(startedAt) >= StreamLimit.maxS { return true }
        if awayTracking { return false }
        guard let since = noSince, let last = lastNo else { return false }
        return last.timeIntervalSince(since) >= StreamLimit.noSessionS
    }
}

/// Why the Watch is recording nothing, for the box (POST /watch/ingest `note`).
public enum StreamNote {
    public static let silentAfterS: Double = 180

    public static func startFailed(_ reason: String) -> String {
        String("start failed: \(reason)".prefix(200))
    }

    /// Nil unless it has run 3 minutes with neither a heart rate nor a window of movement.
    public static func silent(startedAt: Date, heartSeen: Bool, motionSeen: Bool,
                              now: Date) -> String? {
        guard !heartSeen, !motionSeen,
              now.timeIntervalSince(startedAt) >= silentAfterS else { return nil }
        return "no heart rate, no motion 3 min"
    }
}

/// Was last night spent at home? The Watch marks it when it sees itself home in the night, so
/// away in the morning it still asks about a night that was on the bed.
public enum NightAtHome {
    public static let key = "night.home.day"

    /// The evening a moment belongs to: before noon it is yesterday's.
    public static func night(_ date: Date, calendar: Calendar = .current) -> String {
        let hour: Int = calendar.component(.hour, from: date)
        var day: Date = date
        if hour < 12 { day = calendar.date(byAdding: .day, value: -1, to: date) ?? date }
        return NudgeLedger.dayKey(day, calendar: calendar)
    }

    /// Is this a moment that says where the night is spent?
    public static func counts(_ date: Date, calendar: Calendar = .current) -> Bool {
        let hour: Int = calendar.component(.hour, from: date)
        return hour >= 21 || hour < 7
    }

    public static func wasHome(marked: String?, now: Date, calendar: Calendar = .current) -> Bool {
        marked == night(now, calendar: calendar)
    }
}

/// The day card on the watch face: the day's plan or readiness first, then daylight, then the
/// caffeine cutoff.
public struct DayFace: Equatable, Sendable {
    public var icon: String
    public var text: String
    public var detail: String?
    /// A few characters for the round complication.
    public var short: String

    public static func make(today: WatchToday?, now: Date,
                            calendar: Calendar = .current) -> DayFace {
        let cutoff: String = today?.cutoffToday ?? "14:00"
        let left: Int = Hero.minutesUntilToday(cutoff, now: now, calendar: calendar) ?? 0
        let coffee: String = left > 0 ? "Caffeine until \(cutoff)" : "No more caffeine"
        let daylight: String? = today?.daylightMin.map { (m: Double) -> String in "Daylight \(Int(m)) min" }

        var short: String = cutoff
        if let score = today?.readiness?.score {
            short = "\(Int(score))"
        } else if let m = today?.daylightMin {
            short = "\(Int(m))m"
        }

        let label: String? = today?.dayPlan?.label.map { (l: String) -> String in "\(l) day" }
        if let lead = label ?? today?.readiness?.call {
            return DayFace(icon: "figure.walk", text: lead, detail: daylight ?? coffee, short: short)
        }
        if let d = daylight {
            return DayFace(icon: "sun.max.fill", text: d, detail: coffee, short: short)
        }
        return DayFace(icon: "cup.and.saucer.fill", text: coffee, detail: nil, short: short)
    }
}
