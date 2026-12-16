import SwiftUI

/// Data tab, Biomarkers (GET /biomarkers): your measures grouped as Heart, Heart & breathing,
/// Rhythm and Daytime, each against your own usual range. Colour only outside that range;
/// "not enough data" said plainly, with what it needs. Tap one for its 90 days and the evidence.
struct DataBiomarkersSection: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("DataBiomarkersSection")
        let markers: [Biomarker] = store.biomarkers?.markers ?? []
        let groups: [(String, [Biomarker])] = DataCenterMath.grouped(markers)
        VStack(alignment: .leading, spacing: 16) {
            DCLoadNote(load: store.state("biomarkers"), hasData: store.biomarkers != nil,
                       collecting: "Biomarkers aren't on the bed's computer yet. Each one needs a few weeks of nights with the Watch before it has a personal range.")
            if store.biomarkers != nil && markers.isEmpty {
                DCCollectingCard(text: "No biomarkers yet. Wear the Watch to bed: heart rate, HRV and breathing need about two weeks of nights for your own range.")
            }
            ForEach(groups.indices, id: \.self) { (g: Int) in
                BiomarkerGroupCard(title: groups[g].0, markers: groups[g].1)
            }
            if let gen = store.biomarkers?.generated {
                Text("Worked out " + (DCFormat.clock(.string(gen)) ?? gen))
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }
        .task { await DataCenterStore.shared.loadBiomarkers() }
    }
}

struct BiomarkerGroupCard: View {
    let title: String
    let markers: [Biomarker]

    var body: some View {
        let _ = PerfProbe.render("BiomarkerGroupCard")
        Card {
            SectionLabel(text: title)
            ForEach(markers.indices, id: \.self) { (i: Int) in
                BiomarkerRow(marker: markers[i])
                if i < markers.count - 1 { Divider().opacity(0.3) }
            }
        }
    }
}

struct BiomarkerRow: View {
    let marker: Biomarker

    var body: some View {
        let _ = PerfProbe.render("BiomarkerRow")
        let value: Double? = marker.latest?.value
        let status: String = marker.status ?? DataCenterMath.status(value: value, baseline: marker.baseline)
        let tone: DCTone = DataCenterMath.tone(status: status, goodDirection: marker.goodDirection)
        let layout: RangeLayout? = DataCenterMath.range(value: value, low: marker.baseline?.low,
                                                        high: marker.baseline?.high)
        let key: String = marker.key ?? marker.id
        NavigationLink {
            MetricDetailView(key: key, title: marker.title, unit: marker.unit, initialPoints: [],
                             initialBaseline: marker.baseline, trend: marker.trend30d,
                             marker: marker, fetchSeries: marker.key != nil)
        } label: {
            VStack(alignment: .leading, spacing: 6) {
                HStack(alignment: .firstTextBaseline) {
                    Text(marker.title).font(.subheadline.weight(.medium))
                    Spacer()
                    Text(DCFormat.optional(value, unit: marker.unit))
                        .font(.headline.monospacedDigit())
                        .foregroundStyle(tone == .usual || tone == .unknown ? Color.primary : tone.color)
                    Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                }
                if tone == .unknown {
                    Text(Self.insufficientLine(marker))
                        .font(.caption).foregroundStyle(.secondary)
                } else {
                    if let l = layout { DCRangeBar(layout: l, tone: tone) }
                    HStack {
                        DCStatusTag(status: status, tone: tone)
                        Spacer()
                        if let b = marker.baseline, b.hasRange {
                            Text("usual " + DCFormat.optional(b.low) + "–" + DCFormat.optional(b.high, unit: marker.unit))
                                .font(.caption2).foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .padding(.vertical, 2)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("data.biomarker." + key)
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
                BaselineCard(baseline: baseline, unit: unit, trend: trend ?? about?.trend30d,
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
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                if let url = ref.link {
                    Link(destination: url) {
                        Text(ref.citation ?? url.absoluteString)
                            .font(.caption2)
                            .multilineTextAlignment(.leading)
                    }
                    .accessibilityIdentifier("data.ref.\(index)")
                } else {
                    Text(ref.citation ?? "Citation missing").font(.caption2).foregroundStyle(.secondary)
                }
                Spacer(minLength: 4)
                if !verified {
                    Text("unverified")
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(.orange)
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Color.orange.opacity(0.14), in: Capsule())
                }
            }
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 10))
    }
}

struct BaselineCard: View {
    let baseline: DCBaseline?
    let unit: String?
    let trend: DCTrend?
    let latest: Double?
    let status: String?
    let goodDirection: String?

    var body: some View {
        let _ = PerfProbe.render("BaselineCard")
        let st: String = status ?? DataCenterMath.status(value: latest, baseline: baseline)
        let tone: DCTone = DataCenterMath.tone(status: st, goodDirection: goodDirection)
        let layout: RangeLayout? = DataCenterMath.range(value: latest, low: baseline?.low, high: baseline?.high)
        Card {
            SectionLabel(text: "Your baseline")
            if let b = baseline, b.hasRange {
                HStack(spacing: 8) {
                    DCStat(title: "Usual", value: DCFormat.optional(b.low) + "–" + DCFormat.optional(b.high, unit: unit))
                    DCStat(title: "Middle", value: DCFormat.optional(b.median, unit: unit),
                           sub: b.n.map { "from \($0) days" } ?? " ")
                }
                if let l = layout { DCRangeBar(layout: l, tone: tone) }
                DCStatusTag(status: st, tone: tone)
            } else {
                Text(Self.noRangeLine(baseline?.n))
                    .font(.footnote).foregroundStyle(.secondary)
            }
            if let t = DataCenterMath.trendLine(trend, unit: unit) {
                Text("Last 30 days: " + t).font(.footnote)
            }
            if let g = goodDirection {
                Text(Self.directionLine(g)).font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private static func noRangeLine(_ n: Int?) -> String {
        guard let n, n > 0 else { return "No personal range yet. It needs about two weeks of nights." }
        return "No personal range yet: \(n) readings so far. It needs about two weeks of nights."
    }

    private static func directionLine(_ g: String) -> String {
        switch g.lowercased() {
        case "higher": return "Higher is generally better for this measure."
        case "lower": return "Lower is generally better for this measure."
        default: return "Best kept inside your usual range."
        }
    }
}
