import Charts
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
struct DCLoadNote: View {
    let load: DataCenterStore.Load
    let hasData: Bool
    let collecting: String

    var body: some View {
        let _ = PerfProbe.render("DCLoadNote")
        switch load {
        case .loading where !hasData:
            ProgressView().frame(maxWidth: .infinity, minHeight: 80)
        case .missing where !hasData:
            DCCollectingCard(text: collecting)
        case .failed(let why):
            ErrorBanner(text: why)
        default:
            EmptyView()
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

/// A series with your usual range shaded behind it (and your median dashed).
struct DCBandChart: View {
    let points: [DayPoint]
    let baseline: DCBaseline?
    var height: CGFloat = 160
    var showAxes = true

    private struct Band {
        let from: Date
        let to: Date
        let low: Double
        let high: Double
    }

    private var band: Band? {
        guard let b = baseline, b.hasRange, let lo = b.low, let hi = b.high,
              let a = points.first?.date, let z = points.last?.date, z > a else { return nil }
        return Band(from: a, to: z, low: lo, high: hi)
    }

    var body: some View {
        let _ = PerfProbe.render("DCBandChart")
        let shaded: Band? = band
        let median: Double? = baseline?.median
        Chart {
            if let s = shaded {
                RectangleMark(xStart: .value("From", s.from), xEnd: .value("To", s.to),
                              yStart: .value("Low", s.low), yEnd: .value("High", s.high))
                    .foregroundStyle(Theme.cool.opacity(0.16))
            }
            if let m = median {
                RuleMark(y: .value("Usual", m))
                    .foregroundStyle(Theme.cool.opacity(0.6))
                    .lineStyle(StrokeStyle(lineWidth: 1, dash: [3, 3]))
            }
            ForEach(points) { (p: DayPoint) in
                LineMark(x: .value("Day", p.date), y: .value("Value", p.value))
                    .foregroundStyle(Theme.moon)
                    .interpolationMethod(.monotone)
            }
            if let last = points.last {
                PointMark(x: .value("Day", last.date), y: .value("Value", last.value))
                    .foregroundStyle(Theme.moon)
            }
        }
        .chartYScale(domain: .automatic(includesZero: false))
        .chartXAxis(showAxes ? .automatic : .hidden)
        .chartYAxis(showAxes ? .automatic : .hidden)
        .frame(height: height)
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
