import SwiftUI

// ONE VISUAL GRAMMAR FOR EVERY METRIC, for every tab:
//
//   MetricRow    a full-width row: title, value with unit, your usual range as a bar (band
//                shaded, today's dot), status in words, trend arrow + words, optional sparkline
//   MetricTile   the same in a compact tile, for grids of two or three
//   Sparkline    a small line of values over your shaded band (no axes)
//
// Rules, the same everywhere: the value is coloured ONLY when it is outside your own range
// (green on the good side, orange on the side worth a look); inside the range it is plain. A
// metric without a range yet says "Not enough data yet" and what it needs. The words come from
// Shared/MetricGrammar.swift (pure, tested); these views only lay them out.
//
// Every initialiser takes plain values, so a tab can show a metric without the Data tab's
// models:
//
//   MetricRow(title: "Resting heart rate", value: 52, unit: "bpm", low: 50, high: 58,
//             goodDirection: "lower", slopePerWeek: -0.4, history: last30Days)
//   MetricTile(title: "HRV", value: 61, unit: "ms", low: 40, high: 56, goodDirection: "higher")
//   Sparkline(values: last30Days, low: 50, high: 58)
//
// Dynamic Type: nothing is truncated; the header and footer stack when they do not fit across.
// VoiceOver: each row / tile is one element that reads as one sentence.

extension DCTone {
    /// The value's colour in the grammar: plain inside your range or without one.
    var valueColor: Color {
        switch self {
        case .better: return Theme.good
        case .attention: return Color.orange
        case .usual, .unknown: return Color.primary
        }
    }
}

/// A small line of values over your shaded usual band.
struct Sparkline: View {
    let layout: SparkLayout
    var tint: Color = Theme.moon
    var height: CGFloat = 36

    /// A layout worked out ahead (off the main actor for long series).
    init(layout: SparkLayout, tint: Color = Theme.moon, height: CGFloat = 36) {
        self.layout = layout
        self.tint = tint
        self.height = height
    }

    /// Plain values, oldest first (thinned to 60 points here: pass a few hundred at most).
    init(values: [Double], low: Double? = nil, high: Double? = nil, tint: Color = Theme.moon,
         height: CGFloat = 36) {
        self.layout = MetricGrammar.spark(values, low: low, high: high)
        self.tint = tint
        self.height = height
    }

    var body: some View {
        let _ = PerfProbe.render("Sparkline")
        let ys: [Double] = layout.ys
        let bandLow: Double? = layout.bandLow
        let bandHigh: Double? = layout.bandHigh
        let lineColor: Color = tint
        GeometryReader { (geo: GeometryProxy) in
            let w: CGFloat = geo.size.width
            let h: CGFloat = geo.size.height
            ZStack(alignment: .topLeading) {
                if let lo = bandLow, let hi = bandHigh {
                    let top: CGFloat = h * CGFloat(1 - hi)
                    let size: CGFloat = max(2, h * CGFloat(hi - lo))
                    Rectangle()
                        .fill(Theme.cool.opacity(0.16))
                        .frame(width: w, height: size)
                        .offset(y: top)
                }
                SparklineShape(ys: ys)
                    .stroke(lineColor, style: StrokeStyle(lineWidth: 1.5, lineCap: .round, lineJoin: .round))
                if let last = ys.last {
                    let y: CGFloat = h * CGFloat(1 - last)
                    Circle()
                        .fill(lineColor)
                        .frame(width: 5, height: 5)
                        .offset(x: w - 5, y: min(max(0, y - 2.5), max(0, h - 5)))
                }
            }
        }
        .frame(height: height)
        .accessibilityHidden(true)
    }
}

struct SparklineShape: Shape {
    /// heights 0...1, 1 = top
    let ys: [Double]

    func path(in rect: CGRect) -> Path {
        var p = Path()
        let n: Int = ys.count
        guard n >= 2 else { return p }
        // room for the last point's dot
        let width: CGFloat = max(1, rect.width - 3)
        let step: CGFloat = width / CGFloat(n - 1)
        for i in 0..<n {
            let x: CGFloat = rect.minX + CGFloat(i) * step
            let y: CGFloat = rect.maxY - CGFloat(ys[i]) * rect.height
            let pt = CGPoint(x: x, y: y)
            if i == 0 {
                p.move(to: pt)
            } else {
                p.addLine(to: pt)
            }
        }
        return p
    }
}

/// The trend: an arrow and words (never a colour).
struct MetricTrendLabel: View {
    let trend: MetricTrend
    let text: String

    var body: some View {
        let _ = PerfProbe.render("MetricTrendLabel")
        HStack(alignment: .firstTextBaseline, spacing: 3) {
            Image(systemName: trend.symbol)
                .imageScale(.small)
                .accessibilityHidden(true)
            Text(text)
        }
        .font(.caption)
        .foregroundStyle(.secondary)
    }
}

/// One metric, full width.
struct MetricRow: View {
    let display: MetricDisplay
    var spark: SparkLayout? = nil
    var showsChevron: Bool = false

    /// From the grammar (Shared/MetricGrammar.swift).
    init(display: MetricDisplay, spark: SparkLayout? = nil, showsChevron: Bool = false) {
        self.display = display
        self.spark = spark
        self.showsChevron = showsChevron
    }

    /// From plain values. `goodDirection`: "higher", "lower" or nil (best inside your range).
    /// `history`: recent values, oldest first, for the sparkline (empty: none).
    init(title: String, value: Double?, unit: String? = nil, low: Double? = nil, high: Double? = nil,
         goodDirection: String? = nil, slopePerWeek: Double? = nil, history: [Double] = [],
         readings: Int? = nil, showsChevron: Bool = false) {
        self.display = MetricGrammar.display(title: title, value: value, unit: unit, low: low, high: high,
                                             goodDirection: goodDirection, slopePerWeek: slopePerWeek,
                                             readings: readings)
        self.spark = history.count >= 2 ? MetricGrammar.spark(history, low: low, high: high) : nil
        self.showsChevron = showsChevron
    }

    var body: some View {
        let _ = PerfProbe.render("MetricRow")
        let d: MetricDisplay = display
        let line: SparkLayout? = spark
        VStack(alignment: .leading, spacing: 6) {
            MetricHeader(display: d, showsChevron: showsChevron)
            if let s = line, !s.isEmpty {
                Sparkline(layout: s)
            }
            if let r = d.range {
                DCRangeBar(layout: r, tone: d.tone)
            }
            MetricFooter(display: d)
        }
        .padding(.vertical, 2)
        .frame(maxWidth: .infinity, alignment: .leading)
        .contentShape(Rectangle())
        // one element: title, value, status, trend and range read as one sentence (and merge
        // into the link's label when the row is a NavigationLink's)
        .accessibilityElement(children: .combine)
    }
}

/// Title and value: side by side, or stacked when large text does not fit across.
struct MetricHeader: View {
    let display: MetricDisplay
    let showsChevron: Bool

    var body: some View {
        let _ = PerfProbe.render("MetricHeader")
        let title: String = display.title
        let value: String = display.valueText
        let color: Color = display.tone.valueColor
        let chevron: Bool = showsChevron
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline) {
                    Text(title).font(.subheadline.weight(.medium))
                    Spacer(minLength: 8)
                    Text(value).font(.headline.monospacedDigit()).foregroundStyle(color)
                }
                VStack(alignment: .leading, spacing: 2) {
                    Text(title).font(.subheadline.weight(.medium))
                    Text(value).font(.headline.monospacedDigit()).foregroundStyle(color)
                }
            }
            if chevron {
                Image(systemName: "chevron.right")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .accessibilityHidden(true)
            }
        }
    }
}

/// Status and trend on the left, your range on the right; stacked when they do not fit.
struct MetricFooter: View {
    let display: MetricDisplay

    var body: some View {
        let _ = PerfProbe.render("MetricFooter")
        let d: MetricDisplay = display
        if let note = d.note {
            Text(note)
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        } else {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    MetricStatusLine(display: d)
                    Spacer(minLength: 8)
                    MetricRangeText(text: d.rangeText)
                }
                VStack(alignment: .leading, spacing: 2) {
                    MetricStatusLine(display: d)
                    MetricRangeText(text: d.rangeText)
                }
            }
        }
    }
}

struct MetricStatusLine: View {
    let display: MetricDisplay

    var body: some View {
        let _ = PerfProbe.render("MetricStatusLine")
        let d: MetricDisplay = display
        let coloured: Bool = d.tone == .better || d.tone == .attention
        VStack(alignment: .leading, spacing: 2) {
            if !d.statusText.isEmpty {
                Text(d.statusText)
                    .font(.caption.weight(coloured ? .semibold : .regular))
                    .foregroundStyle(coloured ? d.tone.valueColor : Color.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let t = d.trend, let words = d.trendText {
                MetricTrendLabel(trend: t, text: words)
            }
        }
    }
}

struct MetricRangeText: View {
    let text: String?

    var body: some View {
        let _ = PerfProbe.render("MetricRangeText")
        if let t = text {
            Text(t)
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

/// One metric, compact: for a grid of two or three across.
struct MetricTile: View {
    let display: MetricDisplay
    /// A line of your own instead of the status ("at 3:40 AM").
    var sub: String? = nil

    init(display: MetricDisplay, sub: String? = nil) {
        self.display = display
        self.sub = sub
    }

    /// From plain values. `valueText` replaces the formatted value ("7 h 32 min").
    init(title: String, value: Double?, unit: String? = nil, low: Double? = nil, high: Double? = nil,
         goodDirection: String? = nil, slopePerWeek: Double? = nil, valueText: String? = nil,
         sub: String? = nil) {
        self.display = MetricGrammar.display(title: title, value: value, unit: unit, low: low, high: high,
                                             goodDirection: goodDirection, slopePerWeek: slopePerWeek,
                                             valueText: valueText)
        self.sub = sub
    }

    var body: some View {
        let _ = PerfProbe.render("MetricTile")
        let d: MetricDisplay = display
        let coloured: Bool = d.tone == .better || d.tone == .attention
        let under: String = MetricTile.underLine(d, sub: sub)
        VStack(alignment: .leading, spacing: 4) {
            Text(d.title.uppercased())
                .font(.caption2)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Text(d.valueText)
                .font(.headline.monospacedDigit())
                .foregroundStyle(d.tone.valueColor)
                .fixedSize(horizontal: false, vertical: true)
            if let r = d.range {
                DCRangeBar(layout: r, tone: d.tone)
            }
            HStack(alignment: .firstTextBaseline, spacing: 3) {
                if let t = d.trend, sub == nil {
                    Image(systemName: t.symbol)
                        .imageScale(.small)
                        .accessibilityHidden(true)
                }
                Text(under)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .font(.caption2.weight(coloured && sub == nil ? .semibold : .regular))
            .foregroundStyle(coloured && sub == nil ? d.tone.valueColor : Color.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10)
        .background(Color.white.opacity(0.06), in: RoundedRectangle(cornerRadius: 12))
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(d.title)
        .accessibilityValue(MetricTile.spoken(d, sub: sub))
    }

    /// The tile for VoiceOver: the grammar's sentence, then your own line.
    static func spoken(_ d: MetricDisplay, sub: String?) -> String {
        guard let s = sub, !s.isEmpty else { return d.spoken }
        return d.spoken + ", " + s
    }

    /// The line under the value: yours, else the status when outside the range, else the trend,
    /// else the range.
    static func underLine(_ d: MetricDisplay, sub: String?) -> String {
        if let s = sub, !s.isEmpty { return s }
        if d.tone == .better || d.tone == .attention { return d.statusText }
        if d.range == nil { return d.hasValue ? "no range yet" : " " }
        if let t = d.trendText { return t }
        return d.rangeText ?? d.statusText
    }
}

/// Tiles two across; one across at the largest text sizes, where two would squeeze the words.
struct MetricTileGrid<Content: View>: View {
    @Environment(\.dynamicTypeSize) private var typeSize
    @ViewBuilder var content: Content

    var body: some View {
        let _ = PerfProbe.render("MetricTileGrid")
        let columns: [GridItem] = typeSize.isAccessibilitySize
            ? [GridItem(.flexible())]
            : [GridItem(.flexible(), spacing: 8), GridItem(.flexible(), spacing: 8)]
        LazyVGrid(columns: columns, alignment: .leading, spacing: 8) {
            content
        }
    }
}
