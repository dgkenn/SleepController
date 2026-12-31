import AVFoundation
import SwiftUI

/// A 60-second pulse check with the iPhone camera (docs/BIOSIGNALS.md): a fingertip over the
/// back camera with the light on, and the frame's redness rises and falls with each heartbeat
/// (the same optical principle as the Watch, whose own raw trace Apple does not share). The
/// trace goes to the box (`camera_ppg` chunk), which finds the beats and compares this
/// morning's beat-to-beat variability with your usual. Optional: the Watch's overnight data and
/// the automatic stand test already cover most mornings.
struct PulseCheckView: View {
    @State private var cam = PulseCamera()
    @State private var result: String?
    @State private var error: String?

    var body: some View {
        let _ = PerfProbe.render("PulseCheckView")
        Form {
            Section {
                Text("Cover the back camera and its light with a fingertip, lightly, and keep still for a minute. Lying or sitting, before coffee.")
                    .font(.footnote)
                if cam.running {
                    ProgressView(value: cam.progress)
                    Text(cam.signalOK ? "Pulse found, keep still…" : "Looking for your pulse…")
                        .font(.footnote).foregroundStyle(.secondary)
                    Button("Cancel", role: .cancel) { cam.stop() }
                } else {
                    Button("Start") { start() }
                }
            }
            if let r = result { Section { Text(r) } }
            if let e = error { Section { ErrorBanner(text: e) } }
        }
        .navigationTitle("Pulse check")
        .countsOpen("pulsecheck")
        .onDisappear { cam.stop() }
    }

    private func start() {
        result = nil
        error = nil
        Task {
            do {
                guard let trace = try await cam.record(seconds: 60) else { return }
                let reply = try await APIClient.shared.sendSignals([[
                    "kind": "camera_ppg", "t0": trace.t0, "rate_hz": trace.rate, "channels": 1,
                    "values": trace.values, "source": "iphone",
                ]])
                let r = (reply["results"] as? [[String: Any]])?.first ?? [:]
                if let check = r["check"] as? [String: Any],
                   let hr = (check["hr_bpm"] as? NSNumber)?.doubleValue {
                    var line = "Heart rate \(Int(hr.rounded()))"
                    if let rm = (check["rmssd_ms"] as? NSNumber)?.doubleValue {
                        line += ", variability (RMSSD) \(Int(rm.rounded())) ms"
                    }
                    result = line + ". Saved for this morning's readiness."
                } else {
                    result = "Couldn't find a clean pulse. Try again with a lighter touch and a still hand."
                }
            } catch {
                self.error = error.localizedDescription
            }
        }
    }
}

/// The camera with its torch on; each frame's mean red level over the middle of the image.
@MainActor
@Observable
final class PulseCamera: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    var running = false
    var progress = 0.0
    var signalOK = false

    private let session = AVCaptureSession()
    private let queue = DispatchQueue(label: "sleepctl.pulse")
    private let frames = FrameLog()
    private var device: AVCaptureDevice?

    struct Trace { let t0: Double; let rate: Double; let values: [Double] }

    func record(seconds: Double) async throws -> Trace? {
        guard await AVCaptureDevice.requestAccess(for: .video) else {
            throw NSError(domain: "SleepCtl", code: 1, userInfo: [NSLocalizedDescriptionKey:
                "Camera access is off: Settings > SleepCtl > Camera."])
        }
        guard let dev = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back),
              let input = try? AVCaptureDeviceInput(device: dev) else {
            throw NSError(domain: "SleepCtl", code: 2, userInfo: [NSLocalizedDescriptionKey:
                "No back camera."])
        }
        session.beginConfiguration()
        session.sessionPreset = .low
        session.inputs.forEach { session.removeInput($0) }
        session.outputs.forEach { session.removeOutput($0) }
        if session.canAddInput(input) { session.addInput(input) }
        let out = AVCaptureVideoDataOutput()
        out.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
        out.alwaysDiscardsLateVideoFrames = true
        out.setSampleBufferDelegate(self, queue: queue)
        if session.canAddOutput(out) { session.addOutput(out) }
        session.commitConfiguration()
        try dev.lockForConfiguration()
        // an unsupported frame duration throws an Objective-C exception (a crash): only ask
        // for 30 fps when the active format offers it
        if dev.activeFormat.videoSupportedFrameRateRanges.contains(where: {
            $0.minFrameRate <= 30 && 30 <= $0.maxFrameRate }) {
            dev.activeVideoMinFrameDuration = CMTime(value: 1, timescale: 30)
            dev.activeVideoMaxFrameDuration = CMTime(value: 1, timescale: 30)
        }
        dev.unlockForConfiguration()
        device = dev
        frames.reset()
        running = true
        progress = 0
        let s = session
        queue.async { s.startRunning() }
        try? await Task.sleep(nanoseconds: 500_000_000)
        setTorch(true)
        let start = Date()
        while running, Date().timeIntervalSince(start) < seconds {
            try? await Task.sleep(nanoseconds: 250_000_000)
            progress = Date().timeIntervalSince(start) / seconds
            signalOK = frames.looksLikeFinger()
        }
        let finished = running
        stop()
        guard finished else { return nil }
        let log = frames.drain()
        guard log.count > 300, let first = log.first, let last = log.last, last.0 > first.0 else {
            return nil
        }
        let rate = Double(log.count - 1) / (last.0 - first.0)
        let boot = Date().timeIntervalSince1970 - ProcessInfo.processInfo.systemUptime
        return Trace(t0: boot + first.0, rate: rate,
                     values: log.map { ($0.1 * 1000).rounded() / 1000 })
    }

    func stop() {
        guard running else { return }
        running = false
        setTorch(false)
        let s = session
        queue.async { s.stopRunning() }
    }

    private func setTorch(_ on: Bool) {
        guard let d = device, d.hasTorch, (try? d.lockForConfiguration()) != nil else { return }
        if on { try? d.setTorchModeOn(level: 0.5) } else { d.torchMode = .off }
        d.unlockForConfiguration()
    }

    nonisolated func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer,
                                   from connection: AVCaptureConnection) {
        guard let px = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        let t = CMSampleBufferGetPresentationTimeStamp(sampleBuffer).seconds
        CVPixelBufferLockBaseAddress(px, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(px, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddress(px) else { return }
        let w = CVPixelBufferGetWidth(px), h = CVPixelBufferGetHeight(px)
        let row = CVPixelBufferGetBytesPerRow(px)
        let p = base.assumingMemoryBound(to: UInt8.self)
        var red = 0.0, green = 0.0, n = 0.0
        // the middle half of the image, every 4th pixel
        for y in stride(from: h / 4, to: 3 * h / 4, by: 4) {
            for x in stride(from: w / 4, to: 3 * w / 4, by: 4) {
                let o = y * row + x * 4                     // BGRA
                red += Double(p[o + 2]); green += Double(p[o + 1]); n += 1
            }
        }
        guard n > 0 else { return }
        frames.add(t, red / n, green / n)
    }
}

/// Frame times (CoreMedia host clock, seconds since boot) and mean red, from the camera queue.
final class FrameLog: @unchecked Sendable {
    private let lock = NSLock()
    private var log: [(Double, Double)] = []
    private var lastGreen = 0.0

    func reset() { lock.lock(); log.removeAll(); lock.unlock() }

    func add(_ t: Double, _ red: Double, _ green: Double) {
        lock.lock(); log.append((t, red)); lastGreen = green; lock.unlock()
    }

    /// A lit fingertip fills the frame with red and little green.
    func looksLikeFinger() -> Bool {
        lock.lock(); defer { lock.unlock() }
        guard let r = log.last?.1 else { return false }
        return r > 120 && lastGreen < r * 0.6
    }

    func drain() -> [(Double, Double)] {
        lock.lock(); defer { lock.unlock() }
        let out = log
        log.removeAll()
        return out
    }
}
