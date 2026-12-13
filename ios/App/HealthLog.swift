import Foundation
import HealthKit

/// The app's own entries into Apple Health: caffeine, drinks and mood (State of Mind, iOS 18).
/// Saved to Health first (it is the user's record), then sent to the box with the normal Health
/// sync, so the disruptor analysis and the learners see them like any Health data.
enum HealthLog {
    private static let store = HKHealthStore()

    static var shareTypes: Set<HKSampleType> {
        var s: Set<HKSampleType> = []
        if let t = HKQuantityType.quantityType(forIdentifier: .dietaryCaffeine) { s.insert(t) }
        if let t = HKQuantityType.quantityType(forIdentifier: .numberOfAlcoholicBeverages) { s.insert(t) }
        if #available(iOS 18.0, *) { s.insert(HKSampleType.stateOfMindType()) }
        return s
    }

    static func authorize() async throws {
        try await store.requestAuthorization(toShare: shareTypes, read: [])
    }

    static func caffeine(mg: Double, at date: Date = Date()) async throws {
        guard let t = HKQuantityType.quantityType(forIdentifier: .dietaryCaffeine) else { return }
        try await save(HKQuantitySample(type: t, quantity: HKQuantity(unit: .gramUnit(with: .milli),
                                                                       doubleValue: mg),
                                        start: date, end: date), type: t)
    }

    static func alcohol(drinks: Double, at date: Date = Date()) async throws {
        guard let t = HKQuantityType.quantityType(forIdentifier: .numberOfAlcoholicBeverages) else { return }
        try await save(HKQuantitySample(type: t, quantity: HKQuantity(unit: .count(), doubleValue: drinks),
                                        start: date, end: date), type: t)
    }

    /// Mood as Apple's State of Mind: valence -1 (very unpleasant) ... +1 (very pleasant).
    @available(iOS 18.0, *)
    static func mood(valence: Double, daily: Bool = true) async throws {
        let m = HKStateOfMind(date: Date(), kind: daily ? .dailyMood : .momentaryEmotion,
                              valence: max(-1, min(1, valence)), labels: [], associations: [])
        try await save(m, type: HKSampleType.stateOfMindType())
    }

    private static func save(_ sample: HKSample, type: HKSampleType) async throws {
        try await authorize()
        try await store.save(sample)
        _ = await HealthSync.shared.sync(only: type)
    }
}
