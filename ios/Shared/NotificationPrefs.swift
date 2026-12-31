import Foundation

// The notification centre (Settings > Notifications): the box's settings and catalog
// (`GET/PUT /notifications/prefs`, dashboard/api/app/notification_prefs.py), the notifications
// this phone schedules itself, and the rules the phone applies to its own (quiet hours, the
// daily cap on coaching). Pure parts tested: Tests/NotificationPrefsTests.swift.

public struct DigestPrefs: Codable, Equatable, Sendable {
    public var enabled: Bool
    public var morning: String
    public var evening: String

    public init(enabled: Bool = false, morning: String = "08:00", evening: String = "18:30") {
        self.enabled = enabled
        self.morning = morning
        self.evening = evening
    }

    enum CodingKeys: String, CodingKey {
        case enabled, morning, evening
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let on: Bool? = try? c.decodeIfPresent(Bool.self, forKey: .enabled)
        let a: String? = try? c.decodeIfPresent(String.self, forKey: .morning)
        let b: String? = try? c.decodeIfPresent(String.self, forKey: .evening)
        enabled = on ?? false
        morning = a ?? "08:00"
        evening = b ?? "18:30"
    }
}

/// One push the box can send, with its switch.
public struct NotifyKind: Codable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var group: String?
    public var title: String?
    public var why: String?
    /// Sent at once, also in quiet hours (alarms, trouble during the night).
    public var urgent: Bool?
    public var on: Bool?
    public var id: String { key ?? title ?? "kind" }
}

public struct NotifyGroup: Codable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var title: String?
    public var id: String { key ?? title ?? "group" }
}

public struct NotifyToday: Codable, Equatable, Sendable {
    public var coachingSent: Int?
    public var waiting: Int?
    public var quietNow: Bool?
}

public struct NotificationPrefs: Codable, Equatable, Sendable {
    public var quiet: QuietHours?
    /// Coaching nudges a day; 0 = no limit.
    public var coachingCap: Int?
    public var digest: DigestPrefs?
    public var groups: [NotifyGroup]?
    public var catalog: [NotifyKind]?
    public var today: NotifyToday?

    public var quietHours: QuietHours { quiet ?? QuietHours() }
    public var cap: Int { max(0, coachingCap ?? 0) }

    public func kinds(in group: String) -> [NotifyKind] {
        (catalog ?? []).filter { $0.group == group }
    }
}

/// A notification this phone schedules itself (the box never sees it). Its switch is kept on
/// the phone, under `defaultsKey`.
public struct LocalNotifyKind: Equatable, Sendable, Identifiable {
    public let key: String
    public let group: String
    public let title: String
    public let why: String
    public let defaultsKey: String
    public let defaultOn: Bool
    public let urgent: Bool
    public var id: String { key }

    public init(key: String, group: String, title: String, why: String, defaultsKey: String,
                defaultOn: Bool, urgent: Bool = false) {
        self.key = key
        self.group = group
        self.title = title
        self.why = why
        self.defaultsKey = defaultsKey
        self.defaultOn = defaultOn
        self.urgent = urgent
    }

    public func isOn(_ defaults: UserDefaults) -> Bool {
        (defaults.object(forKey: defaultsKey) as? Bool) ?? defaultOn
    }
}

public enum LocalNotify {
    /// The four groups, in order (the box sends the same list; this is the offline copy).
    public static let groups: [NotifyGroup] = [
        NotifyGroup(key: "bed", title: "Bed & alarm"),
        NotifyGroup(key: "coaching", title: "Coaching"),
        NotifyGroup(key: "health", title: "Health warnings"),
        NotifyGroup(key: "reports", title: "Check-ins & reports"),
    ]

    public static let alarm = LocalNotifyKind(
        key: "alarm_local", group: "bed", title: "Alarm on this phone",
        why: "At your wake time, with Snooze and I'm awake buttons on the lock screen. The bed wakes you either way.",
        defaultsKey: "notify.alarm", defaultOn: true, urgent: true)
    public static let headingHome = LocalNotifyKind(
        key: "heading_home", group: "bed", title: "Nearly home near bedtime",
        why: "Offers to warm or cool the bed before you get in. Needs \"This is home\" in Settings.",
        defaultsKey: "notify.headingHome", defaultOn: true)
    public static let moveBreaks = LocalNotifyKind(
        key: "move_breaks", group: "coaching", title: "Time to move",
        why: "After about 50 minutes sitting still. Not in meetings, in the evening or at night.",
        defaultsKey: "move.breaks", defaultOn: false)
    public static let mealWalk = LocalNotifyKind(
        key: "meal_walk", group: "coaching", title: "Walk after a meal",
        why: "12 minutes after you log a meal: a short walk blunts the sugar spike.",
        defaultsKey: "move.mealWalks", defaultOn: true)
    public static let coffeeCheck = LocalNotifyKind(
        key: "coffee_check", group: "coaching", title: "Coffee check",
        why: "At your \"last coffee by\" time, with a Yes button that logs one. Late caffeine is still with you at bedtime.",
        defaultsKey: "notify.coffeeCheck", defaultOn: false)
    public static let workAir = LocalNotifyKind(
        key: "work_air", group: "coaching", title: "Open a window (where you work)",
        why: "When the air in your work room is stale. Needs a HomeKit CO2 sensor there.",
        defaultsKey: "notify.workAir", defaultOn: true)
    public static let morningCheckin = LocalNotifyKind(
        key: "checkin_morning", group: "reports", title: "Morning check-in",
        why: "After you get up: how the bed felt and how you slept, answered with one tap each.",
        defaultsKey: "notify.checkin.morning", defaultOn: true)
    public static let eveningCheckin = LocalNotifyKind(
        key: "checkin_evening", group: "reports", title: "Evening check-in",
        why: "About two hours before bed: drinks, last meal, stress. Three taps, no typing.",
        defaultsKey: "notify.checkin.evening", defaultOn: true)

    public static let all: [LocalNotifyKind] = [alarm, headingHome, moveBreaks, mealWalk, coffeeCheck, workAir,
                                               morningCheckin, eveningCheckin]

    public static func kinds(in group: String) -> [LocalNotifyKind] {
        all.filter { $0.group == group }
    }
}

/// What the phone scheduled today, so the daily cap can count what was actually shown: an entry
/// whose time has passed was delivered; one still ahead can be re-planned or dropped.
public struct NudgeLedger: Codable, Equatable, Sendable {
    public var day: String
    public var times: [String: Date]

    public init(day: String = "", times: [String: Date] = [:]) {
        self.day = day
        self.times = times
    }

    public static func dayKey(_ date: Date, calendar: Calendar = .current) -> String {
        let c = calendar.dateComponents([.year, .month, .day], from: date)
        return String(format: "%04d-%02d-%02d", c.year ?? 0, c.month ?? 0, c.day ?? 0)
    }

    /// The ledger for today: yesterday's entries are dropped.
    public func rolled(to now: Date, calendar: Calendar = .current) -> NudgeLedger {
        let today = NudgeLedger.dayKey(now, calendar: calendar)
        if day == today { return self }
        return NudgeLedger(day: today, times: [:])
    }

    /// Shown so far today.
    public func delivered(now: Date) -> Int {
        var n = 0
        for (_, t) in times where t <= now { n += 1 }
        return n
    }

    /// Forget the planned-but-not-yet-shown entries whose id starts with `prefix`.
    public mutating func dropPending(prefix: String, now: Date) {
        let stale = times.filter { $0.key.hasPrefix(prefix) && $0.value > now }
        for (k, _) in stale { times.removeValue(forKey: k) }
    }

    /// A delivered entry keeps its place under a new key, so re-using an id doesn't erase it.
    public mutating func record(id: String, at: Date, now: Date) {
        if let old = times[id], old <= now {
            times[id + "@" + String(Int(old.timeIntervalSince1970))] = old
        }
        times[id] = at
    }
}

public enum NotifyRules {
    /// The times the phone may still use for coaching notifications today: none in quiet hours,
    /// and no more than the daily cap leaves (`cap` 0 = no limit; `used` = shown so far today,
    /// by the phone and by the box). Order kept.
    public static func allowed(_ times: [Date], quiet: QuietHours, cap: Int, used: Int,
                               calendar: Calendar = .current) -> [Date] {
        let open = times.filter { !quiet.contains($0, calendar: calendar) }
        if cap <= 0 { return open }
        let room = max(0, cap - used)
        return Array(open.prefix(room))
    }

    /// "22:00" -> a Date today at that time (for the time pickers), nil if unreadable.
    public static func date(_ hhmm: String, on day: Date = Date(),
                            calendar: Calendar = .current) -> Date? {
        guard let m = MovementPlanner.minutes(hhmm) else { return nil }
        return calendar.date(bySettingHour: m / 60, minute: m % 60, second: 0,
                             of: calendar.startOfDay(for: day))
    }

    /// A Date -> "22:00".
    public static func hhmm(_ date: Date, calendar: Calendar = .current) -> String {
        let c = calendar.dateComponents([.hour, .minute], from: date)
        return String(format: "%02d:%02d", c.hour ?? 0, c.minute ?? 0)
    }

    /// One line under the quiet-hours rows.
    public static func summary(quiet: QuietHours, cap: Int, digest: DigestPrefs) -> String {
        var parts: [String] = []
        if quiet.enabled {
            parts.append("Quiet from \(quiet.start) to \(quiet.end)")
        } else {
            parts.append("No quiet hours")
        }
        if digest.enabled {
            parts.append("coaching arrives as two summaries (\(digest.morning) and \(digest.evening))")
        } else if cap > 0 {
            parts.append("at most \(cap) coaching nudge\(cap == 1 ? "" : "s") a day")
        } else {
            parts.append("no limit on coaching nudges")
        }
        return parts.joined(separator: "; ") + "."
    }
}

public extension APIClient {
    func notificationPrefs() async throws -> NotificationPrefs {
        try decode(NotificationPrefs.self, try await request("GET", "/notifications/prefs"))
    }

    /// Change part of the settings (`PUT /notifications/prefs`): only what is passed changes.
    @discardableResult
    func setNotificationPrefs(quiet: QuietHours? = nil, coachingCap: Int? = nil,
                              digest: DigestPrefs? = nil,
                              kinds: [String: Bool]? = nil) async throws -> NotificationPrefs {
        var body: [String: Any] = [:]
        if let q = quiet {
            let quietBody: [String: Any] = ["enabled": q.enabled, "start": q.start, "end": q.end]
            body["quiet"] = quietBody
        }
        if let c = coachingCap { body["coaching_cap"] = max(0, min(20, c)) }
        if let d = digest {
            let digestBody: [String: Any] = ["enabled": d.enabled, "morning": d.morning,
                                             "evening": d.evening]
            body["digest"] = digestBody
        }
        if let k = kinds { body["kinds"] = k }
        return try decode(NotificationPrefs.self,
                          try await request("PUT", "/notifications/prefs", json: body))
    }
}

/// The last settings the box gave, kept in the App Group so the phone can apply quiet hours and
/// the cap to its own notifications without asking the box each time.
public enum NotificationPrefsCache {
    static let key = "notify.prefs"

    public static func load(_ defaults: UserDefaults = Store.shared.defaults) -> NotificationPrefs? {
        guard let d = defaults.data(forKey: key) else { return nil }
        return try? JSON.decoder.decode(NotificationPrefs.self, from: d)
    }

    public static func save(_ prefs: NotificationPrefs,
                            _ defaults: UserDefaults = Store.shared.defaults) {
        if let d = try? JSON.encoder.encode(prefs) { defaults.set(d, forKey: key) }
    }
}
