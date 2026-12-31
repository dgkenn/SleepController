import SwiftUI

/// Data tab, Trends (GET /datacenter/trends?days=): "Your week" (GET /scorecard) on top, then
/// each measure's days against your own range (shaded), with its trend in words; tap one for
/// its detail. Below: this week against last week, the week's review, the month, fitness, the
/// recent nights' charts (the old Sleep tab) and, at the bottom, your records (usual ranges,
/// best and hardest nights, streaks).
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
            DCFreshnessLine(section: "trends")
            ScorecardCard()
            DataPatternsSection()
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
                            // a full-size touch target around the small chip
                            .frame(minHeight: 44)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("data.trends.days.\(d)")
                    .accessibilityAddTraits(d == days ? .isSelected : [])
                }
            }
            DCLoadNote(load: store.state(store.trendsKey), hasData: store.trendsDays == days && !metrics.isEmpty,
                       collecting: "Long-term trends aren't on the bed's computer yet. The nightly charts below come from your recent nights.",
                       section: "trends", savedKey: store.trendsKey)
            ForEach(metrics.indices, id: \.self) { (i: Int) in
                TrendMetricRow(metric: metrics[i], points: store.trendPoints[metrics[i].id] ?? [],
                               spark: store.trendSparks[metrics[i].id],
                               marks: store.trendMarks[metrics[i].id] ?? [])
            }
            TrendTiles(trends: store.weekTrends)
            WeeklyReviewCard(week: store.week)
            MonthlyReportCard()
            FitnessTrendCard()
            RecentNightsCharts(nights: store.nights)
            DataRecordsSection()
        }
        .task(id: days) {
            await DataCenterStore.shared.loadSummary()
            await DataCenterStore.shared.loadScorecard()
            await DataCenterStore.shared.loadTrends()
            await DataCenterStore.shared.loadNights()
        }
    }
}

/// One measure in the grammar (MetricRow): its latest value against your range, a sparkline
/// over your shaded band, the trend in words. Opens the measure's detail.
struct TrendMetricRow: View {
    let metric: TrendMetric
    let points: [DayPoint]
    let spark: SparkLayout?
    var marks: [TrendMark] = []

    var body: some View {
        let _ = PerfProbe.render("TrendMetricRow")
        let display: MetricDisplay = MetricGrammar.display(
            title: metric.title, value: points.last?.value, unit: metric.unit,
            low: metric.baseline?.low, high: metric.baseline?.high,
            goodDirection: MetricGrammar.direction(better: metric.better),
            slopePerWeek: metric.trend?.slopePerWeek, trendP: metric.trend?.p,
            direction: metric.trend?.direction, readings: metric.baseline?.n ?? points.count)
        NavigationLink {
            MetricDetailView(key: metric.key ?? metric.id, title: metric.title, unit: metric.unit,
                             initialPoints: points, initialBaseline: metric.baseline,
                             trend: metric.trend, marker: nil, fetchSeries: false)
        } label: {
            Card {
                MetricRow(display: display, spark: spark, showsChevron: true)
                if !marks.isEmpty {
                    TrendMarksRow(marks: marks).equatable()
                }
            }
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("data.trend." + (metric.key ?? metric.id))
    }
}
