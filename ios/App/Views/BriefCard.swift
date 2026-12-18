import SwiftUI

// The daily brief at the top of Today (GET /brief, docs/HUB.md): the headline, the night against
// your usual, the likely cause with how sure the box is, the one thing to do (accept) with a
// small "Not now", what you tried and how it went, what was counted for you, and when the data
// was last fresh. It holds its space while loading (no spinner); a failure is one line.

struct BriefSection: View {
    var body: some View {
        Section {
            BriefCard()
        } header: { Text("Your day") }
    }
}

struct BriefCard: View {
    @Environment(AppModel.self) private var model
    @State private var brief: HubBrief?
    @State private var failed: String?
    @State private var busy = false
    @State private var note: String?

    var body: some View {
        let _ = PerfProbe.render("BriefCard")
        VStack(alignment: .leading, spacing: 10) {
            if let b = brief {
                BriefContent(brief: b, busy: busy, note: note,
                             accept: { (a: HubAction) in accept(a) },
                             decline: { (a: HubAction) in decline(a) })
            } else if let why = failed {
                Text(why).font(.footnote).foregroundStyle(.orange)
                    .frame(maxWidth: .infinity, minHeight: 60, alignment: .leading)
                    .accessibilityIdentifier("brief.error")
            } else {
                BriefPlaceholder()
            }
        }
        .accessibilityIdentifier("brief.card")
        .task { await load() }
    }

    private func load() async {
        do {
            brief = try await APIClient.shared.brief()
            failed = nil
        } catch {
            if (error as? APIError)?.endpointMissing == true {
                failed = "The daily brief needs a newer bed computer."
            } else if brief == nil {
                failed = error.localizedDescription
            }
        }
    }

    private func accept(_ a: HubAction) {
        busy = true
        note = nil
        Task {
            do {
                try await APIClient.shared.acceptAction(id: a.id)
                note = "Started. It will be checked for you."
                await open(a)
                await load()
            } catch {
                note = error.localizedDescription
            }
            busy = false
        }
    }

    private func decline(_ a: HubAction) {
        busy = true
        note = nil
        Task {
            do {
                try await APIClient.shared.declineAction(id: a.id, days: 14)
                await load()
            } catch {
                note = error.localizedDescription
            }
            busy = false
        }
    }

    /// An "open" action leads to its screen, as the insight feed's buttons do. A quick log is
    /// already on this tab; an experiment or reminder starts on the box.
    private func open(_ a: HubAction) async {
        guard a.type == "open" else { return }
        let route: InsightRoute = InsightRouter.route(a.insightAction)
        switch route {
        case .tab(let t, let section):
            if t == .data, let name = section, let sec = DataSection.named(name) {
                DataCenterStore.shared.section = sec
            }
            model.tab = t
        case .screen, .goingToSleep:
            model.tab = .bed
        default:
            break
        }
    }
}

/// The same size as the loaded card, drawn grey.
private struct BriefPlaceholder: View {
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("A good night, more deep sleep than usual").font(.headline)
            Text("Night score 78 · usual 71").font(.subheadline)
            Text("Late caffeine is the likely reason. One thing to try today.")
                .font(.footnote).lineLimit(2, reservesSpace: true)
        }
        .redacted(reason: .placeholder)
        .accessibilityHidden(true)
    }
}

private struct BriefContent: View {
    let brief: HubBrief
    let busy: Bool
    let note: String?
    let accept: (HubAction) -> Void
    let decline: (HubAction) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(brief.headline ?? "Your day").font(.headline)
                .fixedSize(horizontal: false, vertical: true)
            if let s = HubWords.score(brief.night) {
                Text(s).font(.subheadline).foregroundStyle(.secondary)
            }
            if let c = brief.cause, let t = c.text {
                causeRow(t, c)
            }
            ForEach(Array((brief.today ?? []).enumerated()), id: \.offset) { item in
                if let t = item.element.text { causeRow(t, item.element) }
            }
            if let t = brief.tonight {
                Text(t).font(.footnote).foregroundStyle(.secondary)
            }
            if let a = brief.action { actionRow(a) }
            if let n = note { Text(n).font(.footnote).foregroundStyle(.secondary) }
            ForEach(brief.verdicts ?? []) { (v: HubVerdict) in
                VerdictLine(verdict: v)
            }
            countedLines
            freshnessLine
        }
    }

    private func causeRow(_ text: String, _ c: HubCause) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(text).font(.subheadline).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 4)
            Text(c.chip)
                .font(.caption2.weight(.semibold))
                .padding(.horizontal, 8).padding(.vertical, 3)
                .background(Color.white.opacity(0.10), in: Capsule())
                .accessibilityIdentifier("brief.confidence")
        }
    }

    private func actionRow(_ a: HubAction) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            if let d = a.detail { Text(d).font(.footnote).foregroundStyle(.secondary) }
            HStack(spacing: 10) {
                Button(a.label ?? "Do it") { accept(a) }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.regular)
                    .disabled(busy)
                    .accessibilityIdentifier("brief.action")
                Spacer(minLength: 0)
                Button("Not now") { decline(a) }
                    .font(.footnote)
                    .buttonStyle(.borderless)
                    .frame(minHeight: 44)
                    .disabled(busy)
                    .accessibilityIdentifier("brief.decline")
            }
        }
    }

    @ViewBuilder private var countedLines: some View {
        let rows: [HubCounted] = (brief.counted ?? []).filter { (c: HubCounted) -> Bool in c.text != nil }
        if !rows.isEmpty {
            VStack(alignment: .leading, spacing: 3) {
                ForEach(Array(rows.enumerated()), id: \.offset) { item in
                    Text("Counted: " + (item.element.text ?? ""))
                        .font(.caption).foregroundStyle(.secondary)
                }
                NavigationLink("Your routines") { RoutinesView() }
                    .font(.caption)
                    .frame(minHeight: 44, alignment: .leading)
                    .accessibilityIdentifier("brief.routines")
            }
        }
    }

    @ViewBuilder private var freshnessLine: some View {
        // only the data's own time: the brief's "generated" is always now (2026-12-18)
        let asOf: String? = brief.freshness?.dataAsOf
        let line: String? = HubWords.updated(asOf: asOf)
        VStack(alignment: .leading, spacing: 2) {
            if let l = line { Text(l).font(.caption2).foregroundStyle(.secondary) }
            if let n = brief.freshness?.note {
                Text(n).font(.caption2).foregroundStyle(.orange)
            }
        }
    }
}

struct VerdictLine: View {
    let verdict: HubVerdict
    var body: some View {
        let title: String = (verdict.label ?? "You tried it") + ": " + HubWords.result(verdict.result)
        VStack(alignment: .leading, spacing: 2) {
            Text(title).font(.footnote.weight(.semibold))
            if let t = verdict.text { Text(t).font(.caption).foregroundStyle(.secondary) }
        }
    }
}
