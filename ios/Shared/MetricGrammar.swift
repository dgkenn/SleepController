import Foundation

// One visual grammar for every number in the app (App/Views/MetricViews.swift draws it):
// the value with its unit, where it sits against YOUR usual range, which way it is heading in
// words, and a colour only when it is outside that range. This file is the grammar's logic,
// from plain values: no views, Foundation only, covered by Tests/MetricGrammarTests.swift.

/// Which way a measure has been heading.
public enum MetricTrend: String, Equatable, Sendable {
    case rising, falling, steady

    /// SF Symbol for the arrow.
    public var symbol: String {
        switch self {
        case .rising: return "arrow.up.right"
        case .falling: return "arrow.down.right"
        case .steady: return "arrow.right"
        }
    }

    public var word: String {
        switch self {
        case .rising: return "Rising"
        case .falling: return "Falling"
        case .steady: return "Steady"
        }
    }
}

/// Everything one metric row or tile shows, already in words.
public struct MetricDisplay: Equatable, Sendable {
    public var title: String
    /// "52 bpm", "7 h 32 min", or "--" without a reading.
    public var valueText: String
    public var hasValue: Bool
    /// Where the band and the dot sit; nil without a personal range.
    public var range: RangeLayout?
    /// "usual 50–58 bpm"
    public var rangeText: String?
    /// Colour only outside your range.
    public var tone: DCTone
    /// "Within your usual range" / "Above your usual range" / "Not enough data yet"
    public var statusText: String
    public var trend: MetricTrend?
    /// "Rising 0.4 ms a week"
    public var trendText: String?
    /// What is missing, when there is no range yet.
    public var note: String?
    /// The whole row for VoiceOver.
    public var spoken: String

    public init(title: String, valueText: String, hasValue: Bool = true, range: RangeLayout? = nil,
                rangeText: String? = nil, tone: DCTone = .usual, statusText: String = "",
                trend: MetricTrend? = nil, trendText: String? = nil, note: String? = nil,
                spoken: String? = nil) {
        self.title = title
        self.valueText = valueText
        self.hasValue = hasValue
        self.range = range
        self.rangeText = rangeText
        self.tone = tone
        self.statusText = statusText
        self.trend = trend
        self.trendText = trendText
        self.note = note
        self.spoken = spoken ?? MetricGrammar.spoken(value: valueText, status: statusText,
                                                     range: rangeText, trend: trendText, note: note)
    }
}

/// A sparkline ready to draw: heights 0...1 (1 = top), and where your usual band sits.
public struct SparkLayout: Equatable, Sendable {
    public var ys: [Double]
    public var bandLow: Double?
    public var bandHigh: Double?

    public init(ys: [Double], bandLow: Double? = nil, bandHigh: Double? = nil) {
        self.ys = ys
        self.bandLow = bandLow
        self.bandHigh = bandHigh
    }

    public var isEmpty: Bool { ys.count < 2 }
}

/// Your usual range for one measure, whichever reply it came from (Records or Trends).
public struct MetricUsual: Equatable, Sendable {
    public var low: Double?
    public var high: Double?
    public var median: Double?
    public var n: Int?
    /// "higher" / "lower" / nil
    public var goodDirection: String?
    public var unit: String?

    public init(low: Double?, high: Double?, median: Double? = nil, n: Int? = nil,
                goodDirection: String? = nil, unit: String? = nil) {
        self.low = low
        self.high = high
        self.median = median
        self.n = n
        self.goodDirection = goodDirection
        self.unit = unit
    }
}

public enum MetricGrammar {
    /// Your usual ranges by measure key ("sleep_min", "hr_nadir" ...; any spelling), from the
    /// Records reply and, where it has none, the Trends reply. Looked up with `DCKey.norm`.
    public static func usuals(records: RecordsReport?, trends: TrendsReport?) -> [String: MetricUsual] {
        var out: [String: MetricUsual] = [:]
        for m in trends?.metrics ?? [] {
            guard let key = m.key, let b = m.baseline, b.hasRange else { continue }
            out[DCKey.norm(key)] = MetricUsual(low: b.low, high: b.high, median: b.median, n: b.n,
                                               goodDirection: direction(better: m.better), unit: m.unit)
        }
        for b in records?.baselines ?? [] {
            guard let key = b.key, hasRange(low: b.low, high: b.high) else { continue }
            out[DCKey.norm(key)] = MetricUsual(low: b.low, high: b.high, median: b.median, n: b.n,
                                               goodDirection: direction(better: b.better), unit: b.unit)
        }
        return out
    }

    // MARK: one metric

    /// A metric from plain values. `goodDirection`: "higher", "lower" or nil (best inside your
    /// range). `status` ("high" / "low" / "normal" / "insufficient") is worked out from the
    /// value and the range when the box sent none. `direction` is the box's own word for the
    /// trend ("improving", "worsening", "steady", "rising", "falling"), when it sent one.
    public static func display(title: String, value: Double?, unit: String? = nil,
                               low: Double? = nil, high: Double? = nil,
                               goodDirection: String? = nil, status: String? = nil,
                               slopePerWeek: Double? = nil, trendP: Double? = nil,
                               direction: String? = nil, readings: Int? = nil,
                               valueText: String? = nil) -> MetricDisplay {
        let ranged: Bool = MetricGrammar.hasRange(low: low, high: high)
        let finite: Double? = (value?.isFinite ?? false) ? value : nil
        var st: String = (status ?? "").lowercased()
        if st.isEmpty { st = computedStatus(value: finite, low: low, high: high) }
        if !ranged || finite == nil { st = "insufficient" }
        let tone: DCTone = DataCenterMath.tone(status: st, goodDirection: goodDirection)
        let text: String = valueText ?? MetricGrammar.valueText(finite, unit: unit)
        let layout: RangeLayout? = ranged ? DataCenterMath.range(value: finite, low: low, high: high) : nil
        let rText: String? = ranged ? rangeText(low: low, high: high, unit: unit) : nil
        let tr: MetricTrend? = trend(slopePerWeek: slopePerWeek, p: trendP, direction: direction)
        let trText: String? = trendText(slopePerWeek: slopePerWeek, p: trendP, direction: direction, unit: unit)
        var statusText: String = DataCenterMath.statusLine(st)
        var note: String?
        if !ranged {
            note = insufficientNote(readings: readings)
        } else if finite == nil {
            statusText = "No reading yet"
        }
        return MetricDisplay(title: title, valueText: text, hasValue: finite != nil, range: layout,
                             rangeText: rText, tone: tone, statusText: statusText, trend: tr,
                             trendText: trText, note: note)
    }

    /// A usual range on its own (Records): the range is the value, the band has no dot.
    public static func rangeDisplay(title: String, low: Double?, high: Double?, median: Double? = nil,
                                    unit: String? = nil, readings: Int? = nil) -> MetricDisplay {
        guard hasRange(low: low, high: high) else {
            return MetricDisplay(title: title, valueText: "--", hasValue: false, tone: .unknown,
                                 statusText: DataCenterMath.statusLine(nil),
                                 note: insufficientNote(readings: readings))
        }
        let span: String = spanText(low: low, high: high, unit: unit)
        var parts: [String] = []
        if let m = median, m.isFinite { parts.append("Middle " + valueText(m, unit: unit)) }
        if let n = readings, n > 0 { parts.append("from \(n) " + (n == 1 ? "night" : "nights")) }
        let line: String = parts.isEmpty ? "Your usual range" : parts.joined(separator: ", ")
        let layout: RangeLayout? = DataCenterMath.range(value: nil, low: low, high: high)
        return MetricDisplay(title: title, valueText: span, hasValue: true, range: layout,
                             rangeText: nil, tone: .usual, statusText: line,
                             spoken: "usual " + span.replacingOccurrences(of: "–", with: " to ") + ", " + line)
    }

    // MARK: pieces

    public static func hasRange(low: Double?, high: Double?) -> Bool {
        guard let l = low, let h = high, l.isFinite, h.isFinite else { return false }
        return h >= l
    }

    /// "high" / "low" / "normal", or "insufficient" without a value or a range.
    public static func computedStatus(value: Double?, low: Double?, high: Double?) -> String {
        guard let v = value, v.isFinite, hasRange(low: low, high: high),
              let l = low, let h = high else { return "insufficient" }
        if v > h { return "high" }
        if v < l { return "low" }
        return "normal"
    }

    /// The value as people read it: minutes of an hour and a half or more as "7 h 32 min".
    public static func valueText(_ value: Double?, unit: String?) -> String {
        guard let v = value, v.isFinite else { return "--" }
        if isMinutes(unit) && abs(v) >= 90 { return DCFormat.minutes(v) }
        return DCFormat.number(v, unit: unit)
    }

    /// "50–58 bpm", "7 h 10 min–8 h".
    public static func spanText(low: Double?, high: Double?, unit: String?) -> String {
        guard let l = low, let h = high else { return "--" }
        if isMinutes(unit) && abs(h) >= 90 {
            return DCFormat.minutes(l) + "–" + DCFormat.minutes(h)
        }
        return DCFormat.number(l) + "–" + DCFormat.number(h, unit: unit)
    }

    /// "usual 50–58 bpm"
    public static func rangeText(low: Double?, high: Double?, unit: String?) -> String {
        "usual " + spanText(low: low, high: high, unit: unit)
    }

    private static func isMinutes(_ unit: String?) -> Bool {
        let u: String = (unit ?? "").lowercased().trimmingCharacters(in: .whitespaces)
        return u == "min" || u == "mins" || u == "minutes"
    }

    /// The arrow: steady when the box says so, when the slope is not clear (p >= 0.05) or flat.
    public static func trend(slopePerWeek: Double?, p: Double? = nil, direction: String? = nil) -> MetricTrend? {
        let word: String = (direction ?? "").lowercased()
        if word == "steady" { return .steady }
        guard let s = slopePerWeek, s.isFinite else {
            if word == "rising" { return .rising }
            if word == "falling" { return .falling }
            return nil
        }
        if let p, p >= 0.05 { return .steady }
        if abs(s) < 1e-9 { return .steady }
        return s > 0 ? .rising : .falling
    }

    /// "Rising 0.4 ms a week", "Steady", "Falling 3 min a week, improving".
    public static func trendText(slopePerWeek: Double?, p: Double? = nil, direction: String? = nil,
                                 unit: String? = nil) -> String? {
        guard let t = trend(slopePerWeek: slopePerWeek, p: p, direction: direction) else { return nil }
        if t == .steady { return "Steady" }
        var out: String = t.word
        if let s = slopePerWeek, s.isFinite {
            out += " " + DCFormat.number(abs(s), unit: unit) + " a week"
        }
        let word: String = (direction ?? "").lowercased()
        if word == "improving" || word == "worsening" { out += ", " + word }
        return out
    }

    /// What a measure without a range still needs.
    public static func insufficientNote(readings: Int?) -> String {
        let n: Int = readings ?? 0
        if n <= 0 { return "Not enough data yet: no readings so far." }
        return "Not enough data yet: \(n) reading\(n == 1 ? "" : "s") so far. Your own range needs about two weeks."
    }

    /// The box's `better` (1 higher is better, -1 lower, 0 neither) as a direction word.
    public static func direction(better: Int?) -> String? {
        guard let b = better else { return nil }
        if b > 0 { return "higher" }
        if b < 0 { return "lower" }
        return nil
    }

    /// One sentence for VoiceOver: value, status, range, trend.
    public static func spoken(value: String, status: String, range: String?, trend: String?,
                              note: String?) -> String {
        var parts: [String] = [value == "--" ? "no reading" : value]
        if let n = note, !n.isEmpty {
            parts.append(n)
        } else if !status.isEmpty {
            parts.append(status)
        }
        if let r = range, !r.isEmpty { parts.append(r.replacingOccurrences(of: "–", with: " to ")) }
        if let t = trend, !t.isEmpty { parts.append(t) }
        return parts.joined(separator: ", ")
    }

    // MARK: sparkline

    /// Values as a sparkline: at most `maxPoints` (bucket means), scaled 0...1 over the values
    /// and your band together, so the band is always in view.
    public static func spark(_ values: [Double], low: Double? = nil, high: Double? = nil,
                             maxPoints: Int = 60) -> SparkLayout {
        let clean: [Double] = values.filter { (v: Double) -> Bool in v.isFinite }
        let pts: [Double] = thin(clean, maxPoints: maxPoints)
        guard pts.count >= 2 else { return SparkLayout(ys: []) }
        var lo: Double = pts.min() ?? 0
        var hi: Double = pts.max() ?? 1
        let banded: Bool = hasRange(low: low, high: high)
        if banded, let l = low, let h = high {
            lo = min(lo, l)
            hi = max(hi, h)
        }
        let span: Double = hi - lo
        func f(_ x: Double) -> Double {
            if span <= 0 { return 0.5 }
            return max(0, min(1, (x - lo) / span))
        }
        let ys: [Double] = pts.map { (v: Double) -> Double in f(v) }
        if banded, let l = low, let h = high {
            return SparkLayout(ys: ys, bandLow: f(l), bandHigh: f(h))
        }
        return SparkLayout(ys: ys)
    }

    /// At most `maxPoints` values: each the mean of its stretch, order kept.
    public static func thin(_ values: [Double], maxPoints: Int) -> [Double] {
        let cap: Int = max(2, maxPoints)
        guard values.count > cap else { return values }
        let size: Int = Int((Double(values.count) / Double(cap)).rounded(.up))
        var out: [Double] = []
        var i: Int = 0
        while i < values.count {
            let end: Int = min(values.count, i + size)
            var sum: Double = 0
            for j in i..<end { sum += values[j] }
            out.append(sum / Double(end - i))
            i = end
        }
        return out
    }
}
