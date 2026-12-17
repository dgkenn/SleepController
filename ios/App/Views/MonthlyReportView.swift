import Charts
import SwiftUI

/// Reports tab: the month in health (GET /reports/monthly, sleepctl/learning/monthly_report.py).
/// The last 30 days vs the 30 before for resting heart rate, HRV, VO2max, weight and blood
/// pressure (when they are in Health), sleep, deep / REM, readiness and regularity, and ONE
/// focus for next month with its two-week experiment in one tap.
struct MonthlyReportCard: View {
    @State private var report: MonthlyReport?
    @State private var started = false
    @State private var error: String?

    private let charted: Set<String> = ["resting_hr", "hrv", "sleep_h", "readiness"]

    var body: some View {
        let _ = PerfProbe.render("MonthlyReportCard")
        Card {
            SectionLabel(text: "The month")
            if let r = report, let metrics = r.metrics, !metrics.isEmpty {
                if let h = r.headline { Text(h).font(.footnote) }
                ForEach(metrics) { m in
                    MonthlyMetricRow(metric: m, chart: charted.contains(m.key))
                    if m.id != metrics.last?.id { Divider().opacity(0.3) }
                }
                if let f = r.focus {
                    Divider().opacity(0.3)
                    Text("Next month: \(f.title ?? "")").font(.subheadline.weight(.semibold))
                    if let t = f.text { Text(t).font(.footnote) }
                    if let key = f.template {
                        Button(started ? "Started: two weeks, alternating" : "Start an experiment") {
                            Task {
                                do {
                                    try await APIClient.shared.startExperiment(key: key)
                                    started = true
                                } catch {
                                    self.error = error.localizedDescription
                                }
                            }
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(started)
                        .accessibilityIdentifier("reports.monthly.experiment")
                    }
                }
                if let missing = r.missing, !missing.isEmpty {
                    Text("Not in Health or not enough data: " + missing.joined(separator: ", "))
                        .font(.caption2).foregroundStyle(.secondary)
                }
            } else {
                Text(report?.headline ?? "A month of nights and Health sync makes this report.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            if let e = error { ErrorBanner(text: e) }
        }
        .task { report = try? await APIClient.shared.monthlyReport() }
    }
}

private struct MonthlyMetricRow: View {
    let metric: ReportMetric
    let chart: Bool

    var body: some View {
        let _ = PerfProbe.render("MonthlyMetricRow")
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(metric.label ?? metric.key).font(.subheadline)
                Spacer()
                Text(value).font(.subheadline.monospacedDigit())
                if let t = metric.trend, let c = metric.change {
                    Text(String(format: "%+g", c))
                        .font(.caption.monospacedDigit())
                        .foregroundStyle(color(t))
                }
            }
            if chart, points.count >= 3 {
                Chart(points) { p in
                    LineMark(x: .value("Day", p.day), y: .value("Value", p.value))
                }
                .chartXAxis(.hidden)
                .chartYScale(domain: .automatic(includesZero: false))
                .frame(height: 50)
            }
        }
    }

    private struct Point: Identifiable {
        let day: String
        let value: Double
        var id: String { day }
    }

    private var points: [Point] {
        (metric.series ?? []).compactMap { p in
            guard let d = p.date, let v = p.value else { return nil }
            return Point(day: String(d.suffix(5)), value: v)
        }
    }

    private var value: String {
        guard let n = metric.now else { return "–" }
        let unit = (metric.unit ?? "").isEmpty ? "" : " \(metric.unit ?? "")"
        return (n == n.rounded() ? String(Int(n)) : String(format: "%.1f", n)) + unit
    }

    private func color(_ trend: String) -> Color {
        switch trend {
        case "better": return .green
        case "worse": return .orange
        default: return .secondary
        }
    }
}
