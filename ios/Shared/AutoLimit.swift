import Foundation

// "Never warmer than": the warmest water Autopilot may set by itself (PUT /settings
// `auto_max_f`, 0 = off; GET /status `auto_limit`). Your own changes are never held to it.
// Pure and tested (AutoLimitTests). An older box sends no `auto_limit`: the setting is hidden.

public struct AutoLimit: Codable, Equatable, Sendable {
    public var maxF: Double?
    public var on: Bool?
    /// Auto wanted warmer just now and was held at the limit.
    public var limiting: Bool?
    /// The higher limit toward morning (03:30 to noon, a night running). nil: an older box.
    public var morningMaxF: Double?
    /// The one of the two that applies now.
    public var inForceF: Double?

    enum CodingKeys: String, CodingKey { case maxF, on, limiting, morningMaxF, inForceF }

    public init(maxF: Double? = nil, on: Bool? = nil, limiting: Bool? = nil,
                morningMaxF: Double? = nil, inForceF: Double? = nil) {
        self.maxF = maxF
        self.on = on
        self.limiting = limiting
        self.morningMaxF = morningMaxF
        self.inForceF = inForceF
    }

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        maxF = try? c.decodeIfPresent(Double.self, forKey: .maxF)
        on = try? c.decodeIfPresent(Bool.self, forKey: .on)
        limiting = try? c.decodeIfPresent(Bool.self, forKey: .limiting)
        morningMaxF = try? c.decodeIfPresent(Double.self, forKey: .morningMaxF)
        inForceF = try? c.decodeIfPresent(Double.self, forKey: .inForceF)
    }

    /// The limit in force, as the setting's own value: whole °F, 0 when off.
    public var setting: Double {
        guard on != false, let f = maxF, f.isFinite, f > 0 else { return 0 }
        return f
    }

    /// The box shows `wanted` (0 = off).
    public func shows(_ wanted: Double) -> Bool { abs(setting - wanted) < 0.5 }

    /// The morning's limit as the setting's own value; 0 when unknown.
    public var morningSetting: Double {
        guard let f = morningMaxF, f.isFinite, f > 0 else { return 0 }
        return f
    }

    public func showsMorning(_ wanted: Double) -> Bool { abs(morningSetting - wanted) < 0.5 }

    /// What Auto is held to right now.
    public var current: Double {
        guard setting > 0, let f = inForceF, f.isFinite, f > 0 else { return setting }
        return f
    }
}

/// GET /status `off_pending`: a switch-off the bed has not confirmed.
public struct OffPending: Codable, Equatable, Sendable {
    public var since: String?

    enum CodingKeys: String, CodingKey { case since }

    public init(since: String?) { self.since = since }

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        since = try? c.decodeIfPresent(String.self, forKey: .since)
    }
}

public enum AutoLimitText {
    public static let title = "Never warmer than"
    public static let help = "Auto won't go above this. Your own changes still can."
    public static let morningTitle = "Toward morning"
    public static let morningHelp = "From 3:30 AM Auto may go up to the second one."
    public static let lowF = 65.0
    public static let highF = 95.0
    public static let defaultF = 78.0

    /// A whole °F the box accepts (65-95).
    public static func clamp(_ f: Double) -> Double {
        guard f.isFinite else { return defaultF }
        return max(lowF, min(highF, f.rounded()))
    }

    /// "78°F · dial −0.9"
    public static func value(_ f: Double) -> String {
        "\(BedReadout.deg(f)) · dial \(Dial.format(Dial.dial(fahrenheit: f)))"
    }

    /// The Bed tab's line while Auto is being held at the limit; nil otherwise.
    public static func limitingLine(_ l: AutoLimit?) -> String? {
        guard let l, l.limiting == true, l.setting > 0 else { return nil }
        return "Auto is at your \(BedReadout.deg(l.current)) limit"
    }
}

public extension APIClient {
    /// The warmest water Auto may set, °F; 0 switches the limit off.
    func setAutoMax(_ f: Double) async throws {
        let v: Double = f > 0 ? AutoLimitText.clamp(f) : 0
        try await request("PUT", "/settings", json: ["values": ["auto_max_f": v]])
    }

    /// The warmest water Auto may set toward morning, °F.
    func setAutoMorningMax(_ f: Double) async throws {
        let v: Double = AutoLimitText.clamp(f)
        try await request("PUT", "/settings", json: ["values": ["auto_morning_max_f": v]])
    }
}
