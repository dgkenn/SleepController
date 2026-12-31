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
            if let line = model.alarmFailed ? AlarmLine.failed : model.alarmNote {
                Text(line).font(.footnote.weight(.semibold)).foregroundStyle(.orange)
                    .multilineTextAlignment(.center)
                    .accessibilityIdentifier("watch.alarm.problem")
            } else if case .sending = model.alarmAction, let line = model.alarmResult {
                Text(line).font(.caption2).foregroundStyle(.secondary)
            }
            Button {
                WKInterfaceDevice.current().play(.click)
                Task { await model.snooze() }
            } label: {
                Text("Snooze \(alert?.snoozeMin ?? 9) min")
                    .font(.title3.bold()).frame(maxWidth: .infinity, minHeight: 54)
            }
            .tint(.indigo)
            .accessibilityIdentifier("watch.alarm.snooze")
            Button {
                WKInterfaceDevice.current().play(.stop)
                Task { await model.stopAlarm() }
            } label: {
                Label("Alarm off", systemImage: "bell.slash.fill")
                    .font(.title3.bold()).frame(maxWidth: .infinity, minHeight: 54)
            }
            .tint(.gray)
            .accessibilityIdentifier("watch.alarm.off")
            Button {
                WKInterfaceDevice.current().play(.success)
                Task {
                    await model.wakeUp()
                    heart.stopAfterGettingUp()
                }
            } label: {
                Label("I'm up", systemImage: "sun.max.fill")
                    .frame(maxWidth: .infinity, minHeight: 44)
            }
            .tint(.orange)
            .accessibilityIdentifier("watch.alarm.up")
            Button {
                WKInterfaceDevice.current().play(.click)
                Task { await model.lightsOff() }
            } label: {
                Label(model.lightsOffAt != nil ? "Lights are off" : "Lights off", systemImage: "lightbulb.slash")
                    .font(.caption).frame(maxWidth: .infinity)
            }
            .tint(.gray)
            .disabled(model.lightsOffAt != nil)
            .accessibilityIdentifier("watch.alarm.lightsOff")
            Text("Alarm off: everything stops and you keep sleeping. I'm up: the night ends and the lights come on.")
                .font(.system(size: 10)).foregroundStyle(.secondary).multilineTextAlignment(.center)
        }
        .disabled(model.busy)
    }
}

/// The middle of the night: change the bed fast and in the dark. Big cooler / warmer halves and
/// the Digital Crown, one dial step per click; quick taps and turns are gathered and sent as
/// ONE change after a short pause, so a few presses never fight each other.
/// The night, built for 3 a.m.: dim red (no blue light to wake you further), the bed's dial
/// big, the Crown to turn it, and the two things you actually reach for -- "Too hot" and
/// "Too cold" -- as the big buttons. Each is one step, held for an hour, and (asleep) counted
/// as a too-warm / too-cold awakening the learners use. "I'm awake" says why without ending
/// the night; ending it takes a deliberate one-second hold. Always-on: just the dial, dimmer.
struct WatchNightScreen: View {
    @Environment(WatchModel.self) private var model
    @Environment(HeartStreamer.self) private var heart
    @Environment(\.isLuminanceReduced) private var dimmed
    @State private var crown = 0.0
    @State private var showWhy = false
    @State private var ending = false

    static let ink = Color(red: 1.0, green: 0.36, blue: 0.24)
    static let dimInk = Color(red: 0.62, green: 0.22, blue: 0.15)
    static let fill = Color(red: 0.32, green: 0.07, blue: 0.04)

    var body: some View {
        let s = model.status
        let pending = model.batch.pending
        let preview = model.shownLevel.map { Dial.dial(level: $0) }
        let canChange = (s?.powerOn ?? true) && (s?.mode ?? "auto") != "view"
        VStack(spacing: 5) {
            Text(preview.map(Dial.format) ?? "--")
                .font(.system(size: dimmed ? 38 : 44, weight: .semibold, design: .rounded))
                .monospacedDigit()
                .foregroundStyle(dimmed ? Self.dimInk : Self.ink)
            if !dimmed {
                // the alarm, and for a moment what your taps are doing
                WatchAlarmRow(night: true, id: "watch.night.alarm", note: tapNote(pending))
                HStack(spacing: 6) {
                    nightButton("Colder", "arrow.down", WatchTemp.colder) { step(-1) }
                        .accessibilityIdentifier("watch.night.hot")
                    nightButton("Hotter", "arrow.up", WatchTemp.hotter) { step(1) }
                        .accessibilityIdentifier("watch.night.cold")
                }
                .disabled(!canChange)
                HStack(spacing: 6) {
                    Button { showWhy = true } label: {
                        Text("I'm awake").font(.caption2.weight(.semibold))
                            .frame(maxWidth: .infinity, minHeight: 34)
                    }
                    .tint(Self.fill)
                    .accessibilityIdentifier("watch.night.awake")
                    NavigationLink { WatchBreatheView() } label: {
                        Text("Breathe").font(.caption2.weight(.semibold))
                            .frame(maxWidth: .infinity, minHeight: 34)
                    }
                    .tint(Self.fill)
                    .accessibilityIdentifier("watch.night.breathe")
                }
                .foregroundStyle(Self.ink)
                Text(ending ? "Ending the night…" : "Hold to end the night")
                    .font(.system(size: 11)).foregroundStyle(Self.dimInk)
                    .frame(maxWidth: .infinity, minHeight: 24)
                    .contentShape(Rectangle())
                    .accessibilityIdentifier("watch.night.hold")
                    .onLongPressGesture(minimumDuration: 1.0) {
                        ending = true
                        WKInterfaceDevice.current().play(.success)
                        Task {
                            await model.wakeUp()
                            heart.stopAfterGettingUp()
                            ending = false
                        }
                    }
            }
        }
        .focusable()
        .digitalCrownRotation($crown, from: -1000, through: 1000, by: 1, sensitivity: .low,
                              isContinuous: false, isHapticFeedbackEnabled: true)
        .onChange(of: crown) { old, new in
            let d = Int(new.rounded()) - Int(old.rounded())
            if d != 0 { step(d, haptic: false) }
        }
        .sheet(isPresented: $showWhy) {
            AwakeReasonView()
        }
    }

    private func tapNote(_ pending: Int) -> String? {
        if pending > 0 { return "hotter \(pending)" }
        if pending < 0 { return "colder \(-pending)" }
        return model.dialNote
    }

    private func nightButton(_ title: String, _ icon: String, _ color: Color,
                             _ action: @escaping () -> Void) -> some View {
        VStack(spacing: 2) {
            Image(systemName: icon).font(.title3.weight(.bold))
            Text(title).font(.caption2.weight(.semibold))
        }
        .foregroundStyle(.white)
        .frame(maxWidth: .infinity, minHeight: 56)
        .background(color, in: RoundedRectangle(cornerRadius: 14))
        .rapidTap(action)
        .accessibilityLabel(title)
    }

    /// Each click goes through the model's batcher: quick clicks are sent as one change.
    private func step(_ d: Int, haptic: Bool = true) {
        let unit = d > 0 ? 1 : -1
        for _ in 0..<abs(d) {
            guard model.tapDial(unit) else { return }
        }
        if haptic { WKInterfaceDevice.current().play(d > 0 ? .directionUp : .directionDown) }
    }
}

/// "I'm awake" in the night, and why -- one tap, the night goes on. The box counts the
/// awakening with its cause (the morning "why", the wake detector's ground truth). A racing
/// mind goes straight to slow breathing.
struct AwakeReasonView: View {
    @Environment(WatchModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var breathe = false

    private let reasons: [(id: String, title: String, icon: String)] = [
        ("noise", "A noise", "ear"),
        ("bathroom", "Bathroom", "figure.walk"),
        ("mind", "Mind racing", "brain.head.profile"),
        ("unexplained", "Not sure", "questionmark"),
    ]

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 6) {
                    Text("Why are you awake?").font(.footnote)
                        .foregroundStyle(WatchNightScreen.ink)
                    ForEach(reasons, id: \.id) { r in
                        Button {
                            Task {
                                let ok = await model.declareAwake(r.id)
                                if ok && r.id == "mind" {
                                    breathe = true
                                } else if ok {
                                    dismiss()
                                }
                            }
                        } label: {
                            Label(r.title, systemImage: r.icon)
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(WatchNightScreen.ink)
                                .frame(maxWidth: .infinity, minHeight: 38, alignment: .leading)
                        }
                        .tint(WatchNightScreen.fill)
                        .accessibilityIdentifier("watch.why.\(r.id)")
                    }
                    .disabled(model.busy)
                    Text("Too hot or too cold? Use those buttons: they fix it and count it too.")
                        .font(.system(size: 10)).foregroundStyle(WatchNightScreen.dimInk)
                        .multilineTextAlignment(.center)
                }
            }
            .navigationDestination(isPresented: $breathe) { WatchBreatheView() }
        }
    }
}
