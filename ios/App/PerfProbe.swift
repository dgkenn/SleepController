import Foundation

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

    static func start() {
        guard let base = Store.testBox, !started else { return }
        started = true
        // a background thread asks the main thread to answer every 50 ms and times the answer
        Thread.detachNewThread {
            while true {
                let sent = Date()
                let done = DispatchSemaphore(value: 0)
                DispatchQueue.main.async { done.signal() }
                done.wait()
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

    private static func post(_ base: String) {
        lock.lock()
        windows.append([Date().timeIntervalSince1970, Double(pings - winStart.pings),
                        Double(stalls - winStart.stalls), winMax, busyMs - winStart.busy])
        if windows.count > 60 { windows.removeFirst(windows.count - 60) }
        winStart = (pings, stalls, busyMs)
        winMax = 0
        let body: [String: Any] = ["renders": renders, "pings": pings, "stalls_over_100ms": stalls,
                                   "max_stall_ms": Int(maxMs), "main_busy_ms": Int(busyMs),
                                   "windows": windows]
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
