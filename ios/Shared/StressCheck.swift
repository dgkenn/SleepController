import Foundation

/// One heart-rate reading (the Watch's own, from HealthKit).
public struct HRSample: Equatable, Sendable {
    public var at: Date
    public var bpm: Double
    /// Apple tags each heart-rate reading with a motion context; "active" = you were moving.
    public var active: Bool
    public init(at: Date, bpm: Double, active: Bool = false) {
        self.at = at
        self.bpm = bpm
        self.active = active
    }
}

/// Daytime stress check (pure, tested in Tests/StressCheckTests.swift): is the heart rate up
/// while you sit still, so two minutes of slow breathing are worth offering?
///
/// "Up" = every reading in the last `windowMin` minutes at or above your resting heart rate plus
/// a margin (`max(15 bpm, 25 % of resting)`), at least `minSamples` readings spanning
/// `minSpanMin` minutes, (almost) no steps in the same window and no reading Apple tagged as
/// "active" (moving), so a walk up the stairs or a bike ride does not count. Out of the
/// Watch's workouts, the 60 minutes after one, the evening and the night (the evening has its
/// own wind-down breathing), and at most `maxPerDay` a day, `minGapMin`
/// apart. Meetings: the Watch cannot see your calendar without another permission, so the
/// prompt is an ordinary notification that a Work / Do Not Disturb Focus holds back, and
/// "Not now" quiets it for two hours.
///
/// Limits (watchOS): with no workout running, the Watch measures heart rate only every few
/// minutes, and background wake-ups are budgeted (a few an hour, more with the complication on
/// the watch face), so a prompt can come 10-20 minutes after the rise, or not at all.
public enum StressCheck {
    public static let windowMin = 15.0
    public static let minSamples = 2
    public static let minSpanMin = 4.0
    public static let freshMin = 8.0          // the newest reading must be this recent
    public static let maxSteps = 40.0          // in the window: sitting, not walking
    public static let maxPerDay = 3
    public static let minGapMin = 120.0
    public static let quietFromHour = 21       // evening + night: no prompts
    public static let quietUntilHour = 8
    public static let workoutCooldownMin = 60.0

    public struct Decision: Equatable, Sendable {
        public var prompt: Bool
        public var reason: String
        public var thresholdBPM: Double?
        public var lowestBPM: Double?
    }

    public static func threshold(restingBPM: Double) -> Double {
        restingBPM + max(15, restingBPM * 0.25)
    }

    /// The prompts already shown today (same calendar day as `now`).
    public static func today(_ prompts: [Date], now: Date, calendar: Calendar = .current) -> [Date] {
        prompts.filter { calendar.isDate($0, inSameDayAs: now) && $0 <= now }
    }

    public static func evaluate(samples: [HRSample], stepsInWindow: Double, restingBPM: Double?,
                                now: Date, prompts: [Date], lastWorkoutEnd: Date? = nil,
                                inWorkout: Bool = false, sessionRunning: Bool = false,
                                snoozedUntil: Date? = nil,
                                calendar: Calendar = .current) -> Decision {
        func no(_ why: String, _ thr: Double? = nil, _ low: Double? = nil) -> Decision {
            Decision(prompt: false, reason: why, thresholdBPM: thr, lowestBPM: low)
        }
        if sessionRunning { return no("a sleep session is running") }
        if inWorkout { return no("in a workout") }
        let hour = calendar.component(.hour, from: now)
        if hour >= quietFromHour || hour < quietUntilHour { return no("quiet hours") }
        if let s = snoozedUntil, now < s { return no("snoozed") }
        if let w = lastWorkoutEnd, now.timeIntervalSince(w) < workoutCooldownMin * 60 {
            return no("just after a workout")
        }
        let shown = today(prompts, now: now, calendar: calendar)
        if shown.count >= maxPerDay { return no("enough for today") }
        if let last = shown.max(), now.timeIntervalSince(last) < minGapMin * 60 {
            return no("too soon after the last one")
        }
        guard let rest = restingBPM, rest > 25, rest < 140 else { return no("no resting heart rate") }
        let thr = threshold(restingBPM: rest)
        let lo = now.addingTimeInterval(-windowMin * 60)
        let recent = samples.filter { $0.at >= lo && $0.at <= now }.sorted { $0.at < $1.at }
        guard recent.count >= minSamples, let first = recent.first, let last = recent.last else {
            return no("not enough readings", thr)
        }
        if last.at.timeIntervalSince(first.at) < minSpanMin * 60 { return no("too short", thr) }
        if now.timeIntervalSince(last.at) > freshMin * 60 { return no("readings too old", thr) }
        let lowest = recent.map(\.bpm).min() ?? 0
        if lowest < thr { return no("heart rate not raised", thr, lowest) }
        if stepsInWindow > maxSteps || recent.contains(where: \.active) {
            return no("moving", thr, lowest)
        }
        return Decision(prompt: true, reason: "raised at rest", thresholdBPM: thr, lowestBPM: lowest)
    }
}
