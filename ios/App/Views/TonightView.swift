import SwiftUI

/// Tonight: the alarm (time, smart window, vibration), who controls the bed (Auto / Manual /
/// View), a Manual temperature on the Eight Sleep dial, and the bed's power.
struct TonightView: View {
    @Environment(AppModel.self) private var model
    @State private var wakeTime = Calendar.current.date(bySettingHour: 7, minute: 0, second: 0,
                                                        of: Date()) ?? Date()
    @State private var window = 30
    @State private var vibration = 50
    @State private var manualDial: Double = -4
    @State private var loaded = false
    @State private var saved: String?

    private let windows = [0, 10, 20, 30, 45, 60]
    private let strengths = [(0, "Off"), (20, "Low"), (50, "Medium"), (100, "High")]

    var body: some View {
        let _ = PerfProbe.render("TonightView")
        NavigationStack {
            Form {
                if let e = model.error { Section { ErrorBanner(text: e) } }
                Section("Alarm") {
                    DatePicker("Wake at", selection: $wakeTime, displayedComponents: .hourAndMinute)
                    Picker("Smart window", selection: $window) {
                        ForEach(windows, id: \.self) { w in
                            Text(w == 0 ? "Auto" : "\(w) min").tag(w)
                        }
                    }
                    Picker("Vibration", selection: $vibration) {
                        ForEach(0..<strengths.count, id: \.self) { i in
                            Text(strengths[i].1).tag(strengths[i].0)
                        }
                    }
                    Button("Set alarm") {
                        let c = Calendar.current.dateComponents([.hour, .minute], from: wakeTime)
                        let hhmm = String(format: "%02d:%02d", c.hour ?? 7, c.minute ?? 0)
                        Task {
                            await model.setWake(time: hhmm, windowMin: window == 0 ? nil : window,
                                                vibrationPower: vibration)
                            if model.error == nil {
                                saved = "Alarm set for \(Fmt.clock(hhmm))."
                            }
                        }
                    }
                    .sensoryFeedback(.success, trigger: saved)
                    if let n = saved { Text(n).font(.footnote).foregroundStyle(.secondary) }
                    if model.status?.wake != nil {
                        Button("Clear alarm", role: .destructive) {
                            Task { await model.clearWake() }
                        }
                    }
                }
                Section {
                    Picker("Control", selection: Binding(
                        get: { model.shownMode },
                        set: { m in Task { await model.setMode(m) } })) {
                        Text("Auto").tag("auto")
                        Text("Manual").tag("manual")
                        Text("View").tag("view")
                    }
                    .pickerStyle(.segmented)
                    if model.shownMode == "manual" {
                        Stepper(value: $manualDial, in: -10...10, step: 1) {
                            HStack {
                                Text("Temperature")
                                Spacer()
                                Text(Dial.format(manualDial)).monospacedDigit().bold()
                                Text(String(format: "%.0f°F",
                                            Dial.fahrenheit(level: manualDial * 10)))
                                    .foregroundStyle(.secondary)
                            }
                        }
                        Button("Apply") {
                            let f = Dial.fahrenheit(level: manualDial * 10)
                            Task { await model.run("temp") { try await APIClient.shared.setTemp(f) } }
                        }
                    }
                } header: {
                    Text("Who controls the bed")
                } footer: {
                    Text(modeFooter)
                }
                Section("Power") {
                    Toggle("Bed on", isOn: Binding(
                        get: { model.shownPower },
                        set: { on in Task { await model.setPower(on) } }))
                }
            }
            .nightBackground()
            .navigationTitle("Tonight")
            .onAppear(perform: loadFromStatus)
        }
    }

    private var modeFooter: String {
        switch model.shownMode {
        case "manual": return "You set the temperature; it applies within a second."
        case "view": return "View only: nothing is sent to the bed."
        default: return "Autopilot sets the temperature; a change on Home holds for an hour."
        }
    }

    private func loadFromStatus() {
        guard !loaded, let s = model.status else { return }
        loaded = true
        if let w = s.wake {
            if let hhmm = w.wakeTime {
                let p = hhmm.split(separator: ":").compactMap { Int($0) }
                if p.count >= 2, let d = Calendar.current.date(bySettingHour: p[0], minute: p[1],
                                                                second: 0, of: Date()) {
                    wakeTime = d
                }
            }
            window = w.windowMin ?? 30
            vibration = w.vibrationPower ?? 50
        }
        if let lvl = s.headingLevel { manualDial = (lvl / 10).rounded() }
    }
}
