import Foundation

// GET /scorecard: "Your week". Each measure for the last week against the weeks before, up to
// eight weeks of history, the no-new-features window and what changed. Every field optional:
// an older box answers {} or has no such endpoint (the card is then hidden).

public struct ScorecardSpan: Decodable, Equatable, Sendable {
    public var from: String?
    public var to: String?
    public var nights: Int?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        from = c.dcText("from")
        to = c.dcText("to")
        nights = c.dcInt("nights")
    }
}

public struct ScorecardItem: Decodable, Equatable, Sendable {
    public var key: String?
    public var label: String?
    public var value: Double?
    public var unit: String?
    public var text: String?
    public var before: Double?
    /// better | worse | same | new
    public var change: String?
    public var nights: Int?

    public init(key: String? = nil, label: String? = nil, value: Double? = nil, unit: String? = nil,
                text: String? = nil, before: Double? = nil, change: String? = nil,
                nights: Int? = nil) {
        self.key = key; self.label = label; self.value = value; self.unit = unit
        self.text = text; self.before = before; self.change = change; self.nights = nights
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("key")
        label = c.dcText("label")
        value = c.dcNumber("value")
        unit = c.dcText("unit")
        text = c.dcText("text")
        before = c.dcNumber("before")
        change = c.dcText("change")
        nights = c.dcInt("nights")
    }

    public var displayLabel: String {
        label ?? key.map { (k: String) -> String in DCKey.human(k) } ?? "Measure"
    }
}

/// One earlier week: its values by measure. A missing or null value is simply not there.
public struct ScorecardWeek: Decodable, Equatable, Sendable {
    public var from: String?
    /// by `DCKey.norm` of the measure's key
    public var values: [String: Double]

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        from = c.dcText("from")
        var out: [String: Double] = [:]
        if let k = c.dcKey("values"),
           let v = try? c.nestedContainer(keyedBy: DCAnyKey.self, forKey: k) {
            for name in v.allKeys {
                if let n = v.dcNumber(name.stringValue), n.isFinite {
                    out[DCKey.norm(name.stringValue)] = n
                }
            }
        }
        values = out
    }
}

public struct ScorecardFreeze: Decodable, Equatable, Sendable {
    public var from: String?
    public var to: String?
    public var text: String?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        from = c.dcText("from")
        to = c.dcText("to")
        text = c.dcText("text")
    }
}

public struct ScorecardChange: Decodable, Equatable, Sendable {
    public var date: String?
    public var text: String?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        text = c.dcText("text")
    }
}

public struct Scorecard: Decodable, Equatable, Sendable {
    public var available: Bool?
    public var headline: String?
    public var week: ScorecardSpan?
    public var items: [ScorecardItem]?
    /// oldest first
    public var weeks: [ScorecardWeek]?
    public var freeze: ScorecardFreeze?
    public var changes: [ScorecardChange]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        available = c.dcBool("available")
        headline = c.dcText("headline")
        week = c.dc(ScorecardSpan.self, "week")
        items = c.dcList(ScorecardItem.self, "items")
        weeks = c.dcList(ScorecardWeek.self, "weeks")
        freeze = c.dc(ScorecardFreeze.self, "freeze")
        changes = c.dcList(ScorecardChange.self, "changes")
    }

    /// Is there anything to show?
    public var shows: Bool {
        if available == false { return false }
        if !(items ?? []).isEmpty { return true }
        return !(headline ?? "").isEmpty
    }
}

/// The card's words and the little bars' heights.
public enum ScorecardText {
    public static let noValue = "Not enough nights yet"
    public static let barWeeks = 8

    /// The measure's unit: what the box said, else the usual one for its key.
    static func unit(_ item: ScorecardItem) -> String {
        if let u = item.unit, !u.isEmpty { return u }
        switch item.key ?? "" {
        case "bed_obeyed", "heart_rate_nights": return "%"
        case "hand_changes", "awakenings": return "a night"
        case "sleep_min": return "min"
        case "rested": return "/10"
        default: return ""
        }
    }

    /// 92, 1.4, 7.5: a decimal only when it says something.
    static func number(_ v: Double) -> String {
        let tenths: Double = (v * 10).rounded() / 10
        if tenths == tenths.rounded() && abs(tenths) < 1e9 { return String(Int(tenths)) }
        return String(format: "%.1f", tenths)
    }

    private static func whole(_ v: Double) -> Int {
        guard v.isFinite else { return 0 }
        return Int(max(-1e9, min(1e9, v.rounded())))
    }

    /// "92%", "1.4 a night", "7 h 5 min", "7.2/10".
    public static func value(_ v: Double, unit: String) -> String {
        guard v.isFinite else { return noValue }
        switch unit {
        case "%": return "\(whole(v))%"
        case "/10": return number(v) + "/10"
        case "min":
            let m: Int = max(0, whole(v))
            if m < 60 { return "\(m) min" }
            return "\(m / 60) h \(m % 60) min"
        case "": return number(v)
        default: return number(v) + " " + unit
        }
    }

    /// The same, as it is read aloud.
    public static func spokenValue(_ v: Double, unit: String) -> String {
        guard v.isFinite else { return noValue }
        switch unit {
        case "%": return "\(whole(v)) percent"
        case "/10": return number(v) + " out of 10"
        case "min":
            let m: Int = max(0, whole(v))
            if m < 60 { return "\(m) minutes" }
            return "\(m / 60) hours \(m % 60) minutes"
        default: return value(v, unit: unit)
        }
    }

    public static func valueText(_ item: ScorecardItem) -> String {
        guard let v = item.value else { return noValue }
        return value(v, unit: unit(item))
    }

    /// "was 1.4 a night"; nil when there is nothing to compare with.
    public static func beforeText(_ item: ScorecardItem) -> String? {
        guard let b = item.before, b.isFinite else { return nil }
        return "was " + value(b, unit: unit(item))
    }

    public static func changeWord(_ change: String?) -> String? {
        switch change {
        case "better": return "Better"
        case "worse": return "Worse"
        case "same": return "Same"
        case "new": return "New"
        default: return nil
        }
    }

    /// A shape for each, so the mark does not rest on colour.
    public static func changeSymbol(_ change: String?) -> String {
        switch change {
        case "better": return "checkmark.circle.fill"
        case "worse": return "exclamationmark.triangle.fill"
        case "same": return "equal.circle"
        default: return "sparkle"
        }
    }

    /// The whole row as one sentence.
    public static func spoken(_ item: ScorecardItem) -> String {
        let u: String = unit(item)
        var parts: [String] = []
        if let v = item.value {
            parts.append(item.displayLabel + ": " + spokenValue(v, unit: u))
        } else {
            parts.append(item.displayLabel + ": " + noValue)
        }
        if let w = changeWord(item.change) { parts.append(w) }
        if let b = item.before, b.isFinite { parts.append("was " + spokenValue(b, unit: u)) }
        if let t = item.text, !t.isEmpty { parts.append(t) }
        return parts.joined(separator: ", ")
    }

    /// Heights (0...1) of the last eight weeks for one measure, oldest first, always eight
    /// long (short histories are padded on the left); nil where there is no value. Percentages
    /// stand on 100, "rested" on 10, the rest on their own largest.
    public static func bars(_ weeks: [ScorecardWeek], item: ScorecardItem) -> [Double?] {
        let key: String = DCKey.norm(item.key ?? "")
        let recent: [ScorecardWeek] = Array(weeks.suffix(barWeeks))
        let raw: [Double?] = recent.map { (w: ScorecardWeek) -> Double? in w.values[key] }
        let top: Double
        switch unit(item) {
        case "%": top = 100
        case "/10": top = 10
        default:
            let have: [Double] = raw.compactMap { (v: Double?) -> Double? in v }
            top = have.max() ?? 0
        }
        let pad: [Double?] = Array(repeating: nil, count: barWeeks - raw.count)
        let heights: [Double?] = raw.map { (v: Double?) -> Double? in
            guard let v else { return nil }
            guard top > 0 else { return 0 }
            return max(0, min(1, v / top))
        }
        return pad + heights
    }

    private static let months: [String] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                                           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    /// "2026-12-31" -> "31 Dec"; anything else as it came.
    public static func day(_ s: String?) -> String {
        guard let s else { return "" }
        let p: [Substring] = s.prefix(10).split(separator: "-")
        guard p.count == 3, let m = Int(p[1]), let d = Int(p[2]), m >= 1, m <= 12 else { return s }
        return "\(d) \(months[m - 1])"
    }

    /// "25 Dec to 31 Dec · 6 nights".
    public static func spanLine(_ span: ScorecardSpan?) -> String? {
        var parts: [String] = []
        if let f = span?.from, let t = span?.to { parts.append(day(f) + " to " + day(t)) }
        if let n = span?.nights { parts.append(n == 1 ? "1 night" : "\(n) nights") }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }
}

public extension APIClient {
    func scorecard() async throws -> Scorecard {
        try decode(Scorecard.self, try await request("GET", "/scorecard"))
    }
}
