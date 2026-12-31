import Foundation

// "Preheat" / "Pre-cool" before you get in: POST /bed/prep, POST /bed/prep/stop, and GET /status
// `bed_prep`. The words and the decisions (pure, tested).

/// GET /status `bed_prep`. Read field by field and never throwing: an unexpected shape must not
/// cost the whole status.
public struct BedPrepInfo: Codable, Equatable, Sendable {
    public var available: Bool?
    public var active: Bool?
    public var dial: Int?
    public var targetF: Double?
    public var until: String?          // ISO time with offset
    public var reached: Bool?
    public var state: String?          // sending | on | not_following

    enum CodingKeys: String, CodingKey {
        case available, active, dial, targetF, until, reached, state
    }

    public init(available: Bool? = nil, active: Bool? = nil, dial: Int? = nil,
                targetF: Double? = nil, until: String? = nil, reached: Bool? = nil,
                state: String? = nil) {
        self.available = available
        self.active = active
        self.dial = dial
        self.targetF = targetF
        self.until = until
        self.reached = reached
        self.state = state
    }

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        available = try? c.decodeIfPresent(Bool.self, forKey: .available)
        active = try? c.decodeIfPresent(Bool.self, forKey: .active)
        dial = try? c.decodeIfPresent(Int.self, forKey: .dial)
        targetF = try? c.decodeIfPresent(Double.self, forKey: .targetF)
        until = try? c.decodeIfPresent(String.self, forKey: .until)
        reached = try? c.decodeIfPresent(Bool.self, forKey: .reached)
        state = try? c.decodeIfPresent(String.self, forKey: .state)
    }
}

public enum BedPrep {
    public static let warm = 3
    public static let cool = -3
    public static let failed = "Couldn't set the bed. Try again."
    public static let footnote = "The bed holds it for 90 minutes; if you get in, it stays until that time is up, then Auto takes over. A temperature change of your own replaces it."

    /// At home, no night running, and a box that has it.
    public static func shows(info: BedPrepInfo?, sessionRunning: Bool, away: Bool) -> Bool {
        info?.available == true && !sessionRunning && !away
    }

    public static func title(_ dial: Int) -> String {
        dial > 0 ? "Preheat +\(dial)" : "Pre-cool −\(-dial)"
    }

    static func signed(_ dial: Int) -> String {
        dial > 0 ? "+\(dial)" : "−\(-dial)"
    }

    /// The dial it is preparing, nil when none is on.
    public static func activeDial(_ info: BedPrepInfo?) -> Int? {
        info?.active == true ? info?.dial : nil
    }

    /// Python's isoformat, with or without a fraction of a second.
    public static func date(_ text: String) -> Date? {
        var t: String = text
        if let dot = t.firstIndex(of: ".") {
            var end = t.index(after: dot)
            while end < t.endIndex, t[end].isNumber { end = t.index(after: end) }
            t.removeSubrange(dot..<end)
        }
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f.date(from: t)
    }

    /// "Preheating to +3 · until 7:40 PM"; nil when nothing is on.
    public static func line(_ info: BedPrepInfo?, clock: (Date) -> String) -> String? {
        guard let dial = activeDial(info) else { return nil }
        let level: String = signed(dial)
        var text: String = dial > 0 ? "Preheating to \(level)" : "Pre-cooling to \(level)"
        if info?.reached == true {
            text = "Ready at \(level)"
        } else if info?.state == "not_following" {
            text = "The bed isn't following \(level) yet"
        }
        if let u = info?.until, let end = date(u) { text += " · until \(clock(end))" }
        return text
    }

    /// Does the box show what was asked? `dial` nil: stopped.
    public static func confirmed(_ info: BedPrepInfo?, dial: Int?) -> Bool {
        guard let info else { return false }
        guard let want = dial else { return info.active != true }
        return info.active == true && info.dial == want
    }
}

public struct BedPrepNotConfirmed: LocalizedError {
    public var errorDescription: String? { BedPrep.failed }
}

public extension APIClient {
    /// Start (dial +3 / -3) or stop (nil), then wait until the box's status shows it: success
    /// means the box confirms it, not only that the request left.
    func setBedPrep(_ dial: Int?, tries: Int = 8, everyS: Double = 1.0) async throws -> BedStatus {
        let data: Data
        if let d = dial {
            data = try await request("POST", "/bed/prep", json: ["dial": d])
        } else {
            data = try await request("POST", "/bed/prep/stop")
        }
        let reply = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        if (reply?["ok"] as? Bool) == false { throw BedPrepNotConfirmed() }
        for attempt in 0..<tries {
            if attempt > 0 { try await Task.sleep(nanoseconds: UInt64(everyS * 1_000_000_000)) }
            guard let s = try? await status() else { continue }
            if BedPrep.confirmed(s.bedPrep, dial: dial) { return s }
        }
        throw BedPrepNotConfirmed()
    }
}
