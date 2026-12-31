import SwiftUI

/// Bed > More > Last night's bed: alerts first, then each temperature that was asked for, who
/// asked, how long the bed took to get there, how long it held, and what ended it.
struct BedReportView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("BedReportView")
        let report: BedReport? = model.bedReport
        DetailScreen(title: "Last night's bed") {
            if let r = report, !r.isEmpty {
                content(r)
            } else {
                Card {
                    Text(BedReportText.empty)
                        .font(.subheadline).foregroundStyle(.secondary)
                        .accessibilityIdentifier("bedReport.empty")
                }
            }
        }
        .accessibilityIdentifier("screen.bedReport")
        .countsOpen("bed.report")
        .task { await model.refreshBedReport(force: true) }
    }

    @ViewBuilder private func content(_ r: BedReport) -> some View {
        let alerts: [String] = r.shownAlerts
        let asks: [BedReportAsk] = r.shownAsks
        if !alerts.isEmpty {
            Card {
                SectionLabel(text: "Alerts")
                ForEach(alerts.indices, id: \.self) { (i: Int) in
                    Label(alerts[i], systemImage: "exclamationmark.triangle.fill")
                        .font(.subheadline).foregroundStyle(.orange)
                }
            }
        }
        Card {
            SectionLabel(text: nightLabel(r.night))
            Text(BedReportText.line(r)).font(.headline)
                .accessibilityIdentifier("bedReport.summary")
            Text("Temperatures are the bed's water.")
                .font(.caption).foregroundStyle(.secondary)
        }
        ForEach(asks.indices, id: \.self) { (i: Int) in
            BedReportAskCard(ask: asks[i])
        }
    }

    private func nightLabel(_ night: String?) -> String {
        guard let n = night, let d = Hypnogram.date(n + "T12:00:00") else { return "Last night" }
        return "Night of " + d.formatted(.dateTime.weekday(.abbreviated).month(.abbreviated).day())
    }
}

struct BedReportAskCard: View {
    let ask: BedReportAsk

    var body: some View {
        let _ = PerfProbe.render("BedReportAskCard")
        let mark: BedReportMark? = BedReportText.mark(ask)
        let ending: String = BedReportText.ending(ask)
        Card {
            HStack {
                Text(heading).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                Spacer()
                if let m = mark {
                    Label(m.label, systemImage: m.icon)
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(tint(m))
                }
            }
            Text(BedReportText.target(ask)).font(.title3.weight(.semibold)).monospacedDigit()
            Text(BedReportText.progress(ask)).font(.subheadline).monospacedDigit()
            if !ending.isEmpty {
                Text(ending).font(.caption).foregroundStyle(.secondary)
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("bedReport.ask")
    }

    private var heading: String {
        let who: String = BedReportText.who(ask)
        var parts: [String] = []
        if let d = Hypnogram.date(ask.at) {
            parts.append(d.formatted(date: .omitted, time: .shortened))
        }
        if !who.isEmpty { parts.append(who) }
        return parts.joined(separator: " · ")
    }

    private func tint(_ m: BedReportMark) -> Color {
        switch m {
        case .ok: return Theme.good
        case .slow: return .orange
        case .missed: return .red
        case .replaced, .running: return .secondary
        }
    }
}
