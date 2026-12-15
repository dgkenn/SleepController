import Charts
import SwiftUI

/// One night: the stage timeline (hypnogram), heart rate, and the bed against the room, from
/// GET /nights/{date}/samples.
struct NightDetailView: View {
    let night: NightBrief
    @State private var samples: [NightSample] = []
    @State private var loading = true
    @State private var error: String?
    // worked out once when the samples arrive, not on every redraw
    @State private var segs: [StageSegment] = []
    @State private var hr: [Point] = []
    @State private var temps: [Point] = []

    private struct Point: Identifiable {
        var id: String { series + String(at.timeIntervalSince1970) }
        let at: Date
        let value: Double
        let series: String
    }

    var body: some View {
        let _ = PerfProbe.render("NightDetailView")
        let totals = Hypnogram.totals(segs)
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                summary
                if let e = error { ErrorBanner(text: e) }
                if loading {
                    ProgressView().frame(maxWidth: .infinity, minHeight: 120)
                } else if segs.isEmpty {
                    Card {
                        Text("No stage data was recorded for this night.")
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                } else {
                    Card {
                        SectionLabel(text: "Stages")
                        Chart(segs) { s in
                            RectangleMark(xStart: .value("Start", s.start), xEnd: .value("End", s.end),
                                          y: .value("Stage", s.stage.label))
                                .foregroundStyle(color(s.stage))
                                .cornerRadius(2)
                        }
                        .chartYScale(domain: Stage.allCases.sorted { $0.lane < $1.lane }.map(\.label))
                        .chartXAxis {
                            AxisMarks(values: .stride(by: .hour)) { _ in
                                AxisGridLine()
                                AxisValueLabel(format: .dateTime.hour())
                            }
                        }
                        .frame(height: 170)
                        HStack(spacing: 10) {
                            ForEach([Stage.deep, .rem, .light, .awake], id: \.self) { st in
                                VStack(spacing: 2) {
                                    Circle().fill(color(st)).frame(width: 8, height: 8)
                                    Text(st.label).font(.caption2).foregroundStyle(.secondary)
                                    Text("\(Int((totals[st] ?? 0).rounded())) min").font(.caption.monospacedDigit())
                                }
                                .frame(maxWidth: .infinity)
                            }
                        }
                    }
                    if !hr.isEmpty {
                        Card {
                            SectionLabel(text: "Heart rate")
                            Chart(hr) { p in
                                LineMark(x: .value("Time", p.at), y: .value("bpm", p.value))
                                    .interpolationMethod(.monotone)
                                    .foregroundStyle(Theme.warm)
                            }
                            .chartYScale(domain: .automatic(includesZero: false))
                            .chartXAxis {
                                AxisMarks(values: .stride(by: .hour)) { _ in
                                    AxisGridLine()
                                    AxisValueLabel(format: .dateTime.hour())
                                }
                            }
                            .frame(height: 130)
                            if let lo = hr.map(\.value).min() {
                                Text("Lowest \(Int(lo)) bpm").font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                    if !temps.isEmpty {
                        Card {
                            SectionLabel(text: "Bed and room")
                            Chart(temps) { p in
                                LineMark(x: .value("Time", p.at), y: .value("°F", p.value))
                                    .foregroundStyle(by: .value("Where", p.series))
                                    .interpolationMethod(.monotone)
                            }
                            .chartForegroundStyleScale(["Bed": Theme.warm, "Room": Theme.cool])
                            .chartYScale(domain: .automatic(includesZero: false))
                            .chartXAxis {
                                AxisMarks(values: .stride(by: .hour)) { _ in
                                    AxisGridLine()
                                    AxisValueLabel(format: .dateTime.hour())
                                }
                            }
                            .frame(height: 150)
                        }
                    }
                }
            }
            .padding()
        }
        .nightBackground()
        .accessibilityIdentifier("screen.nightDetail")
        .navigationTitle(title)
        .navigationBarTitleDisplayMode(.inline)
        .task { await load() }
    }

    private var title: String {
        guard let d = night.date, let date = Hypnogram.date(d + "T12:00:00") else { return "Night" }
        return date.formatted(.dateTime.weekday(.wide).month().day())
    }

    @ViewBuilder private var summary: some View {
        Card {
            HStack(alignment: .firstTextBaseline) {
                Text(night.totalSleepMin.map { String(format: "%.1f h asleep", $0 / 60) } ?? "--")
                    .font(.title2.bold())
                Spacer()
                if let e = night.sleepEfficiency {
                    Text(String(format: "%.0f%% efficient", e <= 1 ? e * 100 : e))
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            HStack(spacing: 10) {
                MiniStat(title: "Deep", value: night.deepMin.map { "\(Int($0)) min" } ?? "--", sub: " ")
                MiniStat(title: "REM", value: night.remMin.map { "\(Int($0)) min" } ?? "--", sub: " ")
                MiniStat(title: "HRV", value: night.avgHrv.map { "\(Int($0)) ms" } ?? "--", sub: " ")
                MiniStat(title: "Wake-ups", value: night.wakeEvents.map { "\(Int($0))" } ?? "--", sub: " ")
            }
        }
    }

    /// Samples within 16 hours of the night's middle: one stray timestamp (a clock reset, 1970)
    /// stretched the hourly axis over decades -- hundreds of thousands of ticks, a hang.
    private static func oneNight(_ s: [NightSample]) -> [NightSample] {
        let times = s.compactMap { Hypnogram.date($0.ts) }.sorted()
        guard !times.isEmpty else { return s }
        let mid = times[times.count / 2]
        return s.filter { x in
            guard let t = Hypnogram.date(x.ts) else { return false }
            return abs(t.timeIntervalSince(mid)) <= 16 * 3600
        }
    }

    private func points(_ k: KeyPath<NightSample, Double?>, _ series: String) -> [Point] {
        // one point a minute at most: the charts stay light on long nights
        var out: [Point] = []
        var last: Date?
        for s in samples {
            guard let v = s[keyPath: k], v > 0, let at = Hypnogram.date(s.ts) else { continue }
            if let l = last, at.timeIntervalSince(l) < 60 { continue }
            out.append(Point(at: at, value: v, series: series))
            last = at
        }
        return out
    }

    private func color(_ s: Stage) -> Color {
        switch s {
        case .awake: return Theme.warm
        case .rem: return Theme.cool
        case .light: return Theme.mid.opacity(0.7)
        case .deep: return Color(red: 0.30, green: 0.30, blue: 0.85)
        }
    }

    private func load() async {
        guard let d = night.date else { loading = false; return }
        do {
            samples = Self.oneNight(try await APIClient.shared.nightSamples(date: d))
            segs = Hypnogram.segments(samples)
            hr = points(\.heartRate, "Heart rate")
            temps = points(\.bedTempF, "Bed") + points(\.roomTempF, "Room")
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
        loading = false
    }
}

/// The sleep-window coach (CBT-I): how long to spend in bed for the next week, and why.
struct SleepWindowCard: View {
    @State private var advice: SleepWindowAdvice?
    @State private var showTips = false

    var body: some View {
        let _ = PerfProbe.render("SleepWindowCard")
        if let a = advice, let tib = a.recommendedTibMin, (a.eligibleNights ?? 0) > 0 {
            Card {
                SectionLabel(text: "Sleep window coach")
                HStack(alignment: .firstTextBaseline) {
                    Text(DayContext.span(Int(tib))).font(.title2.bold())
                    Text("in bed").foregroundStyle(.secondary)
                    Spacer()
                    if let c = a.changeMin, abs(c) >= 1 {
                        Text(String(format: "%+.0f min", c)).font(.caption.weight(.semibold))
                            .foregroundStyle(c > 0 ? Theme.good : .orange)
                    }
                }
                Text(directionText(a.direction)).font(.subheadline.weight(.medium))
                if let r = a.rationale { Text(r).font(.footnote).foregroundStyle(.secondary) }
                ForEach(a.safetyNotes ?? [], id: \.self) { n in
                    Label(n, systemImage: "exclamationmark.shield").font(.caption).foregroundStyle(.orange)
                }
                if let tips = a.tips, !tips.isEmpty {
                    DisclosureGroup("Tips for tonight", isExpanded: $showTips) {
                        ForEach(tips, id: \.self) { t in
                            Label(t, systemImage: "lightbulb").font(.footnote)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                    .font(.footnote)
                }
                Text("Advice only: the bed doesn't change your schedule.").font(.caption2).foregroundStyle(.secondary)
            }
        } else {
            Color.clear.frame(height: 0)
                .task { advice = try? await APIClient.shared.sleepWindow() }
        }
    }

    private func directionText(_ d: String?) -> String {
        switch d {
        case "compress": return "Spend a little less time in bed: it deepens and consolidates sleep."
        case "expand": return "You're sleeping efficiently: you can give yourself a bit more time in bed."
        default: return "Keep your current window this week."
        }
    }
}
