import HealthKit

extension HKHealthStore {
    /// Health's permission sheet -- except under the UI tests (a simulated box): the simulator
    /// cannot grant Health access (`simctl privacy` has no such service), so the sheet stayed up
    /// over the app and every later tap landed on it (2026-12-15: the Watch's evening dial after
    /// "Log a drink"). There the request is skipped and the save after it fails quietly.
    func ask(toShare: Set<HKSampleType>, read: Set<HKObjectType>) async throws {
        guard Store.testBox == nil else { return }
        try await requestAuthorization(toShare: toShare, read: read)
    }
}
