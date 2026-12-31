import SwiftUI

// The phone at night: a pure black screen with two very large buttons while you sleep, a
// breathing coach, and help for lying awake at 3 a.m.

/// Warm, low light for the night screens (no blue).
enum NightInk {
    static let text = Color(red: 0.95, green: 0.55, blue: 0.40)
    static let dim = Color(red: 0.55, green: 0.30, blue: 0.22)
    static let fill = Color(red: 0.20, green: 0.08, blue: 0.05)
    /// Red-light mode: the buttons without any blue (Colder dark, Hotter brighter).
    static let redColder = Color(red: 0.30, green: 0.07, blue: 0.05)
    static let redHotter = Color(red: 0.62, green: 0.12, blue: 0.08)
}

/// The Bed tab while a night is running: true night mode. Pure black, no navigation bar, no
/// tab bar, no clock; the dial, Colder and Hotter as two very large targets (each tap confirmed
/// on the line under the number), the alarm, "I was awake" (one tap, the night goes on) beside
/// "Can't sleep?", and "I'm awake" (ends the night) behind a confirmation. "Full app" brings everything back for five minutes; "Red light" takes the blue
/// out of the buttons. The lock screen's Live Activity and controls stay the first way in
/// (LiveNight.swift, Widgets): this is what opens when the phone is picked up.
struct NightHomeView: View {
    @Environment(AppModel.self) private var model
    /// Opens a Bed screen (Can't sleep).
    let open: (BedScreen) -> Void
    @AppStorage("night.red") private var red = false
    @State private var confirmAwake = false
    @State private var confirmAlarm = false

    var body: some View {
        let _ = PerfProbe.render("NightHomeView")
        let s: BedStatus? = model.status
        let shown: Double? = model.shownLevel
        let canChange: Bool = model.shownPower && model.shownMode != "view"
        let wake: SendPhase = model.phase("wake")
        let mark: SendPhase = model.phase("awakeMark")
        VStack(spacing: 14) {
            HStack {
                Text(Fmt.stateText(s)).font(.footnote).foregroundStyle(NightInk.dim)
                Spacer()
                Button(red ? "Red light on" : "Red light") { red.toggle() }
                    .font(.footnote).foregroundStyle(NightInk.dim)
                    .frame(minHeight: 44)
                    .accessibilityIdentifier("night.red")
                Button("Full app") { model.nightFullSince = Date() }
                    .font(.footnote).foregroundStyle(NightInk.dim)
                    .frame(minHeight: 44)
                    .padding(.leading, 10)
            }
            Spacer(minLength: 0)
            Text(model.shownPower ? Fmt.dial(level: shown) : "Off")
                .font(.system(size: 84, weight: .semibold, design: .rounded))
                .monospacedDigit()
                .contentTransition(.numericText())
                .foregroundStyle(NightInk.text)
                .animation(.snappy, value: shown)
                .lineLimit(1)
                .minimumScaleFactor(0.6)
                .frame(height: 92)
                .accessibilityLabel("Bed temperature")
                .accessibilityValue(model.shownPower ? "dial \(Fmt.dial(level: shown))" : "off")
            SendStateLine(phase: model.dialPhase, idle: model.dialNote ?? "", night: true,
                          retry: { model.retryDial() })
                .frame(maxWidth: 260)
            HStack(spacing: 14) {
                NightDialButton(hotter: false, red: red, enabled: canChange) { model.tapDial(-1) }
                NightDialButton(hotter: true, red: red, enabled: canChange) { model.tapDial(1) }
            }
            .sensoryFeedback(.selection, trigger: model.batch.pending)
            .sensoryFeedback(.error, trigger: model.dialRefusals)
            .sensoryFeedback(.success, trigger: model.dialApplies)
            alarmButton(s)
            Spacer(minLength: 0)
            HStack(spacing: 14) {
                Button { Task { await model.noteAwake() } } label: {
                    Text(AwakeMark.label(mark)).font(.headline).foregroundStyle(NightInk.text)
                        .lineLimit(1).minimumScaleFactor(0.7)
                        .frame(maxWidth: .infinity, minHeight: 88)
                        .background(NightInk.fill, in: RoundedRectangle(cornerRadius: 16))
                }
                .buttonStyle(.plain)
                .disabled(!AwakeMark.canTap(mark))
                .accessibilityIdentifier("night.wasAwake")
                Button { open(.cantSleep) } label: {
                    Text("Can't sleep?").font(.headline).foregroundStyle(NightInk.text)
                        .lineLimit(1).minimumScaleFactor(0.7)
                        .frame(maxWidth: .infinity, minHeight: 88)
                        .background(NightInk.fill, in: RoundedRectangle(cornerRadius: 16))
                }
                .buttonStyle(.plain)
            }
            Button(wake.inFlight ? "Ending the night…" : "I'm awake") { confirmAwake = true }
                .font(.subheadline).foregroundStyle(NightInk.dim)
                .frame(maxWidth: .infinity, minHeight: 48)
                .disabled(wake.inFlight)
                .accessibilityIdentifier("night.awake")
            SendStateLine(phase: wake, night: true, retry: { Task { await model.wakeUp() } })
                .frame(maxWidth: 260)
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 12)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color.black.ignoresSafeArea())
        .statusBarHidden(true)
        .persistentSystemOverlays(.hidden)
        .countsOpen("night.home")
        .confirmationDialog("End the night?", isPresented: $confirmAwake) {
            Button("I'm awake") { Task { await model.wakeUp() } }
            Button("Cancel", role: .cancel) {}
        }
    }

    /// Tonight's alarm; a tap turns it off or stops the bed. A fixed height: what it says must
    /// never move Colder / Hotter.
    private func alarmButton(_ s: BedStatus?) -> some View {
        let text: String = alarmText(s)
        return Button { confirmAlarm = true } label: {
            Text(text)
                .font(.subheadline).monospacedDigit().foregroundStyle(NightInk.dim)
                .lineLimit(2).minimumScaleFactor(0.8).multilineTextAlignment(.center)
                .frame(maxWidth: .infinity, minHeight: 44, maxHeight: 44)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("night.alarm")
        .confirmationDialog(text, isPresented: $confirmAlarm, titleVisibility: .visible) {
            Button("Turn off tonight's alarm") { Task { await model.clearWake() } }
            Button("Stop the bed buzzing") { Task { await model.alarmOff() } }
            Button("Cancel", role: .cancel) {}
        }
    }

    private func alarmText(_ s: BedStatus?) -> String {
        if let last = model.latest(["setWake", "alarm-off"]) {
            if last.phase.isFailed { return AlarmLine.failed }
            let off: Bool = last.name == "alarm-off" || model.alarmChangeWasOff
            if off && last.phase.inFlight { return "Turning the alarm off…" }
        }
        return AlarmLine.text(s, clock: { (t: String) -> String in Fmt.clock(t) })
    }
}

/// Colder (down) / Hotter (up) for the dark: the full width between them, 132 pt high (well
/// over the 88 pt a half-asleep thumb needs). Blue and red as by day, dimmed; with "Red light"
/// both are red, the darker one Colder.
struct NightDialButton: View {
    let hotter: Bool
    let red: Bool
    let enabled: Bool
    let action: () -> Void

    var body: some View {
        let _ = PerfProbe.render("NightDialButton")
        let fill: Color = red ? (hotter ? NightInk.redHotter : NightInk.redColder)
                              : (hotter ? Theme.hotter : Theme.colder).opacity(0.6)
        VStack(spacing: 6) {
            Image(systemName: hotter ? "arrow.up" : "arrow.down").font(.largeTitle.weight(.bold))
            Text(hotter ? "Hotter" : "Colder").font(.title3.weight(.semibold))
        }
        .foregroundStyle(red ? NightInk.text : Color.white.opacity(0.9))
        .frame(maxWidth: .infinity, minHeight: 132)
        .background(fill, in: RoundedRectangle(cornerRadius: 24))
        .rapidTap(enabled: enabled, action)
        .opacity(enabled ? 1 : 0.4)
        .accessibilityLabel(hotter ? "Hotter" : "Colder")
        .accessibilityIdentifier(hotter ? "night.plus" : "night.minus")
    }
}

/// Lying awake: what helps, in the order to try it (CBT-I stimulus control).
struct CantSleepView: View {
    @Environment(AppModel.self) private var model
    @State private var cooled = false

    var body: some View {
        let _ = PerfProbe.render("CantSleepView")
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                step(1, "Breathe slowly", "Six breaths a minute for a few minutes calms the heart.") {
                    NavigationLink("Start breathing") { BreatheView(night: true) }
                        .foregroundStyle(NightInk.text)
                }
                step(2, "A slightly cooler bed", "Feeling warm is a common reason to wake. One step cooler, held for an hour.") {
                    Button(cooled ? "Cooled one step" : "Cool one step") {
                        model.tapDial(-1)
                        cooled = true
                    }
                    .foregroundStyle(NightInk.text)
                    .disabled(cooled)
                }
                step(3, "Don't check the time", "Clock-watching wakes you further. Turn the phone face down.") { EmptyView() }
                step(4, "Awake 20 minutes or more?",
                     "Get up, keep the light low, and do something calm and dull. Come back when you feel sleepy. The bed should be for sleep.") { EmptyView() }
            }
            .padding(24)
        }
        .background(Color.black.ignoresSafeArea())
        .accessibilityIdentifier("screen.cantSleep")
        .navigationTitle("Can't sleep")
        .countsOpen("cantsleep")
        .navigationBarTitleDisplayMode(.inline)
        .toolbarColorScheme(.dark, for: .navigationBar)
        .toolbar(.visible, for: .navigationBar)
        .toolbar(.hidden, for: .tabBar)
    }

    private func step<C: View>(_ n: Int, _ title: String, _ text: String,
                               @ViewBuilder _ extra: () -> C) -> some View {
        HStack(alignment: .top, spacing: 14) {
            Text("\(n)").font(.headline).foregroundStyle(NightInk.text)
                .frame(width: 30, height: 30)
                .background(NightInk.fill, in: Circle())
            VStack(alignment: .leading, spacing: 4) {
                Text(title).font(.headline).foregroundStyle(NightInk.text)
                Text(text).font(.subheadline).foregroundStyle(NightInk.dim)
                extra()
            }
        }
    }
}

/// Paced breathing at 6 a minute (4 s in, 6 s out) with a haptic at each turn, logged to the
/// box (POST /breathing) like the Watch's, so the analysis can tell whether it helps.
struct BreatheView: View {
    var night = false
    @State private var minutes = 5
    @State private var running = false
    @State private var inhale = true
    @State private var started: Date?
    @State private var loop: Task<Void, Never>?
    @State private var done: String?
    @State private var turns = 0

    private let inS = 4.0, outS = 6.0

    var body: some View {
        let _ = PerfProbe.render("BreatheView")
        let ink = night ? NightInk.text : Theme.moon
        VStack(spacing: 28) {
            Spacer()
            ZStack {
                Circle().fill(ink.opacity(0.10)).frame(width: 260, height: 260)
                Circle()
                    .fill(RadialGradient(colors: [ink.opacity(0.9), ink.opacity(0.25)],
                                         center: .center, startRadius: 5, endRadius: 130))
                    .frame(width: 240, height: 240)
                    .scaleEffect(running ? (inhale ? 1.0 : 0.42) : 0.6)
                    .animation(.easeInOut(duration: inhale ? inS : outS), value: inhale)
                    .animation(.easeInOut(duration: 0.6), value: running)
                Text(running ? (inhale ? "Breathe in" : "Breathe out") : "Ready")
                    .font(.title3.weight(.semibold))
                    .foregroundStyle(night ? Color.black : Color.white)
            }
            if let s = started, running {
                Text(timerInterval: s...s.addingTimeInterval(Double(minutes) * 60), countsDown: true)
                    .font(.title3.monospacedDigit()).foregroundStyle(.secondary)
            }
            if let d = done { Text(d).font(.footnote).foregroundStyle(.secondary) }
            Spacer()
            if running {
                Button("Stop") { finish() }
                    .buttonStyle(.bordered).tint(ink)
            } else {
                Stepper("\(minutes) minutes", value: $minutes, in: 2...20)
                    .foregroundStyle(night ? NightInk.text : .primary)
                Button {
                    start()
                } label: {
                    Text("Begin").frame(maxWidth: .infinity, minHeight: 44)
                }
                .buttonStyle(.borderedProminent).tint(night ? NightInk.fill : Theme.mid)
                Text("4 s in, 6 s out. Slow breathing like this raises heart-rate variability and quiets the body before sleep.")
                    .font(.caption).foregroundStyle(.secondary).multilineTextAlignment(.center)
            }
        }
        .padding(24)
        .background((night ? Color.black : Theme.night).ignoresSafeArea())
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("screen.breathe")
        .navigationTitle("Breathe")
        .countsOpen("breathe")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(.visible, for: .navigationBar)
        .toolbar(night ? .hidden : .automatic, for: .tabBar)
        .sensoryFeedback(.impact(weight: .light), trigger: turns)
        .onDisappear { if running { finish() } }
    }

    private func start() {
        done = nil
        started = Date()
        running = true
        UIApplication.shared.isIdleTimerDisabled = true      // keep the screen on while breathing
        let end = Date().addingTimeInterval(Double(minutes) * 60)
        loop = Task { @MainActor in
            while !Task.isCancelled && Date() < end {
                inhale = true
                turns += 1
                try? await Task.sleep(nanoseconds: UInt64(inS * 1e9))
                if Task.isCancelled { break }
                inhale = false
                turns += 1
                try? await Task.sleep(nanoseconds: UInt64(outS * 1e9))
            }
            if !Task.isCancelled { finish() }
        }
    }

    private func finish() {
        loop?.cancel()
        loop = nil
        running = false
        UIApplication.shared.isIdleTimerDisabled = false
        guard let s = started else { return }
        started = nil
        let mins = Date().timeIntervalSince(s) / 60
        guard mins >= 0.5 else { return }
        done = String(format: "%.0f min done", mins)
        Task {
            try? await APIClient.shared.breathing(minutes: (mins * 10).rounded() / 10, rate: 6,
                                                  hrStart: nil, hrEnd: nil)
        }
    }
}
