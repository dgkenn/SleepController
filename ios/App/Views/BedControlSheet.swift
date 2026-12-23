import SwiftUI

/// Control, a sheet from the Bed tab's Control row (it was the Tonight tab): who steers the bed
/// (Auto / Manual / View), a Manual temperature on the Eight Sleep dial, and the bed's power.
/// Each choice shows at once; the line under it goes "Sending…" → "Sent" → "Bed applied ✓", or
/// "Didn't reach the bed" with Retry (the control then goes back to what the bed has).
struct BedControlSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var manualDial: Double = -4
    @State private var loaded = false

    var body: some View {
        let _ = PerfProbe.render("BedControlSheet")
        let mode: String = model.shownMode
        NavigationStack {
            Form {
                Section {
                    ModePicker(mode: mode)
                    SendStateLine(phase: model.phase("mode"), idle: modeLine(mode), retry: { retryMode() })
                    if let note = HeldTemp.defendedNote(model.status?.appHold, now: Date()) {
                        Text(note)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .accessibilityIdentifier("control.held.note")
                    }
                    if mode == "manual" {
                        Stepper(value: $manualDial, in: -10...10, step: 1) {
                            HStack {
                                Text("Temperature")
                                Spacer()
                                Text(Dial.format(manualDial)).monospacedDigit().bold()
                                Text(String(format: "%.0f°F", Dial.fahrenheit(level: manualDial * 10)))
                                    .monospacedDigit()
                                    .foregroundStyle(.secondary)
                            }
                        }
                        Button("Apply") { applyManual() }
                        SendStateLine(phase: model.phase("temp"), retry: { applyManual() })
                    }
                } header: {
                    Text("Who controls the bed")
                } footer: {
                    Text(roomLine)
                }
                Section("Power") {
                    Toggle("Bed on", isOn: Binding<Bool>(
                        get: { model.shownPower },
                        set: { (on: Bool) in Task { await model.setPower(on) } }))
                    SendStateLine(phase: model.phase("power"), retry: { retryPower() })
                }
            }
            .nightBackground()
            .navigationTitle("Control")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } }
            }
            .onAppear(perform: loadFromStatus)
        }
    }

    private func modeLine(_ mode: String) -> String {
        switch mode {
        case "manual": return "You set the temperature; it applies within a second."
        case "view": return "View only: nothing is sent to the bed."
        default: return "Autopilot sets the temperature; your change holds for an hour."
        }
    }

    /// "Room 68°F · 2° colder than usual · bed +0.5°F for it" (why Autopilot leans).
    private var roomLine: String {
        BedReadout.roomLine(model.status?.room) ?? ""
    }

    private func applyManual() {
        let f: Double = Dial.fahrenheit(level: manualDial * 10)
        Task { await model.setManualTemp(f) }
    }

    private func retryMode() {
        guard let m = model.failedMode else { return }
        Task { await model.setMode(m) }
    }

    private func retryPower() {
        guard let on = model.failedPower else { return }
        Task { await model.setPower(on) }
    }

    private func loadFromStatus() {
        guard !loaded, let s = model.status else { return }
        loaded = true
        if let lvl = s.headingLevel { manualDial = (lvl / 10).rounded() }
    }
}

/// Auto / Manual / View. A view of its own that reads nothing but the mode it is given: the sheet
/// redraws with every status (each few seconds), and a redraw between touching a segment and
/// letting go put the control back, so the OLD choice was sent again and the tap was lost.
private struct ModePicker: View {
    @Environment(AppModel.self) private var model
    let mode: String

    var body: some View {
        Picker("Control", selection: Binding<String>(
            get: { mode },
            set: { (m: String) in Task { await model.setMode(m) } })) {
            Text("Auto").tag("auto")
            Text("Manual").tag("manual")
            Text("View").tag("view")
        }
        .pickerStyle(.segmented)
    }
}
