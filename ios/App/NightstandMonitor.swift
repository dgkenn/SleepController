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
/// Also sends two signal streams to `POST /signals/ingest` (docs/BIOSIGNALS.md), still never audio:
///   audio_level   the room's loudness once a second -- snoring that stops, silence, then a gasp
///                 is a breathing pause, worked out on the box;
///   sonar         whenever the Watch isn't covering the night -- not worn, off the wrist, or
///                 silent for 5 min (the box says so in its reply, and turns it off again once
///                 the Watch is back): the speaker
///                 plays an inaudible 19 kHz tone and the microphone hears its echo; chest motion
///                 moves the echo's phase, so breathing shows up from a meter away. Sent as the
///                 echo's in-phase/quadrature pair, 10 times a second. Off in Settings if you
///                 (or a pet) can hear it.
///
/// Runs with the "audio" background mode while the night lasts; stops on "I'm awake", or by
/// itself after 14 hours. Needs the phone on its charger. Started by the bedtime routine, and by
/// the app itself when it is open during a night the Watch isn't covering
/// (`AppModel.coverNightIfNeeded`, `PhoneFallback`): iOS starts the microphone only from the
/// foreground.
@MainActor
@Observable
final class NightstandMonitor {
    static let shared = NightstandMonitor()

    var running = false
    var startedAt: Date?
    var lastUpload: Date?
    var counts: [String: Int] = [:]
    var error: String?
    var sonarOn = false
    /// Settings: allow the sonar on nights without the Watch.
    static var sonarAllowed: Bool {
        get { UserDefaults.standard.object(forKey: "sonarAllowed") as? Bool ?? true }
        set { UserDefaults.standard.set(newValue, forKey: "sonarAllowed") }
    }

    /// When the sensors were last stopped ("I'm awake", 14 h): the app doesn't start them again
    /// by itself right after (`PhoneFallback.afterStopSeconds`).
    static var stoppedAt: Date? {
        get { UserDefaults.standard.object(forKey: "nightstand.stopped.at") as? Date }
        set { UserDefaults.standard.set(newValue, forKey: "nightstand.stopped.at") }
    }

    static let uploadEverySeconds = 60.0
    static let maxRunHours = 14.0

    private let engine = AVAudioEngine()
    private var analyzer: SNAudioStreamAnalyzer?
    private let observer = SoundObserver()
    private let meter = LevelMeter()
    private let analysisQueue = DispatchQueue(label: "sleepctl.nightstand.sound")
    /// Made when a night starts: at launch it held the main thread (glitch lane, 2026-12-31).
    @ObservationIgnored private lazy var motion = CMMotionManager()
    private let motionQueue = OperationQueue()
    private let tilt = TiltDetector()
    private let sink = EventSink()
    private var loop: Task<Void, Never>?
    private let sonar = Sonar()
    private var tone: AVAudioSourceNode?
    private var chunks: [[String: Any]] = []
    private var lastRoomSync = Date.distantPast

    /// Set while start() awaits permission: a second "Going to sleep" in that moment installed a
    /// second microphone tap on the same bus, an Objective-C exception (crash).
    private var starting = false

    func start() async {
        guard !running, !starting else { return }
        starting = true
        defer { starting = false }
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
            // No microphone right now (a call holds it, the simulator, a route change): a tap on
            // a 0 Hz / 0-channel format raises an Objective-C exception and the app crashed.
            guard format.sampleRate > 0, format.channelCount > 0 else {
                self.error = "The microphone isn't available right now; the nightstand sensors are off tonight."
                try? session.setActive(false, options: .notifyOthersOnDeactivation)
                return
            }
            let analyzer = SNAudioStreamAnalyzer(format: format)
            let request = try SNClassifySoundRequest(classifierIdentifier: .version1)
            observer.sink = sink
            try analyzer.add(request, withObserver: observer)
            self.analyzer = analyzer
            meter.sink = sink
            let meter = self.meter
            let queue = analysisQueue
            let sonar = self.sonar
            sonar.configure(sampleRate: format.sampleRate)
            input.installTap(onBus: 0, bufferSize: 8192, format: format) { buffer, when in
                meter.process(buffer)
                sonar.demodulate(buffer)
                queue.async { analyzer.analyze(buffer, atAudioFramePosition: when.sampleTime) }
            }
            attachTone()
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
            // the box's word on the sonar at once (on while the Watch isn't covering the night),
            // not a minute from now
            await self?.upload()
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: UInt64(Self.uploadEverySeconds * 1_000_000_000))
                guard let self else { return }
                await self.upload()
                // the bedroom's air overnight (HomeKit CO2 / temperature / humidity)
                if Date().timeIntervalSince(self.lastRoomSync) >= 600 {
                    self.lastRoomSync = Date()
                    _ = await RoomSensors.shared.sync()
                }
                if let s = self.startedAt, Date().timeIntervalSince(s) > Self.maxRunHours * 3600 {
                    await self.stop()
                    return
                }
            }
        }
    }

    func stop() async {
        Self.stoppedAt = Date()
        guard running else { return }
        loop?.cancel(); loop = nil
        sonarOn = false
        sonar.enabled = false
        motion.stopDeviceMotionUpdates()
        teardownAudio()
        running = false
        await upload()
    }

    private func teardownAudio() {
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        if let t = tone { engine.detach(t); tone = nil }
        analyzer?.removeAllRequests()
        analyzer = nil
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    /// The 19 kHz tone, silent until the sonar is switched on (its gain is the sonar's switch).
    private func attachTone() {
        let out = engine.outputNode.inputFormat(forBus: 0)
        let fs = out.sampleRate > 0 ? out.sampleRate : 48_000
        guard fs >= 2 * Sonar.toneHz + 2_000,
              let mono = AVAudioFormat(standardFormatWithSampleRate: fs, channels: 1) else { return }
        let gen = ToneGenerator(sampleRate: fs, frequency: Sonar.toneHz)
        let sonar = self.sonar
        let node = AVAudioSourceNode(format: mono) { _, _, frameCount, abl -> OSStatus in
            let buffers = UnsafeMutableAudioBufferListPointer(abl)
            gen.render(into: buffers, frames: Int(frameCount), on: sonar.enabled)
            return noErr
        }
        engine.attach(node)
        engine.connect(node, to: engine.mainMixerNode, format: mono)
        tone = node
    }

    private func upload() async {
        // one-second loudness and the sonar's echo, as signal chunks
        if let lv = meter.drainLevels() {
            chunks.append(["kind": "audio_level", "t0": lv.t0, "rate_hz": 1.0, "channels": 1,
                           "values": lv.values, "source": "iphone"])
        }
        if let iq = sonar.drain() {
            chunks.append(["kind": "sonar", "t0": iq.t0, "rate_hz": Sonar.outHz, "channels": 2,
                           "values": iq.values, "source": "iphone"])
        }
        if chunks.count > 240 { chunks.removeFirst(chunks.count - 240) }
        while !chunks.isEmpty {
            let n = min(20, chunks.count)
            do {
                try await APIClient.shared.sendSignals(Array(chunks.prefix(n)))
                chunks.removeFirst(n)
            } catch { break }
        }
        let events = sink.drain()
        do {
            let reply = try await APIClient.shared.sendNightstand(events)
            let want = (reply["sonar"] as? Bool ?? false) && Self.sonarAllowed && tone != nil
            if want != sonarOn {
                sonarOn = want
                sonar.enabled = want
            }
            guard !events.isEmpty else { return }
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

/// Room level (dBFS) per audio buffer: a running baseline, sudden spikes, a per-minute mean, and
/// a once-a-second level for the box's breathing-pause finder. Measured below 4 kHz (two
/// low-pass stages), so the sonar's 19 kHz tone never counts as room noise.
final class LevelMeter: @unchecked Sendable {
    weak var sink: EventSink?
    static let spikeOverBaselineDB = 15.0
    static let spikeFloorDBFS = -50.0
    private let lock = NSLock()
    private var baseline: Double?
    private var minuteSum = 0.0
    private var minuteN = 0
    private var minuteStart = Date()
    private var secSum = 0.0
    private var secN = 0
    private var secStart: Double?
    private var levelsT0: Double?
    private var levels: [Double] = []
    private var lp1 = Biquad(), lp2 = Biquad()
    private var lpRate = 0.0

    func process(_ buffer: AVAudioPCMBuffer) {
        guard let ch = buffer.floatChannelData?[0], buffer.frameLength > 0 else { return }
        let n = Int(buffer.frameLength)
        let fs = buffer.format.sampleRate
        lock.lock()
        if fs != lpRate {
            lp1 = Biquad.lowPass(cutoff: 4_000, sampleRate: fs)
            lp2 = Biquad.lowPass(cutoff: 4_000, sampleRate: fs)
            lpRate = fs
        }
        var sq = 0.0
        for i in 0..<n {
            let v = lp2.step(lp1.step(Double(ch[i])))
            sq += v * v
        }
        lock.unlock()
        let rms = (sq / Double(n)).squareRoot()
        let db = 20 * log10(max(rms, 1e-7))
        let now = Date().timeIntervalSince1970
        lock.lock()
        // once a second, for the breathing-pause finder; a gap restarts the run
        if let s = secStart, now - s >= 1.0 {
            if let t0 = levelsT0, abs(t0 + Double(levels.count) - s) > 3 {
                levels.removeAll(); levelsT0 = nil
            }
            if levelsT0 == nil { levelsT0 = s }
            levels.append((secSum / Double(max(secN, 1)) * 10).rounded() / 10)
            if levels.count > 7200 { levels.removeAll(); levelsT0 = nil }   // box away > 2 h
            secSum = 0; secN = 0; secStart = now
        } else if secStart == nil {
            secStart = now
        }
        secSum += db; secN += 1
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

    /// The once-a-second levels since the last call.
    func drainLevels() -> (t0: Double, values: [Double])? {
        lock.lock(); defer { lock.unlock() }
        guard let t0 = levelsT0, levels.count >= 10 else { return nil }
        let out = (t0, levels)
        levelsT0 = t0 + Double(levels.count)
        levels.removeAll(keepingCapacity: true)
        return out
    }
}

/// A second-order filter section (RBJ cookbook).
struct Biquad {
    var b0 = 1.0, b1 = 0.0, b2 = 0.0, a1 = 0.0, a2 = 0.0
    private var z1 = 0.0, z2 = 0.0

    static func lowPass(cutoff: Double, sampleRate: Double, q: Double = 0.7071) -> Biquad {
        let w = 2 * Double.pi * cutoff / sampleRate
        let alpha = sin(w) / (2 * q), c = cos(w), a0 = 1 + alpha
        var f = Biquad()
        f.b0 = (1 - c) / 2 / a0; f.b1 = (1 - c) / a0; f.b2 = (1 - c) / 2 / a0
        f.a1 = -2 * c / a0; f.a2 = (1 - alpha) / a0
        return f
    }

    mutating func step(_ x: Double) -> Double {
        let y = b0 * x + z1
        z1 = b1 * x - a1 * y + z2
        z2 = b2 * x - a2 * y
        return y
    }
}

/// The sonar's receiver: the microphone signal mixed down at 19 kHz (in-phase and quadrature)
/// and averaged to 10 values a second. Breathing moves the echo's phase by a fraction of the
/// 1.8 cm wavelength each breath; the box takes the pair's main direction of motion as the
/// breathing trace (sleepctl/signals/respiration.py).
final class Sonar: @unchecked Sendable {
    static let toneHz = 19_000.0
    static let outHz = 10.0
    private let lock = NSLock()
    private var _enabled = false
    var enabled: Bool {
        get { lock.lock(); defer { lock.unlock() }; return _enabled }
        set { lock.lock(); _enabled = newValue; if !newValue { reset() }; lock.unlock() }
    }
    private var fs = 48_000.0
    private var cosT: [Double] = [], sinT: [Double] = []
    private var idx = 0
    private var accI = 0.0, accQ = 0.0, accN = 0
    private var block = 4_800
    private var t0: Double?
    private var values: [Double] = []

    func configure(sampleRate: Double) {
        lock.lock(); defer { lock.unlock() }
        fs = sampleRate > 0 ? sampleRate : 48_000
        // one exact repeat of the tone against the sample clock: fs / gcd(fs, f) samples
        func gcd(_ a: Int, _ b: Int) -> Int { b == 0 ? a : gcd(b, a % b) }
        let fsI = Int(fs.rounded()), fI = Int(Self.toneHz)
        let period = max(1, min(fsI / max(gcd(fsI, fI), 1), 96_000))
        cosT = (0..<period).map { cos(2 * .pi * Self.toneHz * Double($0) / fs) }
        sinT = (0..<period).map { -sin(2 * .pi * Self.toneHz * Double($0) / fs) }
        block = max(1, Int(fs / Self.outHz))
        idx = 0
        reset()
    }

    private func reset() {
        accI = 0; accQ = 0; accN = 0; t0 = nil; values.removeAll()
    }

    func demodulate(_ buffer: AVAudioPCMBuffer) {
        guard let ch = buffer.floatChannelData?[0], buffer.frameLength > 0 else { return }
        lock.lock(); defer { lock.unlock() }
        let n = Int(buffer.frameLength)
        guard _enabled, !cosT.isEmpty else { idx = (idx + n) % max(cosT.count, 1); return }
        let period = cosT.count
        for i in 0..<n {
            let x = Double(ch[i])
            accI += x * cosT[idx]; accQ += x * sinT[idx]
            idx += 1; if idx == period { idx = 0 }
            accN += 1
            if accN == block {
                if t0 == nil { t0 = Date().timeIntervalSince1970 - Double(n - i) / fs }
                values.append((accI / Double(block) * 1e6).rounded() / 1e6)
                values.append((accQ / Double(block) * 1e6).rounded() / 1e6)
                accI = 0; accQ = 0; accN = 0
                if values.count > 2 * 25 * 600 { values.removeAll(); t0 = nil }
            }
        }
    }

    func drain() -> (t0: Double, values: [Double])? {
        lock.lock(); defer { lock.unlock() }
        guard let t = t0, values.count >= 2 * Int(Self.outHz) * 10 else { return nil }
        let out = (t, values)
        t0 = t + Double(values.count / 2) / Self.outHz
        values.removeAll(keepingCapacity: true)
        return out
    }
}

/// A steady sine for the sonar, rendered on the audio thread; silent when off.
final class ToneGenerator: @unchecked Sendable {
    private let step: Double
    private var phase = 0.0
    static let amplitude: Float = 0.25

    init(sampleRate: Double, frequency: Double) {
        step = 2 * .pi * frequency / sampleRate
    }

    func render(into buffers: UnsafeMutableAudioBufferListPointer, frames: Int, on: Bool) {
        for b in buffers {
            guard let p = b.mData?.assumingMemoryBound(to: Float.self) else { continue }
            for i in 0..<frames {
                p[i] = on ? Self.amplitude * Float(sin(phase + step * Double(i))) : 0
            }
        }
        phase = (phase + step * Double(frames)).truncatingRemainder(dividingBy: 2 * .pi)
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
