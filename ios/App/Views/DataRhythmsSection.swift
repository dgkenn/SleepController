import SwiftUI

/// Data tab, Rhythms (GET /datacenter/profiles?days=): for each signal, your usual level by hour
/// of the night or day (the middle half shaded, the median as a thin line) with last night's (or
/// today's) line on top and the hours that deviate marked. A row of chips picks the signal; the
/// sentence under the chart says what differed. Drawn with a Canvas (LaneDraw), not Swift
/// Charts, with no gestures on it so the page keeps scrolling.
struct DataRhythmsSection: View {
    private var store: DataCenterStore { DataCenterStore.shared }
    private static let spans: [Int] = [14, 30, 90]

    var body: some View {
        let _ = PerfProbe.render("DataRhythmsSection")
        let days: Int = store.rhythmDays
        let list: [SignalProfile] = store.profilesDays == days ? store.profiles : []
        let chosen: SignalProfile? = list.first { (p: SignalProfile) -> Bool in p.id == store.rhythmKey } ?? list.first
        let layout: ProfileLayout? = chosen.flatMap { (p: SignalProfile) -> ProfileLayout? in store.profileLayouts[p.id] }
        // the summary already says why (DCLoadNote shows it): no second card
        let status: SectionStatus? = store.status("rhythms")
        let hasReason: Bool = (status?.isPending == true || status?.isFailed == true)
            && !(status?.why ?? "").trimmingCharacters(in: .whitespaces).isEmpty
        VStack(alignment: .leading, spacing: 16) {
            DCFreshnessLine(section: "rhythms")
            HStack(spacing: 8) {
                ForEach(Self.spans, id: \.self) { (d: Int) in
                    Button {
                        DataCenterStore.shared.rhythmDays = d
                    } label: {
                        Text("\(d) days")
                            .font(.caption.weight(d == days ? .semibold : .regular))
                            .padding(.horizontal, 10)
                            .padding(.vertical, 5)
                            .background(d == days ? Theme.mid.opacity(0.45) : Color.white.opacity(0.06),
                                        in: Capsule())
                            .frame(minHeight: 44)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("data.rhythms.days.\(d)")
                    .accessibilityAddTraits(d == days ? .isSelected : [])
                }
            }
            DCLoadNote(load: store.state(store.rhythmsKey), hasData: !list.isEmpty,
                       collecting: "Rhythms aren't on the bed's computer yet. They need a couple of weeks of nights.",
                       section: "rhythms")
            if !list.isEmpty {
                RhythmChips(profiles: list, selected: chosen?.id)
            }
            if let p = chosen, let l = layout {
                RhythmCard(profile: p, layout: l, days: days)
            }
            if store.state(store.rhythmsKey) == .ready && list.isEmpty && !hasReason {
                let w = store.waiting("rhythms",
                                      fallback: "No rhythms yet: they need a few nights of heart rate, HRV and breathing from the Watch or the bed.")
                DCWaitingCard(why: w.why, when: w.when)
            }
        }
        .task(id: days) {
            await DataCenterStore.shared.loadSummary()
            await DataCenterStore.shared.loadProfiles()
        }
    }
}

/// The signals as a row of chips that scrolls sideways.
struct RhythmChips: View {
    let profiles: [SignalProfile]
    let selected: String?

    var body: some View {
        let _ = PerfProbe.render("RhythmChips")
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(profiles) { (p: SignalProfile) in
                    let on: Bool = p.id == selected
                    Button {
                        DataCenterStore.shared.rhythmKey = p.id
                    } label: {
                        Text(p.displayTitle)
                            .font(.subheadline.weight(on ? .semibold : .regular))
                            .padding(.horizontal, 12)
                            .padding(.vertical, 6)
                            .foregroundStyle(on ? Theme.night : Color.primary)
                            .background(on ? Theme.moon : Color.white.opacity(0.08), in: Capsule())
                            .frame(minHeight: 44)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("data.rhythm." + (p.key ?? p.id))
                    .accessibilityAddTraits(on ? .isSelected : [])
                }
            }
        }
    }
}

/// One signal: title, the chart, a legend and the sentence.
struct RhythmCard: View {
    let profile: SignalProfile
    let layout: ProfileLayout
    let days: Int

    var body: some View {
        let _ = PerfProbe.render("RhythmCard")
        let unit: String = layout.unit.isEmpty ? "" : " (" + layout.unit + ")"
        let sentence: String = RhythmCard.sentence(profile, layout)
        Card {
            SectionLabel(text: layout.title + unit)
            if layout.isEmpty {
                Text("Nothing recorded for this signal yet.").font(.footnote).foregroundStyle(.secondary)
            } else {
                RhythmChart(layout: layout)
                    .equatable()
                    .frame(height: 220)
                    .accessibilityElement(children: .ignore)
                    .accessibilityLabel(layout.title)
                    .accessibilityValue(layout.spoken)
                    .accessibilityIdentifier("data.rhythm.chart")
                HStack(spacing: 14) {
                    RhythmLegend(color: Theme.cool.opacity(0.35), text: profile.usualLabel(days: days))
                    if layout.hasLatest {
                        RhythmLegend(color: Theme.moon, text: profile.latestLabel)
                    }
                }
            }
            Text(sentence).font(.footnote).fixedSize(horizontal: false, vertical: true)
        }
    }

    static func sentence(_ p: SignalProfile, _ l: ProfileLayout) -> String {
        if l.isEmpty { return "Nothing to compare yet." }
        if !l.hasLatest { return "Nothing recorded for " + p.latestLabel.lowercased() + " yet." }
        if let s = l.summary, !s.trimmingCharacters(in: .whitespaces).isEmpty { return s }
        return p.latestLabel + " was within your usual range."
    }
}

struct RhythmLegend: View {
    let color: Color
    let text: String

    var body: some View {
        HStack(spacing: 5) {
            RoundedRectangle(cornerRadius: 2).fill(color).frame(width: 14, height: 8)
                .accessibilityHidden(true)
            Text(text).font(.caption2).foregroundStyle(.secondary)
        }
    }
}

/// The rhythm chart: the usual band, the median, the latest line, flagged hours as dots. Data
/// units from ProfileLayout (x a bin index, y a value) scaled to the canvas with LanePlot.
struct RhythmChart: View, Equatable {
    let layout: ProfileLayout

    /// x as 0...1 across the bins.
    static func unitX(_ i: Int, count: Int) -> Double {
        Double(i) / Double(max(1, count - 1))
    }

    private static func dotColor(_ t: DataTone) -> Color {
        switch t {
        case .good: return Theme.good
        case .attention: return Color.orange
        default: return Theme.moon
        }
    }

    /// A run of line points in unit coordinates.
    private static func unitRun(_ run: [ProfileLinePoint], layout l: ProfileLayout) -> [LanePlotPoint] {
        run.map { (p: ProfileLinePoint) -> LanePlotPoint in
            LanePlotPoint(x: unitX(p.x, count: l.count), y: LanePlot.y(p.y, lo: l.yMin, hi: l.yMax))
        }
    }

    /// The band as one closed polygon per run: along the top edge, back along the bottom edge.
    private static func bandPath(_ run: [ProfileBandPoint], layout l: ProfileLayout, size: CGSize) -> Path {
        var path = Path()
        guard run.count >= 2 else { return path }
        for (k, b) in run.enumerated() {
            let top = LanePlotPoint(x: unitX(b.x, count: l.count), y: LanePlot.y(b.high, lo: l.yMin, hi: l.yMax))
            let at: CGPoint = LaneDraw.point(top, in: size)
            if k == 0 { path.move(to: at) } else { path.addLine(to: at) }
        }
        for b in run.reversed() {
            let bottom = LanePlotPoint(x: unitX(b.x, count: l.count), y: LanePlot.y(b.low, lo: l.yMin, hi: l.yMax))
            path.addLine(to: LaneDraw.point(bottom, in: size))
        }
        path.closeSubpath()
        return path
    }

    var body: some View {
        let l: ProfileLayout = layout
        let medianRuns: [[LanePlotPoint]] = l.median.map { (r: [ProfileLinePoint]) -> [LanePlotPoint] in
            Self.unitRun(r, layout: l)
        }
        let latestRuns: [[LanePlotPoint]] = l.latest.map { (r: [ProfileLinePoint]) -> [LanePlotPoint] in
            Self.unitRun(r, layout: l)
        }
        let ticks: [Double] = l.xLabels.map { (a: ProfileAxisLabel) -> Double in Self.unitX(a.x, count: l.count) }
        let dotColor: Color = Self.dotColor(l.tone)
        let span: Double = l.yMax - l.yMin
        HStack(alignment: .top, spacing: 4) {
            VStack(spacing: 2) {
                Canvas { (ctx: inout GraphicsContext, size: CGSize) in
                    LaneDraw.grid(ctx, ticks: ticks, size: size)
                    for run in l.band {
                        let area: Path = Self.bandPath(run, layout: l, size: size)
                        ctx.fill(area, with: .color(Theme.cool.opacity(0.28)))
                    }
                    LaneDraw.lines(ctx, runs: medianRuns, size: size, color: Color.secondary.opacity(0.9),
                                   style: StrokeStyle(lineWidth: 1, lineCap: .round, lineJoin: .round))
                    LaneDraw.lines(ctx, runs: latestRuns, size: size, color: Theme.moon,
                                   style: StrokeStyle(lineWidth: 2.5, lineCap: .round, lineJoin: .round))
                    for f in l.flagged {
                        let at = LanePlotPoint(x: Self.unitX(f.x, count: l.count),
                                               y: LanePlot.y(f.y, lo: l.yMin, hi: l.yMax))
                        let c: CGPoint = LaneDraw.point(at, in: size)
                        let r: CGFloat = 4.5
                        let dot = Path(ellipseIn: CGRect(x: c.x - r, y: c.y - r, width: 2 * r, height: 2 * r))
                        ctx.fill(dot, with: .color(dotColor))
                        ctx.stroke(dot, with: .color(Theme.night), lineWidth: 1)
                    }
                }
                RhythmHourLabels(labels: l.xLabels, count: l.count)
            }
            VStack(alignment: .leading) {
                Text(DCBandChart.number(l.yMax, span: span))
                Spacer(minLength: 0)
                Text(DCBandChart.number(l.yMin, span: span))
                Color.clear.frame(height: 16)
            }
            .font(.caption2.monospacedDigit())
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: true, vertical: false)
        }
    }
}

/// The hour labels under the rhythm chart, at the x of the grid lines.
struct RhythmHourLabels: View, Equatable {
    let labels: [ProfileAxisLabel]
    let count: Int

    var body: some View {
        let items: [ProfileAxisLabel] = labels
        let n: Int = count
        Canvas { (ctx: inout GraphicsContext, size: CGSize) in
            for a in items {
                let x: CGFloat = CGFloat(RhythmChart.unitX(a.x, count: n)) * size.width
                let label = Text(a.text).font(.caption2).foregroundColor(.secondary)
                let anchor: UnitPoint = x < 10 ? .leading : (x > size.width - 10 ? .trailing : .center)
                ctx.draw(label, at: CGPoint(x: x, y: size.height / 2), anchor: anchor)
            }
        }
        .frame(height: 14)
        .accessibilityHidden(true)
    }
}
