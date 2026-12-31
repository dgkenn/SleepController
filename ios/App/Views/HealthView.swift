import SwiftUI

/// Apple Health -> the bed's computer, automatically. Replaces the Shortcuts automation.
struct HealthView: View {
    @State private var result: String? = HealthSync.shared.lastResult
    @State private var lastSync: Date? = HealthSync.shared.lastSync
    @State private var working = false
    @State private var error: String?
    @State private var needsAllow = false
    @State private var history: String? = HealthSync.shared.backfillStatus

    var body: some View {
        let _ = PerfProbe.render("HealthView")
        Form {
            Section {
                Text(headline).font(.headline)
                    .fixedSize(horizontal: false, vertical: true)
                Text("Your Watch's sleep, heart rate, breathing, blood oxygen and wrist temperature go to your bed's computer on their own: when Health gets new data, when you open the app, and in the background.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            Section("Status") {
                if !HealthSync.shared.available {
                    Text("Health isn't available on this device.")
                }
                LabeledContent("Last sync") {
                    if let d = lastSync { Text(d, style: .relative) } else { Text("never") }
                }
                if let r = result { Text(r).font(.footnote) }
                if let h = history { Text(h).font(.footnote).foregroundStyle(.secondary) }
                if needsAllow {
                    Text("More kinds of Health data can be sent now (walking, exercise, headphone levels, breathing disturbances). Tap Allow Health access; your last 3 years then follow in the background.")
                        .font(.footnote)
                }
                if let e = error { ErrorBanner(text: e) }
            }
            Section {
                Button("Allow Health access") {
                    Task {
                        do {
                            try await HealthSync.shared.requestAuthorization()
                            HealthSync.shared.enableBackgroundDelivery()
                            error = nil
                            needsAllow = await HealthSync.shared.needsAuthorization()
                            result = await HealthSync.shared.sync()   // + the history backfill
                        } catch { self.error = error.localizedDescription }
                    }
                }
                Button(working ? "Syncing…" : "Sync now") {
                    working = true
                    Task {
                        result = await HealthSync.shared.sync()
                        lastSync = HealthSync.shared.lastSync
                        history = HealthSync.shared.backfillStatus
                        working = false
                    }
                }
                .disabled(working)
            }
        }
        .task { needsAllow = await HealthSync.shared.needsAuthorization() }
        .nightBackground()
        .navigationTitle("Health")
        .countsOpen("health")
    }

    /// One sentence first: is it working?
    private var headline: String {
        if !HealthSync.shared.available { return "Health isn't available on this device." }
        if needsAllow { return "Health needs your OK before anything is sent." }
        if lastSync == nil { return "Nothing has been sent yet." }
        return "Health data is reaching your bed's computer."
    }
}
