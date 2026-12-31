import Foundation

/// The simulated bed computer the UI tests run against (ios/scripts/fake_box.py, CI only):
/// the real API and daemon with a simulated Pod. The tests ask it what the app sent.
final class FakeBox {
    static let shared = FakeBox()

    /// Where the app and the tests find it (the CI script starts it before the tests).
    let base: String = {
        let v = ProcessInfo.processInfo.environment["SLEEPCTL_UITEST_BOX"] ?? ""
        return v.isEmpty ? "http://localhost:8000" : v
    }()

    struct Request {
        let i: Int
        let method: String
        let path: String
        let status: Int
        let body: Any?

        var line: String { "\(method) \(path) → \(status)" }
        /// With what was sent (a wrong body is the difference between "sent" and "did its job").
        var detail: String {
            guard method != "GET", let b = body, !(b is NSNull),
                  let d = try? JSONSerialization.data(withJSONObject: b, options: [.sortedKeys, .fragmentsAllowed]),
                  let t = String(data: d.prefix(120), encoding: .utf8) else { return line }
            return "\(method) \(path) \(t) → \(status)"
        }
    }

    // MARK: plumbing

    /// The test's own look at the box's records is asked again when a busy runner lets it time
    /// out: "no request arrived" was the lookup's failure, not the app's (Watch lane, 2026-12-31).
    @discardableResult
    func send(_ method: String, _ path: String, _ body: Any? = nil, timeout: TimeInterval = 10) -> Any? {
        // a scenario that was not set left the alarm ringing into the next test
        let again: Bool = method == "GET" || path == "/__test__/scenario"
        let tries: Int = again && path.hasPrefix("/__test__/") && timeout >= 10 ? 4 : 1
        for _ in 0..<tries {
            if let v = sendOnce(method, path, body, timeout: timeout) { return v }
        }
        return nil
    }

    private func sendOnce(_ method: String, _ path: String, _ body: Any?, timeout: TimeInterval) -> Any? {
        guard let url = URL(string: base + path) else { return nil }
        var req = URLRequest(url: url, timeoutInterval: timeout)
        req.httpMethod = method
        if let body {
            req.httpBody = try? JSONSerialization.data(withJSONObject: body)
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let box = ResultBox()
        let sem = DispatchSemaphore(value: 0)
        URLSession.shared.dataTask(with: req) { data, _, _ in
            if let data { box.value = try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed]) }
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + timeout + 2)
        return box.value
    }

    private final class ResultBox: @unchecked Sendable { var value: Any? }

    /// The simulated box answers. A slow runner can take a while to have it up for the first
    /// test (2026-12-16: the first glitch test was skipped as "not running"): up to 60 s, once.
    var reachable: Bool {
        if FakeBox.seenUp { return send("GET", "/__test__/health", timeout: 3) != nil }
        let end = Date().addingTimeInterval(60)
        repeat {
            if send("GET", "/__test__/health", timeout: 3) != nil {
                FakeBox.seenUp = true
                return true
            }
            Thread.sleep(forTimeInterval: 2)
        } while Date() < end
        return false
    }
    private static var seenUp = false

    // MARK: what arrived

    /// How many requests the app has made so far (a mark to look after).
    var requestMark: Int {
        ((send("GET", "/__test__/requests?since=1000000000") as? [String: Any])?["next"] as? Int) ?? 0
    }

    func requests(since: Int) -> [Request] {
        let items = ((send("GET", "/__test__/requests?since=\(since)") as? [String: Any])?["items"]
            as? [[String: Any]]) ?? []
        return items.map {
            Request(i: $0["i"] as? Int ?? 0, method: $0["method"] as? String ?? "",
                    path: $0["path"] as? String ?? "", status: $0["status"] as? Int ?? 0,
                    body: $0["body"])
        }
    }

    /// The last command id so far (a mark).
    var commandMark: Int {
        ((send("GET", "/__test__/commands?since=1000000000") as? [String: Any])?["last"] as? Int) ?? 0
    }

    func commands(since: Int) -> [[String: Any]] {
        ((send("GET", "/__test__/commands?since=\(since)") as? [String: Any])?["items"]
            as? [[String: Any]]) ?? []
    }

    func status() -> [String: Any] {
        (send("GET", "/status") as? [String: Any]) ?? [:]
    }

    /// GET /bed/sides: what the box stored for the two sides (ios/scripts/fake_box.py has the real
    /// API on a simulated Pod with ONE side: the other side's state stays needs_person/waiting,
    /// but its settings -- split, temperature, times -- are stored and read back).
    func sides() -> [String: Any] {
        (send("GET", "/bed/sides") as? [String: Any]) ?? [:]
    }

    /// Waits for /bed/sides to satisfy `check`.
    @discardableResult
    func waitSides(timeout: TimeInterval = 20, _ check: ([String: Any]) -> Bool) -> Bool {
        let end = Date().addingTimeInterval(timeout)
        while Date() < end {
            if check(sides()) { return true }
            Thread.sleep(forTimeInterval: 0.5)
        }
        return false
    }

    // MARK: setting the scene

    /// "idle" | "night" | "ringing" | "checkin_due" | "alert" | "clear" | "manual" | "away" |
    /// "prep_on" | "prep_reached" | "prep_old"
    func scenario(_ name: String) {
        send("POST", "/__test__/scenario", ["name": name])
    }

    /// Waits until every queued command has been applied (the daemon applies within ~1 s).
    @discardableResult
    func settle(timeout: TimeInterval = 20) -> Bool {
        let end = Date().addingTimeInterval(timeout)
        while Date() < end {
            let pending = commands(since: 0).filter { ($0["status"] as? String) == "pending" }
            if pending.isEmpty { return true }
            Thread.sleep(forTimeInterval: 0.5)
        }
        return false
    }

    /// Waits for /status to satisfy `check`.
    @discardableResult
    func waitStatus(timeout: TimeInterval = 90, _ check: ([String: Any]) -> Bool) -> Bool {
        let end = Date().addingTimeInterval(timeout)
        while Date() < end {
            if check(status()) { return true }
            Thread.sleep(forTimeInterval: 1)
        }
        return false
    }

    func report(_ rows: [[String: Any]]) {
        guard !rows.isEmpty else { return }
        send("POST", "/__test__/report", rows)
    }
}
