import ActivityKit
import SwiftUI
import WidgetKit

/// The night as a Live Activity: lock screen, Dynamic Island, and StandBy when the phone is
/// charging on its side on the nightstand. Kept current by the box overnight (liveactivity
/// pushes) and by the app while it is open.
struct NightLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: NightActivityAttributes.self) { context in
            NightLockView(state: context.state)
                .padding(14)
                .activityBackgroundTint(Color.black.opacity(0.55))
                .activitySystemActionForegroundColor(.white)
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    Label(context.state.dialText, systemImage: "bed.double.fill")
                        .font(.title3.monospacedDigit())
                }
                DynamicIslandExpandedRegion(.trailing) {
                    if let a = context.state.snoozedUntil {
                        Label(a, systemImage: "zzz").font(.headline.monospacedDigit())
                    } else if let a = context.state.alarm {
                        Label(a, systemImage: "alarm").font(.headline.monospacedDigit())
                    }
                }
                DynamicIslandExpandedRegion(.bottom) {
                    Text(NightLockView.line(context.state))
                        .font(.caption).foregroundStyle(.secondary)
                }
            } compactLeading: {
                Image(systemName: "bed.double.fill")
            } compactTrailing: {
                Text(context.state.dialText).monospacedDigit()
            } minimal: {
                Image(systemName: "moon.zzz.fill")
            }
        }
    }
}

struct NightLockView: View {
    let state: NightActivityAttributes.ContentState

    static func line(_ s: NightActivityAttributes.ContentState) -> String {
        var parts: [String] = []
        if let p = s.phase { parts.append(p) }
        if let st = s.stage { parts.append(st.capitalized) }
        if let h = s.headingDial, let d = s.dial, abs(h - d) >= 0.1 {
            parts.append("heading to \(Dial.format(h))")
        }
        if let f = s.bedF { parts.append("\(Int(f.rounded()))°F") }
        return parts.isEmpty ? "SleepCtl" : parts.joined(separator: " · ")
    }

    /// The wake window (lights rising) or a snooze: the alarm's buttons, right on the lock screen.
    static func alarmNear(_ s: NightActivityAttributes.ContentState) -> Bool {
        s.snoozedUntil != nil || s.phase == "Wake window"
    }

    var body: some View {
        VStack(spacing: 10) {
            summary
            if Self.alarmNear(state) {
                HStack(spacing: 8) {
                    Button(intent: SnoozeControlIntent()) {
                        Label("Snooze", systemImage: "zzz").frame(maxWidth: .infinity)
                    }
                    .tint(.indigo)
                    Button(intent: LightsOffIntent()) {
                        Label("Lights off", systemImage: "lightbulb.slash").frame(maxWidth: .infinity)
                    }
                    .tint(.gray)
                    Button(intent: WakeUpControlIntent()) {
                        Label("I'm awake", systemImage: "sun.max.fill").frame(maxWidth: .infinity)
                    }
                    .tint(.orange)
                }
                .font(.caption.weight(.semibold))
                .buttonStyle(.borderedProminent)
            }
        }
        .foregroundStyle(.white)
    }

    private var summary: some View {
        HStack(alignment: .center, spacing: 14) {
            VStack(alignment: .leading, spacing: 2) {
                Text("Bed").font(.caption).foregroundStyle(.secondary)
                Text(state.dialText).font(.system(size: 34, weight: .semibold, design: .rounded))
                    .monospacedDigit()
            }
            VStack(alignment: .leading, spacing: 4) {
                Text(Self.line(state)).font(.subheadline)
                if let s = state.snoozedUntil {
                    Label("Snoozed until \(s)", systemImage: "zzz").font(.caption)
                } else if let a = state.alarm {
                    Label("Alarm \(a)", systemImage: "alarm").font(.caption)
                }
            }
            Spacer(minLength: 0)
        }
    }
}
