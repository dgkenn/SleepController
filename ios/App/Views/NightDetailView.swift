import SwiftUI

/// One night, any night (from the nights list, Records, System > Nights, Home): the same
/// content as Data > Last night. Its report comes from GET /datacenter/last-night?date= and its
/// aligned timeline from GET /datacenter/night-timeline?date= (DataCenterStore keeps the last
/// few nights opened). Until the report arrives, the night's totals from the list show.
struct NightDetailView: View {
    let night: NightBrief

    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("NightDetailView")
        let date: String = String((night.date ?? "").prefix(10))
        let report: LastNightReport? = store.report(for: date)
        let load: DataCenterStore.Load = store.state("night." + date)
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if let r = report, !r.isEmpty {
                    NightReportContent(report: r, segments: [])
                } else {
                    NightBriefCard(night: night)
                    if load == .loading {
                        ProgressView().frame(maxWidth: .infinity, minHeight: 80)
                    } else if date.count >= 10 {
                        NightTimelineSection(date: date, report: nil, segments: [])
                    }
                }
                if let why = load.failure { ErrorBanner(text: why) }
                if date.count >= 10 { SharedNightCard(date: date) }
            }
            .padding()
        }
        .nightBackground()
        .accessibilityIdentifier("screen.nightDetail")
        .navigationTitle(title)
        .countsOpen("night.detail")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await DataCenterStore.shared.loadNight(date: date, force: true) }
        .task {
            await DataCenterStore.shared.loadNight(date: date)
            await DataCenterStore.shared.loadRecords()
        }
    }

    private var title: String {
        guard let d = night.date, let date = Hypnogram.date(String(d.prefix(10)) + "T12:00:00") else { return "Night" }
        return date.formatted(.dateTime.weekday(.wide).month().day())
    }
}

/// A night's totals as the nights list knows them (shown until its full report arrives).
struct NightBriefCard: View {
    let night: NightBrief

    var body: some View {
        let _ = PerfProbe.render("NightBriefCard")
        let eff: Double? = night.sleepEfficiency.map { (e: Double) -> Double in e <= 1 ? e * 100 : e }
        let asleep = NightGrammar.display("Asleep", night.totalSleepMin, unit: "min", key: "sleep_min")
        let efficiency = NightGrammar.display("Efficiency", eff.map { (e: Double) -> Double in e.rounded() },
                                              unit: "%", key: "efficiency")
        let deep = NightGrammar.display("Deep", night.deepMin, unit: "min", key: "deep_min")
        let rem = NightGrammar.display("REM", night.remMin, unit: "min", key: "rem_min")
        let hrv = NightGrammar.display("HRV", night.avgHrv.map { (v: Double) -> Double in v.rounded() },
                                       unit: "ms", key: "hrv")
        Card {
            Text(DCFormat.minutes(night.totalSleepMin) + " asleep").font(.title2.bold())
            MetricTileGrid {
                MetricTile(display: asleep)
                MetricTile(display: efficiency)
                MetricTile(display: deep)
                MetricTile(display: rem)
                MetricTile(display: hrv)
                MetricTile(title: "Wake-ups", value: night.wakeEvents, unit: nil, sub: "in the night")
            }
        }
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

/// "Someone else slept in the bed", for any night. Hidden until the box has answered (an older
/// one does not know the question).
struct SharedNightCard: View {
    let date: String
    @State private var shown: SharedNight?
    @State private var saving = false
    @State private var failed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if let s = shown {
                Toggle("Someone else slept in the bed", isOn: Binding<Bool>(
                    get: { s.shared },
                    set: { (v: Bool) in save(v, was: s) }))
                    .disabled(saving)
                    .accessibilityIdentifier("night.shared")
                Text(failed ? "Not saved. The bed's computer didn't answer. Try again." : s.note)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .task(id: date) { shown = try? await APIClient.shared.sharedNight(date) }
    }

    private func save(_ v: Bool, was: SharedNight) {
        shown = SharedNight(shared: v, why: v ? "you" : nil)
        saving = true
        failed = false
        Task {
            do {
                shown = try await APIClient.shared.markSharedNight(date, v)
            } catch {
                shown = was
                failed = true
            }
            saving = false
        }
    }
}
