import Foundation

// "Right now": the single most useful thing at this hour, on the phone's Today and the Watch.
// Chosen on the device from the day the box last sent (GET /watch/today) and the clock, so it is
// right to the minute, on both screens alike, and away from home too. Pure, tested.

/// `day_plan.load`: this week's effort against your usual (box: learning/training_load.py).
public struct TrainingLoad: Codable, Equatable, Sendable {
    public var level: String?          // easing_off | steady | building | high; nil: not yet known
    public var label: String?
    public var ratio: Double?
    public var text: String?
    public var weekMin: Double?
    public var workouts: Double?
    public var easyMin: Double?
    public var moderateMin: Double?
    public var hardMin: Double?

    /// "Easy 80 min · moderate 25 · hard 12" from the Watch's heart rate; nil without any.
    public var zonesLine: String? {
        let e: Double = easyMin ?? 0
        let m: Double = moderateMin ?? 0
        let h: Double = hardMin ?? 0
        guard e + m + h >= 1 else { return nil }
        return "Easy \(Int(e)) min · moderate \(Int(m)) · hard \(Int(h))"
    }
}

/// `recap`: what today means for tonight, in one line (box: learning/evening_recap.py).
public struct EveningRecap: Codable, Equatable, Sendable {
    public var text: String?
    public var bed: String?
    public var quiet: Bool?
}

/// `nap`: whether a nap would help (midday only).
public struct NapHint: Codable, Equatable, Sendable {
    public var suggest: Bool?
    public var reason: String?
}

public struct RightNowCard: Equatable, Sendable {
    public enum Action: Equatable, Sendable { case none, nap, prep, sleep }
    public let id: String
    public let icon: String
    public let title: String
    public let line: String?
    public let action: Action

    init(_ id: String, _ icon: String, _ title: String, _ line: String? = nil,
         _ action: Action = .none) {
        self.id = id
        self.icon = icon
        self.title = title
        self.line = line
        self.action = action
    }
}

public enum RightNow {
    /// Minutes before bedtime from which getting the bed ready is the thing to do (it holds 90).
    static let prepFrom = 90
    static let coffeeFrom = 90

    /// nil: a night is running, or nothing is known yet.
    public static func card(now: Date, today: WatchToday?, status: BedStatus?, away: Bool,
                            calendar: Calendar = .current) -> RightNowCard? {
        let running: Bool = status?.isSessionRunning ?? false
        let phase: DayPhase = DayContext.phase(now: now, sessionRunning: running, today: today,
                                               away: away, calendar: calendar)
        guard phase != .night, let t = today else { return nil }
        let bed: String? = t.recap?.bed ?? t.dayPlan?.bed ?? t.tonight?.inBedBy
        switch phase {
        case .night:
            return nil
        case .bedtime:
            return bedtime(t, bed: bed, now: now, away: away, calendar: calendar)
        case .evening:
            if !away, BedPrep.shows(info: status?.bedPrep, sessionRunning: running, away: away),
               BedPrep.activeDial(status?.bedPrep) == nil,
               let m = DayContext.minutesUntil(bed, now: now, calendar: calendar), m <= prepFrom {
                return RightNowCard("prep", "bed.double.fill", "Get the bed ready",
                                    "In bed by \(bed ?? "") · it holds for 90 minutes.", .prep)
            }
            return evening(t, bed: bed)
        case .morning:
            return ill(t) ?? plan(t)
        case .day:
            return day(t, now: now, away: away, calendar: calendar)
        }
    }

    private static func ill(_ t: WatchToday) -> RightNowCard? {
        guard t.dayPlan?.illness == true else { return nil }
        return RightNowCard("ill", "thermometer.medium", "Ease off today",
                            t.dayPlan?.actions?.first ?? "Your body may be fighting something.")
    }

    private static func plan(_ t: WatchToday) -> RightNowCard? {
        if let p = t.dayPlan, let h = p.headline {
            return RightNowCard("plan", "figure.run", h, p.actions?.first)
        }
        guard let r = t.readiness, let call = r.call else { return nil }
        return RightNowCard("plan", "figure.run", call, r.advice)
    }

    private static func day(_ t: WatchToday, now: Date, away: Bool,
                            calendar: Calendar) -> RightNowCard? {
        if let c = ill(t) { return c }
        let hour: Int = calendar.component(.hour, from: now)
        if !away, t.nap?.suggest == true, hour < 15 {
            return RightNowCard("nap", "powersleep", "A 20-minute nap would help", t.nap?.reason, .nap)
        }
        let cutoff: String = t.cutoffToday
        if let m = Hero.minutesUntilToday(cutoff, now: now, calendar: calendar), m > 0, m <= coffeeFrom {
            return RightNowCard("coffee", "cup.and.saucer.fill", "Last coffee by \(cutoff)",
                                "\(DayContext.span(m)) left. Later than that is still with you at bedtime.")
        }
        if hour >= 10, hour < 16, let d = t.daylightMin, let g = t.daylightGoalMin, d < g / 2 {
            let left: Int = max(5, Int(g - d))
            return RightNowCard("light", "sun.max.fill", "Get outside for \(left) minutes",
                                "Daylight now makes it easier to fall asleep tonight.")
        }
        if let e = t.energy, let a = e.bestStart, let b = e.bestEnd,
           let from = Hero.minutesUntilToday(a, now: now, calendar: calendar), from <= 0,
           let to = Hero.minutesUntilToday(b, now: now, calendar: calendar), to > 0 {
            return RightNowCard("focus", "bolt.fill", "Your best focus time, until \(b)",
                                "Put the work that matters here.")
        }
        if let l = t.dayPlan?.load, l.level == "high" {
            return RightNowCard("load", "figure.cooldown", "Keep today's training easy", l.text)
        }
        return plan(t)
    }

    private static func evening(_ t: WatchToday, bed: String?) -> RightNowCard? {
        if let x = t.recap?.text { return RightNowCard("recap", "moon.stars.fill", "Tonight", x) }
        guard let b = bed else { return plan(t) }
        return RightNowCard("recap", "moon.stars.fill", "In bed by \(b)", nil)
    }

    private static func bedtime(_ t: WatchToday, bed: String?, now: Date, away: Bool,
                                calendar: Calendar) -> RightNowCard {
        var title: String = "Time for bed"
        if let m = DayContext.minutesUntil(bed, now: now, calendar: calendar), m > 0 {
            title = "Bed in \(DayContext.span(m))"
        }
        let line: String? = t.recap?.quiet == false ? t.recap?.text : nil
        return RightNowCard("sleep", "bed.double.fill", title, line, away ? .none : .sleep)
    }
}
