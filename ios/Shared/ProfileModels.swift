import Foundation

// GET /datacenter/profiles?days=N (docs/DATA_TAB_V2.md section B): your usual level by hour of
// the night or day, and the latest night or day on top. `ProfileLayout` works the chart's
// geometry out in data units (off the main actor) for Swift Charts. Foundation only.

/// One hour of a profile.
public struct ProfileBin: Decodable, Equatable, Sendable {
    public var hour: Int?
    public var median: Double?
    /// 25th percentile
    public var low: Double?
    /// 75th percentile
    public var high: Double?
    public var n: Int?
    /// the latest night's or day's value for this hour; nil when it has nothing
    public var latest: Double?
    public var z: Double?
    /// "high" | "low" | nil
    public var flag: String?

    public var isHigh: Bool { (flag ?? "").lowercased() == "high" }
    public var isLow: Bool { (flag ?? "").lowercased() == "low" }
    public var isFlagged: Bool { isHigh || isLow }

    public init(hour: Int? = nil, median: Double? = nil, low: Double? = nil, high: Double? = nil,
                n: Int? = nil, latest: Double? = nil, z: Double? = nil, flag: String? = nil) {
        self.hour = hour; self.median = median; self.low = low; self.high = high
        self.n = n; self.latest = latest; self.z = z; self.flag = flag
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        hour = c.dcInt("hour")
        median = c.dcNumber("median")
        low = c.dcNumber("low")
        high = c.dcNumber("high")
        n = c.dcInt("n")
        latest = c.dcNumber("latest")
        z = c.dcNumber("z")
        flag = c.dcText("flag")
    }
}

public struct SignalProfile: Decodable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var title: String?
    public var unit: String?
    /// "night" (hours 20..23, 0..11) or "day" (hours 0..23)
    public var span: String?
    /// lower | higher | none
    public var goodDirection: String?
    public var source: String?
    /// nights or days the usual rests on
    public var nights: Int?
    public var bins: [ProfileBin]?
    /// "Higher than your usual from 23:00 to 02:00."; nil when nothing is flagged
    public var summary: String?
    /// attention | good | info | usual
    public var tone: String?

    public var id: String { key ?? title ?? "profile" }
    public var displayTitle: String { title ?? key.map { DCKey.human($0) } ?? "Signal" }
    public var toneKind: DataTone { DataTone(word: tone) }
    public var isDay: Bool { (span ?? "").lowercased() == "day" }

    /// What the bold line is called: "Last night" for a night span, "Today" for a day span.
    public var latestLabel: String { isDay ? "Today" : "Last night" }

    /// "Your usual, 30 days".
    public func usualLabel(days: Int) -> String { "Your usual, \(days) days" }

    public init(key: String? = nil, title: String? = nil, unit: String? = nil, span: String? = nil,
                goodDirection: String? = nil, source: String? = nil, nights: Int? = nil,
                bins: [ProfileBin]? = nil, summary: String? = nil, tone: String? = nil) {
        self.key = key; self.title = title; self.unit = unit; self.span = span
        self.goodDirection = goodDirection; self.source = source; self.nights = nights
        self.bins = bins; self.summary = summary; self.tone = tone
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("key")
        title = c.dcText("title")
        unit = c.dcText("unit")
        span = c.dcText("span")
        goodDirection = c.dcText("good_direction")
        source = c.dcText("source")
        nights = c.dcInt("nights")
        bins = c.dcList(ProfileBin.self, "bins")
        summary = c.dcText("summary")
        tone = c.dcText("tone")
    }
}

public struct ProfilesReport: Decodable, Equatable, Sendable {
    public var days: Int?
    public var generated: String?
    /// the night the "latest" night values come from
    public var night: String?
    /// the local date the "latest" day values come from
    public var day: String?
    public var profiles: [SignalProfile]?

    public init(days: Int? = nil, generated: String? = nil, night: String? = nil,
                day: String? = nil, profiles: [SignalProfile]? = nil) {
        self.days = days; self.generated = generated; self.night = night
        self.day = day; self.profiles = profiles
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        days = c.dcInt("days")
        generated = c.dcText("generated")
        night = c.dcText("night")
        day = c.dcText("day")
        profiles = c.dcList(SignalProfile.self, "profiles")
    }
}

public extension APIClient {
    /// `days`: 14, 30 or 90.
    func profiles(days: Int) async throws -> ProfilesReport {
        try decode(ProfilesReport.self, try await request("GET", "/datacenter/profiles?days=\(days)"))
    }
}

// MARK: - chart geometry

/// A point of the usual band: x is the bin's position along the span (0 = first hour).
public struct ProfileBandPoint: Equatable, Sendable, Identifiable {
    public var run: Int
    public var x: Int
    public var low: Double
    public var high: Double
    public var id: String { "b\(run)-\(x)" }
}

/// A point of the median or latest line.
public struct ProfileLinePoint: Equatable, Sendable, Identifiable {
    public var run: Int
    public var x: Int
    public var y: Double
    public var id: String { "l\(run)-\(x)" }
}

/// An hour that deviates from your usual.
public struct ProfileFlagPoint: Equatable, Sendable, Identifiable {
    public var x: Int
    public var y: Double
    public var isHigh: Bool
    public var id: String { "f\(x)" }
}

/// An x-axis label.
public struct ProfileAxisLabel: Equatable, Sendable, Identifiable {
    public var x: Int
    public var text: String
    public var id: Int { x }
}

/// Everything a profile chart draws, in data units. x is the bin's position (0..<count); the
/// views draw `band` as AreaMark(x:yStart:yEnd:) (one series per run), `median` and `latest` as
/// LineMark (series: run), `latestDots` and `flagged` as PointMark, and label the axis with
/// `xLabels`. Runs split at hours without a value.
public struct ProfileLayout: Equatable, Sendable {
    public var title: String
    public var unit: String
    public var tone: DataTone
    /// the box's sentence ("Higher than your usual from 23:00 to 02:00."), or nil
    public var summary: String?
    public var count: Int
    /// the hour of day of each position
    public var hours: [Int]
    public var band: [[ProfileBandPoint]]
    public var median: [[ProfileLinePoint]]
    public var latest: [[ProfileLinePoint]]
    /// latest values that stand alone (a line cannot show them)
    public var latestDots: [ProfileLinePoint]
    public var flagged: [ProfileFlagPoint]
    public var yMin: Double
    public var yMax: Double
    public var xLabels: [ProfileAxisLabel]
    /// no bin has anything to draw
    public var isEmpty: Bool
    /// no latest value at all
    public var hasLatest: Bool
    public var spoken: String

    /// Hours as "23:00".
    public static func hourText(_ h: Int) -> String {
        let hh: Int = ((h % 24) + 24) % 24
        return (hh < 10 ? "0\(hh)" : "\(hh)") + ":00"
    }

    private static func finite(_ v: Double?) -> Double? {
        guard let v, v.isFinite else { return nil }
        return v
    }

    /// Splits positions into runs of consecutive ones that have a value.
    private static func runs(_ values: [Double?]) -> [[ProfileLinePoint]] {
        var out: [[ProfileLinePoint]] = []
        var cur: [ProfileLinePoint] = []
        for (i, v) in values.enumerated() {
            if let y = v {
                cur.append(ProfileLinePoint(run: out.count, x: i, y: y))
            } else if !cur.isEmpty {
                out.append(cur)
                cur = []
            }
        }
        if !cur.isEmpty { out.append(cur) }
        return out
    }

    public static func make(_ p: SignalProfile) -> ProfileLayout {
        let bins: [ProfileBin] = p.bins ?? []
        let lows: [Double?] = bins.map { (b: ProfileBin) -> Double? in finite(b.low) }
        let highs: [Double?] = bins.map { (b: ProfileBin) -> Double? in finite(b.high) }
        let medians: [Double?] = bins.map { (b: ProfileBin) -> Double? in finite(b.median) }
        let latests: [Double?] = bins.map { (b: ProfileBin) -> Double? in finite(b.latest) }

        var band: [[ProfileBandPoint]] = []
        var cur: [ProfileBandPoint] = []
        for i in 0..<bins.count {
            if let lo = lows[i], let hi = highs[i] {
                cur.append(ProfileBandPoint(run: band.count, x: i, low: min(lo, hi), high: max(lo, hi)))
            } else if !cur.isEmpty {
                band.append(cur)
                cur = []
            }
        }
        if !cur.isEmpty { band.append(cur) }

        let median: [[ProfileLinePoint]] = runs(medians)
        let latest: [[ProfileLinePoint]] = runs(latests)
        var dots: [ProfileLinePoint] = []
        for r in latest where r.count == 1 { dots.append(contentsOf: r) }

        var flagged: [ProfileFlagPoint] = []
        for (i, b) in bins.enumerated() where b.isFlagged {
            if let y = latests[i] { flagged.append(ProfileFlagPoint(x: i, y: y, isHigh: b.isHigh)) }
        }

        var all: [Double] = []
        for v in lows { if let v { all.append(v) } }
        for v in highs { if let v { all.append(v) } }
        for v in medians { if let v { all.append(v) } }
        for v in latests { if let v { all.append(v) } }
        let isEmpty: Bool = all.isEmpty
        var yMin: Double = 0
        var yMax: Double = 1
        if let lo = all.min(), let hi = all.max() {
            let range: Double = hi - lo
            let pad: Double = range > 0 ? range * 0.08 : max(abs(hi) * 0.1, 1)
            yMin = lo - pad
            yMax = hi + pad
            // counts and minutes never dip below zero
            if lo >= 0 && yMin < 0 { yMin = 0 }
        }

        var hours: [Int] = []
        var labels: [ProfileAxisLabel] = []
        for (i, b) in bins.enumerated() {
            let h: Int = b.hour ?? ((p.isDay ? 0 : 20) + i) % 24
            hours.append(h)
            if i % 3 == 0 {
                let hh: Int = ((h % 24) + 24) % 24
                labels.append(ProfileAxisLabel(x: i, text: hh < 10 ? "0\(hh)" : "\(hh)"))
            }
        }

        let title: String = p.displayTitle
        let hasLatest: Bool = !all.isEmpty && latests.contains { (v: Double?) -> Bool in v != nil }
        let tone: DataTone = p.toneKind
        var spoken: String = title + " by hour."
        if isEmpty {
            spoken += " Nothing recorded yet."
        } else {
            if !hasLatest {
                spoken += " Nothing recorded for " + p.latestLabel.lowercased() + " yet."
            } else if let s = p.summary, !s.trimmingCharacters(in: .whitespaces).isEmpty {
                spoken += " " + p.latestLabel + ": " + s
            } else {
                spoken += " " + p.latestLabel + " was within your usual range."
            }
            if let n = p.nights, n > 0 {
                spoken += " Your usual rests on \(n) " + (p.isDay ? (n == 1 ? "day." : "days.")
                                                          : (n == 1 ? "night." : "nights."))
            }
        }

        return ProfileLayout(title: title, unit: p.unit ?? "", tone: tone, summary: p.summary,
                             count: bins.count, hours: hours, band: band, median: median,
                             latest: latest, latestDots: dots, flagged: flagged,
                             yMin: yMin, yMax: yMax, xLabels: labels, isEmpty: isEmpty,
                             hasLatest: hasLatest, spoken: spoken)
    }
}

// MARK: - unit coordinates (for the Canvas views)

/// A band point in unit coordinates: x 0...1 across, y 0 (bottom) ... 1 (top).
public struct ProfileUnitBand: Equatable, Sendable {
    public var x: Double
    public var low: Double
    public var high: Double
}

public extension ProfileLayout {
    /// Where position `i` sits across the chart, 0...1 (one position sits in the middle).
    func unitX(_ i: Int) -> Double {
        guard count > 1 else { return 0.5 }
        return max(0, min(1, Double(i) / Double(count - 1)))
    }

    /// A value's height, 0 (bottom) ... 1 (top), clamped.
    func unitY(_ v: Double) -> Double {
        LanePlot.y(v, lo: yMin, hi: yMax)
    }

    func unit(_ p: ProfileLinePoint) -> LanePlotPoint {
        LanePlotPoint(x: unitX(p.x), y: unitY(p.y))
    }

    func unit(_ p: ProfileFlagPoint) -> LanePlotPoint {
        LanePlotPoint(x: unitX(p.x), y: unitY(p.y))
    }

    func unitBand(_ p: ProfileBandPoint) -> ProfileUnitBand {
        ProfileUnitBand(x: unitX(p.x), low: unitY(p.low), high: unitY(p.high))
    }

    /// Each polyline of `runs` in unit coordinates.
    func unitRuns(_ runs: [[ProfileLinePoint]]) -> [[LanePlotPoint]] {
        runs.map { (r: [ProfileLinePoint]) -> [LanePlotPoint] in
            r.map { (p: ProfileLinePoint) -> LanePlotPoint in unit(p) }
        }
    }

    /// Each band run in unit coordinates.
    func unitBands() -> [[ProfileUnitBand]] {
        band.map { (r: [ProfileBandPoint]) -> [ProfileUnitBand] in
            r.map { (p: ProfileBandPoint) -> ProfileUnitBand in unitBand(p) }
        }
    }

    /// The x-axis labels with their unit x.
    func unitLabels() -> [(x: Double, text: String)] {
        xLabels.map { (l: ProfileAxisLabel) -> (x: Double, text: String) in (x: unitX(l.x), text: l.text) }
    }
}
