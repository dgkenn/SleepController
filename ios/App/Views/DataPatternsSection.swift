import SwiftUI

// Data tab, Trends > Patterns: the deviation grid, the nights stacked on one clock and this
// week against your last four. Each card loads on its own (the Trends page never waits for
// them) and says why when it has nothing. Every chart is a Canvas drawn with LaneDraw; there are
// no gestures on any of them.

/// The Patterns area: three cards, each with its own loading and waiting state.
struct DataPatternsSection: View {
    var body: some View {
        let _ = PerfProbe.render("DataPatternsSection")
        VStack(alignment: .leading, spacing: 16) {
            Text("Patterns").font(.title3.weight(.semibold))
            DeviationGridCard()
            StackedNightsCard()
            WeekStripsCard()
        }
    }
}

/// What a Patterns card shows while it has no picture: a spinner, or one quiet line why.
struct PatternNote: View {
    let name: String
    let load: DataCenterStore.Load
    let hasData: Bool
    let waiting: String

    var body: some View {
        let _ = PerfProbe.render("PatternNote")
        switch load {
        case .loading where !hasData:
            ProgressView().frame(maxWidth: .infinity, minHeight: 60)
        case .failed(let why):
            ErrorBanner(text: why)
        default:
            if !hasData {
                Card {
                    Text(waiting).font(.footnote).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .accessibilityIdentifier("data.patterns.waiting." + name)
            }
        }
    }
}

// MARK: deviation grid

struct DeviationGridCard: View {
    private var store: DataCenterStore { DataCenterStore.shared }
    @State private var showAll = false
    private static let fewRows = 10

    var body: some View {
        let _ = PerfProbe.render("DeviationGridCard")
        let layout: DeviationLayout? = store.deviationLayout
        let usable: DeviationLayout? = (layout?.isEmpty ?? true) ? nil : layout
        VStack(alignment: .leading, spacing: 8) {
            if let l = usable {
                let rows: [DeviationLayoutRow] = showAll ? l.rows : Array(l.rows.prefix(Self.fewRows))
                Card {
                    SectionLabel(text: "Nights against your usual")
                    DeviationDatesHeader(layout: l).equatable()
                    ForEach(rows) { (r: DeviationLayoutRow) in
                        DeviationRowLink(row: r, columns: l.columnCount,
                                         kind: store.deviationKinds[r.key] ?? "")
                    }
                    if l.rows.count > Self.fewRows {
                        Button {
                            showAll.toggle()
                        } label: {
                            Text(showAll ? "Show fewer" : "Show all \(l.rows.count) measures")
                                .font(.subheadline.weight(.medium))
                                .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityIdentifier("data.patterns.grid.more")
                    }
                    Text("Each square is a night. Orange: further from your usual on the less favourable side. Green: on the favourable side. Grey: usual or no reading.")
                        .font(.caption2).foregroundStyle(.secondary)
                }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("data.patterns.grid")
            } else {
                PatternNote(name: "grid", load: store.state("deviations"), hasData: false,
                            waiting: "The grid of nights against your usual needs a few weeks of nights.")
            }
        }
        .task { await DataCenterStore.shared.loadDeviations() }
    }
}

/// The date labels over the grid's columns, and a mark over the nights with most unusual readings.
struct DeviationDatesHeader: View, Equatable {
    let layout: DeviationLayout

    var body: some View {
        let l: DeviationLayout = layout
        Canvas { (ctx: inout GraphicsContext, size: CGSize) in
            let plotX: CGFloat = DeviationRowLink.titleWidth + 6
            let w: CGFloat = max(1, size.width - plotX)
            let colW: CGFloat = w / CGFloat(max(1, l.columnCount))
            for d in l.dateLabels {
                let x: CGFloat = plotX + (CGFloat(d.column) + 0.5) * colW
                let t = Text(d.text).font(.caption2).foregroundColor(.secondary)
                let anchor: UnitPoint = d.column == 0 ? .leading : (d.column == l.columnCount - 1 ? .trailing : .center)
                ctx.draw(t, at: CGPoint(x: x, y: 6), anchor: anchor)
            }
            for c in l.worstColumns {
                let x: CGFloat = plotX + (CGFloat(c) + 0.5) * colW
                var tri = Path()
                tri.move(to: CGPoint(x: x - 3, y: size.height))
                tri.addLine(to: CGPoint(x: x + 3, y: size.height))
                tri.addLine(to: CGPoint(x: x, y: size.height - 5))
                tri.closeSubpath()
                ctx.fill(tri, with: .color(Color.orange))
            }
        }
        .frame(height: 20)
        .accessibilityHidden(true)
    }
}

/// One measure's row of nights; opens the measure's detail.
struct DeviationRowLink: View {
    let row: DeviationLayoutRow
    let columns: Int
    let kind: String

    static let titleWidth: CGFloat = 104

    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("DeviationRowLink")
        let points: [DayPoint] = store.trendPoints[row.key] ?? []
        NavigationLink {
            MetricDetailView(key: row.key, title: row.title, unit: nil, initialPoints: points,
                             initialBaseline: nil, trend: nil, marker: nil,
                             fetchSeries: kind == "biomarker")
        } label: {
            HStack(spacing: 6) {
                Text(row.title).font(.caption).lineLimit(1)
                    .frame(width: Self.titleWidth, alignment: .leading)
                DeviationCells(row: row).equatable().frame(height: 16)
            }
            .frame(minHeight: 28)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(row.title)
        .accessibilityValue(row.spoken)
        .accessibilityIdentifier("data.patterns.grid.row." + row.key)
    }
}

struct DeviationCells: View, Equatable {
    let row: DeviationLayoutRow

    private static func fill(_ c: DeviationLayoutCell) -> Color {
        switch c.tone {
        case .attention: return Color.orange.opacity(0.35 + 0.65 * min(1, max(0, c.intensity)))
        case .good: return Theme.good.opacity(0.35 + 0.65 * min(1, max(0, c.intensity)))
        case .usual: return Color.white.opacity(0.12)
        case .none: return Color.clear
        }
    }

    var body: some View {
        let cells: [DeviationLayoutCell] = row.cells
        Canvas { (ctx: inout GraphicsContext, size: CGSize) in
            let n: Int = max(1, cells.count)
            let w: CGFloat = size.width / CGFloat(n)
            for (i, c) in cells.enumerated() {
                let rect = CGRect(x: CGFloat(i) * w + 0.5, y: 1, width: max(1, w - 1), height: size.height - 2)
                if c.tone == .none {
                    ctx.stroke(Path(rect), with: .color(Color.white.opacity(0.08)), lineWidth: 0.5)
                } else {
                    ctx.fill(Path(roundedRect: rect, cornerRadius: 1.5), with: .color(Self.fill(c)))
                }
            }
        }
    }
}

// MARK: nights stacked

struct StackedNightsCard: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("StackedNightsCard")
        let layout: StackedNightLayout? = store.stackedLayout
        let usable: StackedNightLayout? = (layout?.isEmpty ?? true) ? nil : layout
        VStack(alignment: .leading, spacing: 8) {
            if let l = usable {
                Card {
                    SectionLabel(text: "Your nights on one clock")
                    StackedNightsChart(layout: l)
                        .equatable()
                        .frame(height: CGFloat(l.rows.count) * 18 + 22)
                        .accessibilityElement(children: .ignore)
                        .accessibilityLabel("Nights on one clock")
                        .accessibilityValue(l.spoken)
                    HStack(spacing: 10) {
                        StackedLegend(color: HypnogramCard.color(.deep), text: "Deep")
                        StackedLegend(color: HypnogramCard.color(.rem), text: "REM")
                        StackedLegend(color: HypnogramCard.color(.light), text: "Light")
                        StackedLegend(color: Theme.warm, text: "Awake")
                    }
                    if let s = l.summary, !s.isEmpty {
                        Text(s).font(.footnote).fixedSize(horizontal: false, vertical: true)
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("data.patterns.nights")
            } else {
                PatternNote(name: "nights", load: store.state("stacked"), hasData: false,
                            waiting: "Your nights on one clock need a few recorded nights.")
            }
        }
        .task { await DataCenterStore.shared.loadStacked() }
    }
}

struct StackedLegend: View {
    let color: Color
    let text: String

    var body: some View {
        HStack(spacing: 4) {
            Circle().fill(color).frame(width: 7, height: 7).accessibilityHidden(true)
            Text(text).font(.caption2).foregroundStyle(.secondary)
        }
    }
}

/// Each night one row, newest on top, on a clock from 18:00 to 12:00: time in bed, the stages,
/// awake spells as ticks, your usual bedtime and wake time as bands.
struct StackedNightsChart: View, Equatable {
    let layout: StackedNightLayout

    private static func stageColor(_ s: Stage?) -> Color {
        guard let s else { return Color.gray.opacity(0.55) }
        return HypnogramCard.color(s)
    }

    var body: some View {
        let l: StackedNightLayout = layout
        Canvas { (ctx: inout GraphicsContext, size: CGSize) in
            let left: CGFloat = 46
            let axis: CGFloat = 16
            let plot = CGSize(width: max(1, size.width - left), height: max(1, size.height - axis))
            // row labels at the left
            for r in l.rows {
                let y: CGFloat = LaneDraw.yPos((r.y0 + r.y1) / 2, in: plot)
                let t = Text(r.label).font(.caption2).foregroundColor(.secondary)
                ctx.draw(t, at: CGPoint(x: 0, y: y), anchor: .leading)
            }
            for a in l.xLabels {
                let t = Text(a.text).font(.caption2).foregroundColor(.secondary)
                ctx.draw(t, at: CGPoint(x: left + CGFloat(a.x) * plot.width, y: plot.height + axis / 2),
                         anchor: a.x < 0.02 ? .leading : .center)
            }
            ctx.translateBy(x: left, y: 0)
            LaneDraw.grid(ctx, ticks: l.hourTicks, size: plot)
            for band in [l.bedBand, l.wakeBand] {
                if let b = band {
                    let rect = CGRect(x: CGFloat(b.x0) * plot.width, y: 0,
                                      width: max(1, CGFloat(b.x1 - b.x0) * plot.width), height: plot.height)
                    ctx.fill(Path(rect), with: .color(Theme.cool.opacity(0.14)))
                }
            }
            for x in [l.usualBedtimeX, l.usualWakeX] {
                if let x {
                    var p = Path()
                    let px: CGFloat = CGFloat(x) * plot.width
                    p.move(to: CGPoint(x: px, y: 0))
                    p.addLine(to: CGPoint(x: px, y: plot.height))
                    ctx.stroke(p, with: .color(Theme.cool.opacity(0.6)),
                               style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
                }
            }
            for r in l.rows {
                let top: CGFloat = LaneDraw.yPos(r.y1, in: plot) + 1
                let bottom: CGFloat = LaneDraw.yPos(r.y0, in: plot) - 1
                let h: CGFloat = max(2, bottom - top)
                if let b = r.inBed {
                    let rect = CGRect(x: CGFloat(b.x0) * plot.width, y: top,
                                      width: max(1, CGFloat(b.x1 - b.x0) * plot.width), height: h)
                    ctx.fill(Path(roundedRect: rect, cornerRadius: 2), with: .color(Color.white.opacity(0.10)))
                }
                if r.segments.isEmpty, let a = r.asleep {
                    let rect = CGRect(x: CGFloat(a.x0) * plot.width, y: top,
                                      width: max(1, CGFloat(a.x1 - a.x0) * plot.width), height: h)
                    ctx.fill(Path(rect), with: .color(Color.gray.opacity(0.55)))
                }
                for s in r.segments {
                    let rect = CGRect(x: CGFloat(s.x0) * plot.width, y: top,
                                      width: max(1, CGFloat(s.x1 - s.x0) * plot.width), height: h)
                    ctx.fill(Path(rect), with: .color(Self.stageColor(s.stage)))
                }
                var ticks = Path()
                for x in r.awakenings {
                    let px: CGFloat = CGFloat(x) * plot.width
                    ticks.move(to: CGPoint(x: px, y: top))
                    ticks.addLine(to: CGPoint(x: px, y: top + h))
                }
                ctx.stroke(ticks, with: .color(Theme.warm), lineWidth: 1.5)
            }
        }
    }
}

// MARK: this week against the last four

struct WeekStripsCard: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("WeekStripsCard")
        let layout: WeekCompareLayout? = store.weekLayout
        let usable: WeekCompareLayout? = (layout?.isEmpty ?? true) ? nil : layout
        VStack(alignment: .leading, spacing: 8) {
            if let l = usable {
                Card {
                    SectionLabel(text: "This week against your last four")
                    if let w = l.weekLabel {
                        Text(w).font(.caption).foregroundStyle(.secondary)
                    }
                    ForEach(l.strips) { (s: WeekStrip) in
                        WeekStripRow(strip: s)
                    }
                    Text("Shaded: the range of your last four weeks. Tick: their average. Dot: this week.")
                        .font(.caption2).foregroundStyle(.secondary)
                }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("data.patterns.weeks")
            } else {
                PatternNote(name: "weeks", load: store.state("weeks"), hasData: false,
                            waiting: "This week against your last four needs a few weeks of nights.")
            }
        }
        .task { await DataCenterStore.shared.loadWeeks() }
    }
}

struct WeekStripRow: View {
    let strip: WeekStrip

    var body: some View {
        let _ = PerfProbe.render("WeekStripRow")
        VStack(alignment: .leading, spacing: 3) {
            HStack(alignment: .firstTextBaseline) {
                Text(strip.title).font(.subheadline)
                Spacer()
                Text(strip.thisText).font(.subheadline.monospacedDigit())
            }
            WeekStripBar(strip: strip).equatable().frame(height: 14)
            Text(strip.text).font(.caption).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(strip.title)
        .accessibilityValue(strip.spoken)
    }
}

struct WeekStripBar: View, Equatable {
    let strip: WeekStrip

    private static func dotColor(_ t: DataTone) -> Color {
        switch t {
        case .good: return Theme.good
        case .attention: return Color.orange
        default: return Theme.moon
        }
    }

    var body: some View {
        let s: WeekStrip = strip
        Canvas { (ctx: inout GraphicsContext, size: CGSize) in
            let mid: CGFloat = size.height / 2
            var rail = Path()
            rail.move(to: CGPoint(x: 0, y: mid))
            rail.addLine(to: CGPoint(x: size.width, y: mid))
            ctx.stroke(rail, with: .color(Color.white.opacity(0.15)), lineWidth: 1)
            if let a = s.beforeX0, let b = s.beforeX1 {
                let rect = CGRect(x: CGFloat(a) * size.width, y: mid - 5,
                                  width: max(3, CGFloat(b - a) * size.width), height: 10)
                ctx.fill(Path(roundedRect: rect, cornerRadius: 3), with: .color(Theme.cool.opacity(0.3)))
            }
            if let m = s.meanX {
                var tick = Path()
                let x: CGFloat = CGFloat(m) * size.width
                tick.move(to: CGPoint(x: x, y: mid - 6))
                tick.addLine(to: CGPoint(x: x, y: mid + 6))
                ctx.stroke(tick, with: .color(Theme.cool.opacity(0.8)), lineWidth: 1.5)
            }
            if let d = s.dotX {
                let x: CGFloat = min(max(5, CGFloat(d) * size.width), size.width - 5)
                let dot = Path(ellipseIn: CGRect(x: x - 5, y: mid - 5, width: 10, height: 10))
                ctx.fill(dot, with: .color(Self.dotColor(s.tone)))
            }
        }
    }
}

// MARK: event marks under a trend chart

/// Small symbols along the foot of a trend chart, one per logged event (alcohol, a late meal,
/// a workout ...). Drawn on a Canvas; read aloud as one sentence.
struct TrendMarksRow: View, Equatable {
    let marks: [TrendMark]

    var body: some View {
        let items: [TrendMark] = marks
        let parts: [String] = items.map { (m: TrendMark) -> String in
            m.text + " on " + DCFormat.day(m.date)
        }
        let spoken: String = "Marked: " + parts.joined(separator: ", ") + "."
        Canvas { (ctx: inout GraphicsContext, size: CGSize) in
            for m in items {
                let x: CGFloat = min(max(6, CGFloat(m.x) * size.width), size.width - 6)
                let sym = Text(Image(systemName: m.symbol)).font(.system(size: 10)).foregroundColor(.secondary)
                ctx.draw(sym, at: CGPoint(x: x, y: size.height / 2), anchor: .center)
            }
        }
        .frame(height: 14)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Events")
        .accessibilityValue(spoken)
    }
}

// MARK: a finding's dot plot

/// A finding against its outcome: each night a dot, the nights with the factor on the right, the
/// nights without on the left, the two medians as lines.
struct DriverDotsView: View {
    let index: Int
    let finding: DriverFinding

    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("DriverDotsView")
        let layout: DriverDotsLayout = store.driverLayouts[index] ?? DriverDotsLayout.make(finding)
        let factor: String = finding.factor.map { (s: String) -> String in DCKey.human(s) } ?? "Factor"
        let outcome: String = finding.outcome.map { (s: String) -> String in DCKey.human(s).lowercased() } ?? "your nights"
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Card {
                    SectionLabel(text: factor + " and " + outcome)
                    if let s = finding.sentence, !s.isEmpty {
                        Text(s).font(.subheadline).fixedSize(horizontal: false, vertical: true)
                    }
                    if layout.isEmpty {
                        Text("The nights behind this finding aren't on the bed's computer yet.")
                            .font(.footnote).foregroundStyle(.secondary)
                    } else {
                        DriverDotsChart(layout: layout)
                            .equatable()
                            .frame(height: 260)
                            .accessibilityElement(children: .ignore)
                            .accessibilityLabel(factor + " against " + outcome)
                            .accessibilityValue(layout.spoken)
                        Text("Each dot is a night. The lines are the typical value for each side.")
                            .font(.caption2).foregroundStyle(.secondary)
                    }
                }
                Card {
                    DriverFindingRow(finding: finding)
                }
            }
            .padding()
        }
        .nightBackground()
        .accessibilityIdentifier("screen.driverDots")
        .navigationTitle(factor)
        .countsOpen("drivers.detail")
        .navigationBarTitleDisplayMode(.inline)
    }
}

struct DriverDotsChart: View, Equatable {
    let layout: DriverDotsLayout

    private static func medianLine(_ ctx: GraphicsContext, x: Double, y: Double?, size: CGSize, color: Color) {
        guard let y else { return }
        let a: CGPoint = LaneDraw.point(LanePlotPoint(x: x - 0.2, y: y), in: size)
        let b: CGPoint = LaneDraw.point(LanePlotPoint(x: x + 0.2, y: y), in: size)
        var p = Path()
        p.move(to: a)
        p.addLine(to: b)
        ctx.stroke(p, with: .color(color), style: StrokeStyle(lineWidth: 2.5, lineCap: .round))
    }

    var body: some View {
        let l: DriverDotsLayout = layout
        Canvas { (ctx: inout GraphicsContext, size: CGSize) in
            let left: CGFloat = 40
            let axis: CGFloat = 18
            let plot = CGSize(width: max(1, size.width - left), height: max(1, size.height - axis))
            for t in l.yTicks {
                let y: CGFloat = LaneDraw.yPos(t.y, in: plot)
                let label = Text(t.text).font(.caption2.monospacedDigit()).foregroundColor(.secondary)
                ctx.draw(label, at: CGPoint(x: 0, y: y), anchor: .leading)
            }
            let withoutAt = CGPoint(x: left + CGFloat(l.withoutX) * plot.width, y: plot.height + axis / 2)
            let withAt = CGPoint(x: left + CGFloat(l.withX) * plot.width, y: plot.height + axis / 2)
            ctx.draw(Text(l.withoutLabel).font(.caption2).foregroundColor(.secondary), at: withoutAt, anchor: .center)
            ctx.draw(Text(l.withLabel).font(.caption2).foregroundColor(.secondary), at: withAt, anchor: .center)
            ctx.translateBy(x: left, y: 0)
            var grid = Path()
            for t in l.yTicks {
                let y: CGFloat = LaneDraw.yPos(t.y, in: plot)
                grid.move(to: CGPoint(x: 0, y: y))
                grid.addLine(to: CGPoint(x: plot.width, y: y))
            }
            ctx.stroke(grid, with: .color(Color.secondary.opacity(0.22)), lineWidth: 0.5)
            for d in l.withoutDots {
                let c: CGPoint = LaneDraw.point(LanePlotPoint(x: d.x, y: d.y), in: plot)
                ctx.fill(Path(ellipseIn: CGRect(x: c.x - 3.5, y: c.y - 3.5, width: 7, height: 7)),
                         with: .color(Theme.cool.opacity(0.75)))
            }
            for d in l.withDots {
                let c: CGPoint = LaneDraw.point(LanePlotPoint(x: d.x, y: d.y), in: plot)
                ctx.fill(Path(ellipseIn: CGRect(x: c.x - 3.5, y: c.y - 3.5, width: 7, height: 7)),
                         with: .color(Theme.moon.opacity(0.85)))
            }
            Self.medianLine(ctx, x: l.withoutX, y: l.withoutMedianY, size: plot, color: Color.white)
            Self.medianLine(ctx, x: l.withX, y: l.withMedianY, size: plot, color: Color.white)
        }
    }
}
