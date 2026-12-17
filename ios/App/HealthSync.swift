import Foundation
import HealthKit

/// Apple Health -> the box, on its own. Replaces the Shortcuts automation: last night's sleep
/// stages and the Watch's heart rate, HRV, breathing rate, blood oxygen, resting heart rate and
/// sleeping wrist temperature are read with anchored queries (only what is new since the last
/// send) and posted to `/apple/shortcut`, the same endpoint the Shortcut used. HealthKit wakes
/// the app when new samples land (background delivery), and the app also syncs whenever it
/// opens and on its background refresh.
///
/// History: anchored queries only start 14 days back, so once after an update that adds kinds
/// (and on a new install) `backfill` reads every kind `HealthBackfillPlan.yearsBack` years back,
/// a week at a time, newest first, in the background (never on the main thread, never holding up
/// "Sync now"), resumable and backing off while the box is away (Shared/SyncPlans.swift).
final class HealthSync: @unchecked Sendable {
    static let shared = HealthSync()
    private let store = HKHealthStore()
    private let defaults = Store.shared.defaults
    private let api = APIClient.shared

    /// (HealthKit type, the box's `kind`, unit for numbers or nil for sleep)
    private var kinds: [(HKSampleType, String, HKUnit?)] {
        var out: [(HKSampleType, String, HKUnit?)] = []
        if let t = HKObjectType.categoryType(forIdentifier: .sleepAnalysis) { out.append((t, "sleep", nil)) }
        let bpm = HKUnit.count().unitDivided(by: .minute())
        let q: [(HKQuantityTypeIdentifier, String, HKUnit)] = [
            (.heartRate, "heart_rate", bpm),
            (.heartRateVariabilitySDNN, "hrv", .secondUnit(with: .milli)),
            (.respiratoryRate, "respiratory_rate", bpm),
            (.oxygenSaturation, "blood_oxygen", .percent()),
            (.restingHeartRate, "resting_heart_rate", bpm),
            (.appleSleepingWristTemperature, "wrist_temperature", .degreeCelsius()),
            // daytime inputs for the box's disruptor analysis (docs/NIGHT_SENSORS.md)
            (.timeInDaylight, "daylight", .minute()),
            (.dietaryCaffeine, "caffeine", .gramUnit(with: .milli)),
            (.numberOfAlcoholicBeverages, "alcohol", .count()),
            (.stepCount, "steps", .count()),
            (.environmentalAudioExposure, "noise", .decibelAWeightedSoundPressureLevel()),
            // the monthly report's body trends (only if you keep them in Health)
            (.bodyMass, "weight", .gramUnit(with: .kilo)),
            (.bloodPressureSystolic, "bp_systolic", .millimeterOfMercury()),
            (.bloodPressureDiastolic, "bp_diastolic", .millimeterOfMercury()),
        ]
        for (id, kind, unit) in q {
            if let t = HKObjectType.quantityType(forIdentifier: id) { out.append((t, kind, unit)) }
        }
        // fitness, for the morning readiness (training load) -- docs/BIOSIGNALS.md
        if let t = HKObjectType.quantityType(forIdentifier: .vo2Max) {
            out.append((t, "vo2_max", HKUnit(from: "ml/kg*min")))
        }
        if let t = HKObjectType.quantityType(forIdentifier: .heartRateRecoveryOneMinute) {
            out.append((t, "heart_rate_recovery_one_minute", bpm))   // box: heart_rate_recovery
        }
        // mobility, activity and exposure (2026-12-16): the box's biomarkers
        // (dashboard/api/app/apple_health.py; percentages are sent as percent, 0-100)
        let mobility: [(HKQuantityTypeIdentifier, String, HKUnit)] = [
            (.walkingSpeed, "walking_speed", HKUnit.meter().unitDivided(by: .second())),
            (.walkingStepLength, "walking_step_length", .meter()),
            (.walkingAsymmetryPercentage, "walking_asymmetry", .percent()),
            (.walkingDoubleSupportPercentage, "walking_double_support", .percent()),
            (.appleWalkingSteadiness, "walking_steadiness", .percent()),
            (.walkingHeartRateAverage, "walking_heart_rate_average", bpm),
            (.sixMinuteWalkTestDistance, "six_minute_walk_distance", .meter()),
            (.appleExerciseTime, "apple_exercise_time", .minute()),
            (.appleStandTime, "apple_stand_time", .minute()),
            (.headphoneAudioExposure, "headphone_audio_exposure",
             .decibelAWeightedSoundPressureLevel()),
            // Apple's effort estimate, kcal per hour per kg (~METs); iOS 17
            (.physicalEffort, "physical_effort",
             HKUnit.kilocalorie().unitDivided(by: HKUnit.gramUnit(with: .kilo)
                                                .unitMultiplied(by: .hour()))),
        ]
        for (id, kind, unit) in mobility {
            if let t = HKObjectType.quantityType(forIdentifier: id) { out.append((t, kind, unit)) }
        }
        // cycle phase, a night factor (off for steering unless you turn it on)
        if let t = HKObjectType.categoryType(forIdentifier: .menstrualFlow) {
            out.append((t, "menstrual_flow", nil))
        }
        // beat-to-beat: Apple's own heartbeat series (its HRV readings), and any ECG you take
        // -- its voltage trace, 512 times a second. Both become beats on the box.
        out.append((HKSeriesType.heartbeat(), "beats", nil))
        out.append((HKObjectType.electrocardiogramType(), "ecg", nil))
        if #available(iOS 18.0, *),
           let t = HKObjectType.quantityType(forIdentifier: .appleSleepingBreathingDisturbances) {
            out.append((t, "sleeping_breathing_disturbances", .count()))   // box: breathing_disturbances
        }
        // workouts (minutes, stamped at their start: evening exercise is a disruptor factor)
        out.append((HKObjectType.workoutType(), "workout", nil))
        // mood logged in Today or the Watch, or in Apple's own State of Mind logging
        if #available(iOS 18.0, *) {
            out.append((HKSampleType.stateOfMindType(), "mood", nil))
        }
        return out
    }

    var available: Bool { HKHealthStore.isHealthDataAvailable() }

    var lastSync: Date? { defaults.object(forKey: "health.lastSync") as? Date }
    var lastResult: String? { defaults.string(forKey: "health.lastResult") }

    func requestAuthorization() async throws {
        let read = Set(kinds.map { $0.0 as HKObjectType })
        try await store.ask(toShare: [], read: read)
    }

    /// Ask HealthKit to wake the app when any of these types gets new samples.
    func enableBackgroundDelivery() {
        for (type, _, _) in kinds {
            let q = HKObserverQuery(sampleType: type, predicate: nil) { [weak self] _, done, err in
                guard err == nil, let self else { done(); return }
                Task {
                    _ = await self.sync(only: type)
                    done()
                }
            }
            store.execute(q)
            store.enableBackgroundDelivery(for: type, frequency: .hourly) { _, _ in }
        }
    }

    private func anchorKey(_ type: HKSampleType) -> String { "health.anchor.\(type.identifier)" }

    private func loadAnchor(_ type: HKSampleType) -> HKQueryAnchor? {
        guard let d = defaults.data(forKey: anchorKey(type)) else { return nil }
        return try? NSKeyedUnarchiver.unarchivedObject(ofClass: HKQueryAnchor.self, from: d)
    }

    private func saveAnchor(_ anchor: HKQueryAnchor?, _ type: HKSampleType) {
        guard let anchor,
              let d = try? NSKeyedArchiver.archivedData(withRootObject: anchor,
                                                        requiringSecureCoding: true) else { return }
        defaults.set(d, forKey: anchorKey(type))
    }

    private func newSamples(_ type: HKSampleType) async throws -> ([HKSample], HKQueryAnchor?) {
        // First run: the last 14 days (the box's sleep-debt window), not all of history.
        let since = Calendar.current.date(byAdding: .day, value: -14, to: Date())
        let pred = loadAnchor(type) == nil
            ? HKQuery.predicateForSamples(withStart: since, end: nil) : nil
        return try await withCheckedThrowingContinuation { cont in
            let q = HKAnchoredObjectQuery(type: type, predicate: pred, anchor: loadAnchor(type),
                                          limit: 5000) { _, added, _, anchor, err in
                if let err { cont.resume(throwing: err) } else {
                    cont.resume(returning: (added ?? [], anchor))
                }
            }
            store.execute(q)
        }
    }

    private static let iso: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    /// Send everything new. Returns a one-line summary.
    @discardableResult
    func sync(only: HKSampleType? = nil) async -> String {
        guard available else { return "Health is not available on this device." }
        var sent = 0
        var problems: [String] = []
        for (type, kind, unit) in kinds where only == nil || only?.identifier == type.identifier {
            do {
                let (samples, anchor) = try await newSamples(type)
                if !samples.isEmpty {
                    if kind == "beats" || kind == "ecg" {
                        try await sendSignals(samples, kind: kind)
                    } else {
                        for chunk in stride(from: 0, to: samples.count, by: 500) {
                            let part = Array(samples[chunk..<min(chunk + 500, samples.count)])
                            try await send(part, kind: kind, unit: unit)
                        }
                    }
                    sent += samples.count
                }
                saveAnchor(anchor, type)        // only after the box has them
            } catch {
                problems.append("\(kind): \(error.localizedDescription)")
            }
        }
        let summary = problems.isEmpty
            ? "Sent \(sent) new sample\(sent == 1 ? "" : "s")."
            : "Sent \(sent); problems: " + problems.prefix(2).joined(separator: "; ")
        defaults.set(Date(), forKey: "health.lastSync")
        defaults.set(summary, forKey: "health.lastResult")
        if only == nil {
            // history, off the caller's path: "Sync now" and the refresh task don't wait for it
            Task.detached(priority: .utility) { await HealthSync.shared.backfill() }
        }
        return summary
    }

    // MARK: history backfill (once; Shared/SyncPlans.swift)

    /// Bump to read history again (e.g. after adding kinds): every kind starts over.
    private static let backfillVersion = 1
    private var bfKey: String { "health.backfill.v\(Self.backfillVersion)" }
    private let bfLock = NSLock()
    private var bfRunning = false

    /// Whether Health would show its permission sheet (kinds added since you last allowed).
    func needsAuthorization() async -> Bool {
        guard available else { return false }
        let read = Set(kinds.map { $0.0 as HKObjectType })
        let status = try? await store.statusForAuthorizationRequest(toShare: [], read: read)
        return status == .shouldRequest
    }

    /// "History: 9 of 31 kinds sent" while it runs, "History sent (3 years)" when done.
    var backfillStatus: String? { defaults.string(forKey: bfKey + ".status") }

    /// Read and send up to `budget` seconds of history: per kind, the week before its cursor,
    /// newest first, `HealthBackfillPlan.batch` samples a request. The cursor moves only after a
    /// week has reached the box, so an interrupted run (the app suspended, the box away) resumes
    /// at that week; the box's upsert keeps a re-sent week once.
    func backfill(budget: TimeInterval = 90) async {
        guard available, claimBackfill() else { return }
        defer { releaseBackfill() }

        if defaults.bool(forKey: bfKey + ".done") { return }
        if let next = defaults.object(forKey: bfKey + ".nextTry") as? Date, next > Date() { return }
        // Not before you have answered Health's sheet for every kind: a kind not yet allowed
        // reads as empty, and its history would be marked sent with nothing in it.
        if await needsAuthorization() { return }

        let start: Date
        if let s = defaults.object(forKey: bfKey + ".start") as? Date { start = s } else {
            start = Date()
            defaults.set(start, forKey: bfKey + ".start")
        }
        let floor = HealthBackfillPlan.floor(from: start)
        let deadline = Date().addingTimeInterval(budget)
        let all = kinds
        var finished = 0
        for (type, kind, unit) in all {
            let key = bfKey + ".until." + type.identifier
            var until = defaults.object(forKey: key) as? Date ?? start
            while let window = HealthBackfillPlan.nextWindow(until: until, floor: floor) {
                if Date() > deadline || Task.isCancelled { saveBackfillStatus(finished, all.count); return }
                do {
                    let samples = try await samplesIn(type, window)
                    if !samples.isEmpty {
                        if kind == "beats" || kind == "ecg" {
                            try await sendSignals(samples, kind: kind)
                        } else {
                            for r in HealthBackfillPlan.batches(count: samples.count) {
                                try await send(Array(samples[r]), kind: kind, unit: unit,
                                               backfill: true)
                                try? await Task.sleep(nanoseconds: 150_000_000)   // the box breathes
                            }
                        }
                    }
                    until = window.start
                    defaults.set(until, forKey: key)
                    defaults.set(0, forKey: bfKey + ".failures")
                } catch {
                    // the box away, Health locked (protected data): wait 1, 2, 4 ... min, max 6 h
                    let n = defaults.integer(forKey: bfKey + ".failures") + 1
                    defaults.set(n, forKey: bfKey + ".failures")
                    defaults.set(Date().addingTimeInterval(HealthBackfillPlan.backoff(failures: n)),
                                 forKey: bfKey + ".nextTry")
                    saveBackfillStatus(finished, all.count)
                    return
                }
            }
            finished += 1
        }
        defaults.set(true, forKey: bfKey + ".done")
        defaults.set("History sent (\(HealthBackfillPlan.yearsBack) years).", forKey: bfKey + ".status")
    }

    /// One backfill at a time (launch, "Sync now" and the refresh task can all start one).
    private func claimBackfill() -> Bool {
        bfLock.lock(); defer { bfLock.unlock() }
        if bfRunning { return false }
        bfRunning = true
        return true
    }

    private func releaseBackfill() {
        bfLock.lock(); defer { bfLock.unlock() }
        bfRunning = false
    }

    private func saveBackfillStatus(_ done: Int, _ total: Int) {
        defaults.set("History: \(done) of \(total) kinds sent so far.", forKey: bfKey + ".status")
    }

    /// Every sample of `type` that starts inside `window`, oldest first.
    private func samplesIn(_ type: HKSampleType, _ window: DateInterval) async throws -> [HKSample] {
        let pred = HKQuery.predicateForSamples(withStart: window.start, end: window.end,
                                               options: .strictStartDate)
        let sort = [NSSortDescriptor(key: HKSampleSortIdentifierStartDate, ascending: true)]
        return try await withCheckedThrowingContinuation { cont in
            let q = HKSampleQuery(sampleType: type, predicate: pred, limit: HKObjectQueryNoLimit,
                                  sortDescriptors: sort) { _, samples, err in
                if let err { cont.resume(throwing: err) } else { cont.resume(returning: samples ?? []) }
            }
            store.execute(q)
        }
    }

    // MARK: beat-to-beat (POST /signals/ingest)

    /// Heartbeat series -> `beats` chunks (one per unbroken run of beats); ECGs -> `ecg` chunks.
    private func sendSignals(_ samples: [HKSample], kind: String) async throws {
        var chunks: [[String: Any]] = []
        for s in samples {
            let t0 = s.startDate.timeIntervalSince1970
            if let hb = s as? HKHeartbeatSeriesSample {
                // each run stamped at its own first beat: one series can hold several runs, and
                // the box keys a chunk by its start (two runs at one t0 overwrote each other)
                for run in try await beatRuns(hb) where run.count >= 5 {
                    let first = run[0]
                    chunks.append(["kind": "beats", "t0": t0 + first, "rate_hz": 0, "channels": 1,
                                   "values": run.map { (($0 - first) * 1000).rounded() / 1000 },
                                   "source": "apple_hrv"])
                }
            } else if let e = s as? HKElectrocardiogram {
                let fs = e.samplingFrequency?.doubleValue(for: .hertz()) ?? 512
                let v = try await ecgMicrovolts(e)
                guard v.count >= Int(fs) * 10 else { continue }
                chunks.append(["kind": "ecg", "t0": t0, "rate_hz": fs, "channels": 1,
                               "values": v.map { ($0 * 10).rounded() / 10 },
                               "source": "apple_ecg"])
            }
        }
        // ECGs are ~15k values each: a few per request
        var i = 0
        while i < chunks.count {
            let n = kind == "ecg" ? 2 : 40
            try await api.sendSignals(Array(chunks[i..<min(i + n, chunks.count)]))
            i += n
        }
    }

    /// The series' beat times (seconds from its start), split where the Watch lost the pulse.
    private func beatRuns(_ s: HKHeartbeatSeriesSample) async throws -> [[Double]] {
        let acc = Accumulator()
        return try await withCheckedThrowingContinuation { cont in
            let q = HKHeartbeatSeriesQuery(heartbeatSeries: s) { _, t, gap, done, err in
                if let err {
                    if acc.finish() { cont.resume(throwing: err) }
                    return
                }
                acc.beat(t, gap: gap)
                if done, acc.finish() { cont.resume(returning: acc.runs) }
            }
            store.execute(q)
        }
    }

    private func ecgMicrovolts(_ e: HKElectrocardiogram) async throws -> [Double] {
        let acc = Accumulator()
        return try await withCheckedThrowingContinuation { cont in
            let q = HKElectrocardiogramQuery(e) { _, result in
                switch result {
                case .measurement(let m):
                    if let v = m.quantity(for: .appleWatchSimilarToLeadI)?
                        .doubleValue(for: .voltUnit(with: .micro)) {
                        acc.beat(v, gap: false)
                    }
                case .done:
                    if acc.finish() { cont.resume(returning: acc.runs.first ?? []) }
                case .error(let err):
                    if acc.finish() { cont.resume(throwing: err) }
                @unknown default:
                    break
                }
            }
            store.execute(q)
        }
    }

    /// HealthKit's `.percent()` is a fraction; the box stores percent.
    private static let percentKinds: Set<String> = [
        "blood_oxygen", "walking_asymmetry", "walking_double_support", "walking_steadiness",
    ]

    private func send(_ samples: [HKSample], kind: String, unit: HKUnit?,
                      backfill: Bool = false) async throws {
        var starts: [String] = [], ends: [String] = [], values: [String] = []
        for s in samples {
            var value: String?
            if let c = s as? HKCategorySample {
                value = String(c.value)                 // HKCategoryValueSleepAnalysis raw value
            } else if let w = s as? HKWorkout {
                value = String(format: "%.1f", w.duration / 60.0)
            } else if #available(iOS 18.0, *), let m = s as? HKStateOfMind {
                value = String(format: "%.3f", m.valence)
            } else if let q = s as? HKQuantitySample, let unit,
                      q.quantity.is(compatibleWith: unit) {   // a wrong unit would crash
                var v = q.quantity.doubleValue(for: unit)
                if Self.percentKinds.contains(kind) { v *= 100 }  // 0.97 -> 97 %
                value = String(format: "%.3f", v)
            }
            guard let value else { continue }           // one odd sample, not the whole batch
            starts.append(Self.iso.string(from: s.startDate))
            ends.append(Self.iso.string(from: s.endDate))
            values.append(value)
        }
        guard !starts.isEmpty else { return }
        let source = samples.first?.sourceRevision.source.name ?? "Apple Health"
        try await api.ingestHealth(kind: kind, starts: starts,
                                   ends: kind == "sleep" ? ends : nil,
                                   values: values, source: source, backfill: backfill)
    }
}

/// Collects a query's callbacks (HealthKit calls them on its own queue) and makes sure the
/// continuation is resumed once.
private final class Accumulator: @unchecked Sendable {
    private let lock = NSLock()
    private var _runs: [[Double]] = [[]]
    private var finished = false

    func beat(_ v: Double, gap: Bool) {
        lock.lock(); defer { lock.unlock() }
        if gap, !(_runs.last?.isEmpty ?? true) { _runs.append([]) }
        _runs[_runs.count - 1].append(v)
    }

    /// true the first time only
    func finish() -> Bool {
        lock.lock(); defer { lock.unlock() }
        if finished { return false }
        finished = true
        return true
    }

    var runs: [[Double]] { lock.lock(); defer { lock.unlock() }; return _runs }
}
