import SwiftUI

/// Data tab, Summary (GET /datacenter/summary): the section the tab opens on. Last night in one
/// sentence, the few things outside your usual range (each opens its section), "everything else
/// is in your usual range", what is still waiting with the reason and when it will arrive, and
/// how fresh each source is.
struct DataSummarySection: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("DataSummarySection")
        let s: DataSummary? = store.summary
        let notable: [SummaryNotable] = s?.notable ?? []
        let waiting: [SummaryWaiting] = s?.waiting ?? []
        VStack(alignment: .leading, spacing: 16) {
            DCLoadNote(load: store.state("summary"), hasData: s != nil,
                       collecting: "The summary isn't on the bed's computer yet. The other sections work on their own.",
                       savedKey: "summary")
            if let s {
                SummaryVerdictCard(verdict: s.verdict, night: s.night)
                if !notable.isEmpty {
                    Card {
                        SectionLabel(text: "Worth a look")
                        ForEach(notable.indices, id: \.self) { (i: Int) in
                            SummaryNotableRow(item: notable[i], index: i)
                            if i < notable.count - 1 { Divider().opacity(0.3) }
                        }
                    }
                }
                if let line = s.inRangeLine {
                    Label(line, systemImage: "checkmark.circle")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .accessibilityIdentifier("data.summary.inRange")
                }
                if !waiting.isEmpty {
                    SummaryWaitingCard(groups: waiting)
                }
                SummarySourcesCard(sources: s.sources)
                if let line = DataFreshness.line(updated: s.generated, from: nil, now: Date()) {
                    Text(line)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .accessibilityIdentifier("data.freshness")
                }
            }
        }
        .task { await DataCenterStore.shared.loadSummary() }
    }
}

/// Last night in one sentence, against your own usual (never a score).
struct SummaryVerdictCard: View {
    let verdict: SummaryVerdict?
    let night: String?

    private static func icon(_ t: DataTone) -> String {
        switch t {
        case .good: return "arrow.up.right.circle"
        case .poor: return "arrow.down.right.circle"
        default: return "moon.zzz"
        }
    }

    private static func tint(_ t: DataTone) -> Color {
        switch t {
        case .good: return Theme.good
        case .poor: return .orange
        default: return .secondary
        }
    }

    var body: some View {
        let _ = PerfProbe.render("SummaryVerdictCard")
        let text: String = (verdict?.text ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let tone: DataTone = verdict?.toneKind ?? .unknown
        let heading: String = night == nil ? "Last night" : DCFormat.day(night)
        Card {
            if text.isEmpty {
                Label("No night recorded yet", systemImage: "moon.zzz")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.secondary)
                Text("Wear the Watch to bed or start the night from Bed. The summary fills in the next morning.")
                    .font(.footnote).foregroundStyle(.secondary)
            } else {
                Label(heading, systemImage: Self.icon(tone))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(Self.tint(tone))
                Text(text)
                    .font(.headline)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("data.summary.verdict")
            }
        }
    }
}

/// One thing outside your usual range; opens the section that has the detail.
struct SummaryNotableRow: View {
    let item: SummaryNotable
    let index: Int

    private static func target(_ open: String?) -> DataSection {
        switch (open ?? "").lowercased() {
        case "biomarker", "biomarkers": return .biomarkers
        case "trend", "trends": return .trends
        case "night", "lastnight": return .lastNight
        case "driver", "drivers": return .drivers
        default: return .summary
        }
    }

    private static func tint(_ t: DataTone) -> Color {
        switch t {
        case .attention: return .orange
        case .good: return Theme.good
        default: return .secondary
        }
    }

    var body: some View {
        let _ = PerfProbe.render("SummaryNotableRow")
        let tone: DataTone = item.toneKind
        let to: DataSection = Self.target(item.open ?? item.kind)
        Button {
            DataCenterStore.shared.section = to
        } label: {
            HStack(alignment: .top, spacing: 10) {
                Circle().fill(Self.tint(tone)).frame(width: 8, height: 8).padding(.top, 6)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 2) {
                    Text(item.title ?? "Something").font(.subheadline.weight(.medium))
                    if let t = item.text {
                        Text(t).font(.caption).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                Spacer(minLength: 4)
                Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                    .accessibilityHidden(true)
            }
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("data.summary.notable.\(index)")
    }
}

/// What has no value yet, grouped by cause, each with its reason and when it will arrive.
struct SummaryWaitingCard: View {
    let groups: [SummaryWaiting]

    var body: some View {
        let _ = PerfProbe.render("SummaryWaitingCard")
        Card {
            SectionLabel(text: "Still waiting")
            ForEach(groups.indices, id: \.self) { (i: Int) in
                VStack(alignment: .leading, spacing: 2) {
                    Text(groups[i].what ?? "Something").font(.subheadline.weight(.medium))
                    if let why = groups[i].why {
                        Text(why).font(.caption).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    if let when = groups[i].when {
                        Text(when).font(.caption.weight(.medium))
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .accessibilityElement(children: .combine)
                if i < groups.count - 1 { Divider().opacity(0.3) }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("data.summary.waiting")
    }
}

/// How fresh each source is: Apple Health, the bed, the Watch, the biomarker job, the analysis.
struct SummarySourcesCard: View {
    let sources: SummarySources?

    private struct Row: Identifiable {
        let id: String
        let name: String
        let detail: String
        let ok: Bool
    }

    private static func when(_ s: SummarySource?) -> String {
        DataFreshness.line(updated: s?.last, from: nil, now: Date()) ?? "Nothing yet"
    }

    private var rows: [Row] {
        guard let src = sources else { return [] }
        var out: [Row] = []
        if let h = src.health {
            out.append(Row(id: "health", name: "Apple Health", detail: Self.when(h), ok: h.ok != false))
        }
        if let b = src.bed {
            out.append(Row(id: "bed", name: "Bed", detail: Self.when(b), ok: b.ok != false))
        }
        if let w = src.watch {
            out.append(Row(id: "watch", name: "Watch", detail: Self.when(w), ok: w.ok != false))
        }
        if let m = src.biomarkers {
            var detail: String = Self.when(m)
            if let n = m.withData, let of = m.of { detail += " · \(n) of \(of) have data" }
            out.append(Row(id: "biomarkers", name: "Biomarkers", detail: detail,
                           ok: m.ok != false && m.stateKind != .failed))
        }
        if let d = src.drivers {
            var detail: String = d.stateKind == .ready ? "Ready" : "Collecting"
            if let n = d.nights, let need = d.needed { detail += " · \(n) of \(need) nights" }
            out.append(Row(id: "drivers", name: "What moves you", detail: detail, ok: true))
        }
        return out
    }

    var body: some View {
        let _ = PerfProbe.render("SummarySourcesCard")
        let list: [Row] = rows
        if !list.isEmpty {
            Card {
                SectionLabel(text: "Where it comes from")
                ForEach(list) { (r: Row) in
                    ViewThatFits(in: .horizontal) {
                        HStack(alignment: .firstTextBaseline) {
                            Text(r.name).font(.footnote)
                            Spacer()
                            Text(r.detail).font(.caption).foregroundStyle(r.ok ? Color.secondary : Color.orange)
                        }
                        VStack(alignment: .leading, spacing: 1) {
                            Text(r.name).font(.footnote)
                            Text(r.detail).font(.caption).foregroundStyle(r.ok ? Color.secondary : Color.orange)
                        }
                    }
                    .accessibilityElement(children: .combine)
                }
            }
        }
    }
}
