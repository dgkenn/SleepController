import SwiftUI

// The phone at night: a dim, red-shifted Home while you sleep, a breathing coach, and help
// for lying awake at 3 a.m.

/// Warm, low light for the night screens (no blue).
enum NightInk {
    static let text = Color(red: 0.95, green: 0.55, blue: 0.40)
    static let dim = Color(red: 0.55, green: 0.30, blue: 0.22)
    static let fill = Color(red: 0.20, green: 0.08, blue: 0.05)
}

/// Home while a night is running: the dial, the alarm, "Can't sleep?" and "I'm awake", dim.
struct NightHomeView: View {
    @Environment(AppModel.self) private var model
    @Binding var showFull: Bool
    @State private var confirmAwake = false

    var body: some View {
        let _ = PerfProbe.render("NightHomeView")
        let s = model.status
        let shown = model.shownLevel
        let canChange = model.shownPower && model.shownMode != "view"
        VStack(spacing: 22) {
            HStack {
                Text(Fmt.stateText(s)).font(.footnote).foregroundStyle(NightInk.dim)
                Spacer()
                Button("Full app") { showFull = true }.font(.footnote).foregroundStyle(NightInk.dim)
            }
            Spacer()
            Text(Fmt.dial(level: shown))
                .font(.system(size: 84, weight: .semibold, design: .rounded))
                .monospacedDigit()
                .contentTransition(.numericText())
                .foregroundStyle(NightInk.text)
                .animation(.snappy, value: shown)
            if model.batch.pending != 0 || model.sending {
                Text(model.batch.pending != 0 ? String(format: "%+d", model.batch.pending) : "sending")
                    .font(.footnote).foregroundStyle(NightInk.dim)
            }
            HStack(spacing: 18) {
                nightButton("minus") { model.tapDial(-1) }
                nightButton("plus") { model.tapDial(1) }
            }
            .disabled(!canChange)
            .sensoryFeedback(.selection, trigger: model.batch.pending)
            if let n = model.dialNote { Text(n).font(.caption).foregroundStyle(NightInk.dim) }
            if let w = s?.wake?.wakeTime {
                Text("Alarm \(Fmt.clock(w))").font(.subheadline).foregroundStyle(NightInk.dim)
            }
            Spacer()
            NavigationLink {
                CantSleepView()
            } label: {
                Text("Can't sleep?").font(.headline).foregroundStyle(NightInk.text)
                    .frame(maxWidth: .infinity, minHeight: 50)
                    .background(NightInk.fill, in: RoundedRectangle(cornerRadius: 16))
            }
            Button("I'm awake") { confirmAwake = true }
                .font(.subheadline).foregroundStyle(NightInk.dim)
                .accessibilityIdentifier("night.awake")
        }
        .padding(24)
        .background(Color.black.ignoresSafeArea())
        .toolbar(.hidden, for: .navigationBar)
        .confirmationDialog("End the night?", isPresented: $confirmAwake) {
            Button("I'm awake") { Task { await model.wakeUp() } }
            Button("Cancel", role: .cancel) {}
        }
    }

    /// Colder (blue, down) / Hotter (red, up), the same colours as by day.
    private func nightButton(_ symbol: String, _ action: @escaping () -> Void) -> some View {
        let hotter = symbol == "plus"
        return VStack(spacing: 4) {
            Image(systemName: hotter ? "arrow.up" : "arrow.down").font(.title.weight(.bold))
            Text(hotter ? "Hotter" : "Colder").font(.headline)
        }
        .foregroundStyle(.white)
        .frame(width: 120, height: 84)
        .background(hotter ? Theme.hotter : Theme.colder, in: RoundedRectangle(cornerRadius: 20))
        .rapidTap(action)          // the row's .disabled(!canChange) turns it off
        .accessibilityLabel(hotter ? "Hotter" : "Colder")
        .accessibilityIdentifier("night.\(symbol)")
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
        .navigationBarTitleDisplayMode(.inline)
        .toolbarColorScheme(.dark, for: .navigationBar)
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
        .navigationBarTitleDisplayMode(.inline)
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
