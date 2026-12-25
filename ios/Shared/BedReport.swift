import Foundation

// Did the bed reach and hold the temperatures it was asked for? GET /bed/report. Also the
// measured surface in GET /status (`bed_surface`) and the night's "I was awake" mark. Pure and
// tested (BedReportTests). Every field is optional and decoded on its own; an older box
// answers 404 and the app hides the row.

/// `bed_surface` in GET /status: the temperature measured under you (°F). It arrives 35-70 min
/// late, so it is never mixed up with the water number.
public struct BedSurface: Codable, Equatable, Sendable {
    public var f: Double?
    public var at: String?
    public var ageMin: Double?

    enum CodingKeys: String, CodingKey { case f, at, ageMin }

    public init(f: Double? = nil, at: String? = nil, ageMin: Double? = nil) {
        self.f = f
        self.at = at
        self.ageMin = ageMin
    }

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        f = try? c.decodeIfPresent(Double.self, forKey: .f)
        at = try? c.decodeIfPresent(String.self, forKey: .at)
        ageMin = try? c.decodeIfPresent(Double.self, forKey: .ageMin)
    }
}

public enum SurfaceLine {
    /// Older than this the reading says nothing about now (the box's own limit).
    public static let maxAgeMin = 180.0

    public static let info = "The temperature under the number is the bed's own water. "
        + "The surface is measured under you, but that reading arrives 35 to 70 minutes late, "
        + "so it shows how the bed felt a while ago."

    /// "surface 85°F, 50 min ago"; nil when there is no reading worth showing. The age is
    /// counted from `at` (a status kept from the last launch must not read as fresh).
    public static func text(_ s: BedSurface?, now: Date) -> String? {
        guard let s, let f = s.f, f.isFinite else { return nil }
        var age: Double? = s.ageMin
        if let d = Hypnogram.date(s.at) { age = now.timeIntervalSince(d) / 60 }
        guard let a = age, a.isFinite, a <= maxAgeMin else { return nil }
        let minutes: Int = max(0, Int(a.rounded()))
        return "surface \(Int(f.rounded()))°F, \(DayContext.span(minutes)) ago"
    }
}

public struct BedReportSummary: Codable, Equatable, Sendable {
    public var asked: Int?
    public var reached: Int?
    public var missed: Int?
    public var text: String?

    enum CodingKeys: String, CodingKey { case asked, reached, missed, text }

    public init() {}

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        asked = try? c.decodeIfPresent(Int.self, forKey: .asked)
        reached = try? c.decodeIfPresent(Int.self, forKey: .reached)
        missed = try? c.decodeIfPresent(Int.self, forKey: .missed)
        text = try? c.decodeIfPresent(String.self, forKey: .text)
    }
}

/// One temperature that was asked for during the night.
public struct BedReportAsk: Codable, Equatable, Sendable {
    public var at: String?
    /// you | auto
    public var by: String?
    public var targetF: Double?
    public var reachedAt: String?
    public var reachMin: Double?
    public var heldMin: Double?
    public var maxDriftF: Double?
    /// time_up | you | auto | bed | session_end
    public var endedBy: String?
    /// ok | slow | missed | replaced | running
    public var status: String?

    enum CodingKeys: String, CodingKey {
        case at, by, targetF, reachedAt, reachMin, heldMin, maxDriftF, endedBy, status
    }

    public init() {}

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        at = try? c.decodeIfPresent(String.self, forKey: .at)
        by = try? c.decodeIfPresent(String.self, forKey: .by)
        targetF = try? c.decodeIfPresent(Double.self, forKey: .targetF)
        reachedAt = try? c.decodeIfPresent(String.self, forKey: .reachedAt)
        reachMin = try? c.decodeIfPresent(Double.self, forKey: .reachMin)
        heldMin = try? c.decodeIfPresent(Double.self, forKey: .heldMin)
        maxDriftF = try? c.decodeIfPresent(Double.self, forKey: .maxDriftF)
        endedBy = try? c.decodeIfPresent(String.self, forKey: .endedBy)
        status = try? c.decodeIfPresent(String.self, forKey: .status)
    }
}

public struct BedReportAlert: Codable, Equatable, Sendable {
    public var at: String?
    public var text: String?

    enum CodingKeys: String, CodingKey { case at, text }

    public init() {}

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        at = try? c.decodeIfPresent(String.self, forKey: .at)
        text = try? c.decodeIfPresent(String.self, forKey: .text)
    }
}

public struct BedReport: Codable, Equatable, Sendable {
    public var available: Bool?
    public var night: String?
    public var summary: BedReportSummary?
    public var asks: [BedReportAsk]?
    public var alerts: [BedReportAlert]?

    enum CodingKeys: String, CodingKey { case available, night, summary, asks, alerts }

    public init() {}

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        available = try? c.decodeIfPresent(Bool.self, forKey: .available)
        night = try? c.decodeIfPresent(String.self, forKey: .night)
        summary = try? c.decodeIfPresent(BedReportSummary.self, forKey: .summary)
        asks = try? c.decodeIfPresent([BedReportAsk].self, forKey: .asks)
        alerts = try? c.decodeIfPresent([BedReportAlert].self, forKey: .alerts)
    }

    /// The asks that say something, oldest first.
    public var shownAsks: [BedReportAsk] {
        let all: [BedReportAsk] = (asks ?? []).filter { (a: BedReportAsk) -> Bool in
            a.at != nil || a.targetF != nil
        }
        return all.sorted { (x: BedReportAsk, y: BedReportAsk) -> Bool in
            let dx: Date = Hypnogram.date(x.at) ?? .distantPast
            let dy: Date = Hypnogram.date(y.at) ?? .distantPast
            return dx < dy
        }
    }

    public var shownAlerts: [String] {
        (alerts ?? []).compactMap { (a: BedReportAlert) -> String? in
            guard let t = a.text, !t.isEmpty else { return nil }
            return t
        }
    }

    public var isEmpty: Bool { available == false || (shownAsks.isEmpty && shownAlerts.isEmpty) }
}

public enum BedReportMark: String, Sendable {
    case ok, slow, missed, replaced, running

    public var label: String {
        switch self {
        case .ok: return "Reached"
        case .slow: return "Slow"
        case .missed: return "Missed"
        case .replaced: return "Replaced"
        case .running: return "Running"
        }
    }

    public var icon: String {
        switch self {
        case .ok: return "checkmark.circle.fill"
        case .slow: return "clock.badge.exclamationmark"
        case .missed: return "xmark.octagon.fill"
        case .replaced: return "arrow.triangle.2.circlepath"
        case .running: return "hourglass"
        }
    }
}

public enum BedReportText {
    public static let empty = "No bed report yet. After a night in bed, this shows each temperature "
        + "that was asked for and whether the bed got there."

    /// The one line: the box's own words, else counted here.
    public static func line(_ r: BedReport) -> String {
        if r.isEmpty { return "Nothing to report yet" }
        if let t = r.summary?.text, !t.isEmpty { return t }
        let asked: Int = r.summary?.asked ?? r.shownAsks.count
        guard asked > 0 else { return "No temperatures were asked for" }
        let reached: Int = r.summary?.reached ?? 0
        return "Bed: \(reached) of \(asked) temperature\(asked == 1 ? "" : "s") reached"
    }

    /// The row's value: only what needs a look.
    public static func flag(_ r: BedReport) -> String {
        let n: Int = r.shownAlerts.count
        if n == 0 { return "" }
        return n == 1 ? "1 alert" : "\(n) alerts"
    }

    public static func who(_ a: BedReportAsk) -> String {
        switch a.by {
        case "you": return "You"
        case "auto": return "Auto"
        default: return ""
        }
    }

    /// "86°F · dial +2.1"
    public static func target(_ a: BedReportAsk) -> String {
        guard let f = a.targetF, f.isFinite else { return "Temperature not recorded" }
        return "\(BedReadout.deg(f)) · dial \(Dial.format(Dial.dial(fahrenheit: f)))"
    }

    /// "reached in 12 min · held 60 min"
    public static func progress(_ a: BedReportAsk) -> String {
        var parts: [String] = []
        if let m = a.reachMin, m.isFinite {
            parts.append("reached in \(DayContext.span(Int(m.rounded())))")
        } else if a.reachedAt != nil {
            parts.append("reached")
        } else if a.status == "running" {
            parts.append("not there yet")
        } else if a.status == "replaced" {
            parts.append("changed before the bed got there")
        } else {
            parts.append("never reached")
        }
        if let h = a.heldMin, h.isFinite, h >= 1 {
            parts.append("held \(DayContext.span(Int(h.rounded())))")
        }
        return parts.joined(separator: " · ")
    }

    /// What ended it, and how far it strayed (only when that is half a degree or more).
    public static func ending(_ a: BedReportAsk) -> String {
        var parts: [String] = []
        switch a.endedBy {
        case "time_up": parts.append("ended: its time was up")
        case "you": parts.append("ended: you changed it")
        case "auto": parts.append("ended: Autopilot changed it")
        case "bed": parts.append("ended: the bed itself stopped it")
        case "session_end": parts.append("ended: the night ended")
        default: break
        }
        if let d = a.maxDriftF, d.isFinite, abs(d) >= 0.5 {
            parts.append("strayed up to \(BedReadout.deg(abs(d)))")
        }
        return parts.joined(separator: " · ")
    }

    public static func mark(_ a: BedReportAsk) -> BedReportMark? {
        BedReportMark(rawValue: a.status ?? "")
    }
}

/// The night screen's "I was awake": one tap, the night goes on (POST /night/awake).
public enum AwakeMark {
    /// The button's own words say where the tap is: nothing else on the night screen changes.
    public static func label(_ p: SendPhase) -> String {
        switch p {
        case .sending: return "Noting…"
        case .sent, .applied: return "Noted ✓"
        case .failed: return "Not noted · tap again"
        default: return "I was awake"
        }
    }

    /// A second tap while the first is on its way (or just arrived) would count twice.
    public static func canTap(_ p: SendPhase) -> Bool {
        switch p {
        case .sending, .sent, .applied: return false
        default: return true
        }
    }
}

public extension APIClient {
    /// GET /bed/report: last night's (or `night`'s, "yyyy-MM-dd") asked temperatures.
    func bedReport(night: String? = nil) async throws -> BedReport {
        var path = "/bed/report"
        if let n = night { path += "?night=\(n)" }
        return try decode(BedReport.self, try await request("GET", path))
    }
}
