import Foundation

// GET /datacenter/nights-stacked?days=N (docs/DATA_TAB_V2.md D2): every night as a bar on one
// shared clock, so drift in bedtime and wake time shows. `StackedNightLayout` gives the
// rectangles in unit coordinates (x 0...1 across the clock window, y 0 bottom ... 1 top).

public struct StackedSegment: Equatable, Sendable {
    public var from: Double
    public var to: Double
    /// awake | rem | light | deep (core reads as light); anything else is nil
    public var stage: Stage?
    public var rawStage: String?
}

public struct StackedNight: Decodable, Equatable, Sendable, Identifiable {
    public var date: String?
    /// apple | ours | eightsleep | consensus
    public var source: String?
    /// [from, to] minutes from clock_start
    public var inBed: [Double]?
    public var asleep: [Double]?
    public var segments: [StackedSegment]?
    /// minutes (from clock_start) of awake runs inside sleep
    public var awakenings: [Double]?

    public var id: String { date ?? "night" }

    public init(date: String? = nil, source: String? = nil, inBed: [Double]? = nil,
                asleep: [Double]? = nil, segments: [StackedSegment]? = nil,
                awakenings: [Double]? = nil) {
        self.date = date; self.source = source; self.inBed = inBed; self.asleep = asleep
        self.segments = segments; self.awakenings = awakenings
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        source = c.dcText("source")
        inBed = c.dcNumbers("in_bed")
        asleep = c.dcNumbers("asleep")
        awakenings = c.dcNumbers("awakenings")
        var segs: [StackedSegment]?
        if let items = c.dcValue("segments")?.array {
            segs = items.compactMap { (v: JSONValue) -> StackedSegment? in
                guard let a = v.array, a.count >= 2, let f = a[0].number, let t = a[1].number else { return nil }
                let raw: String? = a.count >= 3 ? a[2].string : nil
                var st: Stage?
                switch (raw ?? "").lowercased() {
                case "awake": st = .awake
                case "rem": st = .rem
                case "light", "core": st = .light
                case "deep": st = .deep
                default: st = nil
                }
                return StackedSegment(from: f, to: t, stage: st, rawStage: raw)
            }
        }
        segments = segs
    }
}

public struct StackedUsual: Decodable, Equatable, Sendable {
    public var bedtime: Double?
    public var wake: Double?
    public var spreadBedMin: Double?
    public var spreadWakeMin: Double?

    public init(bedtime: Double? = nil, wake: Double? = nil, spreadBedMin: Double? = nil,
                spreadWakeMin: Double? = nil) {
        self.bedtime = bedtime; self.wake = wake
        self.spreadBedMin = spreadBedMin; self.spreadWakeMin = spreadWakeMin
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        bedtime = c.dcNumber("bedtime")
        wake = c.dcNumber("wake")
        spreadBedMin = c.dcNumber("spread_bed_min")
        spreadWakeMin = c.dcNumber("spread_wake_min")
    }
}

public struct StackedNightsReport: Decodable, Equatable, Sendable {
    public var days: Int?
    /// "18:00"
    public var clockStart: String?
    /// newest first
    public var nights: [StackedNight]?
    public var usual: StackedUsual?
    public var summary: String?

    public init(days: Int? = nil, clockStart: String? = nil, nights: [StackedNight]? = nil,
                usual: StackedUsual? = nil, summary: String? = nil) {
        self.days = days; self.clockStart = clockStart; self.nights = nights
        self.usual = usual; self.summary = summary
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        days = c.dcInt("days")
        clockStart = c.dcText("clock_start")
        nights = c.dcList(StackedNight.self, "nights")
        usual = c.dc(StackedUsual.self, "usual")
        summary = c.dcText("summary")
    }
}

public struct StackedRect: Equatable, Sendable {
    public var x0: Double
    public var x1: Double
    public var stage: Stage?
}

/// One night's row. y0 < y1; row 0 is the newest night at the top.
public struct StackedNightRow: Equatable, Sendable, Identifiable {
    public var date: String
    /// "16 Dec"
    public var label: String
    public var y0: Double
    public var y1: Double
    public var inBed: (x0: Double, x1: Double)?
    public var asleep: (x0: Double, x1: Double)?
    public var segments: [StackedRect]
    public var awakenings: [Double]
    public var id: String { date }

    public static func == (a: StackedNightRow, b: StackedNightRow) -> Bool {
        a.date == b.date && a.label == b.label && a.y0 == b.y0 && a.y1 == b.y1
            && a.inBed?.x0 == b.inBed?.x0 && a.inBed?.x1 == b.inBed?.x1
            && a.asleep?.x0 == b.asleep?.x0 && a.asleep?.x1 == b.asleep?.x1
            && a.segments == b.segments && a.awakenings == b.awakenings
    }
}

public struct StackedAxisLabel: Equatable, Sendable {
    public var x: Double
    public var text: String
}

public struct StackedNightLayout: Equatable, Sendable {
    /// newest first (top row first)
    public var rows: [StackedNightRow]
    /// "20", "00", "04", "08"
    public var xLabels: [StackedAxisLabel]
    /// every whole hour, for faint grid lines
    public var hourTicks: [Double]
    public var usualBedtimeX: Double?
    public var usualWakeX: Double?
    /// the usual bedtime / wake spread as bands (x0...x1)
    public var bedBand: (x0: Double, x1: Double)?
    public var wakeBand: (x0: Double, x1: Double)?
    public var summary: String?
    public var isEmpty: Bool
    public var spoken: String

    public static func == (a: StackedNightLayout, b: StackedNightLayout) -> Bool {
        a.rows == b.rows && a.xLabels == b.xLabels && a.hourTicks == b.hourTicks
            && a.usualBedtimeX == b.usualBedtimeX && a.usualWakeX == b.usualWakeX
            && a.bedBand?.x0 == b.bedBand?.x0 && a.bedBand?.x1 == b.bedBand?.x1
            && a.wakeBand?.x0 == b.wakeBand?.x0 && a.wakeBand?.x1 == b.wakeBand?.x1
            && a.summary == b.summary && a.isEmpty == b.isEmpty && a.spoken == b.spoken
    }

    /// "18:00" -> 1080 (minutes of the day); 1080 when it cannot be read.
    static func startMinute(_ s: String?) -> Int {
        let parts: [Substring] = (s ?? "").split(separator: ":")
        guard parts.count >= 2, let h = Int(parts[0]), let m = Int(parts[1]),
              (0...23).contains(h), (0...59).contains(m) else { return 1080 }
        return h * 60 + m
    }

    public static func make(_ r: StackedNightsReport, span: Double = 1080) -> StackedNightLayout {
        let start: Int = startMinute(r.clockStart)
        func x(_ m: Double) -> Double { max(0, min(1, m / span)) }
        func pair(_ a: [Double]?) -> (x0: Double, x1: Double)? {
            guard let a, a.count >= 2, a[0].isFinite, a[1].isFinite, a[1] > a[0] else { return nil }
            return (x0: x(a[0]), x1: x(a[1]))
        }
        let nights: [StackedNight] = r.nights ?? []
        let n: Int = nights.count
        var rows: [StackedNightRow] = []
        for (i, night) in nights.enumerated() {
            let h: Double = 1.0 / Double(max(1, n))
            let top: Double = 1 - Double(i) * h
            var rects: [StackedRect] = []
            for s in night.segments ?? [] where s.to > s.from && s.from.isFinite && s.to.isFinite {
                let a: Double = x(s.from)
                let b: Double = x(s.to)
                if b > a { rects.append(StackedRect(x0: a, x1: b, stage: s.stage)) }
            }
            let d: String = night.date ?? "night \(i + 1)"
            rows.append(StackedNightRow(
                date: d, label: DataFreshness.shortDate(night.date) ?? d,
                y0: top - h, y1: top, inBed: pair(night.inBed), asleep: pair(night.asleep),
                segments: rects,
                awakenings: (night.awakenings ?? []).filter { (m: Double) -> Bool in m.isFinite }
                    .map { (m: Double) -> Double in x(m) }))
        }
        var labels: [StackedAxisLabel] = []
        var ticks: [Double] = []
        var m: Int = 0
        while Double(m) <= span {
            let abs: Int = (start + m) % 1440
            if abs % 60 == 0 {
                ticks.append(x(Double(m)))
                if abs % 240 == 0 && Double(m) < span {
                    let hh: Int = abs / 60
                    labels.append(StackedAxisLabel(x: x(Double(m)), text: hh < 10 ? "0\(hh)" : "\(hh)"))
                }
            }
            m += 1
        }
        let u: StackedUsual? = r.usual
        var bedBand: (x0: Double, x1: Double)?
        var wakeBand: (x0: Double, x1: Double)?
        if let b = u?.bedtime, b.isFinite, let sp = u?.spreadBedMin, sp.isFinite, sp > 0 {
            bedBand = (x0: x(b - sp), x1: x(b + sp))
        }
        if let w = u?.wake, w.isFinite, let sp = u?.spreadWakeMin, sp.isFinite, sp > 0 {
            wakeBand = (x0: x(w - sp), x1: x(w + sp))
        }
        let sum: String? = r.summary
        let isEmpty: Bool = rows.isEmpty
        var spoken: String = "Your last \(n) nights on one clock."
        if isEmpty { spoken = "Nights on one clock. Nothing recorded yet." }
        if let s = sum, !s.isEmpty { spoken += " " + s }
        return StackedNightLayout(rows: rows, xLabels: labels, hourTicks: ticks,
                                  usualBedtimeX: (u?.bedtime).flatMap { (v: Double) -> Double? in
                                      v.isFinite ? x(v) : nil },
                                  usualWakeX: (u?.wake).flatMap { (v: Double) -> Double? in
                                      v.isFinite ? x(v) : nil },
                                  bedBand: bedBand, wakeBand: wakeBand, summary: sum,
                                  isEmpty: isEmpty, spoken: spoken)
    }
}

public extension APIClient {
    /// `days`: 7, 14 or 30.
    func stackedNights(days: Int) async throws -> StackedNightsReport {
        try decode(StackedNightsReport.self, try await request("GET", "/datacenter/nights-stacked?days=\(days)"))
    }
}
