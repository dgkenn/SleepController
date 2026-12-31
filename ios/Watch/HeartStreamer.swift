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
/// Two more streams go to `POST /signals/ingest` (docs/BIOSIGNALS.md):
///   wrist_acc_lf  the accelerometer averaged to 5 Hz, 3 axes: breathing rate and pauses, and
///                 the wrist angle (sleeping position, turns) are worked out on the box;
///   wrist_bcg     30 s at the Watch's fast accelerometer rate (CMBatchedSensorManager, 800 Hz,
///                 averaged to 100 Hz) while you lie still: each heartbeat jolts the wrist, so the
///                 box finds beat-to-beat intervals the Watch otherwise never gives out. How often
///                 comes from the box (`capture.bcg_every_s` in the /watch/ingest reply): every few
///                 minutes before the alarm and after an awakening, rarely otherwise.
///   wrist_bcg_run CONTINUOUS 5-min heartbeat runs at the same rate, one every 30 min while
///                 asleep (`capture.bcg_run_every_s`; `BeatRunPlan` in Shared/SyncPlans.swift),
///                 started only while you lie still: an unbroken beat-to-beat series for the
///                 beat-pattern biomarkers (deceleration capacity, fragmentation, DFA a1,
///                 cardiopulmonary coupling). Sent as 60-s parts sharing `meta.run_t0`; the box
///                 stitches them (`rr_runs`, docs/BIOSIGNALS.md). Switch: "5-min heart runs".
///                 Cost: the fast accelerometer 1/6 of the time asleep, ~2.5 MB uploaded a night;
///                 estimated 2-4 % of an Ultra's battery a night on top of the session (unmeasured:
///                 compare `battery_pct` in /watch/ingest across nights).
///
/// On the wrist? watchOS has no wrist-detection API for apps, so `WristCheck` decides it from the
/// session itself (no heart rate for 10 min and nothing moving) and every window carries it as
/// `worn`: off the wrist, the box keeps the windows as not worn instead of reading a Watch on the
/// nightstand as a sleeper lying deeply still, the 5 Hz motion and heartbeat windows pause, and
/// the nightstand phone's sonar takes over (docs/NIGHT_SENSORS.md).
///
/// Started by "Going to sleep" on the Watch, or from the iPhone's bedtime action
/// (`HKHealthStore.startWatchApp` -> `WatchAppDelegate.handle(_:)`). "I'm up" keeps it going for
/// 3 more minutes (`stopAfterGettingUp`) so the box sees you get out of bed: the heart rate's
/// jump when you stand is the automatic morning stand test. It also ends by itself
/// (`StreamLimit`, Shared/AutoOpen.swift) when the night is over some other way, and says why to
/// the box when it records nothing (`StreamNote`).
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
    /// "I'm up": still streaming until then, for the stand test.
    var endingAt: Date?
    /// On the wrist (`WristCheck`); false: no heart rate and no movement for 10 min.
    var worn = true
    /// Seconds between wrist heartbeat windows (0 = none), set by the box.
    var bcgEverySeconds: Double = 600
    var bcgWindows = 0
    /// Seconds between continuous 5-min runs (0 = none), set by the box.
    var beatRunEverySeconds: Double = BeatRunPlan.defaultEverySeconds
    var beatRuns = 0
    var beatRunActive = false

    static let sampleHz = 50.0
    static let lfHz = 5.0
    static let bcgSeconds = 30.0
    static let bcgDecimate = 8
    /// Movement counts at or under this are "still" (the windows only work then).
    static let stillPIM = 3.0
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
    private var lfT0: Double?
    private var lfValues: [Double] = []
    private var chunks: [[String: Any]] = []
    private var lastBCG: Date?
    private var bcgRunning = false
    private var batched: CMBatchedSensorManager?
    private let bcgBuffer = BCGBuffer()
    private var stopTask: Task<Void, Never>?
    private var wrist = WristCheck()
    // continuous runs
    private var boxSetRunEvery = false
    private var streamStart: Date?
    private var lastRun: Date?
    private var runManager: CMBatchedSensorManager?
    private let runBuffer = RunBuffer(decimate: HeartStreamer.bcgDecimate,
                                      cap: Int(800.0 / Double(HeartStreamer.bcgDecimate)
                                               * (BeatRunPlan.runSeconds + 30)))
    private var runPIMs: [Double] = []
    private var runHint: Double?
    private var runTask: Task<Void, Never>?

    func authorize() async throws {
        let hr = HKQuantityType(.heartRate)
        try await store.ask(toShare: [HKQuantityType.workoutType()], read: [hr])
    }

    /// Set while start() awaits Health: a second start in that moment (the phone's launch and a
    /// tap, or two taps) made a second workout session the first never ended.
    private var starting = false

    // when it ends by itself, and why nothing was recorded
    private var limit: StreamLimit?
    private var limitStopped = false
    private var lastStatusAsk = Date.distantPast
    private var heartSeen = false
    private var motionSeen = false
    private var pendingNote: String?
    private var sentNote: String?
    private var silentTask: Task<Void, Never>?
    static let askStatusEverySeconds = 120.0

    /// `awayTracking`: "Track my sleep" away from home, with no session on the bed to follow.
    /// `restart`: after a session that died, the 14 hours go on counting.
    func start(awayTracking: Bool = false, restart: Bool = false) async {
        stopTask?.cancel(); stopTask = nil; endingAt = nil
        guard !running, !starting else { return }
        starting = true
        defer { starting = false }
        // one an app update or a crash left running is ended before another is made
        await recoverLeftRunning()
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
            // it died while collection was beginning: `sessionDied` has dealt with it
            guard session === s else { return }
            running = true
            error = nil
            wrist = WristCheck(now: now)
            worn = true
            streamStart = now               // (lastRun kept: a restarted session keeps the spacing)
            if !restart || limit == nil {
                limit = StreamLimit(startedAt: now, awayTracking: awayTracking)
            }
            lastStatusAsk = now
            startMotion()
            watchForSilence(from: now)
        } catch {
            let why: String = error.localizedDescription
            // a session already started would keep running unseen, one more with each retry
            await abandonSession()
            self.error = why
            await report(StreamNote.startFailed(why))
        }
    }

    /// Ends the session we hold, if any, and throws its workout away.
    private func abandonSession() async {
        let s: HKWorkoutSession? = session
        let b: HKLiveWorkoutBuilder? = builder
        session = nil
        builder = nil
        running = false
        guard let s else { return }
        s.delegate = nil
        s.end()
        if let b {
            try? await b.endCollection(at: Date())
            b.discardWorkout()
        }
    }

    // MARK: a session left running

    private var recovery: Task<Void, Never>?

    /// A workout session outlives the app (an update installed mid-recording, a crash): watchOS
    /// keeps measuring and bringing the app up, while nothing here reads it. End it and throw it
    /// away; `startIfNightNeedsIt` / `start` then decide about a fresh one. Asks for nothing.
    func recoverLeftRunning() async {
        if let pending = recovery {
            await pending.value
            return
        }
        guard Store.testBox == nil, session == nil, HKHealthStore.isHealthDataAvailable() else { return }
        let task = Task { [weak self] () -> Void in
            await self?.endLeftRunning()
        }
        recovery = task
        await task.value
        recovery = nil
    }

    private func endLeftRunning() async {
        guard let left = await Self.activeSession(in: store), left !== session else { return }
        let b: HKLiveWorkoutBuilder = left.associatedWorkoutBuilder()
        left.end()
        try? await b.endCollection(at: Date())
        b.discardWorkout()
        // on its own: a start waiting for this clean-up doesn't wait for the box too
        Task { [weak self] in await self?.report("ended a workout left running") }
    }

    /// Nil when there is none, on an error, and when watchOS hasn't answered in 5 s (a night's
    /// start waits for this).
    private nonisolated static func activeSession(in store: HKHealthStore) async -> HKWorkoutSession? {
        await withCheckedContinuation { (done: CheckedContinuation<HKWorkoutSession?, Never>) in
            let once = OnceAnswer(done)
            store.recoverActiveWorkoutSession { session, _ in
                once.resume(session)
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + 5) { once.resume(nil) }
        }
    }

    /// Three minutes in with neither a heart rate nor movement: tell the box.
    private func watchForSilence(from started: Date) {
        heartSeen = false
        motionSeen = false
        silentTask?.cancel()
        silentTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(StreamNote.silentAfterS * 1_000_000_000))
            guard !Task.isCancelled, let me = self, me.running,
                  let note = StreamNote.silent(startedAt: started, heartSeen: me.heartSeen,
                                               motionSeen: me.motionSeen, now: Date()) else { return }
            await me.report(note)
        }
    }

    /// Once per failure: the same words are not sent again until something was recorded.
    private func report(_ note: String) async {
        guard Store.testBox == nil, note != sentNote else { return }
        pendingNote = note
        await sendNote()
    }

    private func sendNote() async {
        guard let note = pendingNote else { return }
        let level = Double(WKInterfaceDevice.current().batteryLevel)
        do {
            try await APIClient.shared.sendWatchBatch([], batteryPct: level >= 0 ? level * 100 : nil,
                                                      note: note)
            sentNote = note
            pendingNote = nil
        } catch {
            // kept: sent with the next upload, or at the next failure
        }
    }

    /// The box's status, from the app's polls and from this stream's own.
    func note(status st: BedStatus) {
        limit?.status(sessionRunning: st.isSessionRunning, at: Date())
        if !st.isSessionRunning { limitStopped = false }
        stopIfOver()
    }

    /// The app's polls stop with the screen off, and the upload's reply says nothing about the
    /// session: the stream asks now and then itself.
    private func askStatusIfDue() async {
        guard running, Date().timeIntervalSince(lastStatusAsk) >= Self.askStatusEverySeconds else { return }
        lastStatusAsk = Date()
        if let st = try? await APIClient.shared.status() { note(status: st) }
    }

    private func stopIfOver() {
        guard running, !stopping, endingAt == nil, let l = limit,
              l.shouldStop(now: Date()) else { return }
        limit = nil
        // still "running" on the box after 14 hours: not started again until that session ends
        limitStopped = true
        // a task of its own: stop() cancels the upload loop this may be called from
        Task { [weak self] in await self?.stop() }
    }

    /// Ends the session and throws the workout away: it is a measurement, not exercise.
    func stop() async {
        stopping = true
        defer { stopping = false }
        stopTask?.cancel(); stopTask = nil; endingAt = nil
        silentTask?.cancel(); silentTask = nil
        stopBCG()
        stopRun(keep: true)
        stopMotion()
        await upload()
        guard let s = session else {
            running = false
            await recoverLeftRunning()
            return
        }
        s.end()
        if let b = builder {
            try? await b.endCollection(at: Date())
            b.discardWorkout()
        }
        session = nil
        builder = nil
        running = false
    }

    /// The app is open during a night the box isn't getting the Watch's data for: start the
    /// stream (a night begun on the box, the Pod or the web never launched it). Not after you
    /// stopped it yourself tonight, and at most once a minute.
    private var userStoppedAt: Date?
    private var lastAutoStart: Date = .distantPast
    /// Set while stop() runs: an end we asked for is not "the session died".
    private var stopping = false
    private var restarts: [Date] = []

    /// The session ended or failed without anyone stopping it (the night of 2026-12-14 lost the
    /// Watch's last 50 minutes that way): tidy up and start again, unless you stopped it
    /// yourself or it keeps dying (at most 4 restarts an hour).
    private func sessionDied(_ why: String) {
        guard !stopping, endingAt == nil else { return }
        error = "stream ended (\(why)); restarting"
        stopBCG()
        stopRun(keep: true)
        stopMotion()
        session?.delegate = nil
        session?.end()
        builder?.discardWorkout()
        session = nil
        builder = nil
        running = false
        if let u = userStoppedAt, Date().timeIntervalSince(u) < 12 * 3600 { return }
        restarts = restarts.filter { Date().timeIntervalSince($0) < 3600 }
        guard restarts.count < 4 else { return }
        restarts.append(Date())
        Task { [weak self] in
            await self?.upload()
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            await self?.start(restart: true)
        }
    }

    func startIfNightNeedsIt(_ st: BedStatus, presence: Place) {
        // Not under the UI tests (a simulated box): the Health permission sheet the workout asks
        // for covers the night screen and every tap lands on it (2026-12-15 Watch lane).
        guard Store.testBox == nil, st.needsWatchStream, !running, endingAt == nil, !limitStopped,
              AutoOpen.allowed(sessionRunning: st.isSessionRunning, presence: presence, now: Date()),
              Date().timeIntervalSince(lastAutoStart) > 60 else { return }
        if let u = userStoppedAt, Date().timeIntervalSince(u) < 12 * 3600 { return }
        lastAutoStart = Date()
        Task { await start() }
    }

    /// The "Stop heart rate" / "Stop tracking" buttons: no automatic restart tonight.
    func stopByUser() async {
        userStoppedAt = Date()
        await stop()
    }

    /// "I'm up" / "I'm awake": keep measuring while you get out of bed, then stop.
    func stopAfterGettingUp(seconds: Double = 180) {
        guard running else { return }
        stopTask?.cancel()
        endingAt = Date().addingTimeInterval(seconds)
        stopTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
            guard !Task.isCancelled else { return }
            await self?.stop()
        }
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
                buf.append(a.x, a.y, a.z)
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
                await self?.askStatusIfDue()
                self?.stopIfOver()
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
        let xyz = buffer.drain()
        let mags = xyz.map { ($0.0 * $0.0 + $0.1 * $0.1 + $0.2 * $0.2).squareRoot() }
        defer {
            maybeStartRun()
            maybeStartBCG()
        }
        var sample: [String: Any] = [:]
        var pim: Double?
        if mags.count >= 10 {
            let c = Actigraphy.counts(magnitudes: mags)
            lastPIM = c.pim
            pim = c.pim
            motionSeen = true
            sentNote = nil
            sample["acc"] = c.json(fs: Self.sampleHz)
        }
        if running { worn = wrist.window(pim: pim, at: Date()) }
        if beatRunActive {
            runPIMs.append(((pim ?? -1) * 100).rounded() / 100)   // the run's movement, 2-s steps
            if !worn { finishRun() }                              // off the wrist: send what there is
        }
        // off the wrist the 5 Hz motion is a table's, not breathing: not sent
        if worn { appendLowRate(xyz) } else { dropLowRate() }
        // ...and the last heart rate is stale: not sent either
        if worn, let bpm = lastBPM { sample["hr"] = (bpm * 10).rounded() / 10 }
        guard !sample.isEmpty else { return }
        sample["worn"] = worn
        // when this window was measured: a 30-s batch (or a backlog) lands where it belongs
        sample["t"] = (Date().timeIntervalSince1970 * 10).rounded() / 10
        pending.append(sample)
        if pending.count > Self.maxPending { pending.removeFirst(pending.count - Self.maxPending) }
    }

    private func upload() async {
        guard !uploading else { return }
        uploading = true
        defer { uploading = false }
        flushLowRate()
        await sendNote()
        if !pending.isEmpty {
            let batch = Array(pending.prefix(120))
            let level = Double(WKInterfaceDevice.current().batteryLevel)
            do {
                let reply = try await APIClient.shared.sendWatchBatch(
                    batch, batteryPct: level >= 0 ? level * 100 : nil)
                if let cap = reply["capture"] as? [String: Any],
                   let every = (cap["bcg_every_s"] as? NSNumber)?.doubleValue {
                    bcgEverySeconds = every
                }
                if let cap = reply["capture"] as? [String: Any],
                   let every = (cap["bcg_run_every_s"] as? NSNumber)?.doubleValue {
                    beatRunEverySeconds = every
                    boxSetRunEvery = true
                }
                // the bed's alarm: the wrist buzzes with it (runs with the screen off, thanks
                // to this workout session)
                if reply.keys.contains("alarm") {
                    WristAlarm.shared.update(alarm: reply["alarm"] as? [String: Any])
                }
                pending.removeFirst(min(batch.count, pending.count))
                sent += batch.count
                lastSent = Date()
                error = nil
            } catch {
                failures += 1
                self.error = error.localizedDescription
                return
            }
        }
        while !chunks.isEmpty {
            // the 100 Hz windows are big: a few per request
            var n = 0, size = 0
            while n < chunks.count, n < 20,
                  size + ((chunks[n]["values"] as? [Double])?.count ?? 0) <= 30_000 || n == 0 {
                size += (chunks[n]["values"] as? [Double])?.count ?? 0
                n += 1
            }
            do {
                try await APIClient.shared.sendSignals(Array(chunks.prefix(n)))
                chunks.removeFirst(n)
            } catch {
                self.error = error.localizedDescription
                return
            }
        }
    }

    // MARK: 5 Hz wrist motion (breathing, wrist angle)

    /// One 2-s window's 50 Hz samples, averaged to 5 Hz and added to the running chunk.
    private func appendLowRate(_ xyz: [(Double, Double, Double)]) {
        let groups = Int((Double(xyz.count) / Self.sampleHz * Self.lfHz).rounded())
        guard groups >= 1, xyz.count >= groups * 2 else { flushLowRate(); return }
        if lfT0 == nil { lfT0 = Date().timeIntervalSince1970 - Self.windowSeconds }
        for g in 0..<groups {
            let a = g * xyz.count / groups, b = (g + 1) * xyz.count / groups
            var sx = 0.0, sy = 0.0, sz = 0.0
            for i in a..<b { sx += xyz[i].0; sy += xyz[i].1; sz += xyz[i].2 }
            let n = Double(b - a)
            lfValues.append(contentsOf: [Self.r5(sx / n), Self.r5(sy / n), Self.r5(sz / n)])
        }
    }

    private func dropLowRate() {
        lfT0 = nil
        lfValues.removeAll(keepingCapacity: true)
    }

    private func flushLowRate() {
        defer { lfT0 = nil; lfValues.removeAll(keepingCapacity: true) }
        guard let t0 = lfT0, lfValues.count >= 3 * Int(Self.lfHz) * 10 else { return }
        enqueue(["kind": "wrist_acc_lf", "t0": t0, "rate_hz": Self.lfHz, "channels": 3,
                 "values": lfValues, "source": "watch"])
    }

    private func enqueue(_ chunk: [String: Any]) {
        chunks.append(chunk)
        // about 2 hours of motion chunks while the box is unreachable; oldest dropped first
        if chunks.count > 240 { chunks.removeFirst(chunks.count - 240) }
    }

    private static func r5(_ v: Double) -> Double { (v * 100_000).rounded() / 100_000 }

    // MARK: wrist heartbeats (ballistocardiography)

    private func maybeStartBCG() {
        guard running, worn, !bcgRunning, !beatRunActive, endingAt == nil, bcgEverySeconds > 0,
              CMBatchedSensorManager.isAccelerometerSupported,
              let pim = lastPIM, pim <= Self.stillPIM else { return }
        if let last = lastBCG, Date().timeIntervalSince(last) < bcgEverySeconds { return }
        bcgRunning = true
        lastBCG = Date()
        bcgBuffer.reset()
        let mgr = CMBatchedSensorManager()
        batched = mgr
        let buf = bcgBuffer
        mgr.startAccelerometerUpdates { batch, _ in
            guard let batch else { return }
            for d in batch {
                buf.append(d.timestamp, d.acceleration.x, d.acceleration.y, d.acceleration.z)
            }
        }
        let hint = lastBPM
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(Self.bcgSeconds * 1_000_000_000))
            self?.finishBCG(hrHint: hint)
        }
    }

    private func stopBCG() {
        batched?.stopAccelerometerUpdates()
        batched = nil
        bcgRunning = false
    }

    private func finishBCG(hrHint: Double?) {
        guard bcgRunning else { return }
        stopBCG()
        let s = bcgBuffer.drain()
        guard s.count >= 4000, let first = s.first, let last = s.last, last.0 > first.0 else { return }
        // you moved during it: no clean beats in this one
        if let pim = lastPIM, pim > Self.stillPIM * 2 { return }
        let rate = Double(s.count - 1) / (last.0 - first.0)
        let k = Self.bcgDecimate
        var values: [Double] = []
        values.reserveCapacity(s.count / k * 3)
        var i = 0
        while i + k <= s.count {
            var sx = 0.0, sy = 0.0, sz = 0.0
            for j in i..<(i + k) { sx += s[j].1; sy += s[j].2; sz += s[j].3 }
            values.append(contentsOf: [Self.r5(sx / Double(k)), Self.r5(sy / Double(k)),
                                       Self.r5(sz / Double(k))])
            i += k
        }
        // CoreMotion timestamps count from boot
        let boot = Date().timeIntervalSince1970 - ProcessInfo.processInfo.systemUptime
        var meta: [String: Any] = [:]
        if let h = hrHint { meta["hr_bpm"] = (h * 10).rounded() / 10 }
        enqueue(["kind": "wrist_bcg", "t0": boot + first.0, "rate_hz": rate / Double(k),
                 "channels": 3, "values": values, "source": "watch", "meta": meta])
        bcgWindows += 1
    }

    // MARK: continuous heartbeat runs (5 min, for the beat-pattern biomarkers)

    private func maybeStartRun() {
        let still = (lastPIM ?? .infinity) <= Self.stillPIM
        guard running, !beatRunActive, !bcgRunning,
              CMBatchedSensorManager.isAccelerometerSupported,
              BeatRunPlan.due(now: Date(), lastRun: lastRun, streamStart: streamStart,
                              everySeconds: beatRunEverySeconds, boxDecided: boxSetRunEvery,
                              enabled: BeatRunPlan.enabled(), worn: worn, still: still,
                              ending: endingAt != nil) else { return }
        beatRunActive = true
        lastRun = Date()
        lastBCG = Date()               // the run stands in for the next 30-s window
        runPIMs = []
        runHint = lastBPM
        runBuffer.reset()
        let mgr = CMBatchedSensorManager()
        runManager = mgr
        let buf = runBuffer
        mgr.startAccelerometerUpdates { batch, _ in
            guard let batch else { return }
            for d in batch {
                buf.append(d.timestamp, d.acceleration.x, d.acceleration.y, d.acceleration.z)
            }
        }
        runTask?.cancel()
        runTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(BeatRunPlan.runSeconds * 1_000_000_000))
            guard !Task.isCancelled else { return }
            self?.finishRun()
        }
    }

    /// Ends a run early (the stream stopping); `keep`: send what was captured if long enough.
    private func stopRun(keep: Bool) {
        guard beatRunActive else { return }
        if keep { finishRun() } else {
            runTask?.cancel(); runTask = nil
            runManager?.stopAccelerometerUpdates()
            runManager = nil
            beatRunActive = false
        }
    }

    private func finishRun() {
        guard beatRunActive else { return }
        runTask?.cancel(); runTask = nil
        runManager?.stopAccelerometerUpdates()
        runManager = nil
        beatRunActive = false
        let s = runBuffer.drain()
        guard s.count >= 2, let first = s.first, let last = s.last, last.0 > first.0 else { return }
        let rate = Double(s.count - 1) / (last.0 - first.0)          // ~100 Hz after averaging
        guard rate >= 50, rate <= 200,
              Double(s.count) / rate >= BeatRunPlan.minSeconds else { return }
        // CoreMotion timestamps count from boot
        let boot = Date().timeIntervalSince1970 - ProcessInfo.processInfo.systemUptime
        let runT0 = boot + first.0
        let parts = BeatRunPlan.parts(count: s.count, rate: rate)
        for (i, r) in parts.enumerated() {
            var values: [Double] = []
            values.reserveCapacity(r.count * 3)
            for j in r { values.append(contentsOf: [Self.r5(s[j].1), Self.r5(s[j].2), Self.r5(s[j].3)]) }
            var meta: [String: Any] = ["run_t0": runT0, "part": i, "parts": parts.count,
                                       "duration_s": (Double(s.count) / rate * 10).rounded() / 10]
            if let h = runHint { meta["hr_bpm"] = (h * 10).rounded() / 10 }
            if i == 0 { meta["pim_2s"] = runPIMs }
            enqueue(["kind": "wrist_bcg_run", "t0": runT0 + Double(r.lowerBound) / rate,
                     "rate_hz": rate, "channels": 3, "values": values, "source": "watch",
                     "meta": meta])
        }
        beatRuns += 1
    }

    // MARK: delegates

    nonisolated func workoutSession(_ workoutSession: HKWorkoutSession,
                                    didChangeTo toState: HKWorkoutSessionState,
                                    from fromState: HKWorkoutSessionState, date: Date) {
        Task { @MainActor in
            guard workoutSession === self.session else { return }
            self.running = toState == .running
            if toState == .ended || toState == .stopped {
                self.sessionDied(toState == .ended ? "ended" : "stopped")
            }
        }
    }

    nonisolated func workoutSession(_ workoutSession: HKWorkoutSession, didFailWithError error: Error) {
        let text = error.localizedDescription
        Task { @MainActor in
            self.running = false
            if workoutSession === self.session { self.sessionDied(text) } else { self.error = text }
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
            self.heartSeen = true
            self.sentNote = nil
            self.wrist.heartRate(at: Date())
            self.worn = true
        }
    }
}

/// Accelerometer samples (g, 3 axes) from CoreMotion's queue, read by the main actor every window.
final class MotionBuffer: @unchecked Sendable {
    private let lock = NSLock()
    private var xyz: [(Double, Double, Double)] = []

    func append(_ x: Double, _ y: Double, _ z: Double) {
        lock.lock(); xyz.append((x, y, z)); lock.unlock()
    }

    func drain() -> [(Double, Double, Double)] {
        lock.lock(); defer { lock.unlock() }
        let out = xyz
        xyz.removeAll(keepingCapacity: true)
        return out
    }
}

/// One continuous run's fast accelerometer, averaged `decimate` samples at a time as it arrives
/// (800 Hz -> 100 Hz), so 5 minutes stay ~1 MB. A hole in the stream (> 0.1 s) ends the run there:
/// the box needs evenly spaced samples.
final class RunBuffer: @unchecked Sendable {
    private let lock = NSLock()
    private let decimate: Int
    private let cap: Int
    private var out: [(Double, Double, Double, Double)] = []
    private var sx = 0.0, sy = 0.0, sz = 0.0, st = 0.0
    private var k = 0
    private var lastT: Double?
    private var broken = false

    init(decimate: Int, cap: Int) {
        self.decimate = max(1, decimate)
        self.cap = cap
    }

    func reset() {
        lock.lock(); defer { lock.unlock() }
        out.removeAll(keepingCapacity: true)
        sx = 0; sy = 0; sz = 0; st = 0; k = 0
        lastT = nil
        broken = false
    }

    func append(_ t: Double, _ x: Double, _ y: Double, _ z: Double) {
        lock.lock(); defer { lock.unlock() }
        if broken || out.count >= cap { return }
        if let l = lastT, t - l > 0.1 { broken = true; return }
        lastT = t
        if k == 0 { st = t }
        sx += x; sy += y; sz += z
        k += 1
        if k == decimate {
            let n = Double(k)
            out.append((st, sx / n, sy / n, sz / n))
            sx = 0; sy = 0; sz = 0; k = 0
        }
    }

    func drain() -> [(Double, Double, Double, Double)] {
        lock.lock(); defer { lock.unlock() }
        let o = out
        out.removeAll()
        return o
    }
}

/// The fast accelerometer's batches (timestamp since boot, x, y, z), for one heartbeat window.
final class BCGBuffer: @unchecked Sendable {
    private let lock = NSLock()
    private var s: [(Double, Double, Double, Double)] = []

    func reset() { lock.lock(); s.removeAll(keepingCapacity: true); lock.unlock() }

    func append(_ t: Double, _ x: Double, _ y: Double, _ z: Double) {
        lock.lock()
        if s.count < 800 * 40 { s.append((t, x, y, z)) }
        lock.unlock()
    }

    func drain() -> [(Double, Double, Double, Double)] {
        lock.lock(); defer { lock.unlock() }
        let out = s
        s.removeAll()
        return out
    }
}

/// A continuation answered by whichever comes first: watchOS or the time limit.
private final class OnceAnswer: @unchecked Sendable {
    private let lock = NSLock()
    private var waiting: CheckedContinuation<HKWorkoutSession?, Never>?

    init(_ c: CheckedContinuation<HKWorkoutSession?, Never>) { waiting = c }

    func resume(_ session: HKWorkoutSession?) {
        lock.lock()
        let c = waiting
        waiting = nil
        lock.unlock()
        if let c {
            c.resume(returning: session)
        } else {
            session?.end()          // found after the time limit: still not left running
        }
    }
}
