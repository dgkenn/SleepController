import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking   // Linux only (the API contract check)
#endif

public enum APIError: LocalizedError {
    case notLoggedIn
    case unauthorized
    case unreachable(String)
    case http(Int, String)
    case decoding(String)

    public var errorDescription: String? {
        switch self {
        case .notLoggedIn: return "Not signed in."
        case .unauthorized: return "Your sign-in expired. Sign in again."
        case .unreachable(let why):
            // a whole sentence (UnreachableReason) is shown as it is
            if why.hasSuffix(".") || why.hasSuffix(")." ) { return why }
            return "Can't reach the bed's computer (\(why))."
        case .http(let code, let body): return APIError.httpText(code, body)
        case .decoding(let why): return "Unexpected reply (\(why))."
        }
    }
}

extension APIError {
    /// The box's own reason, not its raw JSON: `{"detail": "an experiment is already running"}`
    /// showed as-is under the brief's buttons (2026-12-18). Pydantic's list form gives its
    /// first message.
    public static func httpText(_ code: Int, _ body: String) -> String {
        var reason: String? = nil
        if let data = body.data(using: .utf8),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            if let d = obj["detail"] as? String {
                reason = d
            } else if let list = obj["detail"] as? [[String: Any]], let m = list.first?["msg"] as? String {
                reason = m
            }
        }
        if code == 404, reason == "no such action" {
            return "That suggestion has changed. Pull down to refresh."
        }
        if let r = reason, !r.isEmpty {
            let first: String = r.prefix(1).uppercased()
            let rest: String = String(r.dropFirst())
            return "The bed's computer said no: \(first)\(rest)."
        }
        let short: String = String(body.prefix(160))
        return "The bed's computer said \(code): \(short)"
    }
}

/// The box closes a connection nobody used for a while; a press sent down it at that moment is
/// lost ("The network connection was lost") and iOS repeats only reads by itself. Snooze failed
/// that way with the box up and well (iPhone lane, 2026-12-31). Such a press is sent once more,
/// at once -- only one that does the same when it arrives twice: a drink or a meal is not.
public enum SendAgain {
    static let safePosts: [String] = [
        "/tonight/temp", "/tonight/temp/nudge", "/tonight/mode", "/tonight/wake", "/tonight/snooze",
        "/tonight/alarm-off", "/tonight/wake-up", "/tonight/session/end",
        "/control/power-on", "/control/power-off", "/wake/light", "/bed/prep", "/bed/prep/stop",
        "/presence",
    ]

    public static func allowed(method: String, path: String, error: Error) -> Bool {
        let e = error as NSError
        guard e.domain == NSURLErrorDomain, e.code == NSURLErrorNetworkConnectionLost else { return false }
        switch method {
        case "GET", "PUT": return true
        case "DELETE": return path == "/tonight/wake"     // not "/meal/last": it takes back one each time
        case "POST": return safePosts.contains(path)
        default: return false
        }
    }
}

/// The box's REST API (dashboard/api/app/main.py). Which address it tries first follows home /
/// away (`order`). Auth: the dashboard login's bearer token.
public final class APIClient: @unchecked Sendable {
    public static let shared = APIClient()
    public let store: Store
    private let session: URLSession

    public init(store: Store = .shared) {
        self.store = store
        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 8
        cfg.timeoutIntervalForResource = 20
        #if !os(Linux)
        cfg.waitsForConnectivity = false
        #endif
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        session = URLSession(configuration: cfg)
    }

    private func orderedBases() -> [URL] {
        APIClient.order(local: APIClient.url(store.localURL), remote: APIClient.url(store.remoteURL),
                        atHome: store.atHome, lastGood: store.lastGoodURL)
    }

    static func url(_ s: String) -> URL? {
        let t = s.trimmingCharacters(in: CharacterSet(charactersIn: " /"))
        return t.isEmpty ? nil : URL(string: t)
    }

    /// The addresses to try, in order. Away from home (the "This is home" geofence says so) the
    /// home-network address cannot answer, and each read waited out its whole timeout on it
    /// before trying the remote one (20 s on the Data tab, 2026-12-17): it is left out when
    /// there is a remote address. At home the home network goes first. Not known: the one that
    /// answered last first.
    public static func order(local: URL?, remote: URL?, atHome: Bool?, lastGood: String?) -> [URL] {
        if atHome == false, let remote { return [remote] }
        var bases: [URL] = [local, remote].compactMap { $0 }
        if atHome == true { return bases }
        if let last = lastGood, let i = bases.firstIndex(where: { $0.absoluteString == last }) {
            bases.insert(bases.remove(at: i), at: 0)
        }
        return bases
    }

    private var learning = false
    private var learnedAt: Date?

    /// Asks the box for its remote address and keeps it when the app has none (typed by hand
    /// before; left blank, the app could not reach the box once you left the house). Called
    /// after a read over the home network answered; at most once an hour.
    private func learnRemoteIfMissing(via base: URL) {
        guard store.remoteURL.trimmingCharacters(in: .whitespaces).isEmpty,
              base.absoluteString == APIClient.url(store.localURL)?.absoluteString,
              !learning, learnedAt.map({ Date().timeIntervalSince($0) > 3600 }) ?? true else { return }
        learning = true
        learnedAt = Date()
        Task {
            defer { self.learning = false }
            guard let data = try? await self.request("GET", "/remote-address"),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let url = obj["remote_url"] as? String,
                  url.hasPrefix("https://"), self.store.remoteURL.isEmpty else { return }
            self.store.remoteURL = url
        }
    }

    /// One request against each address in turn until one answers (any HTTP reply counts).
    @discardableResult
    public func request(_ method: String, _ path: String, json: [String: Any]? = nil,
                        auth: Bool = true) async throws -> Data {
        // The box needs no login by default (SLEEPCTL_NO_LOGIN), so a missing token is fine: it is
        // sent only when there is one. A 401 means the box has the login switched on.
        let token = store.token
        let bases = orderedBases()
        if bases.isEmpty { throw APIError.unreachable("no address set") }
        var lastError = "no answer"
        var triedLocal = false
        var triedRemote = false
        let localBase: String? = APIClient.url(store.localURL)?.absoluteString
        let remoteBase: String? = APIClient.url(store.remoteURL)?.absoluteString
        for base in bases {
            guard let url = URL(string: base.absoluteString + path) else { continue }
            if base.absoluteString == localBase { triedLocal = true }
            if base.absoluteString == remoteBase { triedRemote = true }
            var req = URLRequest(url: url)
            req.httpMethod = method
            if let wait = APIClient.patience(method: method, path: path) { req.timeoutInterval = wait }
            req.setValue("application/json", forHTTPHeaderField: "Accept")
            if let token, auth { req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
            if let json {
                req.setValue("application/json", forHTTPHeaderField: "Content-Type")
                // NaN or infinity anywhere (a silent microphone's level, a sensor glitch) makes
                // JSONSerialization raise an Objective-C exception that `try?` cannot catch: the
                // app crashed. Such numbers go as null.
                req.httpBody = try? JSONSerialization.data(withJSONObject: JSONSafe.clean(json))
            }
            do {
                let (data, resp) = try await answer(req, method: method, path: path)
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                store.lastGoodURL = base.absoluteString
                if code == 401 { throw APIError.unauthorized }
                guard (200..<300).contains(code) else {
                    let body = String(data: data.prefix(300), encoding: .utf8) ?? ""
                    throw APIError.http(code, body)
                }
                if path != "/remote-address" { learnRemoteIfMissing(via: base) }
                return data
            } catch let e as APIError {
                throw e
            } catch {
                lastError = (error as NSError).localizedDescription
                continue
            }
        }
        if lastError == "no answer" && !triedLocal && !triedRemote { throw APIError.unreachable(lastError) }
        let why: String = UnreachableReason.text(
            atHome: store.atHome,
            remoteBlank: store.remoteURL.trimmingCharacters(in: .whitespaces).isEmpty,
            triedLocal: triedLocal, triedRemote: triedRemote)
        throw APIError.unreachable(why)
    }

    /// The answer, asked for a second time when the connection was already closed.
    private func answer(_ req: URLRequest, method: String, path: String) async throws -> (Data, URLResponse) {
        do {
            return try await session.data(for: req)
        } catch {
            guard SendAgain.allowed(method: method, path: path, error: error) else { throw error }
            return try await session.data(for: req)
        }
    }

    /// How long a read may take before the app gives up on it, when that is longer than the
    /// usual 8 s. The Data tab's reads are computed over weeks of nights and the box answers
    /// them one at a time: on a busy or freshly started box the last of a dozen can take more
    /// than 8 s, and a spinner is better than "unavailable" (2026-12-17).
    public static func patience(method: String, path: String) -> TimeInterval? {
        guard method == "GET" else { return nil }
        let slow: [String] = ["/datacenter/", "/biomarkers", "/reports/", "/review/", "/fitness/",
                              "/outcomes/", "/bed/report", "/insights/feed", "/insights/alcohol", "/insights/mood",
                              "/nights", "/scorecard"]
        for prefix in slow where path.hasPrefix(prefix) {
            return 20
        }
        return nil
    }

    public func decode<T: Decodable>(_ type: T.Type, _ data: Data) throws -> T {
        do { return try JSON.decoder.decode(type, from: data) } catch {
            throw APIError.decoding(String(describing: error).prefix(120).description)
        }
    }

    // MARK: endpoints

    public func login(username: String, password: String) async throws {
        let data = try await request("POST", "/auth/login",
                                     json: ["username": username, "password": password,
                                            "remember": true], auth: false)
        let r = try decode(LoginResponse.self, data)
        store.token = r.token
        store.username = username
    }

    public func status() async throws -> BedStatus {
        let s = try decode(BedStatus.self, try await request("GET", "/status"))
        store.lastStatus = s
        return s
    }

    /// A +/- change of `deltaF` °F. `fromLevel`: the level the dial showed when the taps began
    /// (where the bed is heading); the box counts the change from there, so the bed ends where
    /// the dial says (without it the box used its own last target, which can differ).
    public func nudge(deltaF: Double, fromLevel: Double? = nil) async throws {
        var body: [String: Any] = ["delta_f": (deltaF * 100).rounded() / 100]
        if let l = fromLevel, l.isFinite {
            body["from_f"] = (Dial.fahrenheit(level: max(-100, min(100, l))) * 100).rounded() / 100
        }
        try await request("POST", "/tonight/temp/nudge", json: body)
    }

    public func setTemp(_ f: Double) async throws {
        // The dial's top steps map past 110 °F (+9.3 and up: 111 °F), which the box refuses (422):
        // Manual "Apply" at +10 failed. The Pod's range is 55-110 °F either way.
        let clamped = min(Dial.maxF, max(Dial.minF, f.isFinite ? f : 81))
        try await request("POST", "/tonight/temp", json: ["target_f": (clamped * 10).rounded() / 10])
    }

    /// One Eight Sleep dial step (+1 / -1) from where the bed is heading.
    public func dialStep(_ steps: Int, fromLevel level: Double) async throws {
        let delta = Dial.stepDeltaF(fromLevel: level, steps: steps)
        guard abs(delta) > 0.01 else { return }
        try await nudge(deltaF: max(-60, min(60, delta)), fromLevel: level)
    }

    public func setMode(_ mode: String) async throws {
        try await request("POST", "/tonight/mode", json: ["mode": mode])
    }

    public func setWake(time: String, windowMin: Int?, vibrationPower: Int?) async throws {
        var body: [String: Any] = ["wake_time": time]
        if let w = windowMin { body["window_min"] = w }
        if let p = vibrationPower { body["vibration_power"] = p }
        try await request("POST", "/tonight/wake", json: body)
    }

    public func clearWake() async throws { try await request("DELETE", "/tonight/wake") }
    public func induce() async throws { try await request("POST", "/tonight/induce") }
    public func endSession() async throws { try await request("POST", "/tonight/session/end") }
    public func wakeUp() async throws { try await request("POST", "/tonight/wake-up") }
    /// While it rings: stop the bed, the lights and the phone and keep sleeping (the night goes on).
    public func alarmOff() async throws { try await request("POST", "/tonight/alarm-off") }
    /// Wake lights and the light-therapy lamp off now, and kept off for the rest of this wake-up.
    public func lightsOff() async throws { try await request("POST", "/wake/light", json: ["on": false]) }

    public func snooze(minutes: Int? = nil) async throws {
        var body: [String: Any] = [:]
        if let m = minutes { body["minutes"] = max(1, min(30, m)) }
        try await request("POST", "/tonight/snooze", json: body)
    }

    public func power(_ on: Bool) async throws {
        try await request("POST", on ? "/control/power-on" : "/control/power-off")
    }

    /// Health samples in the Shortcuts format (`app/apple_health.py: ingest_shortcut`).
    @discardableResult
    /// `backfill`: part of the one-time history backfill (the box batches its follow-up work).
    public func ingestHealth(kind: String, starts: [String], ends: [String]?, values: [String],
                             source: String, backfill: Bool = false) async throws -> IngestResult {
        var body: [String: Any] = ["kind": kind, "start": starts, "value": values,
                                   "source": Array(repeating: source, count: starts.count)]
        if let ends { body["end"] = ends }
        if backfill { body["backfill"] = true }
        return try decode(IngestResult.self, try await request("POST", "/apple/shortcut", json: body))
    }

    /// One live heart-rate reading, the Health Data Server protocol (`PUT /hds`).
    public func sendHeartRate(_ bpm: Double) async throws {
        try await request("PUT", "/hds", json: ["data": "heartRate:\(Int(bpm.rounded()))"])
    }

    /// The Watch's overnight stream (`POST /watch/ingest`): one entry per ~2 s window,
    /// `["hr": bpm?, "acc": Actigraphy.Counts.json]`. docs/NIGHT_SENSORS.md.
    /// The reply's `capture` says how often to take wrist heartbeat windows.
    @discardableResult
    public func sendWatchBatch(_ samples: [[String: Any]], batteryPct: Double?,
                               note: String? = nil) async throws -> [String: Any] {
        var body: [String: Any] = ["samples": samples]
        if let n = note { body["note"] = String(n.prefix(200)) }
        if let b = batteryPct, b >= 0 { body["battery_pct"] = (b * 100).rounded() / 100 }
        let data = try await request("POST", "/watch/ingest", json: body)
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    }

    /// Biosignal chunks (`POST /signals/ingest`, sleepctl/learning/biosignals.py):
    /// `{"kind", "t0": unix s, "rate_hz", "channels", "values": interleaved, "source", "meta"?}`.
    /// docs/BIOSIGNALS.md.
    @discardableResult
    public func sendSignals(_ chunks: [[String: Any]]) async throws -> [String: Any] {
        let data = try await request("POST", "/signals/ingest", json: ["chunks": chunks])
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    }

    /// "I ate" (`POST /meal`): the last meal's time is one of the night's factors.
    public func meal(kind: String = "meal") async throws {
        try await request("POST", "/meal", json: ["kind": kind])
    }

    /// The nightstand phone's events (`POST /nightstand/ingest`): labels, never audio.
    /// The reply's `sonar` says whether the phone should run its sonar (no Watch tonight).
    @discardableResult
    public func sendNightstand(_ events: [[String: Any]]) async throws -> [String: Any] {
        let data = try await request("POST", "/nightstand/ingest", json: ["events": events])
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    }

    /// This phone's Apple push token (`POST /push/apns/register`), so the box's alerts arrive
    /// as notifications. `env` is "production" (TestFlight/App Store) or "development".
    public func registerPush(token: String, env: String) async throws {
        try await request("POST", "/push/apns/register", json: ["token": token, "env": env])
    }

    /// The night Live Activity's push token (`POST /push/apns/live-activity`): the box keeps
    /// the lock screen / Dynamic Island / StandBy current overnight.
    public func registerLiveActivity(token: String, env: String) async throws {
        try await request("POST", "/push/apns/live-activity", json: ["token": token, "env": env])
    }

    /// The morning check-in (`POST /checkin`), rested on the box's 0-10 scale.
    public func checkin(rested: Double) async throws {
        try await request("POST", "/checkin", json: ["rested": max(0, min(10, rested))])
    }
}


// MARK: the hub (docs/HUB.md)

public extension APIClient {
    /// The daily brief (GET /brief).
    func brief() async throws -> HubBrief {
        try decode(HubBrief.self, try await request("GET", "/brief"))
    }

    /// Accepts the brief's action or the weekly proposal (POST /brief/actions/{id}/accept).
    @discardableResult
    func acceptAction(id: String) async throws -> HubAcceptReply {
        let data = try await request("POST", "/brief/actions/\(APIClient.pathPart(id))/accept", json: [:])
        return try decode(HubAcceptReply.self, data)
    }

    /// "Not now": the action is not offered again for `days` (POST .../decline).
    func declineAction(id: String, days: Int = 14) async throws {
        try await request("POST", "/brief/actions/\(APIClient.pathPart(id))/decline",
                          json: ["days": days])
    }

    /// What was accepted, and how it turned out (GET /brief/actions).
    func trackedActions() async throws -> [HubTracked] {
        try decode(HubTrackedReply.self, try await request("GET", "/brief/actions")).tracked ?? []
    }

    func routines() async throws -> RoutinesReply {
        try decode(RoutinesReply.self, try await request("GET", "/routines"))
    }

    /// Saves the whole list (PUT /routines); the reply is the saved list.
    @discardableResult
    func putRoutines(_ list: [Routine]) async throws -> RoutinesReply {
        let rows: [[String: Any]] = list.map { (r: Routine) -> [String: Any] in
            ["id": r.id, "kind": r.kind, "label": r.label, "amount": r.amount,
             "time": r.time, "days": r.days, "on": r.on]
        }
        let data = try await request("PUT", "/routines", json: ["routines": rows])
        return try decode(RoutinesReply.self, data)
    }

    static func pathPart(_ s: String) -> String {
        s.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed)?
            .replacingOccurrences(of: "/", with: "%2F") ?? s
    }
}


/// Makes any `[String: Any]` safe for JSONSerialization, which raises an uncatchable exception
/// on NaN, infinity or a non-JSON type: those become null (numbers) or text (anything else).
public enum JSONSafe {
    public static func clean(_ v: Any) -> Any {
        let m = Mirror(reflecting: v)
        if m.displayStyle == .optional {
            guard let inner = m.children.first?.value else { return NSNull() }
            return clean(inner)
        }
        switch v {
        case let d as [String: Any]: return d.mapValues { clean($0) }
        case let a as [Any]: return a.map { clean($0) }
        case let s as String: return s
        case let b as Bool: return b
        case let i as Int: return i
        case let x as Double: return x.isFinite ? x : NSNull()
        case let x as Float: return x.isFinite ? Double(x) : NSNull()
        case let n as NSNumber: return n.doubleValue.isFinite ? n : NSNull()
        case is NSNull: return v
        case let d as Date: return ISO8601DateFormatter().string(from: d)
        default: return String(describing: v)
        }
    }
}
