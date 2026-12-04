import Foundation
import HealthKit
import Observation

/// Overnight heart rate from the Watch to the bed, replacing the HDS app.
///
/// A workout session keeps the Watch measuring heart rate continuously with the screen off and
/// lets this app run all night; each reading goes to the box's `PUT /hds` (the same protocol
/// HDS spoke), which feeds the controller's live sleep staging. Stopped by hand, or by
/// "I'm awake" on the Watch.
@MainActor
@Observable
final class HeartStreamer: NSObject, HKWorkoutSessionDelegate, HKLiveWorkoutBuilderDelegate {
    var running = false
    var lastBPM: Double?
    var lastSent: Date?
    var sent = 0
    var failures = 0
    var error: String?

    private let store = HKHealthStore()
    private var session: HKWorkoutSession?
    private var builder: HKLiveWorkoutBuilder?
    private var lastPost = Date.distantPast

    func authorize() async throws {
        let hr = HKQuantityType(.heartRate)
        try await store.requestAuthorization(toShare: [HKQuantityType.workoutType()], read: [hr])
    }

    func start() async {
        guard !running else { return }
        do {
            try await authorize()
            let cfg = HKWorkoutConfiguration()
            cfg.activityType = .mindAndBody
            cfg.locationType = .indoor
            let s = try HKWorkoutSession(healthStore: store, configuration: cfg)
            let b = s.associatedWorkoutBuilder()
            b.dataSource = HKLiveWorkoutDataSource(healthStore: store, workoutConfiguration: cfg)
            s.delegate = self
            b.delegate = self
            session = s
            builder = b
            let now = Date()
            s.startActivity(with: now)
            try await b.beginCollection(at: now)
            running = true
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }

    /// Ends the session and throws the workout away: it is a measurement, not exercise.
    func stop() async {
        guard let s = session else { running = false; return }
        s.end()
        if let b = builder {
            try? await b.endCollection(at: Date())
            b.discardWorkout()
        }
        session = nil
        builder = nil
        running = false
    }

    private func post(_ bpm: Double) {
        // At most one reading every 5 s: the box's staging works on 30-60 s epochs.
        guard Date().timeIntervalSince(lastPost) >= 5 else { return }
        lastPost = Date()
        Task {
            do {
                try await APIClient.shared.sendHeartRate(bpm)
                sent += 1
                lastSent = Date()
                error = nil
            } catch {
                failures += 1
                self.error = error.localizedDescription
            }
        }
    }

    // MARK: delegates

    nonisolated func workoutSession(_ workoutSession: HKWorkoutSession,
                                    didChangeTo toState: HKWorkoutSessionState,
                                    from fromState: HKWorkoutSessionState, date: Date) {
        Task { @MainActor in self.running = toState == .running }
    }

    nonisolated func workoutSession(_ workoutSession: HKWorkoutSession, didFailWithError error: Error) {
        let text = error.localizedDescription
        Task { @MainActor in
            self.error = text
            self.running = false
        }
    }

    nonisolated func workoutBuilderDidCollectEvent(_ workoutBuilder: HKLiveWorkoutBuilder) {}

    nonisolated func workoutBuilder(_ workoutBuilder: HKLiveWorkoutBuilder,
                                    didCollectDataOf collectedTypes: Set<HKSampleType>) {
        let hr = HKQuantityType(.heartRate)
        guard collectedTypes.contains(hr),
              let q = workoutBuilder.statistics(for: hr)?.mostRecentQuantity() else { return }
        let bpm = q.doubleValue(for: HKUnit.count().unitDivided(by: .minute()))
        Task { @MainActor in
            self.lastBPM = bpm
            self.post(bpm)
        }
    }
}
