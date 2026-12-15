import Foundation
#if DEBUG
import Darwin
#endif

/// Debug builds under the UI tests only (a simulated box in the launch environment): how busy
/// the main thread is and which views re-render how often, posted to the simulated box every
/// 5 s (`/__test__/perf`) so the glitch check can say WHY the app is slow, not just that it is.
/// A TestFlight / App Store build compiles none of it.
enum PerfProbe {
    #if DEBUG
    private static let lock = NSLock()
    private static var renders: [String: Int] = [:]
    private static var pings = 0, stalls = 0, maxMs = 0.0, busyMs = 0.0
    private static var started = false
    /// 5-s windows: [unix time, checks, stalls > 100 ms, longest ms, total ms]
    private static var windows: [[Double]] = []
    private static var winStart = (pings: 0, stalls: 0, busy: 0.0), winMax = 0.0

    // While the main thread is stuck: where it is (a signal makes it record its own stack).
    private static var mainThread: pthread_t?
    private static let frames = UnsafeMutablePointer<UnsafeMutableRawPointer?>.allocate(capacity: 64)
    private static var frameCount: Int32 = -1
    /// [stuck for (s), frame, frame, ...] -- newest last
    private static var stacks: [[String]] = []
    private static var stuckIn: [String: Int] = [:]

    static func start() {
        guard let base = Store.testBox, !started, Thread.isMainThread else { return }
        started = true
        mainThread = pthread_self()
        _ = backtrace(frames, 64)                // loads the unwinder before any signal needs it
        frameCount = -1
        signal(SIGUSR2) { _ in PerfProbe.frameCount = backtrace(PerfProbe.frames, 64) }
        // a background thread asks the main thread to answer every 50 ms and times the answer
        Thread.detachNewThread {
            while true {
                let sent = Date()
                let done = DispatchSemaphore(value: 0)
                DispatchQueue.main.async { done.signal() }
                var stuck = 0.0
                while done.wait(timeout: .now() + 0.7) == .timedOut {
                    stuck += 0.7
                    sampleMain(stuck)
                }
                let ms = Date().timeIntervalSince(sent) * 1000
                lock.lock()
                pings += 1
                busyMs += ms
                if ms > 100 { stalls += 1 }
                maxMs = max(maxMs, ms)
                winMax = max(winMax, ms)
                lock.unlock()
                Thread.sleep(forTimeInterval: 0.05)
            }
        }
        Thread.detachNewThread {
            while true {
                Thread.sleep(forTimeInterval: 5)
                post(base)
            }
        }
    }

    /// Call as `let _ = PerfProbe.render("Name")` at the top of a view's body.
    @discardableResult
    static func render(_ name: String) -> Int {
        guard started else { return 0 }
        lock.lock(); defer { lock.unlock() }
        renders[name, default: 0] += 1
        return 0
    }

    /// The main thread's stack right now, as "image: symbol" lines (system frames kept, so a
    /// wait in a framework shows which framework call the app made).
    private static func sampleMain(_ stuck: Double) {
        guard let t = mainThread else { return }
        frameCount = -1
        pthread_kill(t, SIGUSR2)
        var n: Int32 = -1
        for _ in 0..<40 {                          // up to 200 ms for the handler to run
            n = frameCount
            if n >= 0 { break }
            usleep(5_000)
        }
        guard n > 0 else { return }
        var lines: [String] = [String(format: "%.1f", stuck)]
        var firstApp: String?
        let app = Bundle.main.executableURL?.lastPathComponent ?? ""
        for i in 0..<Int(n) {
            guard let a = frames[i] else { continue }
            var info = Dl_info()
            guard dladdr(a, &info) != 0 else { lines.append("?"); continue }
            let image = info.dli_fname.map { URL(fileURLWithPath: String(cString: $0)).lastPathComponent } ?? "?"
            let sym = info.dli_sname.map { demangle(String(cString: $0)) } ?? "?"
            if sym.contains("_sigtramp") || sym.contains("PerfProbe") { continue }
            let line = "\(image): \(sym.prefix(160))"
            if firstApp == nil, image == app || image.hasSuffix(".debug.dylib") { firstApp = line }
            lines.append(line)
            if lines.count > 28 { break }
        }
        lock.lock()
        stacks.append(lines)
        if stacks.count > 12 { stacks.removeFirst(stacks.count - 12) }
        stuckIn[firstApp ?? (lines.count > 1 ? lines[1] : "?"), default: 0] += 1
        lock.unlock()
    }

    private typealias Demangler = @convention(c) (UnsafePointer<CChar>?, Int, UnsafeMutablePointer<CChar>?,
                                                  UnsafeMutablePointer<Int>?, UInt32) -> UnsafeMutablePointer<CChar>?
    private static let demangler: Demangler? = {
        guard let f = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "swift_demangle") else { return nil }
        return unsafeBitCast(f, to: Demangler.self)
    }()

    private static func demangle(_ s: String) -> String {
        guard s.hasPrefix("$s") || s.hasPrefix("_$s"), let d = demangler,
              let out = d(s, s.utf8.count, nil, nil, 0) else { return s }
        defer { free(out) }
        return String(cString: out)
    }

    private static func post(_ base: String) {
        lock.lock()
        windows.append([Date().timeIntervalSince1970, Double(pings - winStart.pings),
                        Double(stalls - winStart.stalls), winMax, busyMs - winStart.busy])
        if windows.count > 60 { windows.removeFirst(windows.count - 60) }
        winStart = (pings, stalls, busyMs)
        winMax = 0
        let body: [String: Any] = ["renders": renders, "pings": pings, "stalls_over_100ms": stalls,
                                   "max_stall_ms": Int(maxMs), "main_busy_ms": Int(busyMs),
                                   "windows": windows, "stacks": stacks, "stuck_in": stuckIn]
        lock.unlock()
        guard let url = URL(string: base + "/__test__/perf"),
              let data = try? JSONSerialization.data(withJSONObject: body) else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = data
        URLSession.shared.dataTask(with: req).resume()
    }
    #else
    static func start() {}
    @discardableResult static func render(_ name: String) -> Int { 0 }
    #endif
}
