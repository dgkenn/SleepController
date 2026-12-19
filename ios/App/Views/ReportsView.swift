import Charts
import SwiftUI

/// The old Sleep tab's reports, now cards inside the Data tab (DataCenterView): the last three
/// weeks of nights (sleep, deep + REM, wake-ups), the week's review with its experiment, and
/// what the disruptor analysis found. The full reports (doctor, airway) stay in the web
/// dashboard (the Data tab's top-right button).

/// Sleep by stage and wake-ups over the recent nights (Trends).
struct RecentNightsCharts: View {
    let nights: [NightBrief]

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
        let _ = PerfProbe.render("RecentNightsCharts")
        if !nights.isEmpty {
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
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("Sleep by stage, last \(nights.count) nights")
                .accessibilityValue(RecentNightsCharts.spoken(average(\.totalSleepMin), average(\.deepMin), average(\.remMin)))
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
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("Wake-ups, last \(nights.count) nights")
                .accessibilityValue(RecentNightsCharts.wakeSpoken(average(\.wakeEvents)))
            }
        }
    }

    static func spoken(_ total: Double?, _ deep: Double?, _ rem: Double?) -> String {
        var parts: [String] = []
        if let t = total { parts.append("average " + DCFormat.minutes(t) + " asleep") }
        if let d = deep { parts.append("deep " + DCFormat.minutes(d)) }
        if let r = rem { parts.append("REM " + DCFormat.minutes(r)) }
        return parts.isEmpty ? "no data" : parts.joined(separator: ", ")
    }

    static func wakeSpoken(_ w: Double?) -> String {
        guard let w else { return "no data" }
        return "average " + DCFormat.number((w * 10).rounded() / 10) + " a night"
    }

    private func average(_ key: KeyPath<NightBrief, Double?>) -> Double? {
        let v = nights.compactMap { $0[keyPath: key] }
        return v.isEmpty ? nil : v.reduce(0, +) / Double(v.count)
    }
}

/// The last two weeks of nights, newest first; each opens its night (Last night).
struct NightsListCard: View {
    let nights: [NightBrief]

    var body: some View {
        let _ = PerfProbe.render("NightsListCard")
        if !nights.isEmpty {
            Card {
                SectionLabel(text: "Recent nights")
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
    }
}

/// The week's review and its one suggestion, startable as an experiment (Trends).
struct WeeklyReviewCard: View {
    let week: WeeklyReview?
    @State private var started: String?
    @State private var error: String?

    var body: some View {
        let _ = PerfProbe.render("WeeklyReviewCard")
        if let w = week, (w.nights ?? 0) > 0 {
            Card {
                SectionLabel(text: "This week")
                if let e = error { ErrorBanner(text: e) }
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
                    .controlSize(.large)
                    .disabled(started == key)
                }
                WeeklyHubParts(week: w)
            }
        }
    }
}

/// The review's hub parts (docs/HUB.md part 7): what was learned, what the bed changed, what
/// is still unknown, and one proposal you can take or leave (the brief's accept / decline).
struct WeeklyHubParts: View {
    let week: WeeklyReview
    @State private var answered: String?
    @State private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            let learned: [HubLearned] = week.learned ?? []
            let changed: [String] = week.bedChanged ?? []
            let unknowns: [HubUnknown] = week.unknowns ?? []
            if !learned.isEmpty {
                Text("What we learned").font(.footnote.weight(.semibold))
                ForEach(Array(learned.enumerated()), id: \.offset) { item in
                    Text(item.element.text ?? "").font(.footnote)
                }
            }
            if !changed.isEmpty {
                Text("What the bed changed").font(.footnote.weight(.semibold))
                ForEach(changed, id: \.self) { Text($0).font(.footnote) }
            }
            if !unknowns.isEmpty {
                Text("Still unknown").font(.footnote.weight(.semibold))
                ForEach(Array(unknowns.enumerated()), id: \.offset) { item in
                    Text((item.element.label ?? "") + ": " + (item.element.needs ?? ""))
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            if let e = error { ErrorBanner(text: e) }
            if let p = week.proposal { proposalRow(p) }
        }
    }

    @ViewBuilder private func proposalRow(_ p: HubAction) -> some View {
        Text("One change to try").font(.footnote.weight(.semibold))
        Text(p.label ?? "").font(.subheadline.weight(.medium))
        if let d = p.detail { Text(d).font(.footnote).foregroundStyle(.secondary) }
        if let a = answered {
            Text(a).font(.footnote).foregroundStyle(.secondary)
        } else {
            HStack(spacing: 10) {
                Button("Accept") { answer(p, accept: true) }
                    .buttonStyle(.borderedProminent)
                    .accessibilityIdentifier("weekly.accept")
                Button("Not now") { answer(p, accept: false) }
                    .buttonStyle(.bordered)
                    .accessibilityIdentifier("weekly.decline")
            }
        }
    }

    private func answer(_ p: HubAction, accept: Bool) {
        Task {
            do {
                if accept {
                    try await APIClient.shared.acceptAction(id: p.id)
                    answered = "Started. It will be checked for you."
                } else {
                    try await APIClient.shared.declineAction(id: p.id, days: 14)
                    answered = "Left for now."
                }
                error = nil
            } catch {
                self.error = error.localizedDescription
            }
        }
    }
}

/// What the disruptor analysis found, and the way to mood & alcohol (What moves you).
struct DisruptorsCard: View {
    let report: DisruptorReport?

    var body: some View {
        let _ = PerfProbe.render("DisruptorsCard")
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
                .frame(minHeight: 44)
                .accessibilityIdentifier("data.insights")
        }
    }
}


/// This week against last week: sleep, efficiency, HRV, wake-ups, as MetricTiles (the arrow
/// and words say which way; no colour, since this is not a range).
struct TrendTiles: View {
    let trends: [Trend]
    var body: some View {
        let _ = PerfProbe.render("TrendTiles")
        if !trends.isEmpty {
            MetricTileGrid {
                ForEach(trends) { (t: Trend) in
                    MetricTile(display: TrendTiles.display(t))
                }
            }
        }
    }

    static func display(_ t: Trend) -> MetricDisplay {
        let now: String = String(format: t.format, t.now)
        guard let d = t.delta, let b = t.before else {
            return MetricDisplay(title: t.label, valueText: now, statusText: "this week")
        }
        let before: String = String(format: t.format, b)
        let trend: MetricTrend = abs(d) < 1e-9 ? .steady : (d > 0 ? .rising : .falling)
        return MetricDisplay(title: t.label, valueText: now, statusText: "this week", trend: trend,
                             trendText: "from " + before + " last week")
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
        .frame(minHeight: 44)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
    }

    private var day: String {
        guard let d = night.date, let date = Hypnogram.date(d + "T12:00:00") else { return night.date ?? "" }
        return date.formatted(.dateTime.weekday(.abbreviated).month(.abbreviated).day())
    }
}
