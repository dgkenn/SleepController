import SwiftUI
import WatchKit

/// The day phase's coach (docs/WELLNESS.md, "The day"): a 20-minute nap on the bed when the
/// box says your sleep debt is high and it's before 15:00 (one tap arms it: the existing nap
/// session, woken by the Pod's vibration), two minutes of daytime breathing, and the switch for
/// the stress prompt (Watch/WatchStressCoach.swift).
struct WatchDayCoachCard: View {
    @Environment(WatchModel.self) private var model
    /// False away from home: the nap on the bed isn't offered.
    private let bed: Bool
    @State private var nap: NapCoach?
    @State private var note: String?
    @State private var busy = false
    @State private var stressOn = WatchStressCoach.shared.enabled

    init(bed: Bool = true) {
        self.bed = bed
    }

    var body: some View {
        VStack(spacing: 6) {
            if bed, let n = nap, n.suggest == true {
                Text("Nap 20 min?").font(.headline)
                if let r = n.reason { Text(r).font(.caption2).multilineTextAlignment(.center) }
                Button {
                    arm()
                } label: {
                    Label("Nap on the bed", systemImage: "bed.double.fill").frame(maxWidth: .infinity)
                }
                .tint(.indigo)
                .disabled(busy || n.canArm == false)
                .accessibilityIdentifier("watch.day.nap")
                Text(n.wake?.method == "phone_alarm" ? "Your phone and Watch wake you."
                     : "The bed vibrates to wake you, before deep sleep.")
                    .font(.system(size: 10)).foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
            }
            if let t = note { Text(t).font(.caption2) }
            NavigationLink("Breathe 2 min") { WatchBreatheView(daytime: true, trigger: "manual") }
                .accessibilityIdentifier("watch.day.breathe")
            Toggle("Offer when my heart rate is up", isOn: $stressOn)
                .font(.system(size: 11))
                .onChange(of: stressOn) { _, on in
                    WatchStressCoach.shared.enabled = on
                    if on { WatchStressCoach.shared.activate() }   // asks for permission now
                }
        }
        .task { nap = try? await APIClient.shared.napCoach() }
    }

    private func arm() {
        busy = true
        WKInterfaceDevice.current().play(.click)
        Task {
            defer { busy = false }
            do {
                _ = try await APIClient.shared.armCoachNap()
                note = "Nap armed. Lie down; the bed wakes you in about 20 min of sleep."
                nap?.suggest = false
                await model.refresh()
            } catch {
                note = error.localizedDescription
            }
        }
    }
}
