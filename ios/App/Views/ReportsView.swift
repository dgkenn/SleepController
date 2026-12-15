import Charts
import SwiftUI

/// Native reports: the last three weeks of nights (sleep, deep + REM, wake-ups) and what the
/// disruptor analysis found. The full reports (doctor, airway) stay in the Dashboard tab.
struct ReportsView: View {
    @State private var nights: [NightBrief] = []
    @State private var report: DisruptorReport?
    @State private var week: WeeklyReview?
    @State private var started: String?
    @State private var error: String?
    @State private var showDashboard = false

    private struct Bar: Identifiable {
        var id: String { day + kind }
        let day: String
        let kind: String
        let hours: Double
    }

    private var stageBars: [Bar] {
        nights.flatMap { n -> [Bar] in
            guard let d = n.date?.suffix(5) else { return [] }
            let total = (n.totalSleepMin ?? 0) / 60
            let deep = (n.deepMin ?? 0) / 60
            let rem = (n.remMin ?? 0) / 60
            return [Bar(day: String(d), kind: "Deep", hours: deep),
                    Bar(day: String(d), kind: "REM", hours: rem),
                    Bar(day: String(d), kind: "Light", hours: max(0, total - deep - rem))]
        }
    }

    var body: some View {
        let _ = PerfProbe.render("ReportsView")
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if let e = error { ErrorBanner(text: e) }
                    TrendTiles(trends: Trends.weekOverWeek(nights))
                    FitnessTrendCard()
                    if let w = week, (w.nights ?? 0) > 0 {
                        Card {
                            SectionLabel(text: "This week")
                            if let h = w.headline { Text(h).font(.footnote) }
                            if let s = w.suggestion?.text {
                                Text(s).font(.subheadline.weight(.medium))
                            }
                            if let key = w.suggestion?.template {
                                Button(started == key ? "Started: two weeks, alternating" : "Try it as an experiment") {
                                    Task {
                                        do {
                                            try await APIClient.shared.startExperiment(key: key)
                                            started = key
                                        } catch {
                                            self.error = error.localizedDescription
                                        }
                                    }
                                }
                                .buttonStyle(.borderedProminent)
                                .disabled(started == key)
                            }
                        }
                    }
                    MonthlyReportCard()
                    Card {
                        SectionLabel(text: "Sleep, last \(nights.count) nights")
                        Chart(stageBars) { b in
                            BarMark(x: .value("Night", b.day), y: .value("Hours", b.hours))
                                .foregroundStyle(by: .value("Stage", b.kind))
                        }
                        .chartForegroundStyleScale(["Deep": Color(red: 0.30, green: 0.30, blue: 0.85),
                                                    "REM": Theme.cool, "Light": Theme.mid.opacity(0.55)])
                        .chartXAxis { AxisMarks(values: .automatic(desiredCount: 5)) }
                        .frame(height: 200)
                        if let avg = average(\.totalSleepMin) {
                            Text(String(format: "Average %.1f h asleep", avg / 60))
                                .font(.footnote).foregroundStyle(.secondary)
                        }
                    }
                    Card {
                        SectionLabel(text: "Wake-ups")
                        Chart(nights) { n in
                            if let d = n.date?.suffix(5), let w = n.wakeEvents {
                                LineMark(x: .value("Night", String(d)), y: .value("Wake-ups", w))
                                PointMark(x: .value("Night", String(d)), y: .value("Wake-ups", w))
                            }
                        }
                        .chartXAxis { AxisMarks(values: .automatic(desiredCount: 5)) }
                        .frame(height: 140)
                    }
                    SleepWindowCard()
                    if !nights.isEmpty {
                        Card {
                            SectionLabel(text: "Nights")
                            let list = Array(nights.reversed().prefix(14))
                            ForEach(list) { n in
                                NavigationLink {
                                    NightDetailView(night: n)
                                } label: {
                                    NightRow(night: n)
                                }
                                .buttonStyle(.plain)
                                .accessibilityIdentifier("night.row.\(n.date ?? "")")
                                if n.id != list.last?.id { Divider().opacity(0.3) }
                            }
                        }
                    }
                    Card {
                        SectionLabel(text: "What changes your nights")
                        let found = (report?.factors ?? []).compactMap(\.headline)
                        if found.isEmpty {
                            Text("Nothing stands out yet. Each factor needs several nights with and without it; log caffeine, drinks and mood in Today to help.")
                                .font(.footnote).foregroundStyle(.secondary)
                        } else {
                            ForEach(found, id: \.self) { Text($0).font(.footnote) }
                        }
                        NavigationLink("Mood & alcohol insights") { InsightsReportView() }
                            .font(.footnote)
                    }
                }
                .padding()
            }
            .nightBackground()
            .navigationTitle("Sleep")
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button { showDashboard = true } label: {
                        Label("Full dashboard", systemImage: "chart.xyaxis.line")
                    }
                    .accessibilityIdentifier("sleep.dashboard")
                }
            }
            .sheet(isPresented: $showDashboard) { DashboardView() }
            .refreshable { await load() }
            .task { await load() }
        }
    }

    private func average(_ key: KeyPath<NightBrief, Double?>) -> Double? {
        let v = nights.compactMap { $0[keyPath: key] }
        return v.isEmpty ? nil : v.reduce(0, +) / Double(v.count)
    }

    private func load() async {
        do {
            nights = try await APIClient.shared.nights(limit: 21).sorted { ($0.date ?? "") < ($1.date ?? "") }
            report = try? await APIClient.shared.disruptors()
            week = try? await APIClient.shared.weeklyReview()
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }
}


/// This week against last week: sleep, efficiency, HRV, wake-ups.
struct TrendTiles: View {
    let trends: [Trend]
    var body: some View {
        let _ = PerfProbe.render("TrendTiles")
        if !trends.isEmpty {
            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 10) {
                ForEach(trends) { t in
                    VStack(alignment: .leading, spacing: 4) {
                        Text(t.label.uppercased()).font(.caption2.weight(.semibold)).foregroundStyle(.secondary)
                        Text(String(format: t.format, t.now)).font(.title3.bold().monospacedDigit())
                        if let d = t.delta, let b = t.before {
                            HStack(spacing: 3) {
                                Image(systemName: d >= 0 ? "arrow.up.right" : "arrow.down.right")
                                Text("from " + String(format: t.format, b))
                            }
                            .font(.caption2)
                            .foregroundStyle(t.better == nil ? Color.secondary : (t.better! ? Theme.good : Color.orange))
                        } else {
                            Text("this week").font(.caption2).foregroundStyle(.secondary)
                        }
                    }
                    .padding(12)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Theme.card.opacity(0.92), in: RoundedRectangle(cornerRadius: 16))
                    .overlay(RoundedRectangle(cornerRadius: 16).stroke(Theme.cardStroke))
                }
            }
        }
    }
}

/// One night in the list.
struct NightRow: View {
    let night: NightBrief
    var body: some View {
        let _ = PerfProbe.render("NightRow")
        HStack {
            VStack(alignment: .leading, spacing: 2) {
                Text(day).font(.subheadline.weight(.medium))
                Text([night.deepMin.map { "deep \(Int($0)) min" }, night.wakeEvents.map { "\(Int($0)) wake-ups" }]
                        .compactMap { $0 }.joined(separator: " · "))
                    .font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            Text(night.totalSleepMin.map { String(format: "%.1f h", $0 / 60) } ?? "--")
                .font(.headline.monospacedDigit())
            Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
        }
        .padding(.vertical, 4)
        .contentShape(Rectangle())
    }

    private var day: String {
        guard let d = night.date, let date = Hypnogram.date(d + "T12:00:00") else { return night.date ?? "" }
        return date.formatted(.dateTime.weekday(.abbreviated).month(.abbreviated).day())
    }
}
