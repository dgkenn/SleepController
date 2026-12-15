import SwiftUI

/// Today's coach (docs/WELLNESS.md, "The day"), as Form sections in the Today tab:
///   * Nap: when your sleep debt is high and it's before 15:00, a 20-min nap on the bed in one
///     tap (the same nap session as the Nap button; woken by the Pod's vibration);
///   * Shower: tonight's warm shower / bath window, 1-2 h before your planned bedtime;
///   * Where you work: the work room's CO2, temperature and humidity (HomeKit, picked in Settings).
struct DayCoachSections: View {
    var body: some View {
        let _ = PerfProbe.render("DayCoachSections")
        NapCoachSection()
        ShowerSection()
        if WorkRoomAir.shared.roomName != nil {
            WorkAirSection()
        }
    }
}

struct NapCoachSection: View {
    @State private var nap: NapCoach?
    @State private var note: String?
    @State private var busy = false
    @State private var confirmLate = false

    var body: some View {
        let _ = PerfProbe.render("NapCoachSection")
        Section {
            if let n = nap {
                if n.suggest == true {
                    Text(n.reason ?? "").font(.footnote)
                    Button {
                        arm(override: false)
                    } label: {
                        Label("Nap 20 min on the bed", systemImage: "bed.double.fill")
                    }
                    .disabled(busy || n.canArm == false)
                    .accessibilityIdentifier("today.nap.arm")
                    if let w = n.wake?.text { Text(w).font(.caption).foregroundStyle(.secondary) }
                } else {
                    Text(n.whyNot ?? "No nap needed today.").font(.footnote).foregroundStyle(.secondary)
                    if n.late == true, (n.debtH ?? 0) >= 3 {
                        // tired, but late: allowed, deliberately
                        Button("Nap anyway") { confirmLate = true }
                            .disabled(busy)
                            .accessibilityIdentifier("today.nap.override")
                    }
                }
            } else {
                Text("Checking your sleep debt…").font(.footnote).foregroundStyle(.secondary)
            }
            if let r = note { Text(r).font(.footnote) }
        } header: { Text("A nap?") } footer: {
            Text("20 minutes wakes you before deep sleep, so without the grogginess. Naps after 15:00 make tonight's sleep come later.")
        }
        .confirmationDialog("A nap this late can push tonight's sleep later.",
                            isPresented: $confirmLate, titleVisibility: .visible) {
            Button("Nap 20 min anyway") { arm(override: true) }
        }
        .task { nap = try? await APIClient.shared.napCoach() }
    }

    private func arm(override: Bool) {
        busy = true
        Task {
            defer { busy = false }
            do {
                let r = try await APIClient.shared.armCoachNap(minutes: 20, override: override)
                note = r.wake?.method == "phone_alarm"
                    ? "Nap armed. Lie down; your phone wakes you."
                    : "Nap armed. Lie down; the bed vibrates to wake you."
                nap?.suggest = false
                nap?.late = false
                nap?.whyNot = "Nap armed."
            } catch {
                note = error.localizedDescription
            }
        }
    }
}

struct ShowerSection: View {
    @State private var plan: ShowerPlan?

    var body: some View {
        let _ = PerfProbe.render("ShowerSection")
        Section {
            if let s = plan {
                Label(s.text ?? "", systemImage: "shower.fill").font(.subheadline)
                if s.available == true, let w = s.window, let a = w.start, let b = w.end {
                    LabeledContent("Window", value: "\(a)–\(b)")
                }
            } else {
                Text("Loading tonight's plan…").font(.footnote).foregroundStyle(.secondary)
            }
        } header: { Text("Warm shower tonight") } footer: {
            Text(plan?.evidence ?? "A warm shower or bath 1–2 h before bed helps you fall asleep faster.")
        }
        .task { plan = try? await APIClient.shared.showerPlan() }
    }
}

struct WorkAirSection: View {
    @State private var air: DayAir?

    var body: some View {
        let _ = PerfProbe.render("WorkAirSection")
        Section {
            if let a = air, a.available == true, let r = a.latest {
                if let c = r.co2Ppm {
                    LabeledContent("CO2", value: "\(Int(c)) ppm · \(a.co2 ?? "")")
                }
                if let t = r.tempF {
                    LabeledContent("Temperature", value: String(format: "%.0f °F · ", t) + (a.temp ?? ""))
                }
                if let h = r.humidity {
                    LabeledContent("Humidity", value: String(format: "%.0f%% · ", h) + (a.humidity ?? ""))
                }
                ForEach(a.advice ?? [], id: \.self) { Text($0).font(.footnote) }
            } else {
                Text(air?.text ?? "No recent reading yet.").font(.footnote).foregroundStyle(.secondary)
            }
        } header: { Text("Where you work") }
        .task { air = try? await APIClient.shared.dayAir() }
    }
}
