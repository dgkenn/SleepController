import Foundation

// Models + endpoints for the daytime wellness features (#11-14, #19): caffeine on board,
// daylight score, meal timing, alcohol impact and mood insights. Same rules as Models.swift:
// every field optional, snake_case decoded by JSON.decoder. Foundation only (Shared is compiled
// into the app, the widget and the Watch).

public struct CaffeineDose: Codable, Equatable, Sendable, Identifiable {
    public var at: String?
    public var mg: Double?
    public var id: String { (at ?? "") + String(mg ?? 0) }
}

public struct CaffeinePoint: Codable, Equatable, Sendable, Identifiable {
    public var t: Double?       // minutes from local midnight
    public var mg: Double?
    public var id: Double { t ?? 0 }
}

public struct CaffeineReviewEffect: Codable, Equatable, Sendable, Identifiable {
    public var outcome: String?
    public var unit: String?
    public var withLate: Double?
    public var without: Double?
    public var diff: Double?
    public var ci: [Double]?
    public var size: String?
    public var clear: Bool?
    public var worse: Bool?
    public var id: String { outcome ?? "effect" }
}

public struct CaffeineReview: Codable, Equatable, Sendable {
    public var lateNights: Int?
    public var headline: String?
    public var effects: [CaffeineReviewEffect]?
}

public struct CaffeinePersonalisation: Codable, Equatable, Sendable {
    public var suggestedHalfLifeH: Double?
    public var defaultHalfLifeH: Double?
    public var nightsWithCaffeine: Int?
    public var evidence: String?
    public var note: String?
}

public struct DayCaffeine: Codable, Equatable, Sendable {
    public var date: String?
    public var halfLifeH: Double?
    public var thresholdMg: Double?
    public var doses: [CaffeineDose]?
    public var totalMg: Double?
    public var nowMg: Double?
    public var bedtime: String?
    public var curve: [CaffeinePoint]?
    public var projectedBedtimeMg: Double?
    public var overThreshold: Bool?
    public var lastCoffeeBy: String?
    public var budgetSpent: Bool?
    public var personalisation: CaffeinePersonalisation?
    public var review: CaffeineReview?
}

public struct DaylightDrift: Codable, Equatable, Sendable {
    public var drifting: Bool?
    public var naturalWake: String?
    public var scheduledWake: String?
    public var gapMin: Double?
    public var direction: String?
    public var note: String?
}

public struct DaylightScore: Codable, Equatable, Sendable {
    public var date: String?
    public var totalMin: Double?
    public var goalMin: Double?
    public var morningMin: Double?
    public var morningTargetMin: Double?
    public var morningBy: String?
    public var morningStatus: String?       // done | go | missed
    public var morningPrompt: String?
    public var dayStatus: String?
    public var middayPrompt: String?
    public var dimFrom: String?
    public var dimNow: Bool?
    public var eveningPrompt: String?
    public var score: Double?
    public var status: String?              // no_data when nothing logged
    public var headline: String?
    public var drift: DaylightDrift?
}

public struct MealEvidenceEffect: Codable, Equatable, Sendable, Identifiable {
    public var outcome: String?
    public var unit: String?
    public var late: Double?
    public var other: Double?
    public var diff: Double?
    public var size: String?
    public var clear: Bool?
    public var worse: Bool?
    public var id: String { outcome ?? "effect" }
}

public struct MealEvidence: Codable, Equatable, Sendable {
    public var lateNights: Int?
    public var otherNights: Int?
    public var headline: String?
    public var effects: [MealEvidenceEffect]?
}

public struct DayMeals: Codable, Equatable, Sendable {
    public var date: String?
    public var fastHours: Double?
    public var mealsLogged: Int?
    public var firstMeal: String?
    public var lastMeal: String?
    public var eatingWindowH: Double?
    public var bedtime: String?
    public var kitchenCloses: String?
    public var lastMealBeforeBedH: Double?
    public var lateDinner: Bool?
    public var prompt: String?
    public var evidence: MealEvidence?
}

public struct AlcoholEffect: Codable, Equatable, Sendable, Identifiable {
    public var outcome: String?
    public var label: String?
    public var unit: String?
    public var withAlcohol: Double?
    public var sober: Double?
    public var diff: Double?
    public var ci: [Double]?
    public var n: Int?
    public var size: String?
    public var clear: Bool?
    public var worse: Bool?
    public var id: String { outcome ?? "effect" }
}

public struct AlcoholBucket: Codable, Equatable, Sendable, Identifiable {
    public var bucket: String?          // one | two_plus
    public var n: Int?
    public var effects: [AlcoholEffect]?
    public var id: String { bucket ?? "bucket" }
}

public struct AlcoholInsight: Codable, Equatable, Sendable {
    public var minN: Int?
    public var nNoDrink: Int?
    public var buckets: [AlcoholBucket]?
    public var headline: String?
}

public struct MoodFactor: Codable, Equatable, Sendable, Identifiable {
    public var factor: String?
    public var label: String?
    public var rho: Double?
    public var ci: [Double]?
    public var n: Int?
    public var clear: Bool?
    public var direction: String?       // lifts | lowers
    public var id: String { factor ?? label ?? "factor" }
}

public struct MoodInsight: Codable, Equatable, Sendable {
    public var ratedDays: Int?
    public var minDays: Int?
    public var factors: [MoodFactor]?
    public var insight: String?
    public var note: String?
}

public extension APIClient {
    func dayCaffeine() async throws -> DayCaffeine {
        try decode(DayCaffeine.self, try await request("GET", "/day/caffeine"))
    }

    func dayLight() async throws -> DaylightScore {
        try decode(DaylightScore.self, try await request("GET", "/day/light"))
    }

    func dayMeals() async throws -> DayMeals {
        try decode(DayMeals.self, try await request("GET", "/day/meals"))
    }

    func alcoholInsight() async throws -> AlcoholInsight {
        try decode(AlcoholInsight.self, try await request("GET", "/insights/alcohol"))
    }

    func moodInsight() async throws -> MoodInsight {
        try decode(MoodInsight.self, try await request("GET", "/insights/mood"))
    }
}
