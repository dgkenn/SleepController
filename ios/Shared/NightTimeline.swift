import Foundation

// One night on one time axis (App/Views/NightTimelineView.swift): stages, heart rate, the bed's
// surface and commanded temperature, the room and movement, with markers for awakenings, what
// the bed did and what you logged. The box sends every series on the same 1-minute grid
// (GET /datacenter/night-timeline, docs/DATA_CENTER.md section 7); this file decodes it, thins
// each series to what a chart needs and answers "what was everything at this minute?".
// Pure, Foundation only, covered by Tests/NightTimelineTests.swift. Run it off the main actor.

// MARK: - the box's reply

public struct TimelineMarkerDTO: Decodable, Equatable, Sendable {
    public var tUnix: Double?
    /// awakening | bed | event
    public var kind: String?
    /// the cause (cold, noise ...), the action (warmer, hold ...) or what was logged (meal ...)
    public var type: String?
    public var label: String?
    public var detail: String?
    public var minutes: Double?

    public init(tUnix: Double?, kind: String?, type: String?, label: String?, detail: String? = nil,
                minutes: Double? = nil) {
        self.tUnix = tUnix
        self.kind = kind
        self.type = type
        self.label = label
        self.detail = detail
        self.minutes = minutes
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        tUnix = c.dcNumber("t_unix")
        kind = c.dcText("kind")
        type = c.dcText("type")
        label = c.dcText("label")
        detail = c.dcText("detail")
        minutes = c.dcNumber("min")
    }
}

/// GET /datacenter/night-timeline?date=
public struct NightTimelineReply: Decodable, Equatable, Sendable {
    public var date: String?
    public var source: String?
    public var startUnix: Double?
    public var epochS: Double?
    public var n: Int?
    /// One entry a minute; nil where nothing staged it.
    public var stages: [String?]
    /// hr, hrv, resp, bed_f, target_f, room_f, movement: one entry a minute, nil where unmeasured.
    public var series: [String: [Double?]]
    public var sources: [String: String]
    /// [cool edge, warm edge] of the comfort band in force
    public var bandF: [Double]?
    public var markers: [TimelineMarkerDTO]

    public init(date: String?, source: String?, startUnix: Double?, epochS: Double?, n: Int?,
                stages: [String?], series: [String: [Double?]], sources: [String: String] = [:],
                bandF: [Double]? = nil, markers: [TimelineMarkerDTO] = []) {
        self.date = date
        self.source = source
        self.startUnix = startUnix
        self.epochS = epochS
        self.n = n
        self.stages = stages
        self.series = series
        self.sources = sources
        self.bandF = bandF
        self.markers = markers
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        source = c.dcText("source")
        startUnix = c.dcNumber("start_unix")
        epochS = c.dcNumber("epoch_s")
        n = c.dcInt("n")
        bandF = c.dcNumbers("band_f")
        markers = c.dcList(TimelineMarkerDTO.self, "markers") ?? []
        var st: [String?] = []
        var numbers: [String: [Double?]] = [:]
        if let table = c.dcValue("series")?.object {
            for (key, value) in table {
                guard let items = value.array else { continue }
                if key == "stage" {
                    st = items.map { (v: JSONValue) -> String? in
                        if case .string(let s) = v { return s }
                        return nil
                    }
                } else {
                    numbers[key] = items.map { (v: JSONValue) -> Double? in v.number }
                }
            }
        }
        stages = st
        series = numbers
        var src: [String: String] = [:]
        if let table = c.dcValue("sources")?.object {
            for (key, value) in table {
                if case .string(let s) = value { src[key] = s }
            }
        }
        sources = src
    }
}

// MARK: - ready to draw

/// One point of a series. `run` changes where the data has a gap, so a line stops there.
public struct TimelinePoint: Equatable, Sendable, Identifiable {
    public var t: Date
    public var value: Double
    public var run: Int
    public var id: Double { t.timeIntervalSinceReferenceDate }

    public init(t: Date, value: Double, run: Int = 0) {
        self.t = t
        self.value = value
        self.run = run
    }
}

public struct TimelineMarker: Equatable, Sendable, Identifiable {
    public enum Kind: String, Sendable {
        case awakening, bed, event
    }

    public var id: Int
    /// When it happened.
    public var at: Date
    /// Where it sits on the night's axis (something logged before bed sits at the start).
    public var t: Date
    public var kind: Kind
    public var type: String
    public var label: String
    public var detail: String?
    public var minutes: Double?
    /// Minutes before getting into bed, for what was logged earlier in the evening.
    public var beforeBedMin: Double?

    /// SF Symbol for the marker.
    public var symbol: String {
        switch kind {
        case .awakening: return "eye.fill"
        case .bed:
            switch type {
            case "warmer", "warm", "hold_warmer": return "arrow.up.circle.fill"
            case "cooler", "cool", "hold_cooler": return "arrow.down.circle.fill"
            case "hold": return "pause.circle.fill"
            case "revert": return "arrow.uturn.backward.circle.fill"
            default: return "bed.double.fill"
            }
        case .event:
            switch type {
            case "meal": return "fork.knife"
            case "caffeine": return "cup.and.saucer.fill"
            case "alcohol": return "wineglass.fill"
            case "lights": return "lightbulb.fill"
            case "sound": return "ear.fill"
            default: return "circle.fill"
            }
        }
    }

    /// "Awake 3 min (cold)", "6 h 50 min before bed".
    public var whenNote: String? {
        guard let b = beforeBedMin, b >= 1 else { return nil }
        return DCFormat.minutes(b) + " before bed"
    }
}

public struct TimelineStats: Equatable, Sendable {
    public var low: Double
    public var high: Double
    public var mean: Double
    public var count: Int
}

public struct TimelineTick: Equatable, Sendable, Identifiable {
    public var date: Date
    /// 0...1 along the night
    public var fraction: Double
    public var id: Double { fraction }
}

/// The values at one minute of the night.
public struct TimelineReadout: Equatable, Sendable {
    public var index: Int
    public var time: Date
    public var stage: Stage?
    public var hr: Double?
    public var hrv: Double?
    public var resp: Double?
    public var bedF: Double?
    public var targetF: Double?
    public var roomF: Double?
    public var movement: Double?
    /// What happened at about this minute.
    public var markers: [TimelineMarker]
    /// One line per series the night has ("--" where this minute has no reading).
    public var lines: [LooseRow]
}

public enum TimelineReduce: Sendable {
    case mean, peak
}

/// A night ready for its charts: each series thinned for drawing, the full grid kept for the
/// readout.
public struct NightTimeline: Equatable, Sendable {
    public var date: String?
    public var start: Date
    public var end: Date
    public var epochS: Double
    public var count: Int
    public var segments: [StageSegment]
    public var hr: [TimelinePoint]
    public var hrv: [TimelinePoint]
    public var resp: [TimelinePoint]
    public var bed: [TimelinePoint]
    public var target: [TimelinePoint]
    public var room: [TimelinePoint]
    public var movement: [TimelinePoint]
    public var bandLow: Double?
    public var bandHigh: Double?
    public var markers: [TimelineMarker]
    /// whole hours along the axis
    public var ticks: [TimelineTick]
    public var stats: [String: TimelineStats]
    /// each lane's words, worked out once: "hr.range", "hr.spoken", "bed.range", "bed.spoken",
    /// "room.range", "room.spoken", "movement.spoken", "stages.spoken"
    public var words: [String: String]
    public var sources: [String: String]
    /// the full 1-minute grid
    public var stageGrid: [Stage?]
    public var grid: [String: [Double?]]

    public var hasStages: Bool { !segments.isEmpty }

    /// Where each awakening starts along the axis, 0...1.
    public var awakeFractions: [Double] {
        let span: Double = end.timeIntervalSince(start)
        guard span > 0 else { return [] }
        var out: [Double] = []
        for m in markers where m.kind == .awakening {
            out.append(max(0, min(1, m.t.timeIntervalSince(start) / span)))
        }
        return out
    }

    /// Something to draw.
    public var hasData: Bool {
        hasStages || !hr.isEmpty || !bed.isEmpty || !room.isEmpty || !movement.isEmpty || !target.isEmpty
    }
}

// MARK: - logic

public enum NightTimelineMath {
    /// Series the readout shows, in order: (key, label, unit).
    public static let readoutSeries: [(String, String, String)] = [
        ("hr", "Heart rate", "bpm"), ("hrv", "HRV", "ms"), ("resp", "Breathing", "/min"),
        ("bed_f", "Bed", "°F"), ("target_f", "Bed set to", "°F"), ("room_f", "Room", "°F"),
        ("movement", "Movement", ""),
    ]

    // MARK: thinning

    /// A 1-minute series as at most `maxPoints` chart points: the grid is cut into equal
    /// stretches and each becomes one point at its middle (the mean, or the peak for movement).
    /// Stretches nothing measured give no point; a gap longer than `maxGapS` starts a new run.
    public static func downsample(_ values: [Double?], start: Date, epochS: Double,
                                  maxPoints: Int = 600, reduce: TimelineReduce = .mean,
                                  maxGapS: Double = 900) -> [TimelinePoint] {
        let n: Int = values.count
        guard n > 0, epochS > 0 else { return [] }
        let cap: Int = max(1, maxPoints)
        let size: Int = max(1, Int((Double(n) / Double(cap)).rounded(.up)))
        let gap: Double = max(maxGapS, Double(size) * epochS * 1.5)
        let t0: Double = start.timeIntervalSince1970
        var out: [TimelinePoint] = []
        out.reserveCapacity(min(n, cap))
        var run: Int = 0
        var lastT: Double?
        var i: Int = 0
        while i < n {
            let end: Int = min(n, i + size)
            var sum: Double = 0
            var count: Int = 0
            var top: Double = -Double.infinity
            for j in i..<end {
                if let v = values[j], v.isFinite {
                    sum += v
                    count += 1
                    if v > top { top = v }
                }
            }
            if count > 0 {
                let mid: Double = Double(i) + Double(end - i - 1) / 2
                let t: Double = t0 + mid * epochS
                if let l = lastT, t - l > gap { run += 1 }
                let v: Double = reduce == .peak ? top : sum / Double(count)
                out.append(TimelinePoint(t: Date(timeIntervalSince1970: t), value: v, run: run))
                lastT = t
            }
            i = end
        }
        return out
    }

    /// Minute-by-minute stages as stretches of one stage. A minute nothing staged ends a stretch.
    public static func segments(_ stages: [Stage?], start: Date, epochS: Double) -> [StageSegment] {
        var out: [StageSegment] = []
        var i: Int = 0
        let n: Int = stages.count
        while i < n {
            guard let st = stages[i] else {
                i += 1
                continue
            }
            var j: Int = i + 1
            while j < n, stages[j] == st { j += 1 }
            let a: Date = start.addingTimeInterval(Double(i) * epochS)
            let b: Date = start.addingTimeInterval(Double(j) * epochS)
            out.append(StageSegment(start: a, end: b, stage: st))
            i = j
        }
        return out
    }

    public static func stats(_ values: [Double?]) -> TimelineStats? {
        var lo: Double = Double.infinity
        var hi: Double = -Double.infinity
        var sum: Double = 0
        var count: Int = 0
        for v in values {
            guard let x = v, x.isFinite else { continue }
            if x < lo { lo = x }
            if x > hi { hi = x }
            sum += x
            count += 1
        }
        guard count > 0 else { return nil }
        return TimelineStats(low: lo, high: hi, mean: sum / Double(count), count: count)
    }

    // MARK: the whole night

    /// The reply as a night ready to draw; nil when the box has no minute-by-minute record.
    public static func prepare(_ r: NightTimelineReply, maxPoints: Int = 600) -> NightTimeline? {
        guard let s0 = r.startUnix, s0 > 1e9 else { return nil }
        let epoch: Double = max(1, r.epochS ?? 60)
        var n: Int = max(r.n ?? 0, r.stages.count)
        for (_, v) in r.series { n = max(n, v.count) }
        // one night at most, whatever arrived
        n = min(n, Int(24 * 3600 / epoch))
        guard n > 0 else { return nil }
        let start: Date = Date(timeIntervalSince1970: s0)
        let end: Date = start.addingTimeInterval(Double(n) * epoch)

        var stageGrid: [Stage?] = r.stages.prefix(n).map { (s: String?) -> Stage? in
            guard let s else { return nil }
            return DataCenterMath.stage(.string(s))
        }
        if stageGrid.count < n {
            stageGrid += [Stage?](repeating: nil, count: n - stageGrid.count)
        }
        var grid: [String: [Double?]] = [:]
        var stats: [String: TimelineStats] = [:]
        for (key, values) in r.series {
            var v: [Double?] = Array(values.prefix(n))
            if v.count < n { v += [Double?](repeating: nil, count: n - v.count) }
            guard let st = NightTimelineMath.stats(v) else { continue }
            grid[key] = v
            stats[key] = st
        }
        func points(_ key: String, _ reduce: TimelineReduce = .mean) -> [TimelinePoint] {
            guard let v = grid[key] else { return [] }
            return downsample(v, start: start, epochS: epoch, maxPoints: maxPoints, reduce: reduce)
        }
        var bandLow: Double?
        var bandHigh: Double?
        if let b = r.bandF, b.count >= 2, b[0].isFinite, b[1].isFinite, b[1] >= b[0] {
            bandLow = b[0]
            bandHigh = b[1]
        }
        let segs: [StageSegment] = segments(stageGrid, start: start, epochS: epoch)
        let words: [String: String] = laneWords(stats: stats, segments: segs, hasTarget: grid["target_f"] != nil,
                                                bandLow: bandLow, bandHigh: bandHigh)
        return NightTimeline(date: r.date, start: start, end: end, epochS: epoch, count: n,
                             segments: segs,
                             hr: points("hr"), hrv: points("hrv"), resp: points("resp"),
                             bed: points("bed_f"), target: points("target_f"), room: points("room_f"),
                             movement: points("movement", .peak),
                             bandLow: bandLow, bandHigh: bandHigh,
                             markers: markers(r.markers, start: start, end: end),
                             ticks: ticks(start: start, end: end),
                             stats: stats, words: words, sources: r.sources, stageGrid: stageGrid, grid: grid)
    }

    /// Markers in time order, each placed on the night's axis.
    public static func markers(_ list: [TimelineMarkerDTO], start: Date, end: Date) -> [TimelineMarker] {
        var raw: [(Double, TimelineMarkerDTO)] = []
        for m in list {
            guard let t = m.tUnix, t.isFinite, t > 1e9 else { continue }
            raw.append((t, m))
        }
        raw.sort { (a: (Double, TimelineMarkerDTO), b: (Double, TimelineMarkerDTO)) -> Bool in a.0 < b.0 }
        var out: [TimelineMarker] = []
        for (i, pair) in raw.enumerated() {
            let at: Date = Date(timeIntervalSince1970: pair.0)
            var t: Date = at
            if t < start { t = start }
            if t > end { t = end }
            let m: TimelineMarkerDTO = pair.1
            let kind: TimelineMarker.Kind = TimelineMarker.Kind(rawValue: (m.kind ?? "").lowercased()) ?? .event
            let type: String = (m.type ?? "").lowercased()
            var before: Double?
            if at < start { before = (start.timeIntervalSince(at) / 60).rounded() }
            let label: String = m.label ?? DCKey.human(type.isEmpty ? kind.rawValue : type)
            out.append(TimelineMarker(id: i, at: at, t: t, kind: kind, type: type, label: label,
                                      detail: m.detail, minutes: m.minutes, beforeBedMin: before))
        }
        return out
    }

    // MARK: scrubbing

    /// The grid minute nearest a moment, kept inside the night.
    public static func index(at date: Date, in t: NightTimeline) -> Int {
        guard t.count > 0, t.epochS > 0 else { return 0 }
        let i: Int = Int((date.timeIntervalSince(t.start) / t.epochS).rounded(.down))
        return max(0, min(t.count - 1, i))
    }

    /// The grid minute at a fraction 0...1 of the axis (a finger's position).
    public static func index(atFraction f: Double, in t: NightTimeline) -> Int {
        guard t.count > 0, f.isFinite else { return 0 }
        let i: Int = Int((f * Double(t.count)).rounded(.down))
        return max(0, min(t.count - 1, i))
    }

    public static func date(at index: Int, in t: NightTimeline) -> Date {
        t.start.addingTimeInterval(Double(index) * t.epochS)
    }

    /// Where a moment sits along the axis, 0...1.
    public static func fraction(of date: Date, in t: NightTimeline) -> Double {
        let span: Double = t.end.timeIntervalSince(t.start)
        guard span > 0 else { return 0 }
        return max(0, min(1, date.timeIntervalSince(t.start) / span))
    }

    /// The reading at a minute, or the nearest one within `reach` minutes (the Pod's own series
    /// has a point every 5 minutes).
    public static func value(_ values: [Double?]?, at index: Int, reach: Int = 3) -> Double? {
        guard let v = values, index >= 0, index < v.count else { return nil }
        if let x = v[index] { return x }
        if reach < 1 { return nil }
        for d in 1...reach {
            if index - d >= 0, let x = v[index - d] { return x }
            if index + d < v.count, let x = v[index + d] { return x }
        }
        return nil
    }

    /// Everything at one minute.
    public static func readout(at index: Int, in t: NightTimeline) -> TimelineReadout {
        let i: Int = max(0, min(max(0, t.count - 1), index))
        let time: Date = date(at: i, in: t)
        let stage: Stage? = i < t.stageGrid.count ? t.stageGrid[i] : nil
        var lines: [LooseRow] = []
        if t.hasStages {
            lines.append(LooseRow(label: "Stage", value: stage?.label ?? "--"))
        }
        var found: [String: Double] = [:]
        for (key, label, unit) in readoutSeries {
            guard let series = t.grid[key] else { continue }
            let v: Double? = value(series, at: i)
            if let v { found[key] = v }
            lines.append(LooseRow(label: label, value: readoutText(key: key, value: v, unit: unit)))
        }
        // what happened within two minutes of here (or while an awakening lasted)
        let near: [TimelineMarker] = t.markers.filter { (m: TimelineMarker) -> Bool in
            let d: Double = time.timeIntervalSince(m.t)
            if m.kind == .awakening, let mins = m.minutes, d >= 0, d <= mins * 60 { return true }
            return abs(d) <= 120
        }
        return TimelineReadout(index: i, time: time, stage: stage, hr: found["hr"], hrv: found["hrv"],
                               resp: found["resp"], bedF: found["bed_f"], targetF: found["target_f"],
                               roomF: found["room_f"], movement: found["movement"], markers: near,
                               lines: lines)
    }

    static func readoutText(key: String, value: Double?, unit: String) -> String {
        guard let v = value else { return "--" }
        switch key {
        case "hr", "hrv": return DCFormat.number(v.rounded(), unit: unit)
        case "bed_f", "target_f", "room_f", "resp":
            return DCFormat.number((v * 10).rounded() / 10, unit: unit)
        default:
            return DCFormat.number((v * 100).rounded() / 100, unit: unit.isEmpty ? nil : unit)
        }
    }

    /// The readout as one sentence for VoiceOver (the time is added by the view, in the
    /// reader's own clock format).
    public static func spoken(_ r: TimelineReadout) -> String {
        var parts: [String] = []
        for line in r.lines where line.value != "--" {
            parts.append(line.label + " " + line.value)
        }
        for m in r.markers { parts.append(m.label) }
        return parts.isEmpty ? "no readings" : parts.joined(separator: ", ")
    }

    // MARK: words

    /// "48 to 71 bpm, average 55" for a chart's VoiceOver value.
    public static func laneSummary(_ s: TimelineStats?, unit: String) -> String {
        guard let s else { return "no data" }
        let lo: String = DCFormat.number((s.low * 10).rounded() / 10)
        let hi: String = DCFormat.number((s.high * 10).rounded() / 10, unit: unit.isEmpty ? nil : unit)
        let mean: String = DCFormat.number((s.mean * 10).rounded() / 10)
        return lo + " to " + hi + ", average " + mean
    }

    /// "48–71 bpm" beside a lane's title.
    public static func laneRange(_ s: TimelineStats?, unit: String) -> String {
        guard let s else { return "" }
        let lo: String = DCFormat.number(s.low.rounded())
        let hi: String = DCFormat.number(s.high.rounded(), unit: unit.isEmpty ? nil : unit)
        return lo == DCFormat.number(s.high.rounded()) ? hi : lo + "–" + hi
    }

    /// Every lane's title detail and VoiceOver sentence.
    public static func laneWords(stats: [String: TimelineStats], segments: [StageSegment], hasTarget: Bool,
                                 bandLow: Double?, bandHigh: Double?) -> [String: String] {
        var w: [String: String] = [:]
        w["stages.spoken"] = stageSummary(segments)
        w["hr.range"] = laneRange(stats["hr"], unit: "bpm")
        w["hr.spoken"] = laneSummary(stats["hr"], unit: "bpm")
        w["room.range"] = laneRange(stats["room_f"], unit: "°F")
        w["room.spoken"] = laneSummary(stats["room_f"], unit: "°F")
        // the bed: its surface, what it was set to (dashed), your band (shaded)
        var detail: [String] = []
        var spoken: [String] = []
        let surface: String = laneRange(stats["bed_f"], unit: "°F")
        if !surface.isEmpty { detail.append(surface) }
        if stats["bed_f"] != nil { spoken.append("surface " + laneSummary(stats["bed_f"], unit: "°F")) }
        if hasTarget {
            detail.append("dashed: set to")
            spoken.append("set to " + laneSummary(stats["target_f"], unit: "°F"))
        }
        if let lo = bandLow, let hi = bandHigh {
            detail.append("shaded: your band")
            spoken.append("your comfort band " + DCFormat.number(lo) + " to " + DCFormat.number(hi, unit: "°F"))
        }
        w["bed.range"] = detail.joined(separator: " · ")
        w["bed.spoken"] = spoken.isEmpty ? "no data" : spoken.joined(separator: ", ")
        if let m = stats["movement"] {
            let peak: String = DCFormat.number((m.high * 100).rounded() / 100)
            let mean: String = DCFormat.number((m.mean * 100).rounded() / 100)
            w["movement.spoken"] = "peak " + peak + ", average " + mean
        } else {
            w["movement.spoken"] = "no data"
        }
        return w
    }

    /// Minutes in each stage as one sentence: "Deep 1 h 50 min, REM 1 h 36 min, ...".
    public static func stageSummary(_ segments: [StageSegment]) -> String {
        let totals: [Stage: Double] = Hypnogram.totals(segments)
        let order: [Stage] = [.deep, .rem, .light, .awake]
        var parts: [String] = []
        for st in order {
            if let m = totals[st], m >= 0.5 { parts.append(st.label + " " + DCFormat.minutes(m)) }
        }
        return parts.isEmpty ? "no stages" : parts.joined(separator: ", ")
    }

    /// Whole hours along the axis, at most `maxTicks` of them.
    public static func ticks(start: Date, end: Date, maxTicks: Int = 5,
                             calendar: Calendar = .current) -> [TimelineTick] {
        let span: Double = end.timeIntervalSince(start)
        guard span > 0 else { return [] }
        var want = DateComponents()
        want.minute = 0
        want.second = 0
        guard let first = calendar.nextDate(after: start.addingTimeInterval(-1), matching: want,
                                            matchingPolicy: .nextTime) else { return [] }
        let hours: Int = Int((end.timeIntervalSince(first) / 3600).rounded(.down)) + 1
        guard hours > 0 else { return [] }
        let stride: Int = max(1, Int((Double(hours) / Double(max(1, maxTicks))).rounded(.up)))
        var out: [TimelineTick] = []
        var k: Int = 0
        while k < hours {
            let d: Date = first.addingTimeInterval(Double(k) * 3600)
            if d <= end {
                out.append(TimelineTick(date: d, fraction: d.timeIntervalSince(start) / span))
            }
            k += stride
        }
        return out
    }

    // MARK: an older box

    /// The same night from GET /nights/{date}/samples, for a box without the timeline endpoint:
    /// stages, heart rate, HRV, bed and room on a 1-minute grid, and the awakenings as markers.
    public static func reply(fromSamples samples: [NightSample], date: String?,
                             awakenings: [NightAwakening] = [], base: Date? = nil) -> NightTimelineReply {
        var rows: [(Double, NightSample)] = []
        for s in samples {
            guard let d = Hypnogram.date(s.ts) else { continue }
            rows.append((d.timeIntervalSince1970, s))
        }
        rows.sort { (a: (Double, NightSample), b: (Double, NightSample)) -> Bool in a.0 < b.0 }
        guard !rows.isEmpty else {
            return NightTimelineReply(date: date, source: nil, startUnix: nil, epochS: 60, n: 0,
                                      stages: [], series: [:])
        }
        // a stray stamp (a clock reset) must not stretch the night over years
        let mid: Double = rows[rows.count / 2].0
        rows = rows.filter { (r: (Double, NightSample)) -> Bool in abs(r.0 - mid) <= 16 * 3600 }
        let start: Double = (rows[0].0 / 60).rounded(.down) * 60
        let last: Double = rows[rows.count - 1].0
        let n: Int = min(24 * 60, Int(((last - start) / 60).rounded(.down)) + 1)
        var stages: [String?] = [String?](repeating: nil, count: n)
        var sums: [String: [Double]] = [:]
        var counts: [String: [Int]] = [:]
        let keys: [String] = ["hr", "hrv", "bed_f", "room_f"]
        for k in keys {
            sums[k] = [Double](repeating: 0, count: n)
            counts[k] = [Int](repeating: 0, count: n)
        }
        for (t, s) in rows {
            let i: Int = Int(((t - start) / 60).rounded(.down))
            guard i >= 0, i < n else { continue }
            if let st = s.stage?.lowercased(), st != "unknown", !st.isEmpty {
                // an awake reading inside the minute wins, as on the box
                if stages[i] != "awake" { stages[i] = st }
            }
            let vals: [(String, Double?)] = [("hr", s.heartRate), ("hrv", s.hrv),
                                             ("bed_f", s.bedTempF), ("room_f", s.roomTempF)]
            for (k, v) in vals {
                guard let x = v, x.isFinite, x > 0 else { continue }
                sums[k]?[i] += x
                counts[k]?[i] += 1
            }
        }
        var series: [String: [Double?]] = [:]
        for k in keys {
            guard let sm = sums[k], let ct = counts[k] else { continue }
            var col: [Double?] = [Double?](repeating: nil, count: n)
            var any: Bool = false
            for i in 0..<n where ct[i] > 0 {
                col[i] = sm[i] / Double(ct[i])
                any = true
            }
            if any { series[k] = col }
        }
        var marks: [TimelineMarkerDTO] = []
        for a in awakenings {
            guard let at = DataCenterMath.moment(a.t, base: base) else { continue }
            var label: String = "Awake"
            if let m = a.min { label += " " + DCFormat.minutes(m) }
            if let c = a.cause, c != "unknown", !c.isEmpty { label += " (" + c + ")" }
            marks.append(TimelineMarkerDTO(tUnix: at.timeIntervalSince1970, kind: "awakening",
                                           type: a.cause ?? "unknown", label: label,
                                           detail: a.evidence, minutes: a.min))
        }
        return NightTimelineReply(date: date, source: "samples", startUnix: start, epochS: 60, n: n,
                                  stages: stages, series: series, markers: marks)
    }
}

// MARK: - endpoint

public extension APIClient {
    /// `date` "YYYY-MM-DD"; nil: the latest night. Decoded off the main actor.
    func nightTimeline(date: String? = nil) async throws -> NightTimelineReply {
        var path = "/datacenter/night-timeline"
        if let d = date, !d.isEmpty { path += "?date=" + d }
        return try decode(NightTimelineReply.self, try await request("GET", path))
    }
}
