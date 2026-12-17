import Foundation

// GET /datacenter/weeks (docs/DATA_TAB_V2.md D5): this week against your last four. The strip
// for each measure: the range of the four earlier weekly means as a bar, this week as a dot,
// all normalised 0...1 (x across).

public struct WeekRange: Decodable, Equatable, Sendable {
    public var from: String?
    public var to: String?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        from = c.dcText("from")
        to = c.dcText("to")
    }

    public init(from: String? = nil, to: String? = nil) { self.from = from; self.to = to }
}

public struct WeekBefore: Decodable, Equatable, Sendable {
    public var mean: Double?
    public var low: Double?
    public var high: Double?
    public var weeks: Int?

    public init(mean: Double? = nil, low: Double? = nil, high: Double? = nil, weeks: Int? = nil) {
        self.mean = mean; self.low = low; self.high = high; self.weeks = weeks
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        mean = c.dcNumber("mean")
        low = c.dcNumber("low")
        high = c.dcNumber("high")
        weeks = c.dcInt("weeks")
    }
}

public struct WeekMeasure: Decodable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var title: String?
    public var unit: String?
    public var goodDirection: String?
    public var thisWeek: Double?
    public var n: Int?
    public var before: WeekBefore?
    public var change: Double?
    /// good | attention | usual
    public var tone: String?
    public var text: String?

    public var id: String { key ?? title ?? "measure" }
    public var displayTitle: String { title ?? key.map { DCKey.human($0) } ?? "Measure" }
    public var toneKind: DataTone { DataTone(word: tone) }

    public init(key: String? = nil, title: String? = nil, unit: String? = nil,
                goodDirection: String? = nil, thisWeek: Double? = nil, n: Int? = nil,
                before: WeekBefore? = nil, change: Double? = nil, tone: String? = nil,
                text: String? = nil) {
        self.key = key; self.title = title; self.unit = unit; self.goodDirection = goodDirection
        self.thisWeek = thisWeek; self.n = n; self.before = before; self.change = change
        self.tone = tone; self.text = text
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("key")
        title = c.dcText("title")
        unit = c.dcText("unit")
        goodDirection = c.dcText("good_direction")
        thisWeek = c.dcNumber("this_week")
        n = c.dcInt("n")
        before = c.dc(WeekBefore.self, "before")
        change = c.dcNumber("change")
        tone = c.dcText("tone")
        text = c.dcText("text")
    }
}

public struct WeekReport: Decodable, Equatable, Sendable {
    public var week: WeekRange?
    public var measures: [WeekMeasure]?

    public init(week: WeekRange? = nil, measures: [WeekMeasure]? = nil) {
        self.week = week; self.measures = measures
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        week = c.dc(WeekRange.self, "week")
        measures = c.dcList(WeekMeasure.self, "measures")
    }
}

/// One measure's strip. All x values are 0...1 across the strip.
public struct WeekStrip: Equatable, Sendable, Identifiable {
    public var key: String
    public var title: String
    public var tone: DataTone
    /// the range of the four earlier weekly means; nil without earlier weeks
    public var beforeX0: Double?
    public var beforeX1: Double?
    public var meanX: Double?
    /// this week's dot; nil without a value
    public var dotX: Double?
    /// "431 min"
    public var thisText: String
    /// "402 to 433 min"; nil without a range
    public var beforeText: String?
    /// the box's sentence ("13 min more than your last four weeks.")
    public var text: String
    public var spoken: String
    public var id: String { key }
}

public struct WeekCompareLayout: Equatable, Sendable {
    public var strips: [WeekStrip]
    /// "10 Dec to 16 Dec"; nil when unknown
    public var weekLabel: String?
    public var isEmpty: Bool

    public static func make(_ r: WeekReport) -> WeekCompareLayout {
        var strips: [WeekStrip] = []
        for m in r.measures ?? [] {
            let unit: String? = m.unit
            let lo: Double? = (m.before?.low).flatMap { (v: Double) -> Double? in v.isFinite ? v : nil }
            let hi: Double? = (m.before?.high).flatMap { (v: Double) -> Double? in v.isFinite ? v : nil }
            let mean: Double? = (m.before?.mean).flatMap { (v: Double) -> Double? in v.isFinite ? v : nil }
            let cur: Double? = m.thisWeek.flatMap { (v: Double) -> Double? in v.isFinite ? v : nil }
            guard cur != nil || lo != nil else { continue }
            var values: [Double] = []
            if let cur { values.append(cur) }
            if let lo { values.append(lo) }
            if let hi { values.append(hi) }
            if let mean { values.append(mean) }
            let d = LanePlot.domain(values)
            func x(_ v: Double) -> Double { LanePlot.y(v, lo: d.lo, hi: d.hi) }
            var beforeText: String?
            if let lo, let hi {
                beforeText = DCFormat.number(lo) + " to " + DCFormat.number(hi, unit: unit)
            }
            let thisText: String = cur.map { (v: Double) -> String in DCFormat.number(v, unit: unit) } ?? "--"
            let sentence: String = m.text ?? ""
            let title: String = m.displayTitle
            var spoken: String = title + ": " + thisText + " this week."
            if let b = beforeText { spoken += " Your last four weeks ran " + b + "." }
            if !sentence.isEmpty { spoken += " " + sentence }
            strips.append(WeekStrip(key: m.id, title: title, tone: m.toneKind,
                                    beforeX0: lo.map { (v: Double) -> Double in x(v) },
                                    beforeX1: hi.map { (v: Double) -> Double in x(v) },
                                    meanX: mean.map { (v: Double) -> Double in x(v) },
                                    dotX: cur.map { (v: Double) -> Double in x(v) },
                                    thisText: thisText, beforeText: beforeText, text: sentence,
                                    spoken: spoken))
        }
        var label: String?
        if let a = DataFreshness.shortDate(r.week?.from), let b = DataFreshness.shortDate(r.week?.to) {
            label = a + " to " + b
        }
        return WeekCompareLayout(strips: strips, weekLabel: label, isEmpty: strips.isEmpty)
    }
}

public extension APIClient {
    func weeks() async throws -> WeekReport {
        try decode(WeekReport.self, try await request("GET", "/datacenter/weeks"))
    }
}
