import Foundation

// The daytime layer from the box (dashboard/api/app/day_features.py):
//   GET /watch/today  `day_plan`  the morning's call: PUSH / MAINTAIN / RECOVER (learning/day_plan.py)
//   GET /watch/today  `energy`    the energy forecast's headline
//   GET /day/energy               the full alertness curve, 15-min steps (learning/energy_forecast.py)
// Same rules as Models.swift: every field optional, snake_case from the box.

public struct DayPlanBrief: Codable, Equatable, Sendable {
    public var call: String?            // PUSH | MAINTAIN | RECOVER
    public var label: String?           // Push | Maintain | Recover
    public var headline: String?
    public var trainingLine: String?    // "Easy · Zone 1-2 only · volume about half"
    public var suggestion: String?      // one line for the workout app (Zone)
    public var intensity: String?       // hard | moderate | easy | rest
    public var caffeineCutoff: String?
    public var bed: String?             // tonight's target in-bed time
    public var windDown: String?
    public var earlierByMin: Double?
    public var actions: [String]?
    public var illness: Bool?
    public var tonightComfort: String?
    public var focusWindow: String?
    public var load: TrainingLoad?
}

public struct EnergyBrief: Codable, Equatable, Sendable {
    public var summary: String?
    public var bestStart: String?
    public var bestEnd: String?
    public var dip: String?
    public var warnings: [String]?
}

public struct EnergyPoint: Codable, Equatable, Sendable {
    public var t: String?
    public var alertness: Double?
    public var zone: String?            // peak | dip | low | steady
}

public struct EnergyWindow: Codable, Equatable, Sendable {
    public var start: String?
    public var end: String?
    public var peak: String?
    public var clock: String?
    public var alertness: Double?
}

public struct EnergyEvent: Codable, Equatable, Sendable, Identifiable {
    public var start: String?
    public var end: String?
    public var title: String?
    public var alertness: Double?
    public var zone: String?
    public var demanding: Bool?
    public var warning: String?
    public var id: String { (start ?? "") + (title ?? "") }
}

public struct EnergyNow: Codable, Equatable, Sendable {
    public var clock: String?
    public var alertness: Double?
    public var zone: String?
}

public struct EnergyForecast: Codable, Equatable, Sendable {
    public var date: String?
    public var wake: String?
    public var bed: String?
    public var stepMin: Double?
    public var points: [EnergyPoint]?
    public var bestWindow: EnergyWindow?
    public var dip: EnergyWindow?
    public var events: [EnergyEvent]?
    public var warnings: [String]?
    public var summary: String?
    public var now: EnergyNow?
}

public struct EnergySample: Identifiable, Equatable, Sendable {
    public let date: Date
    public let value: Double
    public let zone: String
    public var id: Date { date }
}

/// A shaded stretch on the chart: the focus window, the dip, or a calendar event.
public struct EnergySpan: Identifiable, Equatable, Sendable {
    public let id: String
    public let start: Date
    public let end: Date
    public let kind: String             // focus | dip | event | warning
}

public extension WatchToday {
    /// Today's caffeine cutoff: the day plan's (earlier on a Recover day) if the box sent one.
    var cutoffToday: String { dayPlan?.caffeineCutoff ?? caffeineCutoff ?? "14:00" }
}

/// Pure helpers for the energy chart (Tests/DayPlanTests.swift).
public enum EnergyMath {
    /// "HH:MM" on the forecast's day. With `wake`, a time earlier than the wake time is after
    /// midnight (a late bedtime), so it lands on the next day.
    public static func date(_ hhmm: String?, wake: String?, on day: Date,
                            calendar: Calendar = .current) -> Date? {
        guard let t = DayContext.parse(hhmm) else { return nil }
        let start = calendar.startOfDay(for: day)
        guard let d = calendar.date(bySettingHour: t.0, minute: t.1, second: 0, of: start) else { return nil }
        if let w = DayContext.parse(wake), t.0 * 60 + t.1 < w.0 * 60 + w.1 {
            return calendar.date(byAdding: .day, value: 1, to: d)
        }
        return d
    }

    public static func series(_ f: EnergyForecast, on day: Date,
                              calendar: Calendar = .current) -> [EnergySample] {
        (f.points ?? []).compactMap { p -> EnergySample? in
            guard let v = p.alertness, let d = date(p.t, wake: f.wake, on: day, calendar: calendar) else {
                return nil
            }
            return EnergySample(date: d, value: v, zone: p.zone ?? "steady")
        }
    }

    /// The focus window, the dip and today's events, clipped to the curve.
    public static func spans(_ f: EnergyForecast, on day: Date,
                             calendar: Calendar = .current) -> [EnergySpan] {
        let s = series(f, on: day, calendar: calendar)
        guard let lo = s.first?.date, let hi = s.last?.date, lo < hi else { return [] }
        var out: [EnergySpan] = []
        func add(_ id: String, _ a: String?, _ b: String?, _ kind: String, wake: String?) {
            guard var x = date(a, wake: wake, on: day, calendar: calendar),
                  var y = date(b, wake: wake, on: day, calendar: calendar) else { return }
            x = max(x, lo)
            y = min(y, hi)
            if y > x { out.append(EnergySpan(id: id, start: x, end: y, kind: kind)) }
        }
        add("focus", f.bestWindow?.start, f.bestWindow?.end, "focus", wake: f.wake)
        add("dip", f.dip?.start, f.dip?.end, "dip", wake: f.wake)
        for e in f.events ?? [] {
            add("event-" + e.id, e.start, e.end, e.warning == nil ? "event" : "warning", wake: nil)
        }
        return out
    }
}

public extension APIClient {
    func energyForecast() async throws -> EnergyForecast {
        try decode(EnergyForecast.self, try await request("GET", "/day/energy"))
    }
}
