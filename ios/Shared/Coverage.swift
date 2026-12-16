import Foundation

// Settings > "Your data": the box's view of which data arrived in the last 7 days
// (`GET /coverage`, dashboard/api/app/coverage.py) joined with what this phone has switched on.
// The views are in App/Views/YourDataView.swift. Pure parts tested: Tests/CoverageTests.swift.

public struct CoverageFeed: Codable, Equatable, Sendable, Identifiable {
    public var key: String?
    /// watch | health | logs | checkin | microphone | homekit | home | bed
    public var source: String?
    public var label: String?
    public var unlocks: String?
    public var hasData: Bool?
    public var last: String?
    public var id: String { key ?? label ?? "feed" }
}

public struct CoverageFeeds: Codable, Equatable, Sendable {
    public var fed: Int?
    public var total: Int?
    public var items: [CoverageFeed]?
}

public struct CoverageWaiting: Codable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var name: String?
    public var reason: String?
    public var id: String { key ?? name ?? "marker" }
}

public struct CoverageBiomarkers: Codable, Equatable, Sendable {
    public var total: Int?
    public var withData: Int?
    public var waiting: [CoverageWaiting]?
}

public struct CoverageReport: Codable, Equatable, Sendable {
    public var windowDays: Int?
    public var pct: Double?
    public var feeds: CoverageFeeds?
    public var biomarkers: CoverageBiomarkers?

    public func items(from source: String) -> [CoverageFeed] {
        (feeds?.items ?? []).filter { $0.source == source }
    }
}

/// How one data source stands on this phone.
public enum SourceState: String, Sendable {
    case on             // switched on / allowed
    case off            // not yet: the button asks now
    case blocked        // refused earlier: only iOS Settings can change it
    case unavailable    // this phone or this build can't (no Watch paired, no HomeKit)
}

/// One row of "Your data".
public struct DataSource: Equatable, Sendable, Identifiable {
    public let id: String
    public let title: String
    public let symbol: String
    /// What switching it on gives you, in one line.
    public let unlocks: String
    public var state: SourceState
    /// Counts toward "Finish setup (n left)".
    public let essential: Bool
    /// The box's `source` whose feeds belong to this row (nil: none).
    public let feedSource: String?

    public init(id: String, title: String, symbol: String, unlocks: String, state: SourceState,
                essential: Bool, feedSource: String?) {
        self.id = id
        self.title = title
        self.symbol = symbol
        self.unlocks = unlocks
        self.state = state
        self.essential = essential
        self.feedSource = feedSource
    }
}

public enum CoverageMath {
    /// The essential sources still to switch on.
    public static func left(_ sources: [DataSource]) -> Int {
        var n = 0
        for s in sources where s.essential && (s.state == .off || s.state == .blocked) { n += 1 }
        return n
    }

    /// "Finish setup (2 left)" / "Setup complete".
    public static func setupTitle(left: Int) -> String {
        left > 0 ? "Finish setup (\(left) left)" : "Setup complete"
    }

    /// The meter, 0...1 (nil until the box has answered).
    public static func meter(_ report: CoverageReport?) -> Double? {
        guard let p = report?.pct else { return nil }
        return max(0, min(1, p / 100))
    }

    /// The sentence over the meter.
    public static func headline(_ report: CoverageReport?) -> String {
        guard let r = report, let p = r.pct else {
            return "Checking what your bed's computer has received…"
        }
        let pct = Int(p.rounded())
        if pct >= 90 { return "Your bed is learning from almost everything it can: \(pct)%." }
        if pct >= 60 { return "Your bed is learning from \(pct)% of what it can use." }
        return "Your bed is learning from \(pct)% of what it can use. The rows below add more."
    }

    /// The numbers under it: "14 of 20 kinds of data arrived this week · 9 of 15 biomarkers have a value".
    public static func counts(_ report: CoverageReport?) -> String? {
        guard let r = report else { return nil }
        var parts: [String] = []
        if let f = r.feeds, let fed = f.fed, let total = f.total, total > 0 {
            parts.append("\(fed) of \(total) kinds of data arrived this week")
        }
        if let b = r.biomarkers, let have = b.withData, let total = b.total, total > 0 {
            parts.append("\(have) of \(total) biomarkers have a value")
        }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    /// Under a row: what the box has from this source ("2 of 3 arriving · missing: Wrist temperature").
    public static func arriving(_ source: DataSource, report: CoverageReport?) -> String? {
        guard let key = source.feedSource, let r = report else { return nil }
        let feeds = r.items(from: key)
        if feeds.isEmpty { return nil }
        let missing = feeds.filter { $0.hasData != true }
        let have = feeds.count - missing.count
        if missing.isEmpty {
            return feeds.count == 1 ? "Arriving" : "All \(feeds.count) arriving"
        }
        let names = missing.compactMap { $0.label }.prefix(3).joined(separator: ", ")
        if have == 0 { return "Nothing in the last 7 days" }
        return "\(have) of \(feeds.count) arriving · missing: \(names)"
    }

    /// The word shown at the row's right edge.
    public static func stateWord(_ state: SourceState) -> String {
        switch state {
        case .on: return "On"
        case .off: return "Off"
        case .blocked: return "Blocked"
        case .unavailable: return "Not available"
        }
    }
}

public extension APIClient {
    func coverage() async throws -> CoverageReport {
        try decode(CoverageReport.self, try await request("GET", "/coverage"))
    }
}
