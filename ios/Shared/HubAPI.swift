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

    func roomClimate(tempF: Double?, humidity: Double?, source: String = "homekit") async throws {
        var body: [String: Any] = ["source": source]
        if let t = tempF { body["temp_f"] = (t * 10).rounded() / 10 }
        if let h = humidity { body["humidity"] = h.rounded() }
        try await request("POST", "/room/climate", json: body)
    }

    func breathing(minutes: Double, rate: Double, hrStart: Double?, hrEnd: Double?) async throws {
        var body: [String: Any] = ["minutes": minutes, "rate_bpm": rate]
        if let h = hrStart { body["hr_start"] = h }
        if let h = hrEnd { body["hr_end"] = h }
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

    func setWake(hhmm: String) async throws {
        try await setWake(time: hhmm, windowMin: nil, vibrationPower: nil)
    }
}
