import SwiftUI

/// Records (GET /datacenter/records), shown at the bottom of Trends: your usual ranges in one
/// place, your best and worst nights and why, and streaks.
struct DataRecordsSection: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("DataRecordsSection")
        let r: RecordsReport? = store.records
        let baselines: [RecordBaseline] = r?.baselines ?? []
        let best: [RecordDay] = r?.best ?? []
        let worst: [RecordDay] = r?.worst ?? []
        let streaks: [JSONValue] = r?.streaks ?? []
        VStack(alignment: .leading, spacing: 16) {
            Text("Records").font(.title3.weight(.semibold)).padding(.top, 8)
            DCLoadNote(load: store.state("records"), hasData: r != nil,
                       collecting: "Records aren't on the bed's computer yet. They need a few weeks of nights.")
            if r != nil && baselines.isEmpty && best.isEmpty && worst.isEmpty && streaks.isEmpty {
                DCWaitingCard(why: "No records yet: they need a few weeks of nights.",
                              when: "Your first usual ranges appear after about two weeks.")
            }
            if !baselines.isEmpty {
                Card {
                    SectionLabel(text: "Your usual ranges")
                    ForEach(baselines.indices, id: \.self) { (i: Int) in
                        RecordBaselineRow(b: baselines[i])
                        if i < baselines.count - 1 { Divider().opacity(0.3) }
                    }
                }
            }
            if !best.isEmpty {
                RecordDaysCard(title: "Best nights", icon: "star.fill", days: best)
            }
            if !worst.isEmpty {
                RecordDaysCard(title: "Hardest nights", icon: "cloud.rain", days: worst)
            }
            if !streaks.isEmpty {
                Card {
                    SectionLabel(text: "Streaks")
                    ForEach(streaks.indices, id: \.self) { (i: Int) in
                        Label(streaks[i].summary, systemImage: "flame")
                            .font(.footnote)
                    }
                }
            }
        }
        .task { await DataCenterStore.shared.loadRecords() }
    }
}

/// One usual range in the grammar: the range is the value, the band has no dot.
struct RecordBaselineRow: View {
    let b: RecordBaseline

    var body: some View {
        let _ = PerfProbe.render("RecordBaselineRow")
        let name: String = b.name ?? b.key.map { DCKey.human($0) } ?? "Measure"
        let display: MetricDisplay = MetricGrammar.rangeDisplay(title: name, low: b.low, high: b.high,
                                                                median: b.median, unit: b.unit, readings: b.n)
        MetricRow(display: display)
    }
}

struct RecordDaysCard: View {
    let title: String
    let icon: String
    let days: [RecordDay]

    var body: some View {
        let _ = PerfProbe.render("RecordDaysCard")
        Card {
            Label(title.uppercased(), systemImage: icon)
                .font(.caption2.weight(.semibold))
                .foregroundStyle(.secondary)
            ForEach(days.indices, id: \.self) { (i: Int) in
                RecordDayRow(day: days[i])
                if i < days.count - 1 { Divider().opacity(0.3) }
            }
        }
    }
}

/// One record night; opens that night's stages, heart rate and temperatures.
struct RecordDayRow: View {
    let day: RecordDay

    var body: some View {
        let _ = PerfProbe.render("RecordDayRow")
        let text = VStack(alignment: .leading, spacing: 2) {
            Text(DCFormat.day(day.date)).font(.subheadline.weight(.medium))
            if let w = day.why { Text(w).font(.caption).foregroundStyle(.secondary) }
        }
        if let d = day.date, d.count >= 10 {
            NavigationLink {
                NightDetailView(night: NightBrief(date: String(d.prefix(10))))
            } label: {
                HStack {
                    text
                    Spacer()
                    Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                        .accessibilityHidden(true)
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("data.record." + String(d.prefix(10)))
        } else {
            text
        }
    }
}
