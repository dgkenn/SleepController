import Foundation

// The night timeline's lanes, worked out as plain numbers (0...1 across, 0...1 up) so the views
// draw them with a Canvas. They used to be Swift Charts: the first draw of those chart types took
// 2.3 s on the main thread (the glitch lane, 2026-12-17: Swift Charts instantiating its generic
// type metadata). A Canvas has no such cost and draws thousands of points cheaply.
// Covered by Tests/LanePlotTests.swift.

/// A point on a lane, in unit coordinates: x 0 (start) ... 1 (end), y 0 (bottom) ... 1 (top).
public struct LanePlotPoint: Equatable, Sendable {
    public var x: Double
    public var y: Double

    public init(x: Double, y: Double) {
        self.x = x
        self.y = y
    }
}

/// A stage bar: x from / to, and its row (0 = the top row).
public struct LanePlotBar: Equatable, Sendable {
    public var x0: Double
    public var x1: Double
    public var row: Int
    public var stage: Stage
}

public enum LanePlot {
    /// Where `t` sits between start and end, clamped to 0...1.
    public static func x(_ t: Date, start: Date, end: Date) -> Double {
        let span = end.timeIntervalSince(start)
        guard span > 0 else { return 0 }
        return max(0, min(1, t.timeIntervalSince(start) / span))
    }

    /// Where `v` sits between lo and hi (0 bottom, 1 top), clamped.
    public static func y(_ v: Double, lo: Double, hi: Double) -> Double {
        guard hi > lo else { return 0.5 }
        return max(0, min(1, (v - lo) / (hi - lo)))
    }

    /// The value range to draw: every value and the band, padded 8% each way, never empty.
    /// (Swift Charts' `.automatic(includesZero: false)`, without its rounding.)
    public static func domain(_ values: [Double], bandLow: Double? = nil,
                              bandHigh: Double? = nil) -> (lo: Double, hi: Double) {
        var all: [Double] = values.filter { $0.isFinite }
        if let a = bandLow, a.isFinite { all.append(a) }
        if let b = bandHigh, b.isFinite { all.append(b) }
        guard let mn = all.min(), let mx = all.max() else { return (0, 1) }
        var span = mx - mn
        if span < 1e-9 { span = max(abs(mx) * 0.1, 1) }
        let pad = span * 0.08
        return (mn - pad, mx + pad)
    }

    /// One polyline per run (a run ends where the data has a gap), in unit coordinates.
    /// `step`: hold each value until the next point (what the bed was set to), as `.stepEnd`.
    public static func lines(_ points: [TimelinePoint], start: Date, end: Date,
                             lo: Double, hi: Double, step: Bool = false) -> [[LanePlotPoint]] {
        var out: [[LanePlotPoint]] = []
        var cur: [LanePlotPoint] = []
        var run: Int? = nil
        let sorted = points.filter { $0.value.isFinite }.sorted { $0.t < $1.t }
        for p in sorted {
            let px = x(p.t, start: start, end: end)
            let py = y(p.value, lo: lo, hi: hi)
            if run != p.run {
                if !cur.isEmpty { out.append(cur) }
                cur = []
                run = p.run
            }
            if step, let last = cur.last {
                cur.append(LanePlotPoint(x: px, y: last.y))
            }
            cur.append(LanePlotPoint(x: px, y: py))
        }
        if !cur.isEmpty { out.append(cur) }
        return out
    }

    /// Bars from zero up to each value (movement), x and height in unit coordinates.
    public static func bars(_ points: [TimelinePoint], start: Date, end: Date) -> [LanePlotPoint] {
        let top = points.map(\.value).filter { $0.isFinite }.max() ?? 0
        guard top > 0 else { return [] }
        return points.filter { $0.value.isFinite && $0.value > 0 }.map { (p: TimelinePoint) in
            LanePlotPoint(x: x(p.t, start: start, end: end), y: min(1, p.value / top))
        }
    }

    public static func stageBars(_ segments: [StageSegment], start: Date, end: Date) -> [LanePlotBar] {
        var out: [LanePlotBar] = []
        for s in segments {
            let r = s.stage.lane   // awake 0 (top) … deep 3
            let a = x(s.start, start: start, end: end), b = x(s.end, start: start, end: end)
            if b > a { out.append(LanePlotBar(x0: a, x1: b, row: r, stage: s.stage)) }
        }
        return out
    }

    /// Every whole hour between start and end (the grid lines), at most 48.
    public static func hours(start: Date, end: Date, calendar: Calendar = .current) -> [Date] {
        guard end > start else { return [] }
        let comps = calendar.dateComponents([.year, .month, .day, .hour], from: start)
        guard var t = calendar.date(from: comps) else { return [] }
        if t < start { t = t.addingTimeInterval(3600) }
        var out: [Date] = []
        while t <= end && out.count < 48 {
            out.append(t)
            t = t.addingTimeInterval(3600)
        }
        return out
    }

    /// The x of every whole hour between start and end.
    public static func hourTicks(start: Date, end: Date, calendar: Calendar = .current) -> [Double] {
        hours(start: start, end: end, calendar: calendar).map { (t: Date) -> Double in
            x(t, start: start, end: end)
        }
    }

    /// Day points as one run of timeline points, so a day series draws like a night lane.
    public static func points(_ days: [DayPoint]) -> [TimelinePoint] {
        days.map { (d: DayPoint) -> TimelinePoint in TimelinePoint(t: d.date, value: d.value, run: 0) }
    }
}
