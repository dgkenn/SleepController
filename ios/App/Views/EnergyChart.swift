import Charts
import SwiftUI

/// Today's energy forecast (GET /day/energy, sleepctl/learning/energy_forecast.py): alertness
/// from waking to bedtime every 15 min, the best focus window (green), the afternoon dip (orange)
/// and today's calendar events (grey; orange when a demanding one sits in a trough).
struct EnergyChart: View {
    @State private var forecast: EnergyForecast?
    @State private var loadedAt: Date?

    var body: some View {
        let _ = PerfProbe.render("EnergyChart")
        VStack(alignment: .leading, spacing: 6) {
            if let f = forecast, let pts = f.points, !pts.isEmpty {
                let day = Date()
                let series = EnergyMath.series(f, on: day)
                let spans = EnergyMath.spans(f, on: day)
                let nowMarks = nowMark(series)
                SectionLabel(text: "Energy today")
                if let s = f.summary { Text(s).font(.footnote) }
                Chart {
                    ForEach(spans) { s in
                        RectangleMark(xStart: .value("From", s.start), xEnd: .value("To", s.end))
                            .foregroundStyle(spanColor(s.kind))
                    }
                    ForEach(series) { p in
                        AreaMark(x: .value("Time", p.date), y: .value("Energy", p.value))
                            .foregroundStyle(LinearGradient(colors: [Theme.mid.opacity(0.35), Theme.mid.opacity(0.02)],
                                                            startPoint: .top, endPoint: .bottom))
                        LineMark(x: .value("Time", p.date), y: .value("Energy", p.value))
                            .foregroundStyle(Theme.moon)
                            .lineStyle(StrokeStyle(lineWidth: 2))
                    }
                    ForEach(nowMarks, id: \.self) { d in
                        RuleMark(x: .value("Now", d))
                            .foregroundStyle(Color.white.opacity(0.6))
                            .lineStyle(StrokeStyle(lineWidth: 1, dash: [3, 3]))
                    }
                }
                .chartYScale(domain: 0...100)
                .chartYAxis(.hidden)
                .chartXAxis {
                    AxisMarks(values: .stride(by: .hour, count: 3)) { _ in
                        AxisGridLine()
                        AxisValueLabel(format: .dateTime.hour())
                    }
                }
                .frame(height: 120)
                .accessibilityLabel(f.summary ?? "Energy forecast")
                ForEach(f.warnings ?? [], id: \.self) { w in
                    Label(w, systemImage: "exclamationmark.triangle.fill")
                        .font(.footnote).foregroundStyle(.orange)
                }
            } else {
                Color.clear.frame(height: 1)
            }
        }
        .task { await load() }
    }

    private func load() async {
        if let at = loadedAt, Date().timeIntervalSince(at) < 900 { return }
        loadedAt = Date()
        if let f = try? await APIClient.shared.energyForecast() { forecast = f }
    }

    private func nowMark(_ series: [EnergySample]) -> [Date] {
        let now = Date()
        guard let lo = series.first?.date, let hi = series.last?.date, lo <= now, now <= hi else { return [] }
        return [now]
    }

    private func spanColor(_ kind: String) -> Color {
        switch kind {
        case "focus": return Theme.good.opacity(0.16)
        case "dip": return Color.orange.opacity(0.12)
        case "warning": return Color.orange.opacity(0.28)
        default: return Color.white.opacity(0.10)
        }
    }
}
