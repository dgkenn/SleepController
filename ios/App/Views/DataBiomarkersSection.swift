import SwiftUI

/// Data tab, Biomarkers (GET /biomarkers): your measures in three buckets, each against your own
/// usual range: outside it (full rows, the less favourable side first), in it (compact rows),
/// and still waiting for data (folded, each with its reason). Colour only outside the range.
/// Tap one for its 90 days and the evidence.
struct DataBiomarkersSection: View {
    private var store: DataCenterStore { DataCenterStore.shared }
    @State private var waitingOpen = false

    var body: some View {
        let _ = PerfProbe.render("DataBiomarkersSection")
        let markers: [Biomarker] = store.biomarkers?.markers ?? []
        let outside: [Biomarker] = store.markersOutside
        let inRange: [Biomarker] = store.markersInRange
        let waiting: [Biomarker] = store.markersWaiting
        VStack(alignment: .leading, spacing: 16) {
            DCFreshnessLine(section: "biomarkers")
            DCLoadNote(load: store.state("biomarkers"), hasData: store.biomarkers != nil,
                       collecting: "Biomarkers aren't on the bed's computer yet. Each one needs a few weeks of nights with the Watch before it has a personal range.",
                       section: "biomarkers", savedKey: "biomarkers")
            if store.biomarkers != nil && markers.isEmpty {
                let w = store.waiting("biomarkers",
                                      fallback: "No biomarkers yet. Wear the Watch to bed: heart rate, HRV and breathing need about two weeks of nights for your own range.")
                DCWaitingCard(why: w.why, when: w.when)
            }
            if !outside.isEmpty {
                Card {
                    SectionLabel(text: BiomarkerBuckets.outsideTitle(outside.count))
                    ForEach(outside.indices, id: \.self) { (i: Int) in
                        BiomarkerRow(marker: outside[i])
                        if i < outside.count - 1 { Divider().opacity(0.3) }
                    }
                }
            }
            if !inRange.isEmpty {
                Card {
                    SectionLabel(text: BiomarkerBuckets.inRangeTitle(inRange.count))
                    ForEach(inRange.indices, id: \.self) { (i: Int) in
                        BiomarkerCompactRow(marker: inRange[i])
                        if i < inRange.count - 1 { Divider().opacity(0.3) }
                    }
                }
            }
            if !waiting.isEmpty {
                BiomarkerWaitingGroup(markers: waiting, summary: store.summary, open: $waitingOpen)
            }
            if let gen = store.biomarkers?.generated {
                Text("Worked out " + (DCFormat.clock(.string(gen)) ?? gen))
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }
        .task {
            await DataCenterStore.shared.loadSummary()
            await DataCenterStore.shared.loadBiomarkers()
        }
    }
}

/// An in-range biomarker on one line: name, value, a chevron. Opens the same detail.
struct BiomarkerCompactRow: View {
    let marker: Biomarker

    var body: some View {
        let _ = PerfProbe.render("BiomarkerCompactRow")
        let key: String = marker.key ?? marker.id
        let display: MetricDisplay = BiomarkerRow.display(marker)
        NavigationLink {
            MetricDetailView(key: key, title: marker.title, unit: marker.unit, initialPoints: [],
                             initialBaseline: marker.baseline, trend: marker.trend30d,
                             marker: marker, fetchSeries: marker.key != nil)
        } label: {
            HStack(spacing: 8) {
                Text(marker.title).font(.subheadline)
                Spacer(minLength: 6)
                Text(display.valueText).font(.subheadline.monospacedDigit()).foregroundStyle(.secondary)
                Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                    .accessibilityHidden(true)
            }
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("data.biomarker." + key)
    }
}

/// The biomarkers with no value yet, folded: each with the reason it waits.
struct BiomarkerWaitingGroup: View {
    let markers: [Biomarker]
    let summary: DataSummary?
    @Binding var open: Bool

    var body: some View {
        let _ = PerfProbe.render("BiomarkerWaitingGroup")
        Card {
            Button {
                open.toggle()
            } label: {
                HStack {
                    SectionLabel(text: BiomarkerBuckets.waitingTitle(markers.count))
                    Spacer()
                    Image(systemName: open ? "chevron.up" : "chevron.down")
                        .font(.caption).foregroundStyle(.secondary)
                        .accessibilityHidden(true)
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityValue(open ? "Expanded" : "Collapsed")
            .accessibilityIdentifier("data.biomarkers.waiting")
            if open {
                ForEach(markers.indices, id: \.self) { (i: Int) in
                    let m: Biomarker = markers[i]
                    let group: SummaryWaiting? = m.key.flatMap { (k: String) -> SummaryWaiting? in
                        summary?.waitingGroup(forKey: k)
                    }
                    VStack(alignment: .leading, spacing: 2) {
                        Text(m.title).font(.subheadline.weight(.medium))
                        Text(BiomarkerBuckets.waitingReason(m, summary: summary))
                            .font(.caption).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        if let when = group?.when {
                            Text(when).font(.caption.weight(.medium))
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityElement(children: .combine)
                    if i < markers.count - 1 { Divider().opacity(0.3) }
                }
            }
        }
    }
}

/// One biomarker in the grammar (MetricRow). Opens its 90 days and the evidence.
struct BiomarkerRow: View {
    let marker: Biomarker

    var body: some View {
        let _ = PerfProbe.render("BiomarkerRow")
        let key: String = marker.key ?? marker.id
        let display: MetricDisplay = BiomarkerRow.display(marker)
        NavigationLink {
            MetricDetailView(key: key, title: marker.title, unit: marker.unit, initialPoints: [],
                             initialBaseline: marker.baseline, trend: marker.trend30d,
                             marker: marker, fetchSeries: marker.key != nil)
        } label: {
            MetricRow(display: display, showsChevron: true)
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("data.biomarker." + key)
    }

    static func display(_ m: Biomarker) -> MetricDisplay {
        var d: MetricDisplay = MetricGrammar.display(
            title: m.title, value: m.latest?.value, unit: m.unit,
            low: m.baseline?.low, high: m.baseline?.high, goodDirection: m.goodDirection,
            status: m.status, slopePerWeek: m.trend30d?.slopePerWeek, trendP: m.trend30d?.p,
            readings: m.baseline?.n)
        if d.tone == .unknown, d.note != nil {
            d.note = insufficientLine(m)
            d.spoken = MetricGrammar.spoken(value: d.valueText, status: d.statusText, range: d.rangeText,
                                            trend: d.trendText, note: d.note)
        }
        return d
    }

    static func insufficientLine(_ m: Biomarker) -> String {
        let n = m.baseline?.n ?? 0
        if n <= 0 {
            return "Not enough data yet: no readings so far. It needs nights with the Watch on."
        }
        return "Not enough data yet: \(n) reading\(n == 1 ? "" : "s") so far. Your own range needs about two weeks of nights."
    }
}

/// One measure in full: 90 days against your shaded range, what it is, why it matters (with
/// the evidence and its citations; unverified ones marked), your baseline, and what moves it.
struct MetricDetailView: View {
    let key: String
    let title: String
    let unit: String?
    let initialPoints: [DayPoint]
    let initialBaseline: DCBaseline?
    let trend: DCTrend?
    let marker: Biomarker?
    /// GET /biomarkers/{key}?days=90 (a biomarker); a trend metric brings its own points.
    let fetchSeries: Bool

    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("MetricDetailView")
        let points: [DayPoint] = store.series[key] ?? initialPoints
        let baseline: DCBaseline? = store.seriesBaseline[key] ?? initialBaseline ?? marker?.baseline
        let about: Biomarker? = marker ?? Self.findMarker(key, in: store.biomarkers?.markers)
        let findings: [DriverFinding] = (store.drivers?.findings ?? []).filter { (f: DriverFinding) -> Bool in
            f.isAbout(key) || f.isAbout(title)
        }
        let load = store.state("series." + key)
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Card {
                    SectionLabel(text: "Last 90 days")
                    if points.count >= 2 {
                        DCBandChart(points: points, baseline: baseline, height: 200)
                            .accessibilityElement(children: .ignore)
                            .accessibilityLabel(title + ", last 90 days")
                            .accessibilityValue(DataCenterMath.seriesSummary(points, unit: unit))
                        Text("Shaded: your usual range. Dashed: your usual middle.")
                            .font(.caption2).foregroundStyle(.secondary)
                    } else if fetchSeries && load == .loading {
                        ProgressView().frame(maxWidth: .infinity, minHeight: 120)
                    } else {
                        Text(Self.emptyLine(load))
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                    if let why = load.failure { ErrorBanner(text: why) }
                }
                if let e = about?.explain, !e.isEmpty {
                    Card {
                        SectionLabel(text: "What it is")
                        Text(e).font(.footnote)
                    }
                }
                if let ev = about?.evidence, ev.summary != nil || !(ev.refs ?? []).isEmpty {
                    EvidenceCard(evidence: ev)
                }
                BaselineCard(title: title, baseline: baseline, unit: unit, trend: trend ?? about?.trend30d,
                             latest: points.last?.value ?? about?.latest?.value,
                             status: about?.status, goodDirection: about?.goodDirection)
                Card {
                    SectionLabel(text: "What moves it")
                    if findings.isEmpty {
                        Text("Nothing clear yet. As nights add up, the box tests what you log (caffeine, drinks, late meals, exercise, the bed's temperature) against this measure.")
                            .font(.footnote).foregroundStyle(.secondary)
                    } else {
                        ForEach(findings.indices, id: \.self) { (i: Int) in
                            DriverFindingRow(finding: findings[i])
                        }
                    }
                }
            }
            .padding()
        }
        .nightBackground()
        .accessibilityIdentifier("screen.metricDetail")
        .navigationTitle(title)
        .countsOpen("metric.detail")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable {
            if fetchSeries { await DataCenterStore.shared.loadSeries(key: key, force: true) }
        }
        .task {
            if fetchSeries { await DataCenterStore.shared.loadSeries(key: key) }
            await DataCenterStore.shared.loadDrivers()
        }
    }

    private static func emptyLine(_ load: DataCenterStore.Load) -> String {
        load == .missing ? "The daily history isn't on the bed's computer yet." : "Not enough days to draw yet."
    }

    private static func findMarker(_ key: String, in list: [Biomarker]?) -> Biomarker? {
        guard let list else { return nil }
        let want = DCKey.norm(key)
        return list.first { (m: Biomarker) -> Bool in DCKey.norm(m.key ?? "") == want }
    }
}

struct EvidenceCard: View {
    let evidence: BiomarkerEvidence

    var body: some View {
        let _ = PerfProbe.render("EvidenceCard")
        let refs: [EvidenceRef] = evidence.refs ?? []
        Card {
            SectionLabel(text: "Why it matters")
            if let s = evidence.summary { Text(s).font(.footnote) }
            ForEach(refs.indices, id: \.self) { (i: Int) in
                EvidenceRefRow(ref: refs[i], index: i)
            }
        }
    }
}

struct EvidenceRefRow: View {
    let ref: EvidenceRef
    let index: Int

    var body: some View {
        let _ = PerfProbe.render("EvidenceRefRow")
        let verified: Bool = ref.verified == true
        VStack(alignment: .leading, spacing: 3) {
            if let f = ref.finding { Text(f).font(.caption) }
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    EvidenceRefLink(ref: ref, index: index)
                    Spacer(minLength: 4)
                    if !verified { EvidenceUnverifiedTag() }
                }
                VStack(alignment: .leading, spacing: 4) {
                    EvidenceRefLink(ref: ref, index: index)
                    if !verified { EvidenceUnverifiedTag() }
                }
            }
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 10))
    }
}

/// The citation: a link to PubMed / doi.org when the box sent one (a full-size touch target).
struct EvidenceRefLink: View {
    let ref: EvidenceRef
    let index: Int

    var body: some View {
        let _ = PerfProbe.render("EvidenceRefLink")
        if let url = ref.link {
            Link(destination: url) {
                Text(ref.citation ?? url.absoluteString)
                    .font(.caption2)
                    .multilineTextAlignment(.leading)
                    .frame(minHeight: 44, alignment: .leading)
            }
            .accessibilityIdentifier("data.ref.\(index)")
        } else {
            Text(ref.citation ?? "Citation missing").font(.caption2).foregroundStyle(.secondary)
        }
    }
}

struct EvidenceUnverifiedTag: View {
    var body: some View {
        let _ = PerfProbe.render("EvidenceUnverifiedTag")
        Text("unverified")
            .font(.caption2.weight(.semibold))
            .foregroundStyle(.orange)
            .padding(.horizontal, 6).padding(.vertical, 2)
            .background(Color.orange.opacity(0.14), in: Capsule())
    }
}

struct BaselineCard: View {
    let title: String
    let baseline: DCBaseline?
    let unit: String?
    let trend: DCTrend?
    let latest: Double?
    let status: String?
    let goodDirection: String?

    var body: some View {
        let _ = PerfProbe.render("BaselineCard")
        let display: MetricDisplay = MetricGrammar.display(
            title: "Latest", value: latest, unit: unit, low: baseline?.low, high: baseline?.high,
            goodDirection: goodDirection, status: status, slopePerWeek: trend?.slopePerWeek,
            trendP: trend?.p, direction: trend?.direction, readings: baseline?.n)
        let usual: MetricDisplay = MetricGrammar.rangeDisplay(
            title: "Your usual range", low: baseline?.low, high: baseline?.high,
            median: baseline?.median, unit: unit, readings: baseline?.n)
        Card {
            SectionLabel(text: "Your baseline")
            MetricRow(display: display)
            if usual.hasValue {
                Divider().opacity(0.3)
                MetricRow(display: usual)
            }
            if let g = goodDirection {
                Text(Self.directionLine(g)).font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private static func directionLine(_ g: String) -> String {
        switch g.lowercased() {
        case "higher": return "Higher is generally better for this measure."
        case "lower": return "Lower is generally better for this measure."
        default: return "Best kept inside your usual range."
        }
    }
}
