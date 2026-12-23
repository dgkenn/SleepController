import SwiftUI

// Small pieces the Bed tab's screens share: the state line under every control, a row that
// opens a screen, and the frame of a detail screen.

/// One line under a control that says where its last tap is: "Sending…" → "Sent" →
/// "Bed applied ✓", or "Didn't reach the bed" with Retry. Always one line high (the line holds
/// its place when it has nothing to say), so nothing around it moves.
struct SendStateLine: View {
    let phase: SendPhase
    /// What the line says when nothing is on its way.
    var idle: String = ""
    /// Night colours (warm and dim).
    var night = false
    var retry: (() -> Void)? = nil
    /// What the line says in place of "Sent" while the box has the change and is putting it on
    /// the bed ("Setting 84°F…").
    var sentNote: String? = nil

    var body: some View {
        let _ = PerfProbe.render("SendStateLine")
        let failed: Bool = phase.isFailed
        let sent: String = sentNote ?? SendLine.text(phase)
        let text: String = phase == .idle ? idle : (phase == .sent ? sent : SendLine.text(phase))
        HStack(spacing: 6) {
            if phase == .sending {
                // a still icon, not a spinner: nothing on this screen animates without end
                Image(systemName: "arrow.up.circle")
            } else if phase == .applied {
                Image(systemName: "checkmark.circle.fill")
            } else if failed {
                Image(systemName: "exclamationmark.circle")
            }
            Text(text.isEmpty ? " " : text)
                .lineLimit(1)
                .minimumScaleFactor(0.75)
            if failed, let again = retry {
                Button("Retry", action: again)
                    .font(.caption.weight(.semibold))
                    .buttonStyle(.borderless)
                    .accessibilityIdentifier("send.retry")
            }
            Spacer(minLength: 0)
        }
        .font(.caption)
        .monospacedDigit()
        .foregroundStyle(tint(failed: failed))
        .frame(maxWidth: .infinity, minHeight: 20, alignment: .leading)
        .accessibilityElement(children: .contain)
    }

    private func tint(failed: Bool) -> Color {
        if failed { return night ? NightInk.text : Color.orange }
        if phase == .applied { return night ? NightInk.text : Theme.good }
        return night ? NightInk.dim : Color.secondary
    }
}

/// A row of a list on the Bed tab: an icon, a title with a line under it, a value, a chevron.
struct BedRow: View {
    let icon: String
    let title: String
    var sub: String = ""
    var value: String = ""

    var body: some View {
        let _ = PerfProbe.render("BedRow")
        HStack(spacing: 12) {
            Image(systemName: icon)
                .font(.body)
                .foregroundStyle(Theme.moon)
                .frame(width: 28)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.subheadline.weight(.semibold)).lineLimit(1)
                if !sub.isEmpty {
                    Text(sub).font(.caption).foregroundStyle(.secondary)
                        .lineLimit(1).minimumScaleFactor(0.8)
                }
            }
            Spacer(minLength: 8)
            Text(value)
                .font(.subheadline)
                .monospacedDigit()
                .foregroundStyle(.secondary)
                .lineLimit(1)
            Image(systemName: "chevron.right").font(.caption).foregroundStyle(.tertiary)
        }
        .padding(.horizontal, 14)
        .frame(maxWidth: .infinity, minHeight: 54, alignment: .leading)
        .contentShape(Rectangle())
    }
}

/// The background of a list of rows (the same look as a Card, without its padding).
struct RowGroup<Content: View>: View {
    @ViewBuilder var content: Content
    var body: some View {
        let _ = PerfProbe.render("RowGroup")
        VStack(spacing: 0) { content }
            .frame(maxWidth: .infinity)
            .background(Theme.card.opacity(0.92), in: RoundedRectangle(cornerRadius: 20))
            .overlay(RoundedRectangle(cornerRadius: 20).stroke(Theme.cardStroke))
    }
}

/// A detail screen opened from the Bed tab: its cards in a scroll view under an inline title.
struct DetailScreen<Content: View>: View {
    let title: String
    @ViewBuilder var content: Content
    var body: some View {
        let _ = PerfProbe.render("DetailScreen")
        ScrollView {
            VStack(spacing: 16) { content }
                .padding(16)
        }
        .nightBackground()
        .navigationTitle(title)
        .navigationBarTitleDisplayMode(.inline)
    }
}
