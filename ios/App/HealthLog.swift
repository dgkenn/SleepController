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
        try await store.ask(toShare: shareTypes, read: [])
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

    // MARK: one-tap logging (App/QuickLogger.swift)

    private static func sampleType(for target: QuickLogItem.Target) -> HKSampleType? {
        switch target {
        case .caffeine: return HKQuantityType.quantityType(forIdentifier: .dietaryCaffeine)
        case .alcohol: return HKQuantityType.quantityType(forIdentifier: .numberOfAlcoholicBeverages)
        case .mood:
            if #available(iOS 18.0, *) { return HKSampleType.stateOfMindType() }
            return nil
        case .meal: return nil
        }
    }

    /// One tap's Health sample, stamped `date`; returns its UUID so Undo can delete it.
    /// `ask`: show Health's permission sheet if needed (a tap in the app). From a notification
    /// button there is no screen to show it on: then it saves only if you already allowed it.
    static func log(_ item: QuickLogItem, at date: Date, ask: Bool = true) async throws -> UUID? {
        guard let t = sampleType(for: item.target) else { return nil }
        let sample: HKSample
        switch item.target {
        case .caffeine:
            guard let q = t as? HKQuantityType else { return nil }
            sample = HKQuantitySample(type: q, quantity: HKQuantity(unit: .gramUnit(with: .milli),
                                                                    doubleValue: item.amount),
                                      start: date, end: date)
        case .alcohol:
            guard let q = t as? HKQuantityType else { return nil }
            sample = HKQuantitySample(type: q, quantity: HKQuantity(unit: .count(),
                                                                    doubleValue: item.amount),
                                      start: date, end: date)
        case .mood:
            guard #available(iOS 18.0, *) else { return nil }
            sample = HKStateOfMind(date: date, kind: .dailyMood,
                                   valence: max(-1, min(1, item.amount)), labels: [],
                                   associations: [])
        case .meal:
            return nil
        }
        if ask {
            try await authorize()
        } else if store.authorizationStatus(for: t) != .sharingAuthorized {
            throw HealthLogError.notAllowed
        }
        try await store.save(sample)
        _ = await HealthSync.shared.sync(only: t)
        return sample.uuid
    }

    /// Undo: delete the sample this app saved.
    static func remove(uuid: UUID, target: QuickLogItem.Target) async throws {
        guard let t = sampleType(for: target) else { return }
        _ = try await store.deleteObjects(of: t, predicate: HKQuery.predicateForObject(with: uuid))
    }
}

enum HealthLogError: LocalizedError {
    case notAllowed

    var errorDescription: String? {
        "Health isn't allowed to save this yet. Log it once from the Today tab to allow it."
    }
}
