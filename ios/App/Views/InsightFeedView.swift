import SwiftUI

// The Bed tab's insight feed (GET /insights/feed, top 3): each row says what, has its "Why?"
// (the reason, the evidence, how sure), a button that does the thing, and an ✕ that dismisses
// it for a day, a week or for good (POST /insights/feed/{id}/dismiss). While the first reply is
// out, three placeholder rows of the same height hold the space; a box without the endpoint
// (404) shows no section at all. Rows are kept for the next launch (AppModel).

struct InsightFeedSection: View {
    @Environment(AppModel.self) private var model
    let go: (InsightRoute) -> Void

    var body: some View {
        let _ = PerfProbe.render("InsightFeedSection")
        let state: AppModel.FeedState = model.feedState
        let rows: [InsightItem] = Array(model.feed.prefix(3))
        if state != .missing {
            VStack(alignment: .leading, spacing: 8) {
                SectionLabel(text: "For you").padding(.leading, 4)
                if !rows.isEmpty {
                    ForEach(rows) { (item: InsightItem) in
                        InsightRow(item: item, go: go)
                    }
                } else if state == .loading {
                    ForEach(0..<3, id: \.self) { (_: Int) in
                        InsightSkeleton()
                    }
                } else {
                    Text(state == .failed ? "Your insights show once the bed's computer answers."
                                          : "Nothing needs you right now.")
                        .font(.footnote).foregroundStyle(.secondary)
                        .padding(.horizontal, 4)
                        .frame(maxWidth: .infinity, minHeight: 32, alignment: .leading)
                }
                if let note = model.feedNote {
                    Text(note).font(.caption).foregroundStyle(.orange).padding(.horizontal, 4)
                }
            }
        }
    }
}

/// One insight. The title holds one line and the body two, so a row is the size of its
/// placeholder; only "Why?" (a tap of yours) makes it taller.
struct InsightRow: View {
    @Environment(AppModel.self) private var model
    let item: InsightItem
    let go: (InsightRoute) -> Void
    @State private var showWhy = false

    var body: some View {
        let _ = PerfProbe.render("InsightRow")
        let route: InsightRoute = InsightRouter.route(item.action, metricKey: item.metricKey)
        let why: [String] = item.whyLines
        let mark: String = "insight." + item.id
        let phase: SendPhase = model.phase(mark)
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .top, spacing: 8) {
                Image(systemName: icon)
                    .font(.subheadline)
                    .foregroundStyle(tint)
                    .frame(width: 22)
                Text(item.title)
                    .font(.subheadline.weight(.semibold))
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
                Spacer(minLength: 4)
                dismissMenu
            }
            Text(item.body ?? " ")
                .font(.footnote)
                .foregroundStyle(.secondary)
                .lineLimit(showWhy ? 6 : 2, reservesSpace: !showWhy)
            if showWhy {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(Array(why.enumerated()), id: \.offset) { line in
                        Text(line.element).font(.caption).foregroundStyle(.secondary)
                    }
                }
                .padding(10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 10))
            }
            HStack(spacing: 10) {
                if !why.isEmpty {
                    Button(showWhy ? "Hide why" : "Why?") { showWhy.toggle() }
                        .font(.caption.weight(.semibold))
                        .buttonStyle(.borderless)
                        .frame(minHeight: 34)
                        .accessibilityIdentifier("insight.why." + item.id)
                }
                if phase != .idle {
                    SendStateLine(phase: phase, retry: { act(route, mark) })
                } else {
                    Spacer(minLength: 0)
                }
                if route != .nowhere, let a = item.action {
                    Button(a.label) { act(route, mark) }
                        .font(.footnote.weight(.semibold))
                        .buttonStyle(.bordered)
                        .tint(Theme.mid)
                        .lineLimit(1)
                        .disabled(phase.inFlight)
                        .accessibilityIdentifier("insight.action." + item.id)
                }
            }
            .frame(minHeight: 34)
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Theme.card.opacity(0.92), in: RoundedRectangle(cornerRadius: 18))
        .overlay(RoundedRectangle(cornerRadius: 18).stroke(Theme.cardStroke))
    }

    /// ✕: not now (back tomorrow), a week, or for good.
    private var dismissMenu: some View {
        Menu {
            Button("Not now (back tomorrow)") { dismiss(1) }
            Button("Hide for a week") { dismiss(7) }
            Button("Don't show this again") { dismiss(nil) }
        } label: {
            Image(systemName: "xmark")
                .font(.caption.weight(.bold))
                .foregroundStyle(.secondary)
                .frame(width: 44, height: 30)
                .contentShape(Rectangle())
        }
        .accessibilityLabel("Dismiss")
        .accessibilityIdentifier("insight.dismiss." + item.id)
    }

    private func dismiss(_ days: Int?) {
        let it: InsightItem = item
        Task { await model.dismissInsight(it, snoozeDays: days) }
    }

    /// An experiment starts from the row itself (its line confirms it); the rest opens a screen.
    private func act(_ route: InsightRoute, _ mark: String) {
        if case .startExperiment(let key) = route {
            Task { await model.startExperiment(key, mark: mark) }
        } else {
            go(route)
        }
    }

    private var icon: String {
        switch item.kind {
        case "action": return "bolt.fill"
        case "finding": return "lightbulb.fill"
        case "alert": return "exclamationmark.triangle.fill"
        default: return "info.circle.fill"
        }
    }

    private var tint: Color {
        switch item.kind {
        case "action": return Theme.moon
        case "finding": return Theme.good
        case "alert": return Color.orange
        default: return Theme.mid
        }
    }
}

/// A row-sized placeholder while the first feed is out.
struct InsightSkeleton: View {
    var body: some View {
        let _ = PerfProbe.render("InsightSkeleton")
        VStack(alignment: .leading, spacing: 8) {
            Text("An insight about your nights").font(.subheadline.weight(.semibold)).lineLimit(1)
            Text("What it found, in a sentence or two, and what it suggests you do about it tonight.")
                .font(.footnote)
                .lineLimit(2, reservesSpace: true)
            Color.clear.frame(height: 34)
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Theme.card.opacity(0.92), in: RoundedRectangle(cornerRadius: 18))
        .redacted(reason: .placeholder)
        .accessibilityHidden(true)
    }
}
