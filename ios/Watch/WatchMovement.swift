import SwiftUI

/// The Watch's movement glance line in the day phase: "Steps 4,210 / 8,800 · on pace", and
/// "Push day" / "Recover day" when readiness moved the target (GET /day/movement). The count is
/// as fresh as the phone's last hourly upload. Movement-break prompts themselves are the
/// phone's notifications, which iOS mirrors to the wrist as a tap (App/MovementCoach.swift).
struct WatchMovementLine: View {
    @State private var day: DayMovement?

    var body: some View {
        VStack(spacing: 2) {
            if let s = day?.steps, let t = s.target, t > 0 {
                Text(MovementPlanner.glance(soFar: s.soFar ?? 0, target: t, pace: s.pace ?? "–"))
                    .font(.caption2).monospacedDigit()
                    .multilineTextAlignment(.center)
                if let m = day?.mode, m != "maintain" {
                    Text(m == "push" ? "Push day" : "Recover day")
                        .font(.caption2)
                        .foregroundStyle(m == "push" ? Color.green : Color.orange)
                }
            } else {
                Color.clear.frame(height: 1)
            }
        }
        .task { day = try? await APIClient.shared.dayMovement() }
    }
}
