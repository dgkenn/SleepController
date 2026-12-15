import Foundation

// Daytime movement: the fitness trend (GET /fitness/trend), today's movement target
// (GET /day/movement) and when not to prompt a movement break (GET /day/busy). Models follow
// Models.swift: every field optional, snake_case from the box, numbers as Double.
// The planning helpers at the bottom are pure (Foundation only) and covered by
// Tests/MovementTests.swift; App/MovementCoach.swift does the HealthKit and notifications.

// MARK: fitness trend

public struct FitnessEvidence: Codable, Equatable, Sendable, Identifiable {
    public var signal: String?
    public var recent: Double?
    public var prior: Double?
    public var delta: Double?
    public var vote: Double?
    public var text: String?
    public var id: String { signal ?? text ?? "evidence" }
}

public struct FitnessWeek: Codable, Equatable, Sendable, Identifiable {
    public var week: String?
    public var workouts: Double?
    public var hrr1: Double?
    public var restingHr: Double?
    public var vo2max: Double?
    public var id: String { week ?? "week" }
}

public struct FitnessTrend: Codable, Equatable, Sendable {
    public var verdict: String?          // improving | steady | slipping | unknown
    public var score: Double?
    public var headline: String?
    public var evidence: [FitnessEvidence]?
    public var weeks: [FitnessWeek]?
    public var note: String?
}

// MARK: today's movement

public struct MoveStepProgress: Codable, Equatable, Sendable {
    public var target: Double?
    public var usual: Double?
    public var soFar: Double?
    public var pct: Double?
    public var expectedByNow: Double?
    public var pace: String?             // early | ahead | on pace | behind | done
    public var remaining: Double?
    public var personal: Bool?
    public var baseDays: Double?
}

public struct MoveEnergyProgress: Codable, Equatable, Sendable {
    public var targetKcal: Double?
    public var usualKcal: Double?
    public var soFarKcal: Double?
    public var pace: String?
    public var pct: Double?
}

public struct MealWalkStatus: Codable, Equatable, Sendable, Identifiable {
    public var at: String?
    public var kind: String?
    public var stepsAfter: Double?
    public var status: String?           // walked | pending | missed
    public var id: String { (at ?? "") + (kind ?? "") }
}

public struct DayMovement: Codable, Equatable, Sendable {
    public var date: String?
    public var mode: String?             // push | maintain | recover
    public var readinessCall: String?
    public var multiplier: Double?
    public var modeText: String?
    public var steps: MoveStepProgress?
    public var activeEnergy: MoveEnergyProgress?
    public var profile: [Double]?
    public var headline: String?
    public var note: String?
    public var mealWalks: [MealWalkStatus]?
}

// MARK: when not to prompt

public struct MoveBusyBlock: Codable, Equatable, Sendable {
    public var start: String?
    public var end: String?
}

public struct MoveQuietHours: Codable, Equatable, Sendable {
    public var start: String?
    public var end: String?
}

public struct MoveDayBusy: Codable, Equatable, Sendable {
    public var date: String?
    public var busy: [MoveBusyBlock]?
    public var inMeeting: Bool?
    public var quiet: MoveQuietHours?
    public var inQuietHours: Bool?
    public var sleeping: Bool?
    public var away: Bool?
    public var calendar: Bool?
    public var promptsOk: Bool?
    public var sitMin: Double?
    public var breakMin: Double?
    public var walkAfterMealMin: Double?
}

public extension APIClient {
    func fitnessTrend() async throws -> FitnessTrend {
        try decode(FitnessTrend.self, try await request("GET", "/fitness/trend"))
    }

    func dayMovement() async throws -> DayMovement {
        try decode(DayMovement.self, try await request("GET", "/day/movement"))
    }

    func moveDayBusy() async throws -> MoveDayBusy {
        try decode(MoveDayBusy.self, try await request("GET", "/day/busy"))
    }
}

// MARK: planning (pure)

public enum MovementPlanner {
    public static let defaultQuietStart = "21:30"
    public static let defaultQuietEnd = "08:00"
    public static let sitMinutes: Double = 50
    public static let mealWalkMinutes: Double = 12
    /// Steps after a meal that count as the walk (about six minutes of walking).
    public static let walkDoneSteps: Double = 600
    /// A step sample this big means you were walking, not shifting in the chair.
    public static let movedSteps: Double = 25

    /// "21:30" -> 1290 (minutes after midnight), nil if unreadable.
    public static func minutes(_ hm: String) -> Int? {
        let parts = hm.split(separator: ":")
        guard parts.count >= 2, let h = Int(parts[0]), let m = Int(parts[1].prefix(2)),
              (0..<24).contains(h), (0..<60).contains(m) else { return nil }
        return h * 60 + m
    }

    /// Inside the quiet hours (they may wrap midnight: 21:30 -> 08:00).
    public static func inQuiet(_ date: Date, start: String = defaultQuietStart,
                               end: String = defaultQuietEnd,
                               calendar: Calendar = .current) -> Bool {
        guard let a = minutes(start), let b = minutes(end) else { return false }
        let c = calendar.dateComponents([.hour, .minute], from: date)
        let m = (c.hour ?? 0) * 60 + (c.minute ?? 0)
        return a > b ? (m >= a || m < b) : (m >= a && m < b)
    }

    /// The box's local "2026-06-30T09:00" (no zone) as a Date in this phone's zone.
    public static func parseLocal(_ s: String, timeZone: TimeZone = .current) -> Date? {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = timeZone
        for fmt in ["yyyy-MM-dd'T'HH:mm", "yyyy-MM-dd'T'HH:mm:ss"] {
            f.dateFormat = fmt
            if let d = f.date(from: s) { return d }
        }
        return nil
    }

    public static func blocks(_ busy: [MoveBusyBlock]?, timeZone: TimeZone = .current) -> [DateInterval] {
        (busy ?? []).compactMap { b in
            guard let s = b.start.flatMap({ parseLocal($0, timeZone: timeZone) }),
                  let e = b.end.flatMap({ parseLocal($0, timeZone: timeZone) }), e > s else { return nil }
            return DateInterval(start: s, end: e)
        }
    }

    private static func block(at t: Date, in busy: [DateInterval]) -> DateInterval? {
        busy.first { t >= $0.start && t < $0.end }
    }

    /// When to nudge: ``sitMin`` after you last moved, then every ``repeatMin`` while you stay
    /// still (never sooner than ``minLeadMin`` from now); a prompt that lands in a meeting moves
    /// to two minutes after it ends; none in the quiet hours (the evening and night) and none
    /// more than 12 h ahead. Oldest first.
    public static func breakPrompts(lastMove: Date, now: Date, sitMin: Double = sitMinutes,
                                    repeatMin: Double = sitMinutes, busy: [DateInterval] = [],
                                    quietStart: String = defaultQuietStart,
                                    quietEnd: String = defaultQuietEnd, maxCount: Int = 4,
                                    minLeadMin: Double = 10,
                                    calendar: Calendar = .current) -> [Date] {
        var out: [Date] = []
        // never sooner than ``minLeadMin`` from now: the Watch's steps reach Health a few
        // minutes late, so "last moved" can be older than it really is
        var t = max(lastMove.addingTimeInterval(sitMin * 60), now.addingTimeInterval(minLeadMin * 60))
        let horizon = now.addingTimeInterval(12 * 3600)
        var steps = 0
        while out.count < maxCount, t < horizon, steps < 50 {
            steps += 1
            if inQuiet(t, start: quietStart, end: quietEnd, calendar: calendar) { break }
            if let b = block(at: t, in: busy) {
                t = b.end.addingTimeInterval(120)
                continue
            }
            out.append(t)
            t = t.addingTimeInterval(max(10, repeatMin) * 60)
        }
        return out
    }

    /// The walk-after-a-meal prompt: ``afterMin`` after eating, unless that lands in the quiet
    /// hours or a meeting (then there's no prompt: it would come too late to matter).
    public static func mealWalkPrompt(mealAt: Date, afterMin: Double = mealWalkMinutes,
                                      busy: [DateInterval] = [],
                                      quietStart: String = defaultQuietStart,
                                      quietEnd: String = defaultQuietEnd,
                                      calendar: Calendar = .current) -> Date? {
        let t = mealAt.addingTimeInterval(afterMin * 60)
        if inQuiet(t, start: quietStart, end: quietEnd, calendar: calendar) { return nil }
        if block(at: t, in: busy) != nil { return nil }
        return t
    }

    /// Share of the day's steps you usually have by ``now`` (the box's 24-hour cumulative
    /// profile, linear within the hour). A flat ramp when the profile is missing.
    public static func expectedShare(profile: [Double]?, now: Date,
                                     calendar: Calendar = .current) -> Double {
        let c = calendar.dateComponents([.hour, .minute], from: now)
        let h = c.hour ?? 0
        let frac = Double(c.minute ?? 0) / 60
        guard let p = profile, p.count == 24 else { return min(1, (Double(h) + frac) / 24) }
        let before = h > 0 ? p[h - 1] : 0
        return max(0, min(1, before + (p[h] - before) * frac))
    }

    /// "done" | "early" | "ahead" | "on pace" | "behind" -- the box's rule (learning.movement_target).
    public static func pace(soFar: Double, target: Double, profile: [Double]?, now: Date,
                            calendar: Calendar = .current) -> String {
        guard target > 0 else { return "early" }
        if soFar >= target { return "done" }
        let expected = target * expectedShare(profile: profile, now: now, calendar: calendar)
        if expected < 300 { return "early" }
        let r = soFar / expected
        return r >= 1.1 ? "ahead" : (r >= 0.85 ? "on pace" : "behind")
    }

    /// "Steps 4,210 / 8,800 · on pace" for the Watch and the card.
    public static func glance(soFar: Double, target: Double, pace: String) -> String {
        let f = NumberFormatter()
        f.numberStyle = .decimal
        f.maximumFractionDigits = 0
        let a = f.string(from: NSNumber(value: soFar.rounded())) ?? "\(Int(soFar))"
        let b = f.string(from: NSNumber(value: target.rounded())) ?? "\(Int(target))"
        return "Steps \(a) / \(b) · \(pace)"
    }
}
