import Foundation

// The hub's contract (docs/HUB.md): the daily brief, its one action, verdicts, tracked actions
// and routines. Every field is optional so an older or newer box still decodes; the app is
// decoded with `.convertFromSnakeCase` (Models.swift `JSON.decoder`).

/// "confirmed" / "likely" / "unknown": how sure the box is about a cause.
public struct HubCause: Decodable, Equatable, Sendable {
    public var text: String?
    public var factor: String?
    public var status: String?
    public var n: Int?

    public init(text: String? = nil, factor: String? = nil, status: String? = nil, n: Int? = nil) {
        self.text = text
        self.factor = factor
        self.status = status
        self.n = n
    }

    /// The chip beside a cause.
    public var chip: String { HubWords.confidence(status) }
}

/// The one thing to do (brief) or the weekly review's proposal. `params` is opaque to the app
/// except `target` (an "open" action's screen).
public struct HubAction: Decodable, Equatable, Sendable, Identifiable {
    public var id: String
    public var type: String?
    public var label: String?
    public var detail: String?
    public var target: String?

    private enum Keys: String, CodingKey { case id, type, label, detail, params }
    private enum ParamKeys: String, CodingKey { case target }

    public init(id: String, type: String? = nil, label: String? = nil, detail: String? = nil,
                target: String? = nil) {
        self.id = id
        self.type = type
        self.label = label
        self.detail = detail
        self.target = target
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Keys.self)
        id = try c.decode(String.self, forKey: .id)
        type = try? c.decodeIfPresent(String.self, forKey: .type)
        label = try? c.decodeIfPresent(String.self, forKey: .label)
        detail = try? c.decodeIfPresent(String.self, forKey: .detail)
        var found: String? = nil
        if let p = try? c.nestedContainer(keyedBy: ParamKeys.self, forKey: .params) {
            found = try? p.decodeIfPresent(String.self, forKey: .target)
        }
        target = found
    }

    /// The action as the Bed tab's router reads it (`InsightRouter.route`).
    public var insightAction: InsightAction {
        InsightAction(type: type ?? "", label: label ?? "", target: target)
    }
}

public struct HubVerdict: Codable, Equatable, Sendable, Identifiable {
    public var id: String
    public var label: String?
    public var result: String?
    public var text: String?
    public var nights: Int?
}

public struct HubTracked: Codable, Equatable, Sendable, Identifiable {
    public var id: String
    public var label: String?
    public var type: String?
    public var accepted: String?
    public var checkOn: String?
    public var status: String?
    public var verdict: HubVerdict?
}

public struct HubTrackedReply: Codable, Equatable, Sendable {
    public var tracked: [HubTracked]?
}

public struct HubAcceptReply: Codable, Equatable, Sendable {
    public var ok: Bool?
    public var tracked: HubTracked?
}

public struct HubFreshness: Codable, Equatable, Sendable {
    public var dataAsOf: String?
    public var healthAsOf: String?
    public var stale: Bool?
    public var note: String?
}

public struct HubNight: Codable, Equatable, Sendable {
    public var date: String?
    public var score: Double?
    public var usual: Double?
    public var sleepMin: Double?
    public var coverage: Double?
}

/// A routine the brief counted ("Coffee at 08:00 (your routine)").
public struct HubCounted: Codable, Equatable, Sendable {
    public var kind: String?
    public var text: String?
    public var source: String?
}

/// GET /brief.
public struct HubBrief: Decodable, Equatable, Sendable {
    public var generated: String?
    public var phase: String?
    public var headline: String?
    public var night: HubNight?
    public var cause: HubCause?
    public var today: [HubCause]?
    public var tonight: String?
    public var action: HubAction?
    public var counted: [HubCounted]?
    public var verdicts: [HubVerdict]?
    public var freshness: HubFreshness?
}

/// A declared habit that counts by itself (docs/HUB.md part 1). `days`: 0 = Monday.
public struct Routine: Codable, Equatable, Sendable, Identifiable {
    public var id: String
    public var kind: String
    public var label: String
    public var amount: Double
    public var time: String
    public var days: [Int]
    public var on: Bool

    public init(id: String, kind: String, label: String, amount: Double, time: String,
                days: [Int], on: Bool) {
        self.id = id
        self.kind = kind
        self.label = label
        self.amount = amount
        self.time = time
        self.days = days
        self.on = on
    }
}

public struct RoutinesReply: Codable, Equatable, Sendable {
    public var routines: [Routine]?
    public var kinds: [String]?
}

/// The weekly review's new parts (GET /review/weekly).
public struct HubLearned: Codable, Equatable, Sendable {
    public var text: String?
    public var factor: String?
    public var status: String?
}

public struct HubUnknown: Codable, Equatable, Sendable {
    public var factor: String?
    public var label: String?
    public var needs: String?
}

/// The words the hub screens use (pure, tested).
public enum HubWords {
    public static func confidence(_ status: String?) -> String {
        switch status ?? "" {
        case "confirmed": return "Confirmed"
        case "likely": return "Likely"
        default: return "Too early to tell"
        }
    }

    /// "Updated 3 min ago" from the box's local ISO time ("2026-12-18T06:58:00").
    public static func updated(asOf: String?, now: Date = Date(),
                               calendar: Calendar = .current) -> String? {
        guard let s = asOf, let t = parse(s, calendar: calendar) else { return nil }
        let secs: Double = now.timeIntervalSince(t)
        let mins: Int = Int(max(0, secs) / 60)
        if mins < 1 { return "Updated just now" }
        if mins < 60 { return "Updated \(mins) min ago" }
        let hours: Int = mins / 60
        if hours < 24 { return "Updated \(hours) h ago" }
        return "Updated \(hours / 24) d ago"
    }

    static func parse(_ s: String, calendar: Calendar) -> Date? {
        // with the box's UTC offset (2026-12-18 on): right in any time zone the phone is in
        let iso = ISO8601DateFormatter()
        iso.formatOptions = [.withInternetDateTime]
        if let d = iso.date(from: s) { return d }
        iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = iso.date(from: s) { return d }
        let f = DateFormatter()
        f.calendar = calendar
        f.timeZone = calendar.timeZone
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        if s.count >= 19, let d = f.date(from: String(s.prefix(19))) { return d }
        f.dateFormat = "yyyy-MM-dd'T'HH:mm"
        if s.count >= 16, let d = f.date(from: String(s.prefix(16))) { return d }
        return nil
    }

    /// "Night 78 · usual 71".
    public static func score(_ n: HubNight?) -> String? {
        guard let s = n?.score else { return nil }
        var line = "Night score \(Int(s.rounded()))"
        if let u = n?.usual { line += " · usual \(Int(u.rounded()))" }
        return line
    }

    public static func result(_ r: String?) -> String {
        switch r ?? "" {
        case "helped": return "Helped"
        case "worse": return "Made it worse"
        case "no_change": return "No change"
        default: return "Too early"
        }
    }
}

/// Why the app can't reach the box, in words (pure, tested). The request ordering is
/// `APIClient.order`; this only describes what was tried.
public enum UnreachableReason {
    public static let awayNoRemote = "You're away from home and the app has no remote address yet. Open it once on home Wi-Fi, or add the address in Settings → Change addresses."
    public static let homeSilent = "The bed's computer isn't answering on your home network."
    public static let remoteSilent = "The bed's computer isn't answering at its remote address (is it on?)."

    /// `atHome`: the geofence (nil = unknown). `remoteBlank`: no remote address saved.
    /// `triedLocal` / `triedRemote`: which addresses the failed request used.
    public static func text(atHome: Bool?, remoteBlank: Bool, triedLocal: Bool,
                            triedRemote: Bool) -> String {
        if atHome == false && remoteBlank { return awayNoRemote }
        if triedRemote && !triedLocal { return remoteSilent }
        if triedLocal { return homeSilent }
        return remoteSilent
    }
}
