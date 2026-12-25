import Foundation

// The ten-second check-ins: when the phone asks (pure planning), what each notification asks and
// which buttons it has, and what a pressed button means. The notifications themselves are in
// App/CheckinNotifications.swift; the Watch shows the same questions as cards
// (Watch/WatchQuickLog.swift). Pure, tested: Tests/CheckinPlanTests.swift.

/// Quiet hours (Settings > Notifications; stored on the box, `GET /notifications/prefs`).
public struct QuietHours: Codable, Equatable, Sendable {
    public var enabled: Bool
    public var start: String
    public var end: String

    public init(enabled: Bool = false, start: String = "22:00", end: String = "07:00") {
        self.enabled = enabled
        self.start = start
        self.end = end
    }

    enum CodingKeys: String, CodingKey {
        case enabled, start, end
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let on: Bool? = try? c.decodeIfPresent(Bool.self, forKey: .enabled)
        let a: String? = try? c.decodeIfPresent(String.self, forKey: .start)
        let b: String? = try? c.decodeIfPresent(String.self, forKey: .end)
        enabled = on ?? false
        start = a ?? "22:00"
        end = b ?? "07:00"
    }

    /// Inside quiet hours (they may run over midnight). Never when switched off.
    public func contains(_ date: Date, calendar: Calendar = .current) -> Bool {
        guard enabled else { return false }
        return MovementPlanner.inQuiet(date, start: start, end: end, calendar: calendar)
    }

    /// `date` itself when it is outside quiet hours, else the minute they end.
    public func firstAllowed(from date: Date, calendar: Calendar = .current) -> Date {
        guard contains(date, calendar: calendar), let endMin = MovementPlanner.minutes(end) else {
            return date
        }
        let day = calendar.startOfDay(for: date)
        guard let sameDay = calendar.date(bySettingHour: endMin / 60, minute: endMin % 60, second: 0,
                                          of: day) else { return date }
        if sameDay > date { return sameDay }
        return calendar.date(byAdding: .day, value: 1, to: sameDay) ?? date
    }

    /// The last time quiet hours started at or before `date`.
    public func lastStart(before date: Date, calendar: Calendar = .current) -> Date? {
        guard enabled, let startMin = MovementPlanner.minutes(start) else { return nil }
        let day = calendar.startOfDay(for: date)
        guard let sameDay = calendar.date(bySettingHour: startMin / 60, minute: startMin % 60,
                                          second: 0, of: day) else { return nil }
        if sameDay <= date { return sameDay }
        return calendar.date(byAdding: .day, value: -1, to: sameDay)
    }
}

/// A notification the phone plans ahead.
public struct PlannedPrompt: Equatable, Sendable {
    public let at: Date
    /// Delivered without sound: planned while the night was still running, so the phone can't
    /// know you will be up by then.
    public let silent: Bool

    public init(at: Date, silent: Bool) {
        self.at = at
        self.silent = silent
    }
}

public enum CheckinPlan {
    /// Morning: this long after the alarm (or your usual wake).
    public static let morningAfterWakeMin: Double = 30
    /// Morning, once the app has seen the night end: this long from now.
    public static let morningAfterEndMin: Double = 15
    /// Evening: this long before your planned bedtime.
    public static let eveningBeforeBedMin: Double = 120
    public static let defaultBed = "22:30"

    /// The morning check-in ("How was the bed?", then "How did you sleep?").
    /// - While a night runs: `morningAfterWakeMin` after `wake`, silent (never during a night
    ///   with sound). Nothing if there is no wake time to go by.
    /// - Once the night is over and the check-in is still due (04:00-12:00): `morningAfterEndMin`
    ///   from now, with sound, unless it was already asked or answered today (`lastAsked`). A
    ///   prompt already planned for the next 20 minutes is kept, so the time doesn't slide
    ///   every time the app refreshes.
    /// - Moved to the end of quiet hours when it would land in them. Never after 13:00.
    public static func morning(now: Date, wake: Date?, sessionRunning: Bool, checkinDue: Bool,
                               lastAsked: Date?, pending: PlannedPrompt?, quiet: QuietHours,
                               calendar: Calendar = .current) -> PlannedPrompt? {
        if sessionRunning {
            guard let w = wake else { return nil }
            let at = w.addingTimeInterval(morningAfterWakeMin * 60)
            if at <= now { return nil }
            let moved = quiet.firstAllowed(from: at, calendar: calendar)
            return PlannedPrompt(at: moved, silent: true)
        }
        guard checkinDue else { return nil }
        if let l = lastAsked, l <= now, calendar.isDate(l, inSameDayAs: now) { return nil }
        let hour = calendar.component(.hour, from: now)
        guard hour >= 4, hour < 12 else { return nil }
        if let p = pending, !p.silent, p.at > now, p.at.timeIntervalSince(now) <= 20 * 60 {
            return p
        }
        let at = now.addingTimeInterval(morningAfterEndMin * 60)
        let moved = quiet.firstAllowed(from: at, calendar: calendar)
        guard calendar.component(.hour, from: moved) < 13 else { return nil }
        return PlannedPrompt(at: moved, silent: false)
    }

    /// The evening check-in ("Any drinks today?"): `eveningBeforeBedMin` before the planned
    /// bedtime. Never while a night runs, never twice an evening (`lastAsked`: when it was last
    /// shown or answered). If that time is inside quiet hours it moves to 15 minutes before
    /// they start (or is skipped when that is more than 5 h before bed or already past). Opened
    /// inside the last two hours with nothing asked yet: in 5 minutes, if bed is still 45
    /// minutes away.
    public static func evening(now: Date, inBedBy: String?, sessionRunning: Bool, lastAsked: Date?,
                               pending: Date?, quiet: QuietHours,
                               calendar: Calendar = .current) -> Date? {
        if sessionRunning { return nil }
        let planned = DayContext.tonight(inBedBy, now: now, calendar: calendar)
        let fallback = DayContext.tonight(defaultBed, now: now, calendar: calendar)
        guard var bed = planned ?? fallback else { return nil }
        if bed <= now {
            bed = calendar.date(byAdding: .day, value: 1, to: bed) ?? bed
        }
        if let l = lastAsked, l <= now, bed.timeIntervalSince(l) < 16 * 3600 { return nil }
        var at = bed.addingTimeInterval(-eveningBeforeBedMin * 60)
        if at <= now {
            guard bed.timeIntervalSince(now) >= 45 * 60 else { return nil }
            if let p = pending, p > now, p.timeIntervalSince(now) <= 10 * 60 { return p }
            at = now.addingTimeInterval(5 * 60)
        }
        if quiet.contains(at, calendar: calendar) {
            guard let qs = quiet.lastStart(before: at, calendar: calendar) else { return nil }
            let earlier = qs.addingTimeInterval(-15 * 60)
            guard earlier > now, bed.timeIntervalSince(earlier) <= 5 * 3600 else { return nil }
            at = earlier
        }
        return at
    }
}

/// One question a check-in notification (or Watch card) asks.
public enum CheckinQuestion: String, Sendable, CaseIterable {
    case rested, temperature, drinks, meal, stress, coffee

    /// The notification category that carries its buttons.
    public var category: String { "SLEEPCTL_Q_" + rawValue.uppercased() }

    public var title: String {
        switch self {
        case .rested: return "How did you sleep?"
        case .temperature: return "How was the bed?"
        case .drinks: return "Any drinks today?"
        case .meal: return "Finished eating for today?"
        case .stress: return "How stressful was today?"
        case .coffee: return "Had a coffee just now?"
        }
    }

    public var body: String {
        switch self {
        case .rested: return "One tap. Your bed learns from every answer."
        case .temperature: return "Last night, under the covers."
        case .drinks: return "Alcohol changes tonight's sleep; the bed takes it into account."
        case .meal: return "A late meal makes it harder to fall asleep."
        case .stress: return "Stressful days are kept apart, so the bed isn't blamed for them."
        case .coffee: return "From now on, caffeine is still with you at bedtime."
        }
    }

    /// Its buttons, in order.
    public var answers: [CheckinChoice] {
        switch self {
        case .rested:
            return [CheckinChoice(.rested("poor"), "Poor"), CheckinChoice(.rested("ok"), "OK"),
                    CheckinChoice(.rested("great"), "Great")]
        case .temperature:
            return [CheckinChoice(.temperature("cold"), "Too cold"),
                    CheckinChoice(.temperature("right"), "Just right"),
                    CheckinChoice(.temperature("warm"), "Too warm")]
        case .drinks:
            return [CheckinChoice(.drinks(0), "None"), CheckinChoice(.drinks(1), "One"),
                    CheckinChoice(.drinks(2), "Two or more")]
        case .meal:
            return [CheckinChoice(.mealDone(true), "Yes, done"),
                    CheckinChoice(.mealDone(false), "Not yet")]
        case .stress:
            return [CheckinChoice(.stress("low"), "Low"), CheckinChoice(.stress("med"), "Medium"),
                    CheckinChoice(.stress("high"), "High")]
        case .coffee:
            return [CheckinChoice(.coffee(true), "Yes, log a coffee"),
                    CheckinChoice(.coffee(false), "No")]
        }
    }

    /// The morning notification's question: the bed first (the answer most often lost when it
    /// came second), or straight to sleep when the bed was already answered for that night.
    public static func morningFirst(bedAnswered: Bool) -> CheckinQuestion {
        bedAnswered ? .rested : .temperature
    }

    /// The question that follows straight after an answer (a second notification).
    public var next: CheckinQuestion? {
        switch self {
        case .temperature: return .rested
        case .drinks: return .meal
        case .meal: return .stress
        case .rested, .stress, .coffee: return nil
        }
    }
}

/// One button of a question.
public struct CheckinChoice: Equatable, Sendable, Identifiable {
    public let action: CheckinAction
    public let title: String
    public var id: String { action.identifier }

    public init(_ action: CheckinAction, _ title: String) {
        self.action = action
        self.title = title
    }
}

/// A pressed button.
public enum CheckinAction: Equatable, Sendable {
    case rested(String)         // poor | ok | great
    case temperature(String)    // cold | right | warm
    case drinks(Int)            // 0 | 1 | 2 (2 = two or more)
    case mealDone(Bool)
    case stress(String)         // low | med | high
    case coffee(Bool)

    public static let prefix = "SLEEPCTL_A."

    public var question: CheckinQuestion {
        switch self {
        case .rested: return .rested
        case .temperature: return .temperature
        case .drinks: return .drinks
        case .mealDone: return .meal
        case .stress: return .stress
        case .coffee: return .coffee
        }
    }

    /// The notification action identifier ("SLEEPCTL_A.rested.ok").
    public var identifier: String {
        let value: String
        switch self {
        case .rested(let w): value = w
        case .temperature(let w): value = w
        case .drinks(let n): value = String(n)
        case .mealDone(let b): value = b ? "yes" : "no"
        case .stress(let w): value = w
        case .coffee(let b): value = b ? "yes" : "no"
        }
        return CheckinAction.prefix + question.rawValue + "." + value
    }

    public static func parse(_ identifier: String) -> CheckinAction? {
        guard identifier.hasPrefix(prefix) else { return nil }
        let rest = String(identifier.dropFirst(prefix.count))
        let parts = rest.split(separator: ".").map { String($0) }
        guard parts.count == 2, let q = CheckinQuestion(rawValue: parts[0]) else { return nil }
        let v = parts[1]
        switch q {
        case .rested:
            guard restedScore(v) != nil else { return nil }
            return .rested(v)
        case .temperature:
            guard boxTemperature(v) != nil else { return nil }
            return .temperature(v)
        case .drinks:
            guard let n = Int(v), (0...2).contains(n) else { return nil }
            return .drinks(n)
        case .meal:
            if v == "yes" { return .mealDone(true) }
            if v == "no" { return .mealDone(false) }
            return nil
        case .stress:
            guard ["low", "med", "high"].contains(v) else { return nil }
            return .stress(v)
        case .coffee:
            if v == "yes" { return .coffee(true) }
            if v == "no" { return .coffee(false) }
            return nil
        }
    }

    /// Poor / OK / Great on the box's 0-10 "rested" (the middles of 1-2, 3 and 4-5 out of 5).
    public static func restedScore(_ word: String) -> Double? {
        switch word {
        case "poor": return 3
        case "ok": return 6
        case "great": return 9
        default: return nil
        }
    }

    /// Too cold / Just right / Too warm as the box's review words.
    public static func boxTemperature(_ word: String) -> String? {
        switch word {
        case "cold": return "too_cold"
        case "right": return "right"
        case "warm": return "too_warm"
        default: return nil
        }
    }

    /// What the phone says back once the answer is saved.
    public var thanks: String {
        switch self {
        case .rested: return "Saved."
        case .temperature(let w):
            if w == "cold" { return "Saved. Tonight starts a little warmer." }
            if w == "warm" { return "Saved. Tonight starts a little colder." }
            return "Saved. Tonight stays as it was."
        case .drinks(let n): return n == 0 ? "Saved: none." : "Saved."
        case .mealDone, .stress: return "Saved."
        case .coffee(let yes): return yes ? "Coffee logged." : "Nothing logged."
        }
    }
}
