import Foundation

// Endpoints behind the home-base features (docs/HOME_BASE.md): presence, bedroom climate,
// breathing sessions, experiments.

public struct ExperimentTemplate: Codable, Equatable, Sendable, Identifiable {
    public var key: String
    public var name: String?
    public var hypothesis: String?
    public var metric: String?
    public var armA: String?
    public var armB: String?
    public var id: String { key }
}

public struct ExperimentRecord: Codable, Equatable, Sendable, Identifiable {
    public var id: Int
    public var name: String?
    public var status: String?
    public var metric: String?
}

public struct ExperimentAnalysis: Codable, Equatable, Sendable {
    public var recommendation: String?
    public var winner: String?
    public var enoughData: Bool?
    public var nCycles: Int?
}

private struct TemplatesEnvelope: Codable { var templates: [ExperimentTemplate] }
private struct ExperimentsEnvelope: Codable { var experiments: [ExperimentRecord] }
private struct AnalysisEnvelope: Codable { var analysis: ExperimentAnalysis? }

public extension APIClient {
    /// Home / away from the phone's geofence or the Watch reaching the box at home.
    func presence(atHome: Bool, source: String) async throws {
        try await request("POST", "/presence", json: ["at_home": atHome, "source": source])
    }

    func roomClimate(tempF: Double?, humidity: Double?, co2: Double? = nil,
                     source: String = "homekit") async throws {
        var body: [String: Any] = ["source": source]
        if let c = co2, (250...10_000).contains(c) { body["co2_ppm"] = c.rounded() }
        if let t = tempF { body["temp_f"] = (t * 10).rounded() / 10 }
        if let h = humidity { body["humidity"] = h.rounded() }
        try await request("POST", "/room/climate", json: body)
    }

    func breathing(minutes: Double, rate: Double, hrStart: Double?, hrEnd: Double?,
                   context: String? = nil, trigger: String? = nil) async throws {
        var body: [String: Any] = ["minutes": minutes, "rate_bpm": rate]
        if let h = hrStart { body["hr_start"] = h }
        if let h = hrEnd { body["hr_end"] = h }
        if let c = context { body["context"] = c }      // "wind_down" | "daytime"
        if let t = trigger { body["trigger"] = t }      // "stress_prompt" | "manual"
        try await request("POST", "/breathing", json: body)
    }

    func experimentTemplates() async throws -> [ExperimentTemplate] {
        try decode(TemplatesEnvelope.self, try await request("GET", "/experiments/templates")).templates
    }

    func experiments() async throws -> [ExperimentRecord] {
        try decode(ExperimentsEnvelope.self, try await request("GET", "/experiments")).experiments
    }

    func startExperiment(key: String) async throws {
        try await request("POST", "/experiments/from-template", json: ["key": key])
    }

    func analyzeExperiment(id: Int) async throws -> ExperimentAnalysis? {
        try decode(AnalysisEnvelope.self, try await request("GET", "/experiments/\(id)/analyze")).analysis
    }

    func stopExperiment(id: Int) async throws {
        try await request("POST", "/experiments/\(id)/stop")
    }

    /// The week in sleep and one suggestion (GET /review/weekly).
    func weeklyReview() async throws -> WeeklyReview {
        try decode(WeeklyReview.self, try await request("GET", "/review/weekly"))
    }

    func nudges() async throws -> NudgeSettings {
        try decode(NudgeSettings.self, try await request("GET", "/nudges/config"))
    }

    func setNudges(_ n: NudgeSettings) async throws {
        var body: [String: Any] = ["air": n.air, "daylight": n.daylight, "weekly": n.weekly]
        if let v = n.caffeineCutoff { body["caffeine_cutoff"] = v }
        if let v = n.windDown { body["wind_down"] = v }
        if let v = n.easyDay { body["easy_day"] = v }
        try await request("PUT", "/nudges/config", json: body)
    }

    func setWake(hhmm: String) async throws {
        try await setWake(time: hhmm, windowMin: nil, vibrationPower: nil)
    }
}

public struct WeeklyReview: Decodable, Equatable, Sendable {
    public struct Suggestion: Codable, Equatable, Sendable {
        public var text: String?
        public var template: String?
    }
    public var nights: Int?
    public var headline: String?
    public var changes: [String]?
    public var suggestion: Suggestion?
    // docs/HUB.md part 7; absent from an older box
    public var learned: [HubLearned]?
    public var bedChanged: [String]?
    public var unknowns: [HubUnknown]?
    public var proposal: HubAction?
}

public struct NudgeSettings: Codable, Equatable, Sendable {
    public var air: Bool
    public var daylight: Bool
    public var weekly: Bool
    // docs/HUB.md part 5; absent from an older box (default on there)
    public var caffeineCutoff: Bool?
    public var windDown: Bool?
    public var easyDay: Bool?
}
