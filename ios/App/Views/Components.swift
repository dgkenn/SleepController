import SwiftUI

/// Shared look: dark cards like the web dashboard.
struct Card<Content: View>: View {
    @ViewBuilder var content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 12) { content }
            .padding(16)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Theme.card.opacity(0.92), in: RoundedRectangle(cornerRadius: 20))
            .overlay(RoundedRectangle(cornerRadius: 20).stroke(Theme.cardStroke))
    }
}

struct SectionLabel: View {
    let text: String
    var body: some View {
        let _ = PerfProbe.render("SectionLabel")
        Text(text.uppercased())
            .font(.caption2.weight(.semibold))
            .foregroundStyle(.secondary)
            .tracking(1)
    }
}

struct ErrorBanner: View {
    let text: String
    var body: some View {
        let _ = PerfProbe.render("ErrorBanner")
        Label(text, systemImage: "exclamationmark.triangle.fill")
            .font(.footnote)
            .foregroundStyle(.orange)
            .padding(12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 14))
            .accessibilityIdentifier("error.banner")
    }
}

enum Fmt {
    static func dial(level: Double?) -> String {
        guard let level else { return "--" }
        return Dial.format(Dial.dial(level: level))
    }

    static func f(_ v: Double?) -> String {
        guard let v else { return "--" }
        return String(format: "%.1f°F", v)
    }

    static func stateText(_ s: BedStatus?) -> String {
        guard let s else { return "Connecting…" }
        if s.powerOn == false { return "Bed off" }
        switch (s.state ?? "").lowercased() {
        case "idle": return "Ready"
        case "induction": return "Falling asleep"
        case "maintenance": return "Asleep"
        case "wake_window": return "Wake window"
        case "wake_recovery": return "Back to sleep"
        default: return (s.state ?? "").replacingOccurrences(of: "_", with: " ").capitalized
        }
    }

    static func clock(_ hhmm: String?) -> String {
        guard let hhmm else { return "not set" }
        let p = hhmm.split(separator: ":").compactMap { Int($0) }
        guard p.count >= 2 else { return hhmm }
        var c = DateComponents()
        c.hour = p[0]
        c.minute = p[1]
        guard let d = Calendar.current.date(from: c) else { return hhmm }
        return d.formatted(date: .omitted, time: .shortened)
    }
}

/// What a TimelineView gave its content (`tl.date`), from the app model's 15-s clock instead.
struct Tick { let date: Date }

/// Content that follows the clock (AppModel.clock, moved every 15 s while the app is open).
/// Not a TimelineView: those held the main thread inside SwiftUI's update for seconds at a time.
struct Ticking<Content: View>: View {
    @Environment(AppModel.self) private var model
    private let content: (Tick) -> Content
    init(@ViewBuilder content: @escaping (Tick) -> Content) { self.content = content }
    var body: some View { content(Tick(date: model.clock)) }
}
