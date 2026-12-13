import CoreMotion
import Foundation
import HealthKit
import Observation
import WatchKit

/// Overnight heart rate AND movement from the Watch to the bed (docs/NIGHT_SENSORS.md).
///
/// A workout session keeps the Watch measuring heart rate continuously with the screen off and
/// lets this app run all night. The accelerometer runs at 50 Hz alongside it; every 2 s the
/// window becomes actigraphy counts (`Actigraphy`, the same units as the Verity's, so the
/// controller's wake thresholds apply), paired with the latest heart rate. Every 30 s the batch
/// goes to the box's `POST /watch/ingest`, which feeds the same pipeline as the Verity: the
/// stager, the movement wake detector, sleep-onset signals, data-quality guards.
///
/// Started by "Going to sleep" on the Watch, or from the iPhone's bedtime action
/// (`HKHealthStore.startWatchApp` -> `WatchAppDelegate.handle(_:)`); stopped by "I'm awake".
@MainActor
@Observable
final class HeartStreamer: NSObject, HKWorkoutSessionDelegate, HKLiveWorkoutBuilderDelegate {
    static let shared = HeartStreamer()

    var running = false
    var lastBPM: Double?
    var lastSent: Date?
    var lastPIM: Double?
    var sent = 0
    var failures = 0
    var error: String?

    static let sampleHz = 50.0
    static let windowSeconds = 2.0
    static let uploadEverySeconds = 30.0
    /// Kept while the box is unreachable (about 2 hours of windows), oldest dropped first.
    static let maxPending = 3600

    private let store = HKHealthStore()
    private var session: HKWorkoutSession?
    private var builder: HKLiveWorkoutBuilder?
    private let motion = CMMotionManager()
    private let motionQueue = OperationQueue()
    private let buffer = MotionBuffer()
    private var pending: [[String: Any]] = []
    private var windowTask: Task<Void, Never>?
    private var uploadTask: Task<Void, Never>?
    private var uploading = false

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
            startMotion()
        } catch {
            self.error = error.localizedDescription
        }
    }

    /// Ends the session and throws the workout away: it is a measurement, not exercise.
    func stop() async {
        stopMotion()
        await upload()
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

    // MARK: motion -> windows -> batches

    private func startMotion() {
        WKInterfaceDevice.current().isBatteryMonitoringEnabled = true
        _ = buffer.drain()
        if motion.isAccelerometerAvailable {
            motion.accelerometerUpdateInterval = 1.0 / Self.sampleHz
            motionQueue.maxConcurrentOperationCount = 1
            let buf = buffer
            motion.startAccelerometerUpdates(to: motionQueue) { data, _ in
                guard let a = data?.acceleration else { return }
                buf.append((a.x * a.x + a.y * a.y + a.z * a.z).squareRoot())
            }
        }
        windowTask?.cancel()
        windowTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: UInt64(Self.windowSeconds * 1_000_000_000))
                self?.closeWindow()
            }
        }
        uploadTask?.cancel()
        uploadTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: UInt64(Self.uploadEverySeconds * 1_000_000_000))
                await self?.upload()
            }
        }
    }

    private func stopMotion() {
        motion.stopAccelerometerUpdates()
        windowTask?.cancel(); windowTask = nil
        uploadTask?.cancel(); uploadTask = nil
        closeWindow()
    }

    private func closeWindow() {
        let mags = buffer.drain()
        var sample: [String: Any] = [:]
        if mags.count >= 10 {
            let c = Actigraphy.counts(magnitudes: mags)
            lastPIM = c.pim
            sample["acc"] = c.json(fs: Self.sampleHz)
        }
        if let bpm = lastBPM { sample["hr"] = (bpm * 10).rounded() / 10 }
        guard !sample.isEmpty else { return }
        pending.append(sample)
        if pending.count > Self.maxPending { pending.removeFirst(pending.count - Self.maxPending) }
    }

    private func upload() async {
        guard !uploading, !pending.isEmpty else { return }
        uploading = true
        defer { uploading = false }
        let batch = Array(pending.prefix(120))
        let level = Double(WKInterfaceDevice.current().batteryLevel)
        do {
            try await APIClient.shared.sendWatchBatch(batch, batteryPct: level >= 0 ? level * 100 : nil)
            pending.removeFirst(min(batch.count, pending.count))
            sent += batch.count
            lastSent = Date()
            error = nil
        } catch {
            failures += 1
            self.error = error.localizedDescription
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
        Task { @MainActor in self.lastBPM = bpm }
    }
}

/// Accelerometer magnitudes from CoreMotion's queue, read by the main actor every window.
final class MotionBuffer: @unchecked Sendable {
    private let lock = NSLock()
    private var mags: [Double] = []

    func append(_ m: Double) {
        lock.lock(); mags.append(m); lock.unlock()
    }

    func drain() -> [Double] {
        lock.lock(); defer { lock.unlock() }
        let out = mags
        mags.removeAll(keepingCapacity: true)
        return out
    }
}
