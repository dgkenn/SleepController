import SwiftUI

/// The morning's call on the Watch (GET /watch/today `day_plan`): Push / Maintain / Recover,
/// the training line for the workout app, the day's first action and the focus window.
struct WatchDayPlanCard: View {
    @Environment(WatchModel.self) private var model

    var body: some View {
        if let p = model.today?.dayPlan, let label = p.label {
            VStack(spacing: 2) {
                Text(label).font(.headline).foregroundStyle(tint(p.call))
                if let t = p.trainingLine {
                    Text(t).font(.caption2).multilineTextAlignment(.center)
                }
                if let a = p.actions?.first {
                    Text(a).font(.caption2).foregroundStyle(.secondary).multilineTextAlignment(.center)
                }
                if let e = model.today?.energy, let s = e.bestStart, let end = e.bestEnd {
                    Label("Focus \(s)–\(end)", systemImage: "bolt.fill")
                        .font(.caption2).foregroundStyle(.secondary)
                }
            }
        }
    }

    private func tint(_ call: String?) -> Color {
        switch call {
        case "PUSH": return .green
        case "RECOVER": return .orange
        default: return .white
        }
    }
}
