import Foundation

// Pure logic behind the Data tab (App/Views/DataCenterView.swift and its sections): dates,
// the hypnogram's segments, where a value sits against your own range, what colour a status
// earns, plain-language lines. Foundation only, covered by Tests/DataCenterTests.swift. The
// views only read these; anything heavy runs once when a reply arrives, never in a body.

/// One day's value, ready for a chart.
public struct DayPoint: Equatable, Sendable, Identifiable {
    public var date: Date
    public var value: Double
    public var id: Date { date }
    public init(date: Date, value: Double) { self.date = date; self.value = value }
}

/// Where the shaded band and the dot sit on a range bar, as fractions 0...1 of its width.
public struct RangeLayout: Equatable, Sendable {
    public var bandStart: Double
    public var bandEnd: Double
    public var dot: Double?
}

/// An effect and its 95% interval on a bar centred on "no difference", fractions 0...1.
public struct EffectLayout: Equatable, Sendable {
    public var zero: Double
    public var low: Double
    public var high: Double
    public var dot: Double
}

/// How a measure stands against your own range.
public enum DCTone: String, Equatable, Sendable {
    /// inside your range: no colour
    case usual
    /// outside, on the good side (higher HRV)
    case better
    /// outside, on the side worth a look
    case attention
    /// not enough data for a range yet
    case unknown
}

public enum DataCenterMath {
    // MARK: dates

    private static let dayFormat: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = .autoupdatingCurrent
        f.dateFormat = "yyyy-MM-dd"
        return f
    }()

    /// "2026-12-15" (or a full timestamp) -> noon that day, local.
    public static func day(_ s: String?) -> Date? {
        guard let s, s.count >= 10 else { return nil }
        let head = String(s.prefix(10))
        guard let d = dayFormat.date(from: head) else { return nil }
        return d.addingTimeInterval(12 * 3600)
    }

    /// A time from the box: ISO text, unix seconds (or ms), or minutes after `base`.
    public static func moment(_ v: JSONValue?, base: Date? = nil) -> Date? {
        guard let v else { return nil }
        switch v {
        case .string(let s):
            if let d = Hypnogram.date(s) { return d }
            if let n = Double(s) { return moment(.number(n), base: base) }
            return nil
        case .number(let n):
            guard n.isFinite else { return nil }
            if n > 1e12 { return Date(timeIntervalSince1970: n / 1000) }
            if n > 1e9 { return Date(timeIntervalSince1970: n) }
            guard let b = base, n >= 0, n < 24 * 60 else { return nil }
            return b.addingTimeInterval(n * 60)
        default:
            return nil
        }
    }

    /// A day's series as chart points: dated, finite, in order, one per day.
    public static func points(_ series: [DCDayValue]?) -> [DayPoint] {
        var out: [DayPoint] = []
        var seen = Set<Date>()
        for s in series ?? [] {
            guard let v = s.value, v.isFinite, let d = day(s.date), !seen.contains(d) else { continue }
            seen.insert(d)
            out.append(DayPoint(date: d, value: v))
        }
        out.sort { (a: DayPoint, b: DayPoint) -> Bool in a.date < b.date }
        return out
    }

    // MARK: hypnogram

    /// A hypnogram point's stage: words ("deep", "N3", "core"...) or 0 awake, 1 light, 2 deep,
    /// 3 REM.
    public static func stage(_ v: JSONValue?) -> Stage? {
        guard let v else { return nil }
        switch v {
        case .string(let s):
            switch s.lowercased().trimmingCharacters(in: .whitespaces) {
            case "awake", "wake", "w", "out", "inbed", "in_bed": return .awake
            case "rem", "r": return .rem
            case "light", "core", "n1", "n2", "l", "asleep": return .light
            case "deep", "n3", "sws", "d": return .deep
            default: return nil
            }
        case .number(let n):
            switch Int(n.rounded()) {
            case 0: return .awake
            case 1: return .light
            case 2: return .deep
            case 3: return .rem
            default: return nil
            }
        default:
            return nil
        }
    }

    /// [[t, stage]] -> stage segments: each point runs until the next one (the last one until
    /// `end`, else 30 s). A gap over 2 h ends a segment (no data is not a stage); times more than 16 h from the
    /// night's middle (a clock glitch) are dropped, so the chart's axis stays one night long.
    public static func segments(_ points: [[JSONValue]]?, start: Date? = nil, end: Date? = nil)
        -> [StageSegment] {
        var marks: [(Date, Stage?)] = []
        for p in points ?? [] where p.count >= 2 {
            guard let at = moment(p[0], base: start) else { continue }
            marks.append((at, stage(p[1])))
        }
        guard !marks.isEmpty else { return [] }
        marks.sort { (a: (Date, Stage?), b: (Date, Stage?)) -> Bool in a.0 < b.0 }
        let mid = marks[marks.count / 2].0
        marks = marks.filter { (m: (Date, Stage?)) -> Bool in abs(m.0.timeIntervalSince(mid)) <= 16 * 3600 }
        var out: [StageSegment] = []
        for i in marks.indices {
            guard let st = marks[i].1 else { continue }
            let from = marks[i].0
            var to = from.addingTimeInterval(30)
            if i + 1 < marks.count {
                to = marks[i + 1].0
            } else if let e = end, e > from, e.timeIntervalSince(from) <= 7200 {
                to = e
            }
            if to.timeIntervalSince(from) > 7200 { to = from.addingTimeInterval(7200) }
            guard to > from else { continue }
            if var last = out.last, last.stage == st, abs(last.end.timeIntervalSince(from)) < 1 {
                last.end = to
                out[out.count - 1] = last
            } else {
                out.append(StageSegment(start: from, end: to, stage: st))
            }
        }
        return out
    }

    /// The same, off the main actor (a long night has thousands of points).
    public static func segmentsAsync(_ r: LastNightReport) async -> [StageSegment] {
        let start = moment(r.inBed?.start)
        let end = moment(r.inBed?.end)
        return segments(r.stages?.hypnogram, start: start, end: end)
    }

    // MARK: against your own range

    /// The range bar: your band with room either side, and today's dot.
    public static func range(value: Double?, low: Double?, high: Double?) -> RangeLayout? {
        guard let lo = low, let hi = high, lo.isFinite, hi.isFinite, hi >= lo else { return nil }
        var minV = lo
        var maxV = hi
        if let v = value, v.isFinite {
            minV = min(minV, v)
            maxV = max(maxV, v)
        }
        let span = maxV - minV
        let pad = span > 0 ? span * 0.25 : max(abs(hi), 1) * 0.1
        let a = minV - pad
        let b = maxV + pad
        let w = b - a
        func f(_ x: Double) -> Double { max(0, min(1, (x - a) / w)) }
        var dot: Double?
        if let v = value, v.isFinite { dot = f(v) }
        return RangeLayout(bandStart: f(lo), bandEnd: f(hi), dot: dot)
    }

    /// The status's colour: none inside your range, and only outside it a direction.
    public static func tone(status: String?, goodDirection: String?) -> DCTone {
        let s = (status ?? "").lowercased()
        let g = (goodDirection ?? "").lowercased()
        switch s {
        case "high": return g == "higher" ? .better : .attention
        case "low": return g == "lower" ? .better : .attention
        case "normal": return .usual
        default: return .unknown
        }
    }

    /// The status from the value itself, when the box sent none.
    public static func status(value: Double?, baseline: DCBaseline?) -> String {
        guard let v = value, let b = baseline, b.hasRange, let lo = b.low, let hi = b.high else {
            return "insufficient"
        }
        if v > hi { return "high" }
        if v < lo { return "low" }
        return "normal"
    }

    /// One plain line for a status.
    public static func statusLine(_ status: String?) -> String {
        switch (status ?? "").lowercased() {
        case "high": return "Above your usual range"
        case "low": return "Below your usual range"
        case "normal": return "Within your usual range"
        default: return "Not enough data yet"
        }
    }

    /// "Rising 0.4 ms a week" when the trend is clear (p < 0.05), else "Steady".
    public static func trendLine(_ t: DCTrend?, unit: String?) -> String? {
        guard let t, let slope = t.slopePerWeek, slope.isFinite else { return nil }
        if let p = t.p, p >= 0.05 { return "Steady (no clear trend)" }
        if abs(slope) < 1e-9 { return "Steady" }
        let size = DCFormat.number(abs(slope), unit: unit)
        return (slope > 0 ? "Rising " : "Falling ") + size + " a week"
    }

    /// A daily series in one sentence, for a chart's VoiceOver value:
    /// "62 days, from 41 to 58 ms, latest 52 ms".
    public static func seriesSummary(_ points: [DayPoint], unit: String?) -> String {
        guard let last = points.last else { return "no data" }
        var lo: Double = last.value
        var hi: Double = last.value
        for p in points {
            if p.value < lo { lo = p.value }
            if p.value > hi { hi = p.value }
        }
        let days: String = points.count == 1 ? "1 day" : "\(points.count) days"
        let span: String = "from " + DCFormat.number(lo) + " to " + DCFormat.number(hi, unit: unit)
        return days + ", " + span + ", latest " + DCFormat.number(last.value, unit: unit)
    }

    // MARK: drivers

    /// The effect's bar: symmetric around zero, wide enough for the interval.
    public static func effect(_ e: Double?, low: Double?, high: Double?) -> EffectLayout? {
        guard let e, e.isFinite else { return nil }
        var lo = e
        var hi = e
        if let l = low, l.isFinite { lo = l }
        if let h = high, h.isFinite { hi = h }
        let reach = max(abs(lo), abs(hi), abs(e), 1e-9) * 1.2
        func f(_ x: Double) -> Double { max(0, min(1, (x + reach) / (2 * reach))) }
        return EffectLayout(zero: 0.5, low: f(min(lo, hi)), high: f(max(lo, hi)), dot: f(e))
    }

    // MARK: biomarker groups

    /// The four groups, in screen order: (key, title).
    public static let groups: [(String, String)] = [("heart", "Heart"), ("cardioresp", "Heart & breathing"),
                                                     ("rhythm", "Rhythm"), ("daytime", "Daytime")]

    /// Markers by group, in screen order; unknown groups last, under "Other".
    public static func grouped(_ markers: [Biomarker]) -> [(String, [Biomarker])] {
        var out: [(String, [Biomarker])] = []
        var used = Set<String>()
        for (key, title) in groups {
            let list = markers.filter { (m: Biomarker) -> Bool in (m.group ?? "").lowercased() == key }
            used.insert(key)
            if !list.isEmpty { out.append((title, list)) }
        }
        let rest = markers.filter { (m: Biomarker) -> Bool in !used.contains((m.group ?? "").lowercased()) }
        if !rest.isEmpty { out.append(("Other", rest)) }
        return out
    }
}

/// Numbers as people read them.
public enum DCFormat {
    /// 1234 -> "1234", 14.5 -> "14.5", 0.123 -> "0.12", 0.10 -> "0.1"; a unit after a space (°F and % stuck on).
    public static func number(_ d: Double, unit: String? = nil) -> String {
        guard d.isFinite else { return "--" }
        var s: String
        let a = abs(d)
        if a >= 100 || d == d.rounded() {
            s = String(format: "%.0f", d)
        } else if a >= 1 {
            s = String(format: "%.1f", d)
            if s.hasSuffix(".0") { s = String(s.dropLast(2)) }
        } else {
            s = String(format: "%.2f", d)
            while s.hasSuffix("0") { s = String(s.dropLast()) }
            if s.hasSuffix(".") { s = String(s.dropLast()) }
        }
        if s == "-0" { s = "0" }
        guard let u = unit?.trimmingCharacters(in: .whitespaces), !u.isEmpty else { return s }
        if u == "%" || u.hasPrefix("°") { return s + u }
        return s + " " + u
    }

    public static func optional(_ d: Double?, unit: String? = nil) -> String {
        guard let d else { return "--" }
        return number(d, unit: unit)
    }

    /// A fraction (0.91) or a percentage (91) as "91%".
    public static func percent(_ d: Double?) -> String {
        guard let d, d.isFinite else { return "--" }
        let p = abs(d) <= 1 ? d * 100 : d
        return String(format: "%.0f%%", p)
    }

    /// 452 -> "7 h 32 min", 38 -> "38 min".
    public static func minutes(_ m: Double?) -> String {
        guard let m, m.isFinite else { return "--" }
        let total = Int(m.rounded())
        if total < 60 { return "\(total) min" }
        let h = total / 60
        let r = total % 60
        return r == 0 ? "\(h) h" : "\(h) h \(r) min"
    }

    /// A time from the box as "11:42 PM" (or the text it sent).
    public static func clock(_ v: JSONValue?, base: Date? = nil) -> String? {
        guard let v, !v.isNull else { return nil }
        if let d = DataCenterMath.moment(v, base: base) {
            return d.formatted(date: .omitted, time: .shortened)
        }
        return v.string
    }

    /// "2026-12-15" -> "Tue, Dec 15".
    public static func day(_ s: String?) -> String {
        guard let d = DataCenterMath.day(s) else { return s ?? "" }
        return d.formatted(.dateTime.weekday(.abbreviated).month(.abbreviated).day())
    }
}
