import Foundation

// The day (docs/WELLNESS.md, "The day"): nap coach, evening shower timing, the work room's air
// and the monthly health report. Box side: dashboard/api/app/day_coach.py. Every field is
// optional so an older box (or a missing reading) never breaks decoding.

public struct NapWake: Codable, Equatable, Sendable {
    public var method: String?        // "pod_vibration" | "phone_alarm"
    public var text: String?
}

public struct NapCoach: Codable, Equatable, Sendable {
    public var suggest: Bool?
    public var whyNot: String?
    public var reason: String?
    public var debtH: Double?
    public var durationMin: Int?
    public var cutoff: String?
    public var late: Bool?
    public var canArm: Bool?
    public var overrideNeeded: Bool?
    public var wake: NapWake?
    public var bed: String?
    public var text: String?
}

public struct NapArmResult: Codable, Equatable, Sendable {
    public var queued: String?
    public var durationMin: Int?
    public var wake: NapWake?
}

public struct ShowerWindow: Codable, Equatable, Sendable {
    public var start: String?
    public var end: String?
}

public struct ShowerPlan: Codable, Equatable, Sendable {
    public var available: Bool?
    public var status: String?        // "upcoming" | "now" | "passed" | "no_bedtime"
    public var inBedBy: String?
    public var window: ShowerWindow?
    public var best: String?
    public var text: String?
    public var evidence: String?
}

public struct AirReading: Codable, Equatable, Sendable {
    public var room: String?
    public var tempF: Double?
    public var humidity: Double?
    public var co2Ppm: Double?
    public var ageMin: Double?
}

public struct AirPrompt: Codable, Equatable, Sendable {
    public var kind: String?
    public var ppm: Double?
    public var title: String?
    public var body: String?
}

public struct DayAir: Codable, Equatable, Sendable {
    public var latest: AirReading?
    public var available: Bool?
    public var co2: String?           // good | ok | stuffy | high
    public var temp: String?          // cold | cool | comfortable | warm | hot
    public var humidity: String?      // dry | comfortable | humid
    public var advice: [String]?
    public var text: String?
    public var prompt: AirPrompt?
}

public struct ReportPoint: Codable, Equatable, Sendable {
    public var date: String?
    public var value: Double?
}

public struct ReportMetric: Codable, Equatable, Sendable, Identifiable {
    public var key: String
    public var label: String?
    public var unit: String?
    public var now: Double?
    public var before: Double?
    public var change: Double?
    public var trend: String?         // better | worse | steady | up | down
    public var days: Int?
    public var series: [ReportPoint]?
    public var id: String { key }
}

public struct ReportFocus: Codable, Equatable, Sendable {
    public var key: String?
    public var title: String?
    public var text: String?
    public var template: String?
}

public struct MonthlyReport: Codable, Equatable, Sendable {
    public var from: String?
    public var to: String?
    public var month: String?
    public var metrics: [ReportMetric]?
    public var missing: [String]?
    public var nights: Int?
    public var headline: String?
    public var focus: ReportFocus?
}

public extension APIClient {
    func napCoach() async throws -> NapCoach {
        try decode(NapCoach.self, try await request("GET", "/day/nap-coach"))
    }

    /// One tap: a 20-minute nap on the bed (the same nap session as the Nap button).
    /// After 15:00 the box refuses unless `override` is true.
    func armCoachNap(minutes: Int = 20, override: Bool = false) async throws -> NapArmResult {
        try decode(NapArmResult.self, try await request(
            "POST", "/day/nap-coach/arm", json: ["duration_min": minutes, "override": override]))
    }

    func showerPlan() async throws -> ShowerPlan {
        try decode(ShowerPlan.self, try await request("GET", "/day/shower"))
    }

    func dayAir() async throws -> DayAir {
        try decode(DayAir.self, try await request("GET", "/day/air"))
    }

    /// A room other than the bedroom (the work room): the same POST /room/climate with a
    /// `room` field; the reply carries the assessment and, when due, the "open a window" prompt.
    func roomAir(room: String, tempF: Double?, humidity: Double?, co2: Double?) async throws -> DayAir {
        var body: [String: Any] = ["source": "homekit", "room": room]
        if let c = co2, (250...10_000).contains(c) { body["co2_ppm"] = c.rounded() }
        if let t = tempF, (40...100).contains(t) { body["temp_f"] = (t * 10).rounded() / 10 }
        if let h = humidity, (0...100).contains(h) { body["humidity"] = h.rounded() }
        return try decode(DayAir.self, try await request("POST", "/room/climate", json: body))
    }

    func monthlyReport() async throws -> MonthlyReport {
        try decode(MonthlyReport.self, try await request("GET", "/reports/monthly"))
    }
}
