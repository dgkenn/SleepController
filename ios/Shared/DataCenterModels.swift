import Foundation

// The Data tab's box endpoints (night-and-day data center): /biomarkers, /biomarkers/{key},
// /datacenter/last-night, /datacenter/today, /datacenter/trends, /datacenter/drivers,
// /datacenter/records. Same rules as Models.swift, and stricter: every field is optional AND
// decoded on its own, so a field of an unexpected type (a number sent as text, an object where
// a list was expected) is dropped instead of failing the whole reply. Lists drop only the
// entries that do not decode. Keys are matched without regard to snake_case / camelCase.
// Foundation only (Shared is compiled into the app, the widget and the Watch).

// MARK: - loose JSON

/// Any JSON value: for the parts of a reply that are loosely typed (today's cards, comparisons,
/// streaks, hypnogram points).
public enum JSONValue: Decodable, Equatable, Sendable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case object([String: JSONValue])
    case array([JSONValue])
    case null

    public init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null; return }
        if let b = try? c.decode(Bool.self) { self = .bool(b); return }
        if let n = try? c.decode(Double.self) { self = .number(n); return }
        if let s = try? c.decode(String.self) { self = .string(s); return }
        if let a = try? c.decode([JSONValue].self) { self = .array(a); return }
        if let o = try? c.decode([String: JSONValue].self) { self = .object(o); return }
        self = .null
    }

    /// A number, also from numeric text.
    public var number: Double? {
        switch self {
        case .number(let d): return d.isFinite ? d : nil
        case .string(let s): return Double(s.trimmingCharacters(in: .whitespaces))
        default: return nil
        }
    }

    /// Text, also from a number or a yes/no.
    public var string: String? {
        switch self {
        case .string(let s): return s
        case .number(let d): return DCFormat.number(d)
        case .bool(let b): return b ? "yes" : "no"
        default: return nil
        }
    }

    public var object: [String: JSONValue]? {
        if case .object(let o) = self { return o }
        return nil
    }

    public var array: [JSONValue]? {
        if case .array(let a) = self { return a }
        return nil
    }

    public var isNull: Bool { self == .null }

    /// Something to show: a non-empty object or list, or any plain value.
    public var hasContent: Bool {
        switch self {
        case .object(let o): return !o.isEmpty
        case .array(let a): return !a.isEmpty
        case .null: return false
        default: return true
        }
    }

    /// A field of an object, whatever its spelling (`day_plan`, `dayPlan`).
    public subscript(key: String) -> JSONValue? {
        guard let o = object else { return nil }
        if let v = o[key] { return v }
        let want = DCKey.norm(key)
        for (k, v) in o where DCKey.norm(k) == want { return v }
        return nil
    }

    /// The first of these fields that holds text (or a number).
    public func firstText(_ keys: [String]) -> String? {
        for k in keys {
            if let s = self[k]?.string, !s.isEmpty { return s }
        }
        return nil
    }

    /// One short line for any value.
    public var summary: String {
        switch self {
        case .string(let s): return s
        case .number(let d): return DCFormat.number(d)
        case .bool(let b): return b ? "yes" : "no"
        case .null: return "--"
        case .array(let a):
            let parts: [String] = a.prefix(4).map { (v: JSONValue) -> String in v.summary }
            return parts.joined(separator: ", ") + (a.count > 4 ? " …" : "")
        case .object:
            if let s = firstText(["sentence", "headline", "summary", "text", "why", "label", "status"]) {
                return s
            }
            let rows: [LooseRow] = scalarRows(limit: 3)
            let parts: [String] = rows.map { (r: LooseRow) -> String in r.label + " " + r.value }
            return parts.joined(separator: " · ")
        }
    }

    /// An object's plain fields as label / value rows, in key order.
    public func scalarRows(limit: Int = 8, skipping: Set<String> = []) -> [LooseRow] {
        guard let o = object else { return [] }
        let skip: Set<String> = Set(skipping.map { DCKey.norm($0) })
        var out: [LooseRow] = []
        for k in o.keys.sorted() {
            if skip.contains(DCKey.norm(k)) { continue }
            guard let v = o[k] else { continue }
            switch v {
            case .string, .number, .bool:
                out.append(LooseRow(label: DCKey.human(k), value: v.summary))
            default:
                continue
            }
            if out.count >= limit { break }
        }
        return out
    }
}

public struct LooseRow: Equatable, Sendable, Identifiable {
    public var label: String
    public var value: String
    public var id: String { label }
}

/// Keys whatever their spelling.
public enum DCKey {
    /// "trend_30d", "trend30d" and "trend30D" all become "trend30d".
    public static func norm(_ s: String) -> String {
        String(s.lowercased().filter { $0 != "_" && $0 != "-" })
    }

    /// "day_plan" / "dayPlan" -> "Day plan".
    public static func human(_ s: String) -> String {
        var words: [String] = []
        var cur = ""
        var prevLower = false
        for ch in s {
            if ch == "_" || ch == "-" || ch == " " {
                if !cur.isEmpty { words.append(cur); cur = "" }
                prevLower = false
                continue
            }
            if ch.isUppercase && prevLower {
                words.append(cur)
                cur = ""
            }
            cur.append(ch)
            prevLower = ch.isLowercase || ch.isNumber
        }
        if !cur.isEmpty { words.append(cur) }
        let joined = words.joined(separator: " ").lowercased()
        guard let first = joined.first else { return s }
        return String(first).uppercased() + String(joined.dropFirst())
    }
}

/// A coding key for any name: fields are found by `DCKey.norm`.
public struct DCAnyKey: CodingKey {
    public var stringValue: String
    public var intValue: Int?
    public init?(stringValue: String) { self.stringValue = stringValue; intValue = nil }
    public init?(intValue: Int) { self.stringValue = String(intValue); self.intValue = intValue }
}

/// Decodes one element if it can; a list keeps the ones that did.
public struct DCLossy<T: Decodable>: Decodable {
    public var value: T?
    public init(from decoder: Decoder) throws { value = try? T(from: decoder) }
}

extension KeyedDecodingContainer where K == DCAnyKey {
    func dcKey(_ name: String) -> DCAnyKey? {
        let want = DCKey.norm(name)
        return allKeys.first { (k: DCAnyKey) -> Bool in DCKey.norm(k.stringValue) == want }
    }

    /// Any Decodable; nil when missing, null or of another type.
    func dc<T: Decodable>(_ type: T.Type, _ name: String) -> T? {
        guard let k = dcKey(name) else { return nil }
        // `try?` flattens (Swift 5): nil when missing, null or of another type
        let v: T? = try? decodeIfPresent(type, forKey: k)
        return v
    }

    func dcValue(_ name: String) -> JSONValue? {
        guard let v = dc(JSONValue.self, name), !v.isNull else { return nil }
        return v
    }

    /// A number, also from numeric text.
    func dcNumber(_ name: String) -> Double? {
        dcValue(name)?.number
    }

    func dcInt(_ name: String) -> Int? {
        guard let d = dcNumber(name), d.isFinite, abs(d) < 1e15 else { return nil }
        return Int(d.rounded())
    }

    /// Text, also from a number (a PMID sent as 12345).
    func dcText(_ name: String) -> String? {
        guard let v = dcValue(name) else { return nil }
        switch v {
        case .string(let s): return s
        case .number, .bool: return v.string
        default: return nil
        }
    }

    func dcBool(_ name: String) -> Bool? {
        guard let v = dcValue(name) else { return nil }
        switch v {
        case .bool(let b): return b
        case .number(let d): return d != 0
        case .string(let s): return ["true", "yes", "1"].contains(s.lowercased())
        default: return nil
        }
    }

    /// A list of one kind; entries that do not decode are dropped.
    func dcList<T: Decodable>(_ type: T.Type, _ name: String) -> [T]? {
        guard let items = dc([DCLossy<T>].self, name) else { return nil }
        return items.compactMap { (x: DCLossy<T>) -> T? in x.value }
    }

    /// A list of numbers (a CI's [lo, hi]); nulls and text are dropped.
    func dcNumbers(_ name: String) -> [Double]? {
        guard let items = dcValue(name)?.array else { return nil }
        return items.compactMap { (v: JSONValue) -> Double? in v.number }
    }

    /// A list of lines: text as is, anything else summarised.
    func dcLines(_ name: String) -> [String]? {
        guard let items = dcValue(name)?.array else { return nil }
        return items.compactMap { (v: JSONValue) -> String? in v.isNull ? nil : v.summary }
    }
}

// MARK: - shared pieces

/// Your own usual range for a measure.
public struct DCBaseline: Decodable, Equatable, Sendable {
    public var median: Double?
    public var low: Double?
    public var high: Double?
    public var n: Int?

    public init(median: Double? = nil, low: Double? = nil, high: Double? = nil, n: Int? = nil) {
        self.median = median; self.low = low; self.high = high; self.n = n
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        median = c.dcNumber("median")
        low = c.dcNumber("low")
        high = c.dcNumber("high")
        n = c.dcInt("n")
    }

    /// Both ends known and in order.
    public var hasRange: Bool {
        guard let l = low, let h = high else { return false }
        return h >= l
    }
}

/// A trend line's slope and how sure it is.
public struct DCTrend: Decodable, Equatable, Sendable {
    public var slopePerWeek: Double?
    public var p: Double?
    /// improving | worsening | steady | rising | falling (Trends; nil below 4 points)
    public var direction: String?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        slopePerWeek = c.dcNumber("slope_per_week")
        p = c.dcNumber("p")
        direction = c.dcText("direction")
    }
}

/// One day's value.
public struct DCDayValue: Decodable, Equatable, Sendable {
    public var date: String?
    public var value: Double?
    public var quality: JSONValue?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        value = c.dcNumber("value")
        quality = c.dcValue("quality")
    }
}

// MARK: - /biomarkers

public struct EvidenceRef: Decodable, Equatable, Sendable {
    public var citation: String?
    public var pmid: String?
    public var doi: String?
    public var finding: String?
    public var verified: Bool?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        citation = c.dcText("citation")
        pmid = c.dcText("pmid")
        doi = c.dcText("doi")
        finding = c.dcText("finding")
        verified = c.dcBool("verified")
    }

    /// PubMed first, else the DOI.
    public var link: URL? {
        if let p = pmid?.trimmingCharacters(in: .whitespaces), !p.isEmpty,
           p.allSatisfy({ (ch: Character) -> Bool in ch.isNumber }) {
            return URL(string: "https://pubmed.ncbi.nlm.nih.gov/" + p + "/")
        }
        if let d = doi?.trimmingCharacters(in: .whitespaces), !d.isEmpty {
            let bare = d.replacingOccurrences(of: "https://doi.org/", with: "")
            let escaped = bare.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? bare
            return URL(string: "https://doi.org/" + escaped)
        }
        return nil
    }
}

public struct BiomarkerEvidence: Decodable, Equatable, Sendable {
    public var summary: String?
    public var refs: [EvidenceRef]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        summary = c.dcText("summary")
        refs = c.dcList(EvidenceRef.self, "refs")
    }
}

public struct BiomarkerLatest: Decodable, Equatable, Sendable {
    public var date: String?
    public var value: Double?
    public var quality: JSONValue?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        value = c.dcNumber("value")
        quality = c.dcValue("quality")
    }
}

public struct Biomarker: Decodable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var name: String?
    /// heart | cardioresp | rhythm | daytime
    public var group: String?
    public var unit: String?
    public var latest: BiomarkerLatest?
    public var baseline: DCBaseline?
    /// normal | high | low | insufficient
    public var status: String?
    /// higher | lower | in_range
    public var goodDirection: String?
    public var trend30d: DCTrend?
    public var evidence: BiomarkerEvidence?
    public var explain: String?

    public var id: String { key ?? name ?? "marker" }
    public var title: String { name ?? key.map { DCKey.human($0) } ?? "Measure" }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("key")
        name = c.dcText("name")
        group = c.dcText("group")
        unit = c.dcText("unit")
        latest = c.dc(BiomarkerLatest.self, "latest")
        baseline = c.dc(DCBaseline.self, "baseline")
        status = c.dcText("status")
        goodDirection = c.dcText("good_direction")
        trend30d = c.dc(DCTrend.self, "trend_30d")
        evidence = c.dc(BiomarkerEvidence.self, "evidence")
        explain = c.dcText("explain")
    }
}

public struct BiomarkersReport: Decodable, Equatable, Sendable {
    public var generated: String?
    public var markers: [Biomarker]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        generated = c.dcText("generated")
        markers = c.dcList(Biomarker.self, "markers")
    }
}

/// GET /biomarkers/{key}?days=
public struct BiomarkerSeries: Decodable, Equatable, Sendable {
    public var key: String?
    public var series: [DCDayValue]?
    public var baseline: DCBaseline?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("key")
        series = c.dcList(DCDayValue.self, "series")
        baseline = c.dc(DCBaseline.self, "baseline")
    }
}

// MARK: - /datacenter/last-night

public struct DCSpan: Decodable, Equatable, Sendable {
    public var start: JSONValue?
    public var end: JSONValue?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        start = c.dcValue("start")
        end = c.dcValue("end")
    }
}

public struct NightStageMinutes: Decodable, Equatable, Sendable {
    public var awake: Double?
    public var light: Double?
    public var deep: Double?
    public var rem: Double?
    /// [[t, stage]]: t an ISO time or unix seconds (or minutes from getting into bed), stage a
    /// word ("deep", "rem", "light", "awake").
    public var hypnogram: [[JSONValue]]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        awake = c.dcNumber("awake")
        light = c.dcNumber("light")
        deep = c.dcNumber("deep")
        rem = c.dcNumber("rem")
        if let rows = c.dcValue("hypnogram")?.array {
            hypnogram = rows.compactMap { (r: JSONValue) -> [JSONValue]? in r.array }
        } else {
            hypnogram = nil
        }
    }
}

public struct NightAwakening: Decodable, Equatable, Sendable {
    public var t: JSONValue?
    public var min: Double?
    public var cause: String?
    public var evidence: String?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        t = c.dcValue("t")
        min = c.dcNumber("min")
        cause = c.dcText("cause")
        evidence = c.dcValue("evidence")?.summary
    }
}

public struct NightHeart: Decodable, Equatable, Sendable {
    public var nadir: Double?
    public var nadirTime: JSONValue?
    public var nadirFrac: Double?
    public var dipPct: Double?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        nadir = c.dcNumber("nadir")
        nadirTime = c.dcValue("nadir_time")
        nadirFrac = c.dcNumber("nadir_frac")
        dipPct = c.dcNumber("dip_pct")
    }
}

public struct NightHRV: Decodable, Equatable, Sendable {
    public var rmssdNight: Double?
    public var rmssdDeep: Double?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        rmssdNight = c.dcNumber("rmssd_night")
        rmssdDeep = c.dcNumber("rmssd_deep")
    }
}

public struct NightBreathing: Decodable, Equatable, Sendable {
    public var rate: Double?
    /// A difference (breaths/min) or a sentence.
    public var vsBaseline: JSONValue?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        rate = c.dcNumber("rate")
        vsBaseline = c.dcValue("vs_baseline")
    }
}

public struct NightOxygen: Decodable, Equatable, Sendable {
    public var min: Double?
    public var below90Min: Double?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        min = c.dcNumber("min")
        below90Min = c.dcNumber("below90_min")
    }
}

public struct NightTemps: Decodable, Equatable, Sendable {
    public var bedMeanF: Double?
    public var roomMeanF: Double?
    public var inBandFrac: Double?
    /// A count, or the list of changes.
    public var adjustments: JSONValue?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        bedMeanF = c.dcNumber("bed_mean_f")
        roomMeanF = c.dcNumber("room_mean_f")
        inBandFrac = c.dcNumber("in_band_frac")
        adjustments = c.dcValue("adjustments")
    }

    public var adjustmentCount: Int? {
        guard let a = adjustments else { return nil }
        if let n = a.number { return Int(n.rounded()) }
        if let list = a.array { return list.count }
        return nil
    }
}

public struct NightCoverageMinutes: Decodable, Equatable, Sendable {
    public var watchMin: Double?
    public var phoneMin: Double?
    public var neitherMin: Double?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        watchMin = c.dcNumber("watch_min")
        phoneMin = c.dcNumber("phone_min")
        neitherMin = c.dcNumber("neither_min")
    }
}

public struct LastNightReport: Decodable, Equatable, Sendable {
    public var date: String?
    public var inBed: DCSpan?
    public var asleepMin: Double?
    public var inBedMin: Double?
    public var efficiency: Double?
    public var onsetLatencyMin: Double?
    public var stages: NightStageMinutes?
    public var awakenings: [NightAwakening]?
    public var hr: NightHeart?
    public var hrv: NightHRV?
    public var resp: NightBreathing?
    public var spo2: NightOxygen?
    public var temps: NightTemps?
    public var bedActions: [String]?
    public var coverage: NightCoverageMinutes?
    public var comparisons: JSONValue?
    public var notes: [String]?
    /// The night in one sentence (the same object as /datacenter/summary's verdict).
    public var verdict: SummaryVerdict?
    /// Tile keys whose value is outside your usual range ("deep", "awake", "hr_dip", ...).
    /// nil when the box doesn't send it (older box): the phone then decides from tones.
    public var unusual: [String]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        verdict = c.dc(SummaryVerdict.self, "verdict")
        unusual = c.dcLines("unusual")
        inBed = c.dc(DCSpan.self, "in_bed")
        asleepMin = c.dcNumber("asleep_min")
        inBedMin = c.dcNumber("in_bed_min")
        efficiency = c.dcNumber("efficiency")
        onsetLatencyMin = c.dcNumber("onset_latency_min")
        stages = c.dc(NightStageMinutes.self, "stages")
        awakenings = c.dcList(NightAwakening.self, "awakenings")
        hr = c.dc(NightHeart.self, "hr")
        hrv = c.dc(NightHRV.self, "hrv")
        resp = c.dc(NightBreathing.self, "resp")
        spo2 = c.dc(NightOxygen.self, "spo2")
        temps = c.dc(NightTemps.self, "temps")
        bedActions = c.dcLines("bed_actions")
        coverage = c.dc(NightCoverageMinutes.self, "coverage")
        comparisons = c.dcValue("comparisons")
        notes = c.dcLines("notes")
    }

    /// Nothing worth a screen (a night not recorded yet).
    public var isEmpty: Bool {
        asleepMin == nil && inBedMin == nil && (stages?.hypnogram ?? []).isEmpty && hr == nil
    }
}

// MARK: - /datacenter/today

/// Loosely typed: each part is shown as a card from whatever fields it has.
public struct TodayReport: Decodable, Equatable, Sendable {
    public var readiness: JSONValue?
    public var dayPlan: JSONValue?
    public var energy: JSONValue?
    public var movement: JSONValue?
    public var daylight: JSONValue?
    public var caffeine: JSONValue?
    public var lastMeal: JSONValue?
    public var stress: JSONValue?
    public var air: JSONValue?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        readiness = c.dcValue("readiness")
        dayPlan = c.dcValue("day_plan")
        energy = c.dcValue("energy")
        movement = c.dcValue("movement")
        daylight = c.dcValue("daylight")
        caffeine = c.dcValue("caffeine")
        lastMeal = c.dcValue("last_meal")
        stress = c.dcValue("stress")
        air = c.dcValue("air")
    }

    /// The parts present, in the order the screen shows them: (key, value).
    public var parts: [(String, JSONValue)] {
        let all: [(String, JSONValue?)] = [("readiness", readiness), ("day_plan", dayPlan),
                                           ("energy", energy), ("movement", movement),
                                           ("daylight", daylight), ("caffeine", caffeine),
                                           ("last_meal", lastMeal), ("stress", stress), ("air", air)]
        var out: [(String, JSONValue)] = []
        for (k, v) in all {
            if let v { out.append((k, v)) }
        }
        return out
    }
}

// MARK: - /datacenter/trends

public struct TrendMetric: Decodable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var name: String?
    public var unit: String?
    public var series: [DCDayValue]?
    public var baseline: DCBaseline?
    public var trend: DCTrend?
    /// 1 higher is better, -1 lower, 0 neither
    public var better: Int?

    public var id: String { key ?? name ?? "metric" }
    public var title: String { name ?? key.map { DCKey.human($0) } ?? "Measure" }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("key")
        name = c.dcText("name")
        unit = c.dcText("unit")
        series = c.dcList(DCDayValue.self, "series")
        baseline = c.dc(DCBaseline.self, "baseline")
        trend = c.dc(DCTrend.self, "trend")
        better = c.dcInt("better")
    }
}

public struct TrendsReport: Decodable, Equatable, Sendable {
    public var metrics: [TrendMetric]?
    /// event marks for the window, oldest first (alcohol, late meal, workout ...)
    public var events: [TrendEvent]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        metrics = c.dcList(TrendMetric.self, "metrics")
        events = c.dcList(TrendEvent.self, "events")
    }
}

// MARK: - /datacenter/drivers

public struct DriverFinding: Decodable, Equatable, Sendable {
    public var factor: String?
    public var outcome: String?
    public var effect: Double?
    public var unit: String?
    /// [lo, hi]
    public var ci: [Double]?
    public var n: Int?
    public var sentence: String?
    public var strength: String?
    /// the per-night outcome values the finding rests on, newest first
    public var nights: [DriverNight]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        nights = c.dcList(DriverNight.self, "nights")
        factor = c.dcText("factor")
        outcome = c.dcText("outcome")
        effect = c.dcNumber("effect")
        unit = c.dcText("unit")
        ci = c.dcNumbers("ci")
        n = c.dcInt("n")
        sentence = c.dcText("sentence")
        strength = c.dcText("strength")
    }

    public var ciLow: Double? { (ci?.count ?? 0) >= 2 ? ci?[0] : nil }
    public var ciHigh: Double? { (ci?.count ?? 0) >= 2 ? ci?[1] : nil }

    /// Is this finding about that measure (its key or name)?
    public func isAbout(_ keyOrName: String?) -> Bool {
        guard let o = outcome, let k = keyOrName, !k.isEmpty else { return false }
        return DCKey.norm(o) == DCKey.norm(k)
    }
}

public struct DriverWaiting: Decodable, Equatable, Sendable {
    public var factor: String?
    public var outcome: String?
    public var n: Int?
    public var needed: Int?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        factor = c.dcText("factor")
        outcome = c.dcText("outcome")
        n = c.dcInt("n")
        needed = c.dcInt("needed")
    }

    /// 0...1 of the way to enough nights.
    public var progress: Double {
        guard let need = needed, need > 0 else { return 0 }
        return max(0, min(1, Double(n ?? 0) / Double(need)))
    }
}

public struct DriversReport: Decodable, Equatable, Sendable {
    public var findings: [DriverFinding]?
    public var waiting: [DriverWaiting]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        findings = c.dcList(DriverFinding.self, "findings")
        waiting = c.dcList(DriverWaiting.self, "waiting")
    }
}

// MARK: - /datacenter/records

public struct RecordBaseline: Decodable, Equatable, Sendable {
    public var key: String?
    public var name: String?
    public var low: Double?
    public var high: Double?
    public var unit: String?
    public var median: Double?
    public var n: Int?
    /// 1 higher is better, -1 lower, 0 neither
    public var better: Int?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("key")
        name = c.dcText("name")
        low = c.dcNumber("low")
        high = c.dcNumber("high")
        unit = c.dcText("unit")
        median = c.dcNumber("median")
        n = c.dcInt("n")
        better = c.dcInt("better")
    }
}

public struct RecordDay: Decodable, Equatable, Sendable {
    public var date: String?
    public var why: String?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        why = c.dcValue("why")?.summary
    }
}

public struct RecordsReport: Decodable, Equatable, Sendable {
    public var baselines: [RecordBaseline]?
    public var best: [RecordDay]?
    public var worst: [RecordDay]?
    /// Loosely typed: each shown as one line.
    public var streaks: [JSONValue]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        baselines = c.dcList(RecordBaseline.self, "baselines")
        best = c.dcList(RecordDay.self, "best")
        worst = c.dcList(RecordDay.self, "worst")
        streaks = c.dcValue("streaks")?.array
    }
}

// MARK: - endpoints

public extension APIClient {
    /// Decoded here, off the main actor (these functions are not actor-isolated).
    func biomarkers() async throws -> BiomarkersReport {
        try decode(BiomarkersReport.self, try await request("GET", "/biomarkers"))
    }

    func biomarker(key: String, days: Int = 90) async throws -> BiomarkerSeries {
        let k = key.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? key
        return try decode(BiomarkerSeries.self, try await request("GET", "/biomarkers/\(k)?days=\(days)"))
    }

    /// `date` "YYYY-MM-DD"; nil: the latest night.
    func lastNightReport(date: String? = nil) async throws -> LastNightReport {
        var path = "/datacenter/last-night"
        if let d = date, !d.isEmpty { path += "?date=" + d }
        return try decode(LastNightReport.self, try await request("GET", path))
    }

    func todayReport() async throws -> TodayReport {
        try decode(TodayReport.self, try await request("GET", "/datacenter/today"))
    }

    func trendsReport(days: Int) async throws -> TrendsReport {
        try decode(TrendsReport.self, try await request("GET", "/datacenter/trends?days=\(days)"))
    }

    func driversReport() async throws -> DriversReport {
        try decode(DriversReport.self, try await request("GET", "/datacenter/drivers"))
    }

    func recordsReport() async throws -> RecordsReport {
        try decode(RecordsReport.self, try await request("GET", "/datacenter/records"))
    }
}
