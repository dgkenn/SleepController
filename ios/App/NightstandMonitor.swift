import AVFoundation
import CoreMotion
import Foundation
import Observation
import SoundAnalysis

/// The iPhone on the nightstand, overnight (docs/NIGHT_SENSORS.md).
///
/// Listens with Apple's built-in sound classifier (SoundAnalysis, on-device) and measures the
/// room's sound level; watches its own motion sensors. Sends only LABELS to the box
/// (`POST /nightstand/ingest`), never audio:
///   snore / cough / speech   the classifier, confidence >= 0.6, at most one per few seconds
///   noise_spike              a sudden sound 15 dB above the room's running level
///   noise_level              each minute's mean level (dBFS, uncalibrated)
///   pickup                   the phone tilted away from where it lay (lifted: someone is awake).
///                            Vibration alone does not rotate it, so an alarm buzz is not a pickup.
/// The box uses them to see an awakening at once (a pickup), to keep noise-caused awakenings out
/// of the temperature learning, and as snoring/noise factors in the disruptor analysis.
///
/// Runs with the "audio" background mode while the night lasts; stops on "I'm awake", or by
/// itself after 14 hours. Needs the phone on its charger.
@MainActor
@Observable
final class NightstandMonitor {
    static let shared = NightstandMonitor()

    var running = false
    var startedAt: Date?
    var lastUpload: Date?
    var counts: [String: Int] = [:]
    var error: String?

    static let uploadEverySeconds = 60.0
    static let maxRunHours = 14.0

    private let engine = AVAudioEngine()
    private var analyzer: SNAudioStreamAnalyzer?
    private let observer = SoundObserver()
    private let meter = LevelMeter()
    private let analysisQueue = DispatchQueue(label: "sleepctl.nightstand.sound")
    private let motion = CMMotionManager()
    private let motionQueue = OperationQueue()
    private let tilt = TiltDetector()
    private let sink = EventSink()
    private var loop: Task<Void, Never>?

    func start() async {
        guard !running else { return }
        guard await AVAudioApplication.requestRecordPermission() else {
            error = "Microphone access is off: Settings > SleepCtl > Microphone."
            return
        }
        do {
            let session = AVAudioSession.sharedInstance()
            // mixWithOthers: alarms, music and calls keep working while it listens.
            try session.setCategory(.playAndRecord, mode: .measurement,
                                    options: [.mixWithOthers, .defaultToSpeaker])
            try session.setActive(true)
            let input = engine.inputNode
            let format = input.outputFormat(forBus: 0)
            let analyzer = SNAudioStreamAnalyzer(format: format)
            let request = try SNClassifySoundRequest(classifierIdentifier: .version1)
            observer.sink = sink
            try analyzer.add(request, withObserver: observer)
            self.analyzer = analyzer
            meter.sink = sink
            let meter = self.meter
            let queue = analysisQueue
            input.installTap(onBus: 0, bufferSize: 8192, format: format) { buffer, when in
                meter.process(buffer)
                queue.async { analyzer.analyze(buffer, atAudioFramePosition: when.sampleTime) }
            }
            engine.prepare()
            try engine.start()
        } catch {
            self.error = "Couldn't start listening: \(error.localizedDescription)"
            teardownAudio()
            return
        }
        if motion.isDeviceMotionAvailable {
            tilt.sink = sink
            tilt.reset()
            motion.deviceMotionUpdateInterval = 0.1
            motionQueue.maxConcurrentOperationCount = 1
            let tilt = self.tilt
            motion.startDeviceMotionUpdates(to: motionQueue) { dm, _ in
                guard let g = dm?.gravity else { return }
                tilt.observe(x: g.x, y: g.y, z: g.z)
            }
        }
        running = true
        startedAt = Date()
        error = nil
        loop?.cancel()
        loop = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: UInt64(Self.uploadEverySeconds * 1_000_000_000))
                guard let self else { return }
                await self.upload()
                if let s = self.startedAt, Date().timeIntervalSince(s) > Self.maxRunHours * 3600 {
                    await self.stop()
                    return
                }
            }
        }
    }

    func stop() async {
        guard running else { return }
        loop?.cancel(); loop = nil
        motion.stopDeviceMotionUpdates()
        teardownAudio()
        running = false
        await upload()
    }

    private func teardownAudio() {
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        analyzer?.removeAllRequests()
        analyzer = nil
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    private func upload() async {
        let events = sink.drain()
        guard !events.isEmpty else { return }
        do {
            try await APIClient.shared.sendNightstand(events)
            lastUpload = Date()
            for e in events {
                if let k = e["kind"] as? String, k != "noise_level" { counts[k, default: 0] += 1 }
            }
            error = nil
        } catch {
            sink.requeue(events)
            self.error = error.localizedDescription
        }
    }
}

/// Thread-safe event list shared by the audio, classifier and motion callbacks.
final class EventSink: @unchecked Sendable {
    static let cap = 5000
    private let lock = NSLock()
    private var events: [[String: Any]] = []
    private var lastByKind: [String: TimeInterval] = [:]

    /// Adds an event unless one of the same kind came less than `refractory` seconds ago.
    func add(_ kind: String, value: Double? = nil, conf: Double? = nil, refractory: Double = 0) {
        let t = Date().timeIntervalSince1970
        lock.lock(); defer { lock.unlock() }
        if refractory > 0, let last = lastByKind[kind], t - last < refractory { return }
        lastByKind[kind] = t
        var e: [String: Any] = ["t": (t * 10).rounded() / 10, "kind": kind]
        if let value { e["value"] = (value * 10).rounded() / 10 }
        if let conf { e["conf"] = (conf * 100).rounded() / 100 }
        events.append(e)
        if events.count > Self.cap { events.removeFirst(events.count - Self.cap) }
    }

    func drain() -> [[String: Any]] {
        lock.lock(); defer { lock.unlock() }
        let out = Array(events.prefix(2000))
        events.removeFirst(out.count)
        return out
    }

    func requeue(_ batch: [[String: Any]]) {
        lock.lock(); defer { lock.unlock() }
        events.insert(contentsOf: batch, at: 0)
        if events.count > Self.cap { events.removeLast(events.count - Self.cap) }
    }
}

/// Sound classifier results -> snore / cough / speech labels.
final class SoundObserver: NSObject, SNResultsObserving, @unchecked Sendable {
    weak var sink: EventSink?
    /// classifier label -> (our kind, minimum confidence, refractory seconds)
    static let wanted: [String: (String, Double, Double)] = [
        "snoring": ("snore", 0.6, 8), "cough": ("cough", 0.6, 4), "speech": ("speech", 0.7, 30),
    ]

    func request(_ request: SNRequest, didProduce result: SNResult) {
        guard let r = result as? SNClassificationResult else { return }
        for c in r.classifications.prefix(3) {
            if let (kind, minConf, gap) = Self.wanted[c.identifier], c.confidence >= minConf {
                sink?.add(kind, conf: c.confidence, refractory: gap)
            }
        }
    }

    func request(_ request: SNRequest, didFailWithError error: Error) {}
    func requestDidComplete(_ request: SNRequest) {}
}

/// Room level (dBFS) per audio buffer: a running baseline, sudden spikes, a per-minute mean.
final class LevelMeter: @unchecked Sendable {
    weak var sink: EventSink?
    static let spikeOverBaselineDB = 15.0
    static let spikeFloorDBFS = -50.0
    private let lock = NSLock()
    private var baseline: Double?
    private var minuteSum = 0.0
    private var minuteN = 0
    private var minuteStart = Date()

    func process(_ buffer: AVAudioPCMBuffer) {
        guard let ch = buffer.floatChannelData?[0], buffer.frameLength > 0 else { return }
        let n = Int(buffer.frameLength)
        var sq: Float = 0
        for i in 0..<n { sq += ch[i] * ch[i] }
        let rms = Double((sq / Float(n)).squareRoot())
        let db = 20 * log10(max(rms, 1e-7))
        lock.lock()
        let base = baseline ?? db
        let spike = db >= Self.spikeFloorDBFS && db - base >= Self.spikeOverBaselineDB
        // the baseline follows the room slowly, and not during a spike
        if !spike { baseline = base + 0.02 * (db - base) }
        minuteSum += db; minuteN += 1
        var minuteMean: Double?
        if Date().timeIntervalSince(minuteStart) >= 60, minuteN > 0 {
            minuteMean = minuteSum / Double(minuteN)
            minuteSum = 0; minuteN = 0; minuteStart = Date()
        }
        lock.unlock()
        if spike { sink?.add("noise_spike", value: db, refractory: 20) }
        if let m = minuteMean { sink?.add("noise_level", value: m) }
    }
}

/// A pickup is the phone turned away from how it lay: the angle between gravity now and a slowly
/// following reference. Vibration shakes the phone but does not rotate it.
final class TiltDetector: @unchecked Sendable {
    weak var sink: EventSink?
    static let pickupAngleDeg = 25.0
    private let lock = NSLock()
    private var ref: (Double, Double, Double)?

    func reset() {
        lock.lock(); ref = nil; lock.unlock()
    }

    func observe(x: Double, y: Double, z: Double) {
        lock.lock()
        guard let r = ref else { ref = (x, y, z); lock.unlock(); return }
        let dot = x * r.0 + y * r.1 + z * r.2
        let na = (x * x + y * y + z * z).squareRoot(), nb = (r.0 * r.0 + r.1 * r.1 + r.2 * r.2).squareRoot()
        let angle = acos(max(-1, min(1, dot / max(na * nb, 1e-9)))) * 180 / .pi
        // follow slowly (~10 s at 10 Hz), so a phone put down somewhere new settles there
        ref = (r.0 + 0.01 * (x - r.0), r.1 + 0.01 * (y - r.1), r.2 + 0.01 * (z - r.2))
        lock.unlock()
        if angle >= Self.pickupAngleDeg { sink?.add("pickup", value: angle, refractory: 60) }
    }
}
