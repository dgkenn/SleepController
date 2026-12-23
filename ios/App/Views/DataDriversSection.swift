import SwiftUI

/// Data tab, What moves you (GET /datacenter/drivers): what your own data shows changes your
/// nights and days, each with its size, 95% interval and number of nights, and what is still
/// waiting for enough nights. Below: the disruptor analysis and mood & alcohol (the old Sleep
/// tab).
struct DataDriversSection: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("DataDriversSection")
        let findings: [DriverFinding] = store.drivers?.findings ?? []
        let waiting: [DriverWaiting] = store.drivers?.waiting ?? []
        VStack(alignment: .leading, spacing: 16) {
            DCFreshnessLine(section: "drivers")
            DCLoadNote(load: store.state("drivers"), hasData: store.drivers != nil,
                       collecting: "The full analysis isn't on the bed's computer yet. What the disruptor analysis found is below.",
                       section: "drivers", savedKey: "drivers")
            if !findings.isEmpty {
                Card {
                    SectionLabel(text: "What your data shows")
                    ForEach(findings.indices, id: \.self) { (i: Int) in
                        NavigationLink {
                            DriverDotsView(index: i, finding: findings[i])
                        } label: {
                            HStack {
                                DriverFindingRow(finding: findings[i])
                                Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                                    .accessibilityHidden(true)
                            }
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityIdentifier("data.driver.\(i)")
                        if i < findings.count - 1 { Divider().opacity(0.3) }
                    }
                    Text("Bars: the effect (dot) and its 95% range; the line is no difference. Tap one to see each night.")
                        .font(.caption2).foregroundStyle(.secondary)
                }
            } else if store.drivers != nil {
                let w = store.waiting("drivers",
                                      fallback: "Nothing clear yet. Each factor needs nights with it and nights without it before it can be compared fairly.")
                DCWaitingCard(why: w.why, when: w.when)
            }
            if !waiting.isEmpty {
                Card {
                    SectionLabel(text: "Still collecting")
                    ForEach(waiting.indices, id: \.self) { (i: Int) in
                        DriverWaitingRow(item: waiting[i])
                    }
                }
            }
            DisruptorsCard(report: store.disruptors)
        }
        .task {
            await DataCenterStore.shared.loadSummary()
            await DataCenterStore.shared.loadDrivers()
            await DataCenterStore.shared.loadNights()
        }
    }
}

struct DriverFindingRow: View {
    let finding: DriverFinding

    var body: some View {
        let _ = PerfProbe.render("DriverFindingRow")
        let layout: EffectLayout? = DataCenterMath.effect(finding.effect, low: finding.ciLow, high: finding.ciHigh)
        VStack(alignment: .leading, spacing: 5) {
            Text(Self.headline(finding)).font(.subheadline)
            if let l = layout { DCEffectBar(layout: l) }
            HStack(spacing: 8) {
                Text(Self.numbers(finding)).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                Spacer()
                if let s = finding.strength {
                    Text(DCKey.human(s)).font(.caption2.weight(.semibold))
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Color.white.opacity(0.08), in: Capsule())
                }
            }
        }
        .padding(.vertical, 2)
        .accessibilityElement(children: .combine)
    }

    private static func headline(_ f: DriverFinding) -> String {
        if let s = f.sentence, !s.isEmpty { return s }
        let factor = f.factor.map { DCKey.human($0) } ?? "Something"
        let outcome = f.outcome.map { DCKey.human($0).lowercased() } ?? "your nights"
        return factor + " changes " + outcome
    }

    private static func numbers(_ f: DriverFinding) -> String {
        var parts: [String] = []
        if let e = f.effect {
            let sign = e > 0 ? "+" : ""
            parts.append(sign + DCFormat.number(e, unit: f.unit))
        }
        if let lo = f.ciLow, let hi = f.ciHigh {
            parts.append("95% " + DCFormat.number(lo) + " to " + DCFormat.number(hi))
        }
        if let n = f.n { parts.append("\(n) nights") }
        return parts.joined(separator: " · ")
    }
}

struct DriverWaitingRow: View {
    let item: DriverWaiting

    var body: some View {
        let _ = PerfProbe.render("DriverWaitingRow")
        let factor: String = item.factor.map { DCKey.human($0) } ?? "A factor"
        let outcome: String = item.outcome.map { DCKey.human($0).lowercased() } ?? "your nights"
        let count: String = item.needed.map { (need: Int) -> String in "\(item.n ?? 0) of \(need) nights" } ?? ""
        VStack(alignment: .leading, spacing: 4) {
            ViewThatFits(in: .horizontal) {
                HStack {
                    Text(factor + " → " + outcome).font(.caption)
                    Spacer()
                    Text(count).font(.caption2.monospacedDigit()).foregroundStyle(.secondary)
                }
                VStack(alignment: .leading, spacing: 1) {
                    Text(factor + " → " + outcome).font(.caption)
                    Text(count).font(.caption2.monospacedDigit()).foregroundStyle(.secondary)
                }
            }
            ProgressView(value: item.progress).tint(Theme.mid)
                .accessibilityHidden(true)
        }
        .accessibilityElement(children: .combine)
    }
}
