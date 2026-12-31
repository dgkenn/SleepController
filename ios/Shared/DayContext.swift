import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking   // Linux only (the API contract check)
#endif

/// What the Watch (and the phone's Home) should put first right now: decided from the clock,
/// tonight's plan from the box (`GET /watch/today`), whether a night is running, and whether
/// you are home (the box's home address answers) or away.
public enum DayPhase: String, Sendable {
    case night      // a session is running: dial, I'm awake; dark and minimal
    case morning    // after waking: how rested, mood, last night
    case day        // daylight progress, caffeine taps with the cutoff
    case evening    // wind-down: bed in X h, caffeine done, drinks
    case bedtime    // the hour before bed: Going to sleep first
}

public enum Place: String, Sendable {
    case home, away, unknown
}

public struct TravelTimes: Codable, Equatable, Sendable {
    public var bed: String?
    public var wake: String?
    public var seekLight: [String]?
    public var avoidLight: [String]?
}

public struct TravelToday: Codable, Equatable, Sendable {
    public var phase: String?
    public var home: TravelTimes?
    public var destination: TravelTimes?
    public var shiftedH: Double?
    public var shiftH: Double?
}

public struct TonightPlan: Codable, Equatable, Sendable {
    public var inBedBy: String?
    public var asleepBy: String?
    public var lightsDownBy: String?
    public var wake: String?
}

public struct LastNightBrief: Codable, Equatable, Sendable {
    public var date: String?
    public var sleepH: Double?
    public var wakeUps: Double?
    public var deepMin: Double?
    public var remMin: Double?
}

public struct BodyClock: Codable, Equatable, Sendable {
    public var dlmo: String?
    public var cbtmin: String?
    public var naturalWake: String?
}

public struct WatchToday: Codable, Equatable, Sendable {
    public var generated: String?
    public var away: Bool?
    public var sessionRunning: Bool?
    public var tonight: TonightPlan?
    public var wakeIsUsual: Bool?
    public var caffeineCutoff: String?
    public var debtH: Double?
    public var checkinDue: Bool?
    public var lastNight: LastNightBrief?
    public var caffeineMg: Double?
    public var caffeineLast: String?
    public var caffeineOnBoardMg: Double?
    public var caffeineBedtimeMg: Double?
    public var daylightMin: Double?
    public var daylightGoalMin: Double?
    public var drinks: Double?
    public var bodyClock: BodyClock?
    public var travelToday: TravelToday?
    public var why: String?
    public var readiness: Readiness?
    public var calendar: CalendarMorning?
    public var experiment: ExperimentTonight?
    public var room: RoomNow?
    public var dayPlan: DayPlanBrief?     // the morning's call (Shared/DayPlan.swift)
    public var energy: EnergyBrief?
    public var recap: EveningRecap?       // evenings (Shared/RightNow.swift)
    public var nap: NapHint?              // midday
}

public struct Readiness: Codable, Equatable, Sendable {
    public var score: Double?
    public var call: String?          // Ready | Normal day | Easy day
    public var advice: String?
    public var reasons: [String]?
    public var illnessWatch: Bool?
    public var illnessText: String?
}

public struct CalendarMorning: Codable, Equatable, Sendable {
    public var first: String?
    public var title: String?
    public var suggestedWake: String?
    public var earlierThanUsual: Bool?
}

public struct ExperimentTonight: Codable, Equatable, Sendable {
    public var title: String?
    public var arm: String?
    public var label: String?
}

public struct RoomNow: Codable, Equatable, Sendable {
    public var tempF: Double?
    public var humidity: Double?
    public var co2Ppm: Double?
}

public enum DayContext {
    /// "HH:MM" as a Date near `now`: an evening time (12:00 or later) or one just after midnight
    /// belongs to tonight; a morning time to the coming morning (today before noon, else tomorrow).
    public static func tonight(_ hhmm: String?, now: Date, calendar: Calendar = .current) -> Date? {
        guard let (h, m) = parse(hhmm) else { return nil }
        let evening = calendar.component(.hour, from: now) >= 12
        var day = calendar.startOfDay(for: now)
        if !evening { day = calendar.date(byAdding: .day, value: -1, to: day) ?? day }
        // bed times after midnight (00:00-05:59) are the next calendar day
        if h < 6 { day = calendar.date(byAdding: .day, value: 1, to: day) ?? day }
        return calendar.date(bySettingHour: h, minute: m, second: 0, of: day)
    }

    public static func morning(_ hhmm: String?, now: Date, calendar: Calendar = .current) -> Date? {
        guard let (h, m) = parse(hhmm) else { return nil }
        var day = calendar.startOfDay(for: now)
        if calendar.component(.hour, from: now) >= 12 {
            day = calendar.date(byAdding: .day, value: 1, to: day) ?? day
        }
        return calendar.date(bySettingHour: h, minute: m, second: 0, of: day)
    }

    static func parse(_ hhmm: String?) -> (Int, Int)? {
        guard let s = hhmm else { return nil }
        let p = s.prefix(5).split(separator: ":").compactMap { Int($0) }
        guard p.count == 2, (0..<24).contains(p[0]), (0..<60).contains(p[1]) else { return nil }
        return (p[0], p[1])
    }

    /// The phase. `wake` is this morning's (or the usual) wake; `inBedBy` tonight's bedtime.
    /// `away`: a night running on the bed is then not yours (someone else in it, or a lie-in
    /// left running), so the clock decides.
    public static func phase(now: Date, sessionRunning: Bool, today: WatchToday?,
                             away: Bool = false, calendar: Calendar = .current) -> DayPhase {
        if sessionRunning && !away { return .night }
        let hour = Double(calendar.component(.hour, from: now))
            + Double(calendar.component(.minute, from: now)) / 60
        // morning: from the wake time (default 05:00) for 3 hours, never past 12:00
        let wakeH: Double = {
            if let (h, m) = parse(today?.tonight?.wake), h < 12 { return Double(h) + Double(m) / 60 }
            return 7
        }()
        if hour >= min(5, wakeH - 1.5) && hour < min(12, wakeH + 3) { return .morning }
        if let bed = tonight(today?.tonight?.inBedBy, now: now, calendar: calendar) {
            let toBed = bed.timeIntervalSince(now) / 3600
            if toBed <= 1.0 && toBed > -3 { return .bedtime }
            if toBed <= 4.0 && toBed > 1.0 { return .evening }
        } else {
            if hour >= 22 || hour < 3 { return .bedtime }
            if hour >= 18 { return .evening }
        }
        if hour < 5 { return .bedtime }       // up in the small hours with no session
        return .day
    }

    /// Minutes until `hhmm` tonight (negative once past), or nil.
    public static func minutesUntil(_ hhmm: String?, now: Date, calendar: Calendar = .current) -> Int? {
        guard let d = tonight(hhmm, now: now, calendar: calendar) else { return nil }
        return Int((d.timeIntervalSince(now) / 60).rounded())
    }

    /// Short "2 h 10 min" / "25 min".
    public static func span(_ minutes: Int) -> String {
        let m = abs(minutes)
        return m >= 60 ? "\(m / 60) h \(m % 60) min" : "\(m) min"
    }
}

/// Is it the bed's computer that answered at the home address? On another Wi-Fi the same
/// address can be a router, whose page or error once counted as being home.
public enum HomeAnswer {
    public static func isBox(status: Int?, body: Data) -> Bool {
        guard status == 200,
              let d = (try? JSONSerialization.jsonObject(with: body)) as? [String: Any] else { return false }
        return d["ok"] as? Bool == true && d["ts"] is String
    }
}

public extension APIClient {
    func watchToday() async throws -> WatchToday {
        try decode(WatchToday.self, try await request("GET", "/watch/today"))
    }

    /// Home if the box's HOME address answers (on your Wi-Fi), away if only the remote one
    /// does or none does. No location permission needed.
    func probePlace() async -> Place {
        guard let url = URL(string: store.localURL.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
                            + "/health") else { return .unknown }
        var req = URLRequest(url: url)
        req.timeoutInterval = 2.5
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 2.5
        cfg.timeoutIntervalForResource = 4
        #if !os(Linux)
        cfg.waitsForConnectivity = false
        #endif
        do {
            let (body, resp) = try await URLSession(configuration: cfg).data(for: req)
            return HomeAnswer.isBox(status: (resp as? HTTPURLResponse)?.statusCode, body: body) ? .home : .away
        } catch {
            return .away
        }
    }
}
