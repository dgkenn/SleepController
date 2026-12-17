import Charts
import SwiftUI

// A night on ONE time axis: stages, heart rate, the bed's surface with what it was set to and
// your comfort band, the room, and movement, stacked so the same minute lines up down the
// screen. Markers show when you woke (and why), what the bed did, and what you logged. Drag
// across the charts, tap them, or move the slider: the readout shows every value at that minute.
//
// How it stays light: each lane is an Equatable view of points prepared off the main actor
// (Shared/NightTimeline.swift, at most 600 a series), so scrubbing redraws only the readout
// and one thin line laid over the stack, never a chart. The lanes hide their own axes, so every
// plot is exactly as wide as the stack and a finger's position maps straight to a minute.
// Accessibility: each lane is one element with a summary; the slider is the scrubber for
// VoiceOver (its value is the whole readout); the list of markers has full-size rows.

enum TimelineColors {
    static func marker(_ m: TimelineMarker) -> Color {
        switch m.kind {
        case .awakening: return Theme.warm
        case .bed: return Theme.moon
        case .event: return Theme.cool
        }
    }

    /// Which of the strip's three rows a marker sits in.
    static func row(_ m: TimelineMarker) -> CGFloat {
        switch m.kind {
        case .awakening: return 0
        case .bed: return 16
        case .event: return 32
        }
    }
}

/// The whole timeline: readout, the aligned lanes, the hours, the scrubber, the markers.
struct NightTimelineCard: View {
    let timeline: NightTimeline
    /// the minute being read; nil until you touch it (then the middle of the night shows)
    @State private var scrub: Int?

    var body: some View {
        let _ = PerfProbe.render("NightTimelineCard")
        let t: NightTimeline = timeline
        let index: Int = min(max(0, scrub ?? t.count / 2), max(0, t.count - 1))
        let readout: TimelineReadout = NightTimelineMath.readout(at: index, in: t)
        let fraction: Double = (Double(index) + 0.5) / Double(max(1, t.count))
        let clock: String = readout.time.formatted(date: .omitted, time: .shortened)
        let spoken: String = clock + ", " + NightTimelineMath.spoken(readout)
        Card {
            SectionLabel(text: "The night, minute by minute")
            TimelineReadoutView(readout: readout, clock: clock)
            TimelineStack(timeline: t, fraction: fraction) { (f: Double) in
                scrub = NightTimelineMath.index(atFraction: f, in: t)
            }
            TimelineAxisRow(ticks: t.ticks)
                .equatable()
            TimelineScrubSlider(count: t.count, index: index, spoken: spoken) { (i: Int) in
                scrub = i
            }
            TimelineMarkerList(markers: t.markers) { (m: TimelineMarker) in
                scrub = NightTimelineMath.index(at: m.t, in: t)
            }
        }
    }
}

/// Every value at the minute being read. It keeps its shape while you scrub (a line per series
/// the night has), so the charts do not move under your finger.
struct TimelineReadoutView: View {
    let readout: TimelineReadout
    let clock: String

    var body: some View {
        let _ = PerfProbe.render("TimelineReadoutView")
        let lines: [LooseRow] = readout.lines
        let here: [TimelineMarker] = readout.markers
        VStack(alignment: .leading, spacing: 6) {
            Text(clock)
                .font(.headline.monospacedDigit())
            MetricTileGrid {
                ForEach(lines) { (l: LooseRow) in
                    TimelineReadoutCell(label: l.label, value: l.value)
                }
            }
            ForEach(here) { (m: TimelineMarker) in
                Label(m.label, systemImage: m.symbol)
                    .font(.caption)
                    .foregroundStyle(TimelineColors.marker(m))
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10)
        .background(Color.white.opacity(0.06), in: RoundedRectangle(cornerRadius: 12))
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Reading at " + clock)
        .accessibilityValue(NightTimelineMath.spoken(readout))
        .accessibilityIdentifier("timeline.readout")
    }
}

struct TimelineReadoutCell: View {
    let label: String
    let value: String

    var body: some View {
        let _ = PerfProbe.render("TimelineReadoutCell")
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(label).font(.caption).foregroundStyle(.secondary)
                Spacer(minLength: 4)
                Text(value).font(.caption.weight(.semibold).monospacedDigit())
            }
            VStack(alignment: .leading, spacing: 1) {
                Text(label).font(.caption).foregroundStyle(.secondary)
                Text(value).font(.caption.weight(.semibold).monospacedDigit())
            }
        }
    }
}

/// The lanes, one above the other on the same axis, with the scrub line laid over all of them.
struct TimelineStack: View {
    let timeline: NightTimeline
    let fraction: Double
    let onScrub: (Double) -> Void

    var body: some View {
        let _ = PerfProbe.render("TimelineStack")
        let t: NightTimeline = timeline
        let w: [String: String] = t.words
        VStack(alignment: .leading, spacing: 10) {
            if !t.markers.isEmpty {
                TimelineMarkerStrip(markers: t.markers, start: t.start, end: t.end)
                    .equatable()
            }
            if t.hasStages {
                TimelineStageLane(segments: t.segments, start: t.start, end: t.end,
                                  spoken: w["stages.spoken"] ?? "")
                    .equatable()
            }
            if !t.hr.isEmpty {
                TimelineLineLane(title: "Heart rate", detail: w["hr.range"] ?? "",
                                 points: t.hr, dashed: [], bandLow: nil, bandHigh: nil,
                                 start: t.start, end: t.end, color: Theme.warm, height: 84,
                                 spoken: w["hr.spoken"] ?? "")
                    .equatable()
            }
            if !t.bed.isEmpty || !t.target.isEmpty {
                TimelineLineLane(title: "Bed", detail: w["bed.range"] ?? "",
                                 points: t.bed, dashed: t.target, bandLow: t.bandLow, bandHigh: t.bandHigh,
                                 start: t.start, end: t.end, color: Theme.warm, height: 96,
                                 spoken: w["bed.spoken"] ?? "")
                    .equatable()
            }
            if !t.room.isEmpty {
                TimelineLineLane(title: "Room", detail: w["room.range"] ?? "",
                                 points: t.room, dashed: [], bandLow: nil, bandHigh: nil,
                                 start: t.start, end: t.end, color: Theme.cool, height: 60,
                                 spoken: w["room.spoken"] ?? "")
                    .equatable()
            }
            if !t.movement.isEmpty {
                TimelineMovementLane(points: t.movement, start: t.start, end: t.end,
                                     spoken: w["movement.spoken"] ?? "")
                    .equatable()
            }
        }
        .overlay {
            TimelineScrubLayer(fraction: fraction, awake: t.awakeFractions, onScrub: onScrub)
        }
    }
}

struct TimelineLaneTitle: View {
    let title: String
    let detail: String

    var body: some View {
        let _ = PerfProbe.render("TimelineLaneTitle")
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .firstTextBaseline) {
                Text(title).font(.caption.weight(.semibold))
                Spacer(minLength: 6)
                Text(detail).font(.caption2).foregroundStyle(.secondary)
            }
            VStack(alignment: .leading, spacing: 1) {
                Text(title).font(.caption.weight(.semibold))
                Text(detail).font(.caption2).foregroundStyle(.secondary)
            }
        }
        .accessibilityHidden(true)
    }
}

/// Sleep stages: awake at the top, deep at the bottom.
struct TimelineStageLane: View, Equatable {
    let segments: [StageSegment]
    let start: Date
    let end: Date
    let spoken: String

    var body: some View {
        let _ = PerfProbe.render("TimelineStageLane")
        let lanes: [String] = [Stage.awake.label, Stage.rem.label, Stage.light.label, Stage.deep.label]
        VStack(alignment: .leading, spacing: 3) {
            TimelineLaneTitle(title: "Stages", detail: "awake on top · deep at the bottom")
            Chart(segments) { (s: StageSegment) in
                RectangleMark(xStart: .value("Start", s.start), xEnd: .value("End", s.end),
                              y: .value("Stage", s.stage.label))
                    .foregroundStyle(HypnogramCard.color(s.stage))
                    .cornerRadius(2)
            }
            .chartYScale(domain: lanes)
            .chartXScale(domain: start...end)
            .chartXAxis {
                AxisMarks(values: .stride(by: .hour)) { _ in
                    AxisGridLine()
                }
            }
            .chartYAxis(.hidden)
            .chartLegend(.hidden)
            .frame(height: 96)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Sleep stages")
            .accessibilityValue(spoken)
        }
    }
}

/// One measure over the night: a line, an optional dashed second line (what the bed was set
/// to) and an optional shaded band (your comfort range).
struct TimelineLineLane: View, Equatable {
    let title: String
    let detail: String
    let points: [TimelinePoint]
    let dashed: [TimelinePoint]
    let bandLow: Double?
    let bandHigh: Double?
    let start: Date
    let end: Date
    let color: Color
    let height: CGFloat
    let spoken: String

    var body: some View {
        let _ = PerfProbe.render("TimelineLineLane")
        let lo: Double? = bandLow
        let hi: Double? = bandHigh
        let from: Date = start
        let to: Date = end
        let tint: Color = color
        VStack(alignment: .leading, spacing: 3) {
            TimelineLaneTitle(title: title, detail: detail)
            Chart {
                if let a = lo, let b = hi {
                    RectangleMark(xStart: .value("From", from), xEnd: .value("To", to),
                                  yStart: .value("Low", a), yEnd: .value("High", b))
                        .foregroundStyle(Theme.cool.opacity(0.13))
                }
                ForEach(dashed) { (p: TimelinePoint) in
                    LineMark(x: .value("Time", p.t), y: .value("Set to", p.value),
                             series: .value("Run", "set \(p.run)"))
                        .foregroundStyle(Theme.moon)
                        .lineStyle(StrokeStyle(lineWidth: 1.2, dash: [4, 3]))
                        .interpolationMethod(.stepEnd)
                }
                ForEach(points) { (p: TimelinePoint) in
                    LineMark(x: .value("Time", p.t), y: .value("Value", p.value),
                             series: .value("Run", "value \(p.run)"))
                        .foregroundStyle(tint)
                        .lineStyle(StrokeStyle(lineWidth: 1.6))
                        .interpolationMethod(.monotone)
                }
            }
            .chartYScale(domain: .automatic(includesZero: false))
            .chartXScale(domain: from...to)
            .chartXAxis {
                AxisMarks(values: .stride(by: .hour)) { _ in
                    AxisGridLine()
                }
            }
            .chartYAxis(.hidden)
            .chartLegend(.hidden)
            .frame(height: height)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(title)
            .accessibilityValue(spoken)
        }
    }
}

/// Movement: a thin bar per stretch, as tall as its strongest minute.
struct TimelineMovementLane: View, Equatable {
    let points: [TimelinePoint]
    let start: Date
    let end: Date
    let spoken: String

    var body: some View {
        let _ = PerfProbe.render("TimelineMovementLane")
        VStack(alignment: .leading, spacing: 3) {
            TimelineLaneTitle(title: "Movement", detail: "taller: more movement")
            Chart(points) { (p: TimelinePoint) in
                RuleMark(x: .value("Time", p.t), yStart: .value("None", 0.0),
                         yEnd: .value("Movement", p.value))
                    .foregroundStyle(Theme.mid.opacity(0.85))
                    .lineStyle(StrokeStyle(lineWidth: 1))
            }
            .chartXScale(domain: start...end)
            .chartXAxis {
                AxisMarks(values: .stride(by: .hour)) { _ in
                    AxisGridLine()
                }
            }
            .chartYAxis(.hidden)
            .chartLegend(.hidden)
            .frame(height: 50)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Movement")
            .accessibilityValue(spoken)
        }
    }
}

/// Glyphs along the axis: awakenings on top, what the bed did under them, what you logged at
/// the bottom. The list under the charts says each one in words.
struct TimelineMarkerStrip: View, Equatable {
    let markers: [TimelineMarker]
    let start: Date
    let end: Date

    var body: some View {
        let _ = PerfProbe.render("TimelineMarkerStrip")
        let span: Double = end.timeIntervalSince(start)
        let from: Date = start
        GeometryReader { (geo: GeometryProxy) in
            let w: CGFloat = geo.size.width
            ZStack(alignment: .topLeading) {
                ForEach(markers) { (m: TimelineMarker) in
                    let f: Double = span > 0 ? m.t.timeIntervalSince(from) / span : 0
                    let x: CGFloat = min(max(0, CGFloat(f) * w - 7), max(0, w - 14))
                    Image(systemName: m.symbol)
                        .font(.system(size: 11))
                        .foregroundStyle(TimelineColors.marker(m))
                        .frame(width: 14, height: 14)
                        .offset(x: x, y: TimelineColors.row(m))
                }
            }
        }
        .frame(height: 46)
        .accessibilityHidden(true)
    }
}

/// The line at the minute being read, faint lines where you woke, and the touch that moves it:
/// a tap, or a sideways drag (an up-and-down drag still scrolls the page).
struct TimelineScrubLayer: View {
    let fraction: Double
    let awake: [Double]
    let onScrub: (Double) -> Void

    var body: some View {
        let _ = PerfProbe.render("TimelineScrubLayer")
        let at: CGFloat = CGFloat(fraction)
        let wakes: [Double] = awake
        let move: (Double) -> Void = onScrub
        GeometryReader { (geo: GeometryProxy) in
            let w: CGFloat = max(1, geo.size.width)
            let h: CGFloat = geo.size.height
            ZStack(alignment: .topLeading) {
                ForEach(wakes.indices, id: \.self) { (i: Int) in
                    Rectangle()
                        .fill(Theme.warm.opacity(0.22))
                        .frame(width: 1, height: h)
                        .offset(x: CGFloat(wakes[i]) * w)
                }
                Rectangle()
                    .fill(Color.white.opacity(0.9))
                    .frame(width: 1.5, height: h)
                    .offset(x: min(max(0, at * w - 0.75), max(0, w - 1.5)))
                Color.clear
                    .contentShape(Rectangle())
                    .gesture(
                        SpatialTapGesture().onEnded { (v: SpatialTapGesture.Value) in
                            move(Double(v.location.x / w))
                        }
                    )
                    .simultaneousGesture(
                        DragGesture(minimumDistance: 12).onChanged { (g: DragGesture.Value) in
                            let dx: CGFloat = abs(g.translation.width)
                            let dy: CGFloat = abs(g.translation.height)
                            if dx > dy { move(Double(g.location.x / w)) }
                        }
                    )
            }
        }
        .accessibilityHidden(true)
    }
}

/// The hours under the lanes.
struct TimelineAxisRow: View, Equatable {
    let ticks: [TimelineTick]

    var body: some View {
        let _ = PerfProbe.render("TimelineAxisRow")
        GeometryReader { (geo: GeometryProxy) in
            let w: CGFloat = geo.size.width
            ZStack(alignment: .topLeading) {
                ForEach(ticks) { (t: TimelineTick) in
                    Text(t.date.formatted(.dateTime.hour()))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .fixedSize()
                        .frame(width: 60, alignment: .leading)
                        .offset(x: min(CGFloat(t.fraction) * w, max(0, w - 60)))
                }
            }
        }
        .frame(height: 16)
        // the hours are a guide beside the readout's own clock: they stay small enough to fit
        .dynamicTypeSize(...DynamicTypeSize.xLarge)
        .accessibilityHidden(true)
    }
}

/// The scrubber anyone can use: a slider a minute a step. VoiceOver reads the whole readout as
/// its value.
struct TimelineScrubSlider: View {
    let count: Int
    let index: Int
    let spoken: String
    let onChange: (Int) -> Void

    var body: some View {
        let _ = PerfProbe.render("TimelineScrubSlider")
        let top: Double = Double(max(1, count - 1))
        let current: Double = Double(index)
        let change: (Int) -> Void = onChange
        let value = Binding<Double>(
            get: { () -> Double in current },
            set: { (v: Double) in change(Int(v.rounded())) }
        )
        Slider(value: value, in: 0...top, step: 1) {
            Text("Minute of the night")
        }
        .tint(Theme.moon)
        .frame(minHeight: 44)
        .accessibilityLabel("Minute of the night")
        .accessibilityValue(spoken)
        .accessibilityIdentifier("timeline.scrub")
    }
}

/// Every marker in words; a row moves the readout to that moment.
struct TimelineMarkerList: View {
    let markers: [TimelineMarker]
    let onPick: (TimelineMarker) -> Void
    @State private var showAll = false

    var body: some View {
        let _ = PerfProbe.render("TimelineMarkerList")
        let all: [TimelineMarker] = markers
        let list: [TimelineMarker] = showAll ? all : Array(all.prefix(8))
        let pick: (TimelineMarker) -> Void = onPick
        if !all.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                SectionLabel(text: "What happened")
                ForEach(list) { (m: TimelineMarker) in
                    Button {
                        pick(m)
                    } label: {
                        TimelineMarkerRow(marker: m)
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("timeline.marker.\(m.id)")
                }
                if all.count > 8 {
                    Button(showAll ? "Show fewer" : "Show all \(all.count)") {
                        showAll.toggle()
                    }
                    .font(.footnote)
                    .frame(minHeight: 44)
                    .accessibilityIdentifier("timeline.markers.more")
                }
            }
        }
    }
}

struct TimelineMarkerRow: View {
    let marker: TimelineMarker

    var body: some View {
        let _ = PerfProbe.render("TimelineMarkerRow")
        let m: TimelineMarker = marker
        let when: String = m.at.formatted(date: .omitted, time: .shortened)
        let under: String? = TimelineMarkerRow.under(m)
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Image(systemName: m.symbol)
                .foregroundStyle(TimelineColors.marker(m))
                .frame(width: 22)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(when + "  " + m.label)
                    .font(.subheadline)
                    .fixedSize(horizontal: false, vertical: true)
                if let u = under {
                    Text(u)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 0)
        }
        .frame(minHeight: 44)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
        .accessibilityHint("Moves the readout to this moment")
    }

    static func under(_ m: TimelineMarker) -> String? {
        var parts: [String] = []
        if let w = m.whenNote { parts.append(w) }
        if let d = m.detail, !d.isEmpty { parts.append(d) }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }
}

/// A night's timeline wherever a night is shown: the card, a spinner while it loads, the plain
/// hypnogram when only that is known, or an honest "no minute-by-minute record".
struct NightTimelineSection: View {
    let date: String
    let report: LastNightReport?
    let segments: [StageSegment]

    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("NightTimelineSection")
        let t: NightTimeline? = store.timelines[date]
        let load: DataCenterStore.Load = store.state("timeline." + date)
        let waiting: Bool = load == .loading || load == .idle
        if let t, t.hasData {
            NightTimelineCard(timeline: t)
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("night.timeline")
        } else if waiting {
            Card {
                SectionLabel(text: "The night, minute by minute")
                ProgressView().frame(maxWidth: .infinity, minHeight: 120)
            }
        } else if let r = report, !segments.isEmpty {
            HypnogramCard(report: r, segments: segments)
        } else {
            Card {
                SectionLabel(text: "The night, minute by minute")
                Text("No minute-by-minute record for this night: only its totals are on the bed's computer.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        }
        if let why = load.failure {
            ErrorBanner(text: why)
        }
    }
}
