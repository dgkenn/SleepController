import SwiftUI
import WatchKit

/// While the alarm rings (bed vibration, wake lights, phone) or is snoozed: three big buttons,
/// nothing else. Snooze first and largest: it is the one pressed half-asleep.
struct WatchAlarmScreen: View {
    @Environment(WatchModel.self) private var model
    @Environment(HeartStreamer.self) private var heart
    /// nil while the wake lights rise before the alarm time (the box calls it ringing only then).
    let alert: WakeAlert?

    var body: some View {
        VStack(spacing: 8) {
            if let u = alert?.snoozedUntil, let d = WatchSnooze.parse(u) {
                Text("Snoozed until \(d.formatted(date: .omitted, time: .shortened))")
                    .font(.footnote)
            } else {
                Label(alert?.ringing == true ? "Alarm" : "Waking you", systemImage: "alarm.waves.left.and.right.fill")
                    .font(.footnote).foregroundStyle(.orange)
            }
            Button {
                WKInterfaceDevice.current().play(.click)
                Task { await model.snooze() }
            } label: {
                Text("Snooze \(alert?.snoozeMin ?? 9) min")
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
            Button {
                WKInterfaceDevice.current().play(.click)
                Task { await model.lightsOff() }
            } label: {
                Label(model.lightsOffAt != nil ? "Lights are off" : "Lights off", systemImage: "lightbulb.slash")
                    .font(.caption).frame(maxWidth: .infinity)
            }
            .tint(.gray)
            .disabled(model.lightsOffAt != nil)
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
    @State private var crown = 0.0
    @State private var showAwake = false

    var body: some View {
        let s = model.status
        let pending = model.batch.pending
        let preview = model.shownLevel.map { Dial.dial(level: $0) }
        VStack(spacing: 6) {
            Text(preview.map(Dial.format) ?? "--")
                .font(.system(size: 46, weight: .bold, design: .rounded))
                .monospacedDigit()
                .foregroundStyle(pending == 0 ? Color.white : (pending > 0 ? .orange : .cyan))
            if pending != 0 {
                Text(pending > 0 ? "warmer \(pending)" : "cooler \(-pending)")
                    .font(.caption2).foregroundStyle(.secondary)
            } else if let n = model.dialNote {
                Text(n).font(.caption2).foregroundStyle(.orange)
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
            NavigationLink("Can't sleep? Breathe") { WatchBreatheView() }
                .font(.caption2).foregroundStyle(.secondary)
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

    /// Each click goes through the model's batcher, which keeps the batch inside what the bed
    /// accepts (more than ~7 °F in 30 s is ignored by the box as accidental touches).
    private func step(_ d: Int, haptic: Bool = true) {
        let unit = d > 0 ? 1 : -1
        for _ in 0..<abs(d) {
            guard model.tapDial(unit) else { return }
        }
        if haptic { WKInterfaceDevice.current().play(d > 0 ? .directionUp : .directionDown) }
    }
}
