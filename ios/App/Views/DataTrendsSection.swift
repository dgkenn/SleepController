import SwiftUI

/// Data tab, Trends (GET /datacenter/trends?days=): each measure's days against your own range
/// (shaded), with its trend in words; tap one for its detail. Below: this week against last
/// week, the week's review, the month, fitness, and the recent nights' charts (the old Sleep
/// tab).
struct DataTrendsSection: View {
    private var store: DataCenterStore { DataCenterStore.shared }
    private static let spans: [Int] = [30, 90, 365]

    private static func spanLabel(_ d: Int) -> String {
        d == 365 ? "1 year" : "\(d) days"
    }

    var body: some View {
        let _ = PerfProbe.render("DataTrendsSection")
        let days = store.trendDays
        let metrics: [TrendMetric] = store.trends?.metrics ?? []
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 8) {
                ForEach(Self.spans, id: \.self) { (d: Int) in
                    Button {
                        DataCenterStore.shared.trendDays = d
                    } label: {
                        Text(Self.spanLabel(d))
                            .font(.caption.weight(d == days ? .semibold : .regular))
                            .padding(.horizontal, 10)
                            .padding(.vertical, 5)
                            .background(d == days ? Theme.mid.opacity(0.45) : Color.white.opacity(0.06),
                                        in: Capsule())
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("data.trends.days.\(d)")
                    .accessibilityAddTraits(d == days ? .isSelected : [])
                }
            }
            DCLoadNote(load: store.state(store.trendsKey), hasData: store.trendsDays == days && !metrics.isEmpty,
                       collecting: "Long-term trends aren't on the bed's computer yet. The nightly charts below come from your recent nights.")
            ForEach(metrics.indices, id: \.self) { (i: Int) in
                TrendMetricRow(metric: metrics[i], points: store.trendPoints[metrics[i].id] ?? [])
            }
            TrendTiles(trends: store.weekTrends)
            WeeklyReviewCard(week: store.week)
            MonthlyReportCard()
            FitnessTrendCard()
            RecentNightsCharts(nights: store.nights)
        }
        .task(id: days) {
            await DataCenterStore.shared.loadTrends()
            await DataCenterStore.shared.loadNights()
        }
    }
}

/// One measure: its latest value, a sparkline over your shaded range, the trend in words.
struct TrendMetricRow: View {
    let metric: TrendMetric
    let points: [DayPoint]

    var body: some View {
        let _ = PerfProbe.render("TrendMetricRow")
        let latest: Double? = points.last?.value
        let status: String = DataCenterMath.status(value: latest, baseline: metric.baseline)
        let tone: DCTone = DataCenterMath.tone(status: status, goodDirection: nil)
        let trend: String? = DataCenterMath.trendLine(metric.trend, unit: metric.unit)
        NavigationLink {
            MetricDetailView(key: metric.key ?? metric.id, title: metric.title, unit: metric.unit,
                             initialPoints: points, initialBaseline: metric.baseline,
                             trend: metric.trend, marker: nil, fetchSeries: false)
        } label: {
            Card {
                HStack(alignment: .firstTextBaseline) {
                    Text(metric.title).font(.subheadline.weight(.semibold))
                    Spacer()
                    Text(DCFormat.optional(latest, unit: metric.unit))
                        .font(.headline.monospacedDigit())
                        .foregroundStyle(tone == .usual ? Color.primary : tone.color)
                    Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                }
                if points.count >= 2 {
                    DCBandChart(points: points, baseline: metric.baseline, height: 70, showAxes: false)
                } else {
                    Text("Not enough days to draw yet.").font(.caption).foregroundStyle(.secondary)
                }
                HStack {
                    if let t = trend { Text(t).font(.caption).foregroundStyle(.secondary) }
                    Spacer()
                    if let b = metric.baseline, b.hasRange {
                        Text("usual " + DCFormat.optional(b.low) + "–" + DCFormat.optional(b.high, unit: metric.unit))
                            .font(.caption2).foregroundStyle(.secondary)
                    }
                }
            }
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("data.trend." + (metric.key ?? metric.id))
    }
}
