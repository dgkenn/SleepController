import SwiftUI

// Draws LanePlot's unit coordinates into a Canvas. The night lanes, the hypnogram and the
// biomarker band chart use this instead of Swift Charts: the first draw of a Swift Charts type
// stalled the main thread for 2.3 s on the Data tab (glitch lane, 2026-12-17). New charts on
// the Data tab should be drawn this way too.

enum LaneDraw {
    /// Keeps a line at the very top or bottom from being cut in half.
    static let inset: CGFloat = 2

    static func point(_ p: LanePlotPoint, in size: CGSize) -> CGPoint {
        let h: CGFloat = max(1, size.height - 2 * inset)
        return CGPoint(x: CGFloat(p.x) * size.width, y: inset + CGFloat(1 - p.y) * h)
    }

    static func yPos(_ unitY: Double, in size: CGSize) -> CGFloat {
        let h: CGFloat = max(1, size.height - 2 * inset)
        return inset + CGFloat(1 - unitY) * h
    }

    /// Thin vertical lines at each whole hour.
    static func grid(_ ctx: GraphicsContext, ticks: [Double], size: CGSize) {
        var path = Path()
        for x in ticks {
            let px: CGFloat = CGFloat(x) * size.width
            path.move(to: CGPoint(x: px, y: 0))
            path.addLine(to: CGPoint(x: px, y: size.height))
        }
        ctx.stroke(path, with: .color(Color.secondary.opacity(0.22)), lineWidth: 0.5)
    }

    /// One polyline per run; a run of one point is a dot, so it is not lost.
    static func lines(_ ctx: GraphicsContext, runs: [[LanePlotPoint]], size: CGSize,
                      color: Color, style: StrokeStyle) {
        for run in runs {
            guard let first = run.first else { continue }
            if run.count == 1 {
                let c: CGPoint = point(first, in: size)
                let r: CGFloat = max(1.5, style.lineWidth)
                let dot = Path(ellipseIn: CGRect(x: c.x - r, y: c.y - r, width: 2 * r, height: 2 * r))
                ctx.fill(dot, with: .color(color))
                continue
            }
            var path = Path()
            path.move(to: point(first, in: size))
            for p in run.dropFirst() {
                path.addLine(to: point(p, in: size))
            }
            ctx.stroke(path, with: .color(color), style: style)
        }
    }

    /// A shaded horizontal band between two unit heights, across the whole width.
    static func band(_ ctx: GraphicsContext, low: Double, high: Double, size: CGSize, color: Color) {
        let top: CGFloat = yPos(max(low, high), in: size)
        let bottom: CGFloat = yPos(min(low, high), in: size)
        let rect = CGRect(x: 0, y: top, width: size.width, height: max(1, bottom - top))
        ctx.fill(Path(rect), with: .color(color))
    }

    /// Stage rectangles in four rows, awake on top.
    static func stages(_ ctx: GraphicsContext, bars: [LanePlotBar], size: CGSize) {
        let rowH: CGFloat = size.height / 4
        let gap: CGFloat = min(3, rowH * 0.15)
        for b in bars {
            let x0: CGFloat = CGFloat(b.x0) * size.width
            let w: CGFloat = max(1, CGFloat(b.x1 - b.x0) * size.width)
            let rect = CGRect(x: x0, y: CGFloat(b.row) * rowH + gap, width: w, height: rowH - 2 * gap)
            let shape = Path(roundedRect: rect, cornerRadius: min(2, w / 2))
            ctx.fill(shape, with: .color(HypnogramCard.color(b.stage)))
        }
    }
}

/// Hour labels under a night chart, placed at the same x as the grid lines.
struct LaneHourLabels: View, Equatable {
    let start: Date
    let end: Date

    var body: some View {
        let hours: [Date] = LanePlot.hours(start: start, end: end)
        let from: Date = start
        let to: Date = end
        Canvas { (ctx: inout GraphicsContext, size: CGSize) in
            // Every hour on a wide screen, every other one when they would crowd.
            let step: Int = hours.count > 0 && size.width / CGFloat(hours.count) < 34 ? 2 : 1
            for (i, t) in hours.enumerated() where i % step == 0 {
                let x: CGFloat = CGFloat(LanePlot.x(t, start: from, end: to)) * size.width
                let label = Text(t.formatted(.dateTime.hour())).font(.caption2)
                    .foregroundColor(.secondary)
                let anchor: UnitPoint = x < 12 ? .leading : (x > size.width - 12 ? .trailing : .center)
                ctx.draw(label, at: CGPoint(x: x, y: size.height / 2), anchor: anchor)
            }
        }
        .frame(height: 14)
        .accessibilityHidden(true)
    }
}
