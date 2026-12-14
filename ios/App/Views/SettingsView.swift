import SwiftUI
import WatchConnectivity

struct SettingsView: View {
    @Environment(AppModel.self) private var model
    @State private var local = Store.shared.localURL
    @State private var remote = Store.shared.remoteURL
    @State private var dashboard = Store.shared.defaults.string(forKey: "dashboardURL") ?? ""
    @State private var notifications: String?
    @State private var sonar = NightstandMonitor.sonarAllowed
    @State private var nudges: NudgeSettings?

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("Home address", text: $local)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                        .keyboardType(.URL)
                    TextField("Away address (optional)", text: $remote)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                        .keyboardType(.URL)
                    TextField("Dashboard page (optional)", text: $dashboard)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                        .keyboardType(.URL)
                    Button("Save addresses") {
                        Store.shared.localURL = local
                        Store.shared.remoteURL = remote
                        Store.shared.defaults.set(dashboard, forKey: "dashboardURL")
                        WatchBridge.shared.pushConfig()
                        Task { await model.refresh() }
                    }
                } header: {
                    Text("The bed's computer")
                } footer: {
                    Text("Home: \(Store.defaultLocalURL). Away: your Tailscale address ending in /sleep. The app tries the one that worked last first.")
                }
                Section("Alarm on this phone") {
                    Button("Allow notifications") {
                        Task {
                            let ok = await AlarmNotifications.shared.requestPermission()
                            notifications = ok ? "Allowed." : "Not allowed: turn them on in Settings > Notifications > SleepCtl."
                            if let s = model.status { AlarmNotifications.shared.sync(with: s) }
                        }
                    }
                    if let n = notifications { Text(n).font(.footnote) }
                    Text("The phone shows its own alarm at your wake time, with Snooze and I'm awake buttons that work from the lock screen.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                Section("Apple Watch") {
                    LabeledContent("Watch app", value: watchState)
                    Button("Send settings to the Watch") { WatchBridge.shared.pushConfig() }
                }
                Section {
                    Toggle("Sonar breathing on nights without the Watch", isOn: $sonar)
                        .onChange(of: sonar) { _, v in NightstandMonitor.sonarAllowed = v }
                } header: { Text("Nightstand phone") } footer: {
                    Text("The phone's speaker plays a 19 kHz tone most adults can't hear, and its echo follows your breathing. Only when the box sees no Watch data. Turn off if you or a pet can hear it. Keep the volume up and the phone within an arm's length.")
                }
                if let n = nudges {
                    Section {
                        Toggle("Stale bedroom air (evening)", isOn: nudgeBinding(n, \.air))
                        Toggle("No daylight by late morning", isOn: nudgeBinding(n, \.daylight))
                        Toggle("Sunday: your week of sleep", isOn: nudgeBinding(n, \.weekly))
                    } header: { Text("Nudges") } footer: {
                        Text("Air needs a HomeKit CO2 sensor in the bedroom you picked. Never sent while you're asleep.")
                    }
                }
                HomeAndBedroomSection()
                if Store.shared.token != nil {
                    Section("Account") {
                        LabeledContent("Signed in as", value: Store.shared.username ?? "—")
                        Button("Sign out", role: .destructive) { model.logout() }
                    }
                }
            }
            .navigationTitle("Settings")
            .task { nudges = try? await APIClient.shared.nudges() }
        }
    }

    private func nudgeBinding(_ n: NudgeSettings, _ key: WritableKeyPath<NudgeSettings, Bool>) -> Binding<Bool> {
        Binding(get: { nudges?[keyPath: key] ?? n[keyPath: key] },
                set: { v in
                    var c = nudges ?? n
                    c[keyPath: key] = v
                    nudges = c
                    Task { try? await APIClient.shared.setNudges(c) }
                })
    }

    private var watchState: String {
        guard WCSession.isSupported() else { return "not supported" }
        let s = WCSession.default
        if !s.isPaired { return "no Watch paired" }
        return s.isWatchAppInstalled ? "installed" : "not installed"
    }
}
