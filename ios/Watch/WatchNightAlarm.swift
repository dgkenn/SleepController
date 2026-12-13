import SwiftUI
import WatchKit

/// While the alarm rings (bed vibration, wake lights, phone) or is snoozed: three big buttons,
/// nothing else. Snooze first and largest: it is the one pressed half-asleep.
struct WatchAlarmScreen: View {
    @Environment(WatchModel.self) private var model
    @Environment(HeartStreamer.self) private var heart
    let alert: WakeAlert

    var body: some View {
        VStack(spacing: 8) {
            if let u = alert.snoozedUntil, let d = WatchSnooze.parse(u) {
                Text("Snoozed until \(d.formatted(date: .omitted, time: .shortened))")
                    .font(.footnote)
            } else {
                Label("Alarm", systemImage: "alarm.waves.left.and.right.fill")
                    .font(.footnote).foregroundStyle(.orange)
            }
            Button {
                WKInterfaceDevice.current().play(.click)
                Task { await model.snooze() }
            } label: {
                Text("Snooze \(alert.snoozeMin ?? 9) min")
                    .font(.title3.bold()).frame(maxWidth: .infinity, minHeight: 54)
            }
            .tint(.indigo)
            HStack(spacing: 6) {
                Button {
                    WKInterfaceDevice.current().play(.stop)
                    Task { await model.alarmOff() }
                } label: {
                    VStack(spacing: 0) {
                        Image(systemName: "bell.slash.fill")
                        Text("Alarm off").font(.caption2)
                    }
                    .frame(maxWidth: .infinity, minHeight: 44)
                }
                .tint(.gray)
                Button {
                    WKInterfaceDevice.current().play(.success)
                    Task {
                        await model.wakeUp()
                        heart.stopAfterGettingUp()
                    }
                } label: {
                    VStack(spacing: 0) {
                        Image(systemName: "sun.max.fill")
                        Text("I'm up").font(.caption2)
                    }
                    .frame(maxWidth: .infinity, minHeight: 44)
                }
                .tint(.orange)
            }
            Text("Alarm off: everything stops and you keep sleeping. I'm up: the night ends and the lights come on.")
                .font(.system(size: 10)).foregroundStyle(.secondary).multilineTextAlignment(.center)
        }
        .disabled(model.busy)
    }
}

/// The middle of the night: change the bed fast and in the dark. Big cooler / warmer halves and
/// the Digital Crown, one dial step per click; quick taps and turns are gathered and sent as
/// ONE change after a short pause, so a few presses never fight each other.
struct WatchNightScreen: View {
    @Environment(WatchModel.self) private var model
    @Environment(HeartStreamer.self) private var heart
    @State private var pending = 0
    @State private var crown = 0.0
    @State private var commitTask: Task<Void, Never>?
    @State private var showAwake = false

    private static let maxSteps = 5

    var body: some View {
        let s = model.status
        let heading = s?.headingLevel.map { Dial.dial(level: $0) }
        let preview = heading.map { max(-10, min(10, $0 + Double(pending))) }
        VStack(spacing: 6) {
            Text(preview.map(Dial.format) ?? "--")
                .font(.system(size: 46, weight: .bold, design: .rounded))
                .monospacedDigit()
                .foregroundStyle(pending == 0 ? Color.white : (pending > 0 ? .orange : .cyan))
            if pending != 0 {
                Text(pending > 0 ? "warmer \(pending)" : "cooler \(-pending)")
                    .font(.caption2).foregroundStyle(.secondary)
            } else if let now = s?.bedNow?.nowLevel {
                Text("now \(Dial.format(Dial.dial(level: now)))")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            HStack(spacing: 6) {
                Button { step(-1) } label: {
                    Image(systemName: "minus").font(.title2.bold())
                        .frame(maxWidth: .infinity, minHeight: 58)
                }
                .tint(.cyan)
                Button { step(1) } label: {
                    Image(systemName: "plus").font(.title2.bold())
                        .frame(maxWidth: .infinity, minHeight: 58)
                }
                .tint(.orange)
            }
            .disabled(!(s?.powerOn ?? true) || (s?.mode ?? "auto") == "view")
            if let w = s?.wake?.wakeTime {
                Text("Alarm \(w)").font(.caption2).foregroundStyle(.secondary)
            }
            Button("I'm awake") { showAwake = true }
                .font(.caption2).buttonStyle(.plain).foregroundStyle(.secondary)
        }
        .focusable()
        .digitalCrownRotation($crown, from: -1000, through: 1000, by: 1, sensitivity: .low,
                              isContinuous: false, isHapticFeedbackEnabled: true)
        .onChange(of: crown) { old, new in
            let d = Int(new.rounded()) - Int(old.rounded())
            if d != 0 { step(d, haptic: false) }
        }
        .confirmationDialog("End the night?", isPresented: $showAwake) {
            Button("I'm awake") {
                Task {
                    await model.wakeUp()
                    heart.stopAfterGettingUp()
                }
            }
            Button("Cancel", role: .cancel) {}
        }
    }

    private func step(_ d: Int, haptic: Bool = true) {
        pending = max(-Self.maxSteps, min(Self.maxSteps, pending + d))
        if haptic { WKInterfaceDevice.current().play(d > 0 ? .directionUp : .directionDown) }
        commitTask?.cancel()
        commitTask = Task {
            try? await Task.sleep(nanoseconds: 1_200_000_000)
            if Task.isCancelled { return }
            let steps = pending
            guard steps != 0 else { return }
            await model.dialStep(steps)
            pending = 0
            WKInterfaceDevice.current().play(.success)
        }
    }
}
