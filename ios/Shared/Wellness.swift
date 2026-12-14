import Foundation

// Models + endpoints for the wellness screens (Reports, Today, Travel). Same rules as
// Models.swift: every field optional, snake_case from the box.

public struct NightBrief: Codable, Equatable, Sendable, Identifiable {
    public var date: String?
    public var totalSleepMin: Double?
    public var deepMin: Double?
    public var remMin: Double?
    public var wakeEvents: Double?
    public var sleepEfficiency: Double?
    public var avgHrv: Double?
    public var outcomeScore: Double?
    /// Stable: a random fallback made every row new on every redraw (lists jumped).
    public var id: String { date ?? "night" }
}

public struct DisruptorEffect: Codable, Equatable, Sendable {
    public var label: String?
    public var unit: String?
    public var with: Double?
    public var without: Double?
    public var p: Double?
    public var worse: Bool?
    public var verdict: String?
}

public struct DisruptorFactor: Codable, Equatable, Sendable, Identifiable {
    public var factor: String?
    public var label: String?
    public var with: Int?
    public var without: Int?
    public var headline: String?
    public var effects: [DisruptorEffect]?
    public var id: String { factor ?? label ?? headline ?? "factor" }
}

public struct DisruptorReport: Codable, Equatable, Sendable {
    public var nights: Int?
    public var factors: [DisruptorFactor]?
}

public struct ShiftTimes: Codable, Equatable, Sendable {
    public var bed: String?
    public var wake: String?
    public var cbtmin: String?
    public var seekLight: [String]?
    public var avoidLight: [String]?
}

public struct ShiftDay: Codable, Equatable, Sendable, Identifiable {
    public var date: String?
    public var phase: String?          // before | travel | after
    public var shiftedH: Double?
    public var home: ShiftTimes?
    public var destination: ShiftTimes?
    public var id: String { (date ?? "") + (phase ?? "") }
}

public struct ShiftPlan: Codable, Equatable, Sendable {
    public var shiftH: Double?
    public var direction: String?
    public var summary: String?
    public var cbtminSource: String?
    public var days: [ShiftDay]?
    public var notIncluded: String?
}

private struct ShiftPlanEnvelope: Codable { var plan: ShiftPlan? }

public struct CircadianModelView: Codable, Equatable, Sendable {
    public var dlmoClock: String?
    public var cbtminClock: String?
    public var naturalWakeClock: String?
}

private struct CircadianEnvelope: Codable { var model: CircadianModelView? }

public extension APIClient {
    func nights(limit: Int = 21) async throws -> [NightBrief] {
        try decode([NightBrief].self, try await request("GET", "/nights?limit=\(limit)"))
    }

    func disruptors() async throws -> DisruptorReport {
        try decode(DisruptorReport.self, try await request("GET", "/outcomes/disruptors"))
    }

    func bodyClock() async throws -> CircadianModelView? {
        try decode(CircadianEnvelope.self, try await request("GET", "/circadian")).model
    }

    func makeShiftPlan(hours: Double, depart: String, save: Bool = true) async throws -> ShiftPlan {
        try decode(ShiftPlan.self, try await request("POST", "/circadian/shift-plan",
                                                     json: ["shift_h": hours, "depart": depart,
                                                            "save": save]))
    }

    func activeShiftPlan() async throws -> ShiftPlan? {
        try decode(ShiftPlanEnvelope.self, try await request("GET", "/circadian/shift-plan")).plan
    }

    func clearShiftPlan() async throws {
        try await request("DELETE", "/circadian/shift-plan")
    }
}
