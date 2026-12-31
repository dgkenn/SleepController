import SwiftUI

/// Reports section (#19 mood, #14 alcohol): what lifts your mood, and your personal alcohol
/// dose-response. Both carry honest uncertainty (effect sizes with bootstrap CIs and n) and stay
/// quiet until there is enough data. Box: GET /insights/mood, GET /insights/alcohol.
struct InsightsReportView: View {
    @State private var mood: MoodInsight?
    @State private var alcohol: AlcoholInsight?
    @State private var error: String?

    var body: some View {
        let _ = PerfProbe.render("InsightsReportView")
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if let e = error { ErrorBanner(text: e) }
                moodCard
                alcoholCard
            }
            .padding()
        }
        .nightBackground()
        .navigationTitle("What moves your sleep")
        .countsOpen("report.sleep")
        .refreshable { await load() }
        .task { await load() }
    }

    @ViewBuilder
    private var moodCard: some View {
        Card {
            SectionLabel(text: "What lifts your mood")
            if let m = mood {
                if let insight = m.insight { Text(insight).font(.subheadline) }
                if let note = m.note { Text(note).font(.caption).foregroundStyle(.secondary) }
                ForEach((m.factors ?? []).filter { $0.clear == true }) { f in
                    HStack {
                        Image(systemName: f.direction == "lifts" ? "arrow.up.circle.fill" : "arrow.down.circle.fill")
                            .foregroundStyle(f.direction == "lifts" ? Theme.good : Color.orange)
                        Text(f.label ?? f.factor ?? "").font(.footnote)
                        Spacer()
                        Text("n=\(f.n ?? 0)").font(.caption2).foregroundStyle(.secondary)
                    }
                }
            } else {
                Text("Loading…").font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder
    private var alcoholCard: some View {
        Card {
            SectionLabel(text: "Alcohol and your nights")
            if let a = alcohol {
                if let h = a.headline { Text(h).font(.subheadline) }
                else { Text("Not enough nights with and without a drink yet.")
                        .font(.footnote).foregroundStyle(.secondary) }
                ForEach(a.buckets ?? []) { b in
                    let clear = (b.effects ?? []).filter { $0.worse == true }
                    if !clear.isEmpty {
                        Text(b.bucket == "two_plus" ? "Two or more drinks (\(b.n ?? 0) nights)"
                                                     : "One drink (\(b.n ?? 0) nights)")
                            .font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                        ForEach(clear) { e in
                            Text("· \(e.label ?? "") \(diff(e)) \(ciText(e.ci, e.unit))")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
            } else {
                Text("Loading…").font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

    private func diff(_ e: AlcoholEffect) -> String {
        guard let d = e.diff else { return "" }
        return String(format: "%+.0f %@", d, e.unit ?? "")
    }

    private func ciText(_ ci: [Double]?, _ unit: String?) -> String {
        guard let ci, ci.count == 2 else { return "" }
        return String(format: "(95%% CI %.0f…%.0f %@)", ci[0], ci[1], unit ?? "")
    }

    private func load() async {
        do {
            mood = try await APIClient.shared.moodInsight()
            alcohol = try await APIClient.shared.alcoholInsight()
            error = nil
        } catch { self.error = error.localizedDescription }
    }
}
