import HealthKit
import SwiftUI
import WatchKit

@main
struct SleepCtlWatchApp: App {
    @WKApplicationDelegateAdaptor(WatchAppDelegate.self) private var delegate
    @State private var model = WatchModel()
    @State private var heart = HeartStreamer.shared
    @Environment(\.scenePhase) private var phase

    var body: some Scene {
        WindowGroup {
            WatchHomeView()
                .environment(model)
                .environment(heart)
                .onAppear { model.activate() }
        }
        .onChange(of: phase) { _, now in
            if now == .active { model.start() } else { model.stop() }
        }
    }
}

struct WatchHomeView: View {
    @Environment(WatchModel.self) private var model
    @Environment(HeartStreamer.self) private var heart
    @State private var coach = WatchStressCoach.shared

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 10) {
                    if !model.configured {
                        Text("Open SleepCtl on your iPhone once; it sends the settings here.")
                            .font(.footnote).multilineTextAlignment(.center)
                    }
                    if model.alarmNear() {
                        // the alarm owns the screen while it rings, is snoozed, or its lights rise
                        WatchAlarmScreen(alert: model.status?.wakeAlert)
                    } else {
                        if model.morningLightOn() {
                            Button {
                                WKInterfaceDevice.current().play(.click)
                                Task { await model.lightsOff() }
                            } label: {
                                Label("Lights off", systemImage: "lightbulb.slash")
                                    .frame(maxWidth: .infinity)
                            }
                            .tint(.orange)
                            .disabled(model.busy)
                            .accessibilityIdentifier("watch.morning.lightsOff")
                        }
                        WatchContextView()
                    }
                    if let e = model.error ?? heart.error {
                        Text(e).font(.caption2).foregroundStyle(.orange)
                    }
                }
            }
            .navigationTitle("Bed")
            // the daytime stress prompt's "Breathe 2 min" (no bed warmth)
            .sheet(isPresented: $coach.showBreathe) {
                WatchBreatheView(daytime: true, trigger: "stress_prompt")
                    .environment(model)
                    .environment(heart)
            }
        }
    }
}

struct WatchSnooze: View {
    @Environment(WatchModel.self) private var model
    let alert: WakeAlert
    var body: some View {
        VStack(spacing: 6) {
            if let u = alert.snoozedUntil, let d = Self.parse(u) {
                Text("Snoozed to \(d.formatted(date: .omitted, time: .shortened))").font(.footnote)
            }
            Button("Snooze \(alert.snoozeMin ?? 9) min") { Task { await model.snooze() } }
                .tint(.gray)
            Button("I'm awake") { Task { await model.wakeUp() } }
                .tint(.orange)
        }
        .disabled(model.busy)
    }

    static func parse(_ s: String) -> Date? {
        let l = DateFormatter()
        l.locale = Locale(identifier: "en_US_POSIX")
        for f in ["yyyy-MM-dd'T'HH:mm:ss.SSSSSS", "yyyy-MM-dd'T'HH:mm:ss"] {
            l.dateFormat = f
            if let d = l.date(from: s) { return d }
        }
        return ISO8601DateFormatter().date(from: s)
    }
}

struct WatchDial: View {
    @Environment(WatchModel.self) private var model
    @State private var crown = 0.0
    @FocusState private var focused: Bool

    var body: some View {
        let s = model.status
        let on = s?.powerOn ?? true
        let canChange = on && (s?.mode ?? "auto") != "view"
        let pending = model.batch.pending
        VStack(spacing: 4) {
            HStack {
                WatchTempButton(hotter: false, enabled: canChange) { step(-1) }
                    .accessibilityLabel("Colder")
                    .accessibilityIdentifier("watch.dial.minus")
                Text(on ? dialText(model.shownLevel) : "Off")
                    .font(.system(size: 34, weight: .bold, design: .rounded))
                    .monospacedDigit()
                    .foregroundStyle(pending == 0 ? Color.white : (pending > 0 ? WatchTemp.hotter : WatchTemp.colder))
                    .frame(minWidth: 70)
                    .focusable(canChange)
                    .focused($focused)
                    .digitalCrownRotation($crown, from: -1000, through: 1000, by: 1, sensitivity: .low,
                                          isContinuous: false, isHapticFeedbackEnabled: true)
                    .onChange(of: crown) { old, new in
                        let d = Int(new.rounded()) - Int(old.rounded())
                        if d != 0 { step(d) }
                    }
                    .overlay(RoundedRectangle(cornerRadius: 8)
                        .stroke(focused ? Color.green : Color.clear, lineWidth: 1.5))
                WatchTempButton(hotter: true, enabled: canChange) { step(1) }
                    .accessibilityLabel("Hotter")
                    .accessibilityIdentifier("watch.dial.plus")
            }
            if let n = model.dialNote {
                Text(n).font(.caption2).foregroundStyle(.orange)
            } else if pending != 0 {
                Text(pending > 0 ? "hotter \(pending)" : "colder \(-pending)")
                    .font(.caption2).foregroundStyle(.secondary)
            } else if let held = HeldTemp.ownerLine(s?.appHold, deviceLevel: s?.deviceLevel, now: Date()) {
                Text(held).font(.caption2).foregroundStyle(.secondary)
                    .lineLimit(2).minimumScaleFactor(0.8)
                    .accessibilityIdentifier("watch.held")
            } else if canChange && !focused {
                Text("Tap the number, then turn the Crown").font(.system(size: 10)).foregroundStyle(.secondary)
            }
            if let b = s?.bedNow, on {
                Text("now \(dialText(b.nowLevel)) · \(b.trend ?? "")")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            if let f = s?.room?.f {
                Text("Room \(Int(f.rounded()))°F").font(.caption2).foregroundStyle(.secondary)
            }
            WatchAlarmRow(night: false, id: "watch.alarm.row")
            WatchTicking { tl in
                if let t = model.lastUpdated, tl.date.timeIntervalSince(t) > 90 {
                    Text("Last update \(Int(tl.date.timeIntervalSince(t) / 60)) min ago")
                        .font(.system(size: 10)).foregroundStyle(.orange)
                }
            }
        }
    }

    private func step(_ d: Int) {
        let unit = d > 0 ? 1 : -1
        for _ in 0..<abs(d) {
            guard model.tapDial(unit) else { return }
        }
        WKInterfaceDevice.current().play(.click)
    }

    private func dialText(_ level: Double?) -> String {
        guard let level else { return "--" }
        return Dial.format(Dial.dial(level: level))
    }
}

/// Bedtime on the wrist: start the fall-asleep program and the overnight heart-rate stream
/// (what HDS did), or end the night.
struct WatchSleepControls: View {
    @Environment(WatchModel.self) private var model
    @Environment(HeartStreamer.self) private var heart
    /// The continuous 5-min heartbeat runs (HeartStreamer, Shared/SyncPlans.swift), default on.
    @AppStorage(BeatRunPlan.enabledKey) private var beatRuns = true

    var body: some View {
        VStack(spacing: 6) {
            if heart.running {
                Text(heart.worn
                     ? "Sending heart rate" + (heart.lastBPM.map { " · \(Int($0)) bpm" } ?? "")
                     : "Off your wrist? No heart rate for 10 min")
                    .font(.caption2)
                Button("Stop heart rate") { Task { await heart.stopByUser() } }.tint(.gray)
                    .accessibilityIdentifier("watch.heart.stop")
            } else {
                Button("Going to sleep") {
                    Task {
                        // the bed first: the heart stream can sit on a Health prompt, and the
                        // night must not wait for it (2026-12-14, found by the UI tests)
                        if !(model.status?.isSessionRunning ?? false) { await model.induce() }
                        await heart.start()
                    }
                }
                .tint(.indigo)
                .accessibilityIdentifier("watch.sleep")
                Text("Starts the fall-asleep program and sends your heart rate to the bed all night.")
                    .font(.caption2).foregroundStyle(.secondary).multilineTextAlignment(.center)
            }
            if model.status?.isSessionRunning ?? false {
                Button("I'm awake") {
                    Task {
                        await model.wakeUp()
                        heart.stopAfterGettingUp()
                    }
                }
                .tint(.orange)
                .accessibilityIdentifier("watch.awake")
            }
            Toggle("5-min heart runs", isOn: $beatRuns)
                .font(.caption2)
                .accessibilityIdentifier("watch.heart.runs")
            Text("Twice an hour asleep, 5 minutes of beat-to-beat timing for your heart-rhythm markers. A little more battery.")
                .font(.system(size: 10)).foregroundStyle(.secondary).multilineTextAlignment(.center)
        }
        .disabled(model.busy)
    }
}

/// The iPhone's bedtime action launches this app with a workout configuration
/// (`HKHealthStore.startWatchApp`): start the overnight heart rate + movement stream.
final class WatchAppDelegate: NSObject, WKApplicationDelegate {
    func handle(_ workoutConfiguration: HKWorkoutConfiguration) {
        Task { @MainActor in await HeartStreamer.shared.start() }
    }

    /// Daytime stress breathing (Watch/WatchStressCoach.swift): notifications + HR observer.
    func applicationDidFinishLaunching() {
        // a session an update or a crash left running (`start` waits for this clean-up)
        Task { @MainActor in await HeartStreamer.shared.recoverLeftRunning() }
        Task { @MainActor in WatchStressCoach.shared.activate() }
        Task { @MainActor in await WatchBatteryReport.shared.reportIfDue() }
    }

    /// watchOS relaunched us with a workout session still running: end it, and if a night of
    /// yours still wants the stream, begin a fresh one.
    func handleActiveWorkoutRecovery() {
        Task { @MainActor in
            await HeartStreamer.shared.recoverLeftRunning()
            guard let st = try? await APIClient.shared.status() else { return }
            let place: Place = await APIClient.shared.probePlace()
            let fence: Bool? = AutoOpen.watchGeofence(ownerHome: st.ownerHome, place: place)
            let presence: Place = AutoOpen.certain(geofence: fence, place: place, boxAway: st.away)
            HeartStreamer.shared.startIfNightNeedsIt(st, presence: presence)
        }
    }

    func handle(_ backgroundTasks: Set<WKRefreshBackgroundTask>) {
        Task { @MainActor in WatchStressCoach.shared.handle(backgroundTasks) }
    }
}

/// Morning, after the bed question (`WatchComfortCheck`): "How rested?" in one tap. Goes to the box's check-in (0-10 scale), which the
/// learners judge nights against (felt vs measured, disruptor analysis). Once a day, 5-14 h.
struct WatchCheckin: View {
    @Environment(WatchModel.self) private var model
    @AppStorage("checkin.lastDate") private var lastDate = ""
    @AppStorage("mood.lastDate") private var moodDate = ""
    @AppStorage("comfort.lastDate") private var comfortDate = ""
    @State private var sending = false
    @State private var failed = false
    /// Rested is tapped; grogginess is next (the alarm's wake tuning learns from it).
    @State private var rested: Int?

    private var today: String {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd"
        return f.string(from: Date())
    }

    private var due: Bool {
        let h = Calendar.current.component(.hour, from: Date())
        return model.configured && lastDate != today && comfortDate == NudgeLedger.dayKey(Date())
            && (5..<14).contains(h)
            && !(model.status?.isSessionRunning ?? false)
    }

    var body: some View {
        if due {
            VStack(spacing: 4) {
                if let r = rested {
                    Text("Groggy on waking?").font(.footnote)
                    HStack(spacing: 3) {
                        ForEach([("Clear", 1.0), ("A bit", 4.0), ("Very", 8.0)], id: \.0) { o in
                            Button(o.0) { Task { await send(r, grogginess: o.1) } }
                                .font(.caption2.bold())
                                .buttonStyle(.bordered)
                                .accessibilityIdentifier("watch.groggy.\(o.0)")
                        }
                    }
                    Button("Skip") { Task { await send(r, grogginess: nil) } }
                        .font(.caption2).buttonStyle(.plain).foregroundStyle(.secondary)
                        .accessibilityIdentifier("watch.checkin.skip")
                } else {
                    Text("How rested?").font(.footnote)
                    HStack(spacing: 3) {
                        ForEach(1...5, id: \.self) { n in
                            Button("\(n)") { rested = n }
                                .font(.footnote.bold())
                                .buttonStyle(.bordered)
                                .accessibilityIdentifier("watch.rested.\(n)")
                        }
                    }
                    Text("1 exhausted · 5 great").font(.system(size: 10)).foregroundStyle(.secondary)
                }
                if failed {
                    Text("Couldn't reach the bed; try again.").font(.caption2).foregroundStyle(.orange)
                }
            }
            .disabled(sending)
        } else if moodDue, #available(watchOS 11.0, *) {
            // Right after the check-in: today's mood, saved to Health as a State of Mind
            // (the phone sends it on to the box's disruptor analysis).
            VStack(spacing: 4) {
                Text("Mood today?").font(.footnote)
                HStack(spacing: 6) {
                    ForEach([("🙁", -0.6), ("😐", 0.0), ("🙂", 0.6)], id: \.0) { m in
                        Button(m.0) { Task { await WatchMood.save(valence: m.1); moodDate = today } }
                            .buttonStyle(.bordered)
                            .accessibilityIdentifier("watch.mood.\(m.1)")
                    }
                }
                Button("Skip") { moodDate = today }.font(.caption2).buttonStyle(.plain)
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("watch.mood.skip")
            }
        }
    }

    private var moodDue: Bool {
        lastDate == today && moodDate != today
            && (5..<22).contains(Calendar.current.component(.hour, from: Date()))
    }

    private func send(_ n: Int, grogginess: Double?) async {
        sending = true
        defer { sending = false }
        do {
            try await APIClient.shared.checkin(rested: Double(n) * 2, grogginess: grogginess,
                                               awakeningsFelt: nil, onsetFeel: nil, factors: nil)
            lastDate = today
            failed = false
        } catch {
            failed = true
        }
    }
}


/// Mood on the Watch, as Apple Health's State of Mind (watchOS 11+).
@available(watchOS 11.0, *)
enum WatchMood {
    static func save(valence: Double) async {
        let store = HKHealthStore()
        let type = HKSampleType.stateOfMindType()
        do {
            try await store.ask(toShare: [type], read: [])
            let mood = HKStateOfMind(date: Date(), kind: .dailyMood,
                                     valence: max(-1, min(1, valence)), labels: [], associations: [])
            try await store.save(mood)
        } catch {
            // not allowed or not available: the phone's Today tab can log it instead
        }
    }
}

/// The temperature buttons on the Watch: Colder blue, Hotter red, at every hour.
enum WatchTemp {
    static let colder = Color(red: 0.16, green: 0.48, blue: 1.0)
    static let hotter = Color(red: 1.0, green: 0.23, blue: 0.19)
}

/// The Watch dial's Colder / Hotter: every touch counts (see RapidTap).
struct WatchTempButton: View {
    let hotter: Bool
    let enabled: Bool
    let action: () -> Void
    var body: some View {
        VStack(spacing: 0) {
            Image(systemName: hotter ? "arrow.up" : "arrow.down").font(.body.weight(.bold))
            Text(hotter ? "Hotter" : "Colder").font(.system(size: 9, weight: .semibold))
        }
        .foregroundStyle(.white)
        .frame(minWidth: 44, minHeight: 44)
        .background(hotter ? WatchTemp.hotter : WatchTemp.colder, in: RoundedRectangle(cornerRadius: 12))
        .rapidTap(enabled: enabled, action)
        .opacity(enabled ? 1 : 0.4)
    }
}
