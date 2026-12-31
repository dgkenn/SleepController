import Foundation

// Models + endpoints for the coaching and insight screens. Every field optional, snake_case
// from the box (decoded with JSON.decoder).

/// GET /cbti/advice: the sleep-window coach (CBT-I titration from recent sleep efficiency).
public struct SleepWindowAdvice: Codable, Equatable, Sendable {
    public var direction: String?            // compress | expand | hold
    public var recommendedTibMin: Double?
    public var changeMin: Double?
    public var rationale: String?
    public var confidence: String?
    public var safetyNotes: [String]?
    public var baselineTibMin: Double?
    public var meanEfficiency: Double?
    public var meanTotalSleepMin: Double?
    public var eligibleNights: Int?
    public var tips: [String]?

    /// The box's confidence arrives as a word or a number; this is for display.
    enum CodingKeys: String, CodingKey {
        case direction, recommendedTibMin, changeMin, rationale, confidence, safetyNotes
        case baselineTibMin, meanEfficiency, meanTotalSleepMin, eligibleNights, tips
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        direction = try? c.decodeIfPresent(String.self, forKey: .direction)
        recommendedTibMin = try? c.decodeIfPresent(Double.self, forKey: .recommendedTibMin)
        changeMin = try? c.decodeIfPresent(Double.self, forKey: .changeMin)
        rationale = try? c.decodeIfPresent(String.self, forKey: .rationale)
        if let s = try? c.decodeIfPresent(String.self, forKey: .confidence) {
            confidence = s
        } else if let d = try? c.decodeIfPresent(Double.self, forKey: .confidence) {
            confidence = d <= 1 ? "\(Int((d * 100).rounded()))%" : "\(Int(d))"
        }
        safetyNotes = try? c.decodeIfPresent([String].self, forKey: .safetyNotes)
        baselineTibMin = try? c.decodeIfPresent(Double.self, forKey: .baselineTibMin)
        meanEfficiency = try? c.decodeIfPresent(Double.self, forKey: .meanEfficiency)
        meanTotalSleepMin = try? c.decodeIfPresent(Double.self, forKey: .meanTotalSleepMin)
        eligibleNights = try? c.decodeIfPresent(Int.self, forKey: .eligibleNights)
        tips = try? c.decodeIfPresent([String].self, forKey: .tips)
    }
}

/// One condition from GET /alerts/active (device offline, reservoir empty, ...). The box's
/// shape varies by condition, so only the readable parts are kept.
public struct BedAlert: Decodable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var title: String?
    public var message: String?
    public var severity: String?
    public var id: String { key ?? title ?? message ?? "alert" }

    enum CodingKeys: String, CodingKey { case key, condition, code, title, message, body, detail, severity, level }

    public init(from decoder: Decoder) throws {
        if let s = try? decoder.singleValueContainer().decode(String.self) {
            key = s; title = s; message = nil; severity = nil
            return
        }
        let c = try decoder.container(keyedBy: CodingKeys.self)
        func str(_ k: CodingKeys) -> String? { (try? c.decodeIfPresent(String.self, forKey: k)) ?? nil }
        key = str(.key) ?? str(.condition) ?? str(.code)
        title = str(.title)
        message = str(.message) ?? str(.body) ?? str(.detail)
        severity = str(.severity) ?? str(.level)
    }

    public var text: String {
        [title, message].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: ": ")
            .ifEmpty((key ?? "Bed alert").replacingOccurrences(of: "_", with: " ").capitalized)
    }
}

private extension String {
    func ifEmpty(_ other: String) -> String { isEmpty ? other : self }
}

private struct AlertsEnvelope: Decodable {
    var active: [BedAlert]?
}

/// GET /checkin/status: is this morning's "how rested?" still due.
public struct CheckinStatus: Codable, Equatable, Sendable {
    public var due: Bool?
    public var date: String?
    public var lastNight: NightBrief?
}

public extension APIClient {
    func nightSamples(date: String) async throws -> [NightSample] {
        try decode([NightSample].self, try await request("GET", "/nights/\(date)/samples"))
    }

    func sleepWindow() async throws -> SleepWindowAdvice {
        try decode(SleepWindowAdvice.self, try await request("GET", "/cbti/advice"))
    }

    func activeAlerts() async throws -> [BedAlert] {
        (try decode(AlertsEnvelope.self, try await request("GET", "/alerts/active"))).active ?? []
    }

    /// The full morning survey (POST /checkin). Everything but `rested` is optional; `factors`,
    /// when sent, is the whole chip set (an unticked chip is a "no").
    func checkin(rested: Double, grogginess: Double?, awakeningsFelt: Int?, onsetFeel: String?,
                 factors: [String: Bool]?) async throws {
        var body: [String: Any] = ["rested": max(0, min(10, rested))]
        if let g = grogginess { body["grogginess"] = max(0, min(10, g)) }
        if let a = awakeningsFelt { body["awakenings_felt"] = max(0, min(20, a)) }
        if let o = onsetFeel { body["onset_feel"] = o }
        if let f = factors { body["factors"] = f }
        try await request("POST", "/checkin", json: body)
    }

    /// "I'm awake right now" in the night, with why (noise / bathroom / mind / unexplained).
    /// The night goes on; the box counts the awakening and its cause.
    /// `source`: "watch" or "phone" (an older box ignores it).
    func nightAwake(reason: String, source: String = "watch") async throws {
        try await request("POST", "/night/awake", json: ["reason": reason, "source": source])
    }

    /// Did somebody else sleep in the bed that night? (`GET` / `POST /nights/{date}/shared`)
    func sharedNight(_ date: String) async throws -> SharedNight {
        try decode(SharedNight.self, try await request("GET", "/nights/\(date)/shared"))
    }

    func markSharedNight(_ date: String, _ shared: Bool) async throws -> SharedNight {
        try decode(SharedNight.self,
                   try await request("POST", "/nights/\(date)/shared", json: ["shared": shared]))
    }

    func checkinStatus() async throws -> CheckinStatus {
        try decode(CheckinStatus.self, try await request("GET", "/checkin/status"))
    }
}

/// A night with a second person in the bed: the sleep stager does not learn from it.
public struct SharedNight: Codable, Equatable, Sendable {
    public let shared: Bool
    /// "you" (the switch) or "side" (the other side's own profile was on).
    public let why: String?

    public init(shared: Bool, why: String?) {
        self.shared = shared
        self.why = why
    }

    public var note: String {
        if !shared { return "Turn on if two people slept in it. The app then won't learn your sleep from that night." }
        if why == "side" { return "The other side was on that night, so the app isn't learning your sleep from it." }
        return "The app isn't learning your sleep from that night."
    }
}
