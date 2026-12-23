import SwiftUI

// Building blocks of the Data tab: a value against your own range (range bar, banded chart),
// the status tag (colour only outside your range), "collecting data", loosely typed cards.
// A metric itself (value, range, trend, status) is drawn by MetricViews.swift: MetricRow /
// MetricTile / Sparkline, the one grammar every tab uses.

extension DCTone {
    /// Colour only outside your own range.
    var color: Color {
        switch self {
        case .better: return Theme.good
        case .attention: return .orange
        case .usual: return .primary
        case .unknown: return .secondary
        }
    }

    var bandColor: Color { Theme.cool.opacity(0.28) }
}

/// Loading / "collecting data" / error for one section's endpoint. Shows nothing once loaded.
/// With `section`, the summary's reason for an empty section (what it waits for and when) is
/// said instead of the generic text, and a failed status is an error banner.
struct DCLoadNote: View {
    let load: DataCenterStore.Load
    let hasData: Bool
    let collecting: String
    var section: String? = nil
    /// the store's key for what this note is about ("summary", "trends.90", ...): while the
    /// section shows the copy saved on this phone, a line says how old it is
    var savedKey: String? = nil

    var body: some View {
        let _ = PerfProbe.render("DCLoadNote")
        let status: SectionStatus? = (hasData || section == nil) ? nil
            : DataCenterStore.shared.status(section ?? "")
        let why: String? = status?.why?.trimmingCharacters(in: .whitespaces)
        let reason: String? = (why ?? "").isEmpty ? nil : why
        switch load {
        case .loading where !hasData:
            ProgressView().frame(maxWidth: .infinity, minHeight: 80)
        case .failed(let failure):
            ErrorBanner(text: failure)
        default:
            if let k = savedKey, hasData, let since = DataCenterStore.shared.savedFrom[k] {
                Text(DataCache.savedLine(since: since, now: Date()))
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityIdentifier("data.savedCopy")
            }
            if let r = reason, status?.isFailed == true {
                ErrorBanner(text: r)
            } else if let r = reason, status?.isPending == true {
                DCWaitingCard(why: r, when: status?.when)
            } else if load == .missing && !hasData {
                DCCollectingCard(text: collecting)
            }
        }
    }
}

/// Honest "not yet": what is missing and what it needs.
struct DCCollectingCard: View {
    let text: String

    var body: some View {
        let _ = PerfProbe.render("DCCollectingCard")
        Card {
            Label("Collecting data", systemImage: "hourglass")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(.secondary)
            Text(text).font(.footnote).foregroundStyle(.secondary)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("data.collecting")
    }
}

/// An empty section with its reason: why there is nothing yet, and when there will be.
struct DCWaitingCard: View {
    let why: String
    let when: String?

    var body: some View {
        let _ = PerfProbe.render("DCWaitingCard")
        let soon: String = (when ?? "").trimmingCharacters(in: .whitespaces)
        Card {
            Label("Not yet", systemImage: "hourglass")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(.secondary)
            Text(why).font(.footnote).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            if !soon.isEmpty {
                Text(soon).font(.footnote.weight(.medium))
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("data.collecting")
    }
}

/// "Updated 07:42 · Watch + bed", under a section's picker. Nothing when the box did not say.
struct DCFreshnessLine: View {
    let section: String

    var body: some View {
        let _ = PerfProbe.render("DCFreshnessLine")
        let line: String? = DataCenterStore.shared.status(section)?.freshnessLine()
        if let text = line {
            Text(text)
                .font(.caption2)
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .accessibilityIdentifier("data.freshness")
        }
    }
}

/// Your usual range shaded, today's value as a dot. Colour only when the dot is outside.
struct DCRangeBar: View {
    let layout: RangeLayout
    let tone: DCTone

    var body: some View {
        let _ = PerfProbe.render("DCRangeBar")
        let start = CGFloat(layout.bandStart)
        let span = CGFloat(layout.bandEnd - layout.bandStart)
        let dot: CGFloat? = layout.dot.map { (d: Double) -> CGFloat in CGFloat(d) }
        let dotColor: Color = (tone == .usual || tone == .unknown) ? Color.white : tone.color
        GeometryReader { geo in
            let w: CGFloat = geo.size.width
            ZStack(alignment: .leading) {
                Capsule().fill(Color.white.opacity(0.08)).frame(height: 6)
                Capsule()
                    .fill(tone.bandColor)
                    .frame(width: max(4, span * w), height: 6)
                    .offset(x: start * w)
                if let d = dot {
                    Circle()
                        .fill(dotColor)
                        .frame(width: 10, height: 10)
                        .offset(x: min(max(0, d * w - 5), max(0, w - 10)))
                }
            }
            .frame(height: 10)
        }
        .frame(height: 10)
        .accessibilityHidden(true)
    }
}

/// Status in words; coloured only outside your range.
struct DCStatusTag: View {
    let status: String?
    let tone: DCTone

    var body: some View {
        let _ = PerfProbe.render("DCStatusTag")
        Text(DataCenterMath.statusLine(status))
            .font(.caption2.weight(.medium))
            .foregroundStyle(tone == .usual ? Color.secondary : tone.color)
    }
}

/// A series with your usual range shaded behind it (and your median dashed). Drawn with a
/// Canvas (LaneDraw), not Swift Charts: see LaneCanvas.swift.
struct DCBandChart: View {
    let points: [DayPoint]
    let baseline: DCBaseline?
    var height: CGFloat = 160
    var showAxes = true

    private struct Plot {
        var line: [[LanePlotPoint]] = []
        var last: LanePlotPoint? = nil
        var band: (Double, Double)? = nil
        var median: Double? = nil
        var lo: Double = 0
        var hi: Double = 1
    }

    private var plot: Plot {
        var out = Plot()
        let sorted: [DayPoint] = points.filter { $0.value.isFinite }.sorted { $0.date < $1.date }
        guard let a = sorted.first?.date, let z = sorted.last?.date else { return out }
        var low: Double? = nil
        var high: Double? = nil
        if let b = baseline, b.hasRange, let l = b.low, let h = b.high, z > a {
            low = l
            high = h
        }
        var values: [Double] = sorted.map(\.value)
        if let m = baseline?.median, m.isFinite { values.append(m) }
        let dom: (lo: Double, hi: Double) = LanePlot.domain(values, bandLow: low, bandHigh: high)
        out.lo = dom.lo
        out.hi = dom.hi
        let end: Date = z > a ? z : a.addingTimeInterval(86_400)
        out.line = LanePlot.lines(LanePlot.points(sorted), start: a, end: end, lo: dom.lo, hi: dom.hi)
        out.last = out.line.last?.last
        if let l = low, let h = high {
            out.band = (LanePlot.y(l, lo: dom.lo, hi: dom.hi), LanePlot.y(h, lo: dom.lo, hi: dom.hi))
        }
        if let m = baseline?.median, m.isFinite {
            out.median = LanePlot.y(m, lo: dom.lo, hi: dom.hi)
        }
        return out
    }

    var body: some View {
        let _ = PerfProbe.render("DCBandChart")
        let p: Plot = plot
        let first: Date? = points.map(\.date).min()
        let last: Date? = points.map(\.date).max()
        VStack(spacing: 3) {
            HStack(alignment: .top, spacing: 4) {
                Canvas { (ctx: inout GraphicsContext, size: CGSize) in
                    if let b = p.band {
                        LaneDraw.band(ctx, low: b.0, high: b.1, size: size, color: Theme.cool.opacity(0.16))
                    }
                    if let m = p.median {
                        var rule = Path()
                        let y: CGFloat = LaneDraw.yPos(m, in: size)
                        rule.move(to: CGPoint(x: 0, y: y))
                        rule.addLine(to: CGPoint(x: size.width, y: y))
                        ctx.stroke(rule, with: .color(Theme.cool.opacity(0.6)),
                                   style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
                    }
                    LaneDraw.lines(ctx, runs: p.line, size: size, color: Theme.moon,
                                   style: StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round))
                    if let dot = p.last {
                        let c: CGPoint = LaneDraw.point(dot, in: size)
                        let r: CGFloat = 3.5
                        ctx.fill(Path(ellipseIn: CGRect(x: c.x - r, y: c.y - r, width: 2 * r, height: 2 * r)),
                                 with: .color(Theme.moon))
                    }
                }
                if showAxes {
                    VStack(alignment: .leading) {
                        Text(DCBandChart.number(p.hi, span: p.hi - p.lo))
                        Spacer(minLength: 0)
                        Text(DCBandChart.number(p.lo, span: p.hi - p.lo))
                    }
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: true, vertical: false)
                }
            }
            .frame(height: height)
            if showAxes, let a = first, let z = last {
                HStack {
                    Text(a.formatted(.dateTime.month(.abbreviated).day()))
                    Spacer(minLength: 4)
                    Text(z.formatted(.dateTime.month(.abbreviated).day()))
                }
                .font(.caption2)
                .foregroundStyle(.secondary)
                .accessibilityHidden(true)
            }
        }
    }

    /// An axis number with as many decimals as the span needs.
    static func number(_ v: Double, span: Double) -> String {
        if span >= 20 { return String(format: "%.0f", v) }
        if span >= 2 { return String(format: "%.1f", v) }
        return String(format: "%.2f", v)
    }
}

/// A finding's effect and 95% interval against "no difference".
struct DCEffectBar: View {
    let layout: EffectLayout

    var body: some View {
        let _ = PerfProbe.render("DCEffectBar")
        let zero = CGFloat(layout.zero)
        let low = CGFloat(layout.low)
        let span = CGFloat(layout.high - layout.low)
        let dot = CGFloat(layout.dot)
        GeometryReader { geo in
            let w: CGFloat = geo.size.width
            ZStack(alignment: .leading) {
                Rectangle().fill(Color.white.opacity(0.25)).frame(width: 1, height: 14)
                    .offset(x: zero * w)
                Capsule().fill(Theme.mid.opacity(0.55))
                    .frame(width: max(3, span * w), height: 4)
                    .offset(x: low * w)
                Circle().fill(Theme.moon).frame(width: 9, height: 9)
                    .offset(x: min(max(0, dot * w - 4.5), max(0, w - 9)))
            }
            .frame(height: 14)
        }
        .frame(height: 14)
        .accessibilityHidden(true)
    }
}

/// One loosely typed part of a reply as a card: its headline, a big number, a few fields.
struct DCLooseCard: View {
    let title: String
    let icon: String
    let value: JSONValue

    private static let headlineKeys = ["headline", "summary", "sentence", "text", "call", "why", "label", "status"]
    private static let bigKeys = ["score", "value", "now", "total", "mg", "steps", "minutes", "pct"]

    var body: some View {
        let _ = PerfProbe.render("DCLooseCard")
        let headline: String? = Self.headline(value)
        let big: Double? = Self.bigNumber(value)
        let rows: [LooseRow] = value.scalarRows(limit: 5, skipping: Set(Self.headlineKeys + Self.bigKeys))
        Card {
            HStack {
                Label(title, systemImage: icon)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                if let b = big {
                    Text(DCFormat.number(b)).font(.title3.bold().monospacedDigit())
                }
            }
            if let h = headline, !h.isEmpty {
                Text(h).font(.subheadline)
            }
            ForEach(rows) { (r: LooseRow) in
                HStack(alignment: .firstTextBaseline) {
                    Text(r.label).font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Text(r.value).font(.caption.monospacedDigit())
                        .multilineTextAlignment(.trailing)
                }
                .accessibilityElement(children: .combine)
            }
        }
    }

    private static func headline(_ v: JSONValue) -> String? {
        if v.object == nil {
            if case .number = v { return nil }
            return v.summary
        }
        return v.firstText(headlineKeys)
    }

    private static func bigNumber(_ v: JSONValue) -> Double? {
        if case .number(let d) = v { return d }
        for k in bigKeys {
            if case .number(let d)? = v[k] { return d }
        }
        return nil
    }
}

/// A small stat: label, value, a line under it.
struct DCStat: View {
    let title: String
    let value: String
    var sub: String = " "
    var tint: Color = .primary

    var body: some View {
        let _ = PerfProbe.render("DCStat")
        VStack(alignment: .leading, spacing: 2) {
            Text(title.uppercased()).font(.caption2).foregroundStyle(.secondary)
            Text(value).font(.headline.monospacedDigit()).foregroundStyle(tint)
            Text(sub).font(.caption2).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10)
        .background(Color.white.opacity(0.06), in: RoundedRectangle(cornerRadius: 12))
        .accessibilityElement(children: .combine)
    }
}
