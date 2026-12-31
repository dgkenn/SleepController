import SwiftUI
import WatchConnectivity

/// Settings, plain things first: what your bed learns from (Your data), what it may send you
/// (Notifications), where you sleep and work, then the connection details.
struct SettingsView: View {
    @Environment(AppModel.self) private var model
    @State private var local = Store.shared.localURL
    @State private var remote = Store.shared.remoteURL
    @State private var dashboard = Store.shared.defaults.string(forKey: "dashboardURL") ?? ""
    @State private var sonar = NightstandMonitor.sonarAllowed
    @State private var showAddresses = false

    var body: some View {
        let _ = PerfProbe.render("SettingsView")
        NavigationStack {
            Form {
                Section {
                    NavigationLink {
                        YourDataView()
                    } label: {
                        SetupSummaryLabel(always: true)
                    }
                    .accessibilityIdentifier("settings.yourData")
                    NavigationLink {
                        NotificationCentreView()
                    } label: {
                        Label("Notifications", systemImage: "bell.badge")
                    }
                    .accessibilityIdentifier("settings.notifications")
                    NavigationLink {
                        HomeAndRoomsView()
                    } label: {
                        Label("Home and rooms", systemImage: "house")
                    }
                    .accessibilityIdentifier("settings.rooms")
                } footer: {
                    Text("What your bed learns from, what it may send you, and where you sleep and work.")
                }
                Section {
                    Label(connectionLine, systemImage: model.boxUnreachable ? "wifi.slash" : "checkmark.circle")
                        .font(.subheadline)
                        .foregroundStyle(model.boxUnreachable ? Color.orange : Color.primary)
                    DisclosureGroup("Change addresses", isExpanded: $showAddresses) {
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
                        Text("Home: \(Store.defaultLocalURL). Away: your Tailscale address ending in /sleep. The app tries the one that worked last first.")
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                } header: {
                    Text("Your bed's computer")
                }
                EightSleepSection()
                Section {
                    LabeledContent("Watch app", value: watchState)
                    Button("Send settings to the Watch") { WatchBridge.shared.pushConfig() }
                } header: { Text("Apple Watch") } footer: {
                    Text("The Watch gets the bed's address from this phone. Tap if the Watch says it isn't set up.")
                }
                ArmbandBackupSection()
                Section {
                    Toggle("Sonar breathing on nights without the Watch", isOn: $sonar)
                        .onChange(of: sonar) { _, v in NightstandMonitor.sonarAllowed = v }
                } header: { Text("Nightstand phone") } footer: {
                    Text("On nights without the Watch, the phone follows your breathing with a tone most adults can't hear. Turn it off if you or a pet can hear it. Keep the volume up and the phone within an arm's length.")
                }
                Section {
                    NavigationLink("Full dashboard (web)") { DashboardView() }
                }
                AboutSection()
                if Store.shared.token != nil {
                    Section("Account") {
                        LabeledContent("Signed in as", value: Store.shared.username ?? "—")
                        Button("Sign out", role: .destructive) { model.logout() }
                    }
                }
            }
            .nightBackground()
            .navigationTitle("Settings")
            .onAppear { if model.boxUnreachable { showAddresses = true } }
        }
        .countsOpen("tab.settings")
    }

    private var connectionLine: String {
        if model.boxUnreachable { return "Can't reach your bed's computer. Check the addresses." }
        switch model.place {
        case .home: return "Connected, at home."
        case .away: return "Connected, away from home."
        case .unknown: return "Connected."
        }
    }

    private var watchState: String {
        guard WCSession.isSupported() else { return "not supported" }
        let s = WCSession.default
        if !s.isPaired { return "no Watch paired" }
        return s.isWatchAppInstalled ? "installed" : "not installed"
    }
}


/// Sign in to Eight Sleep so the phone can steer the bed itself when the bed's computer is off.
/// Only the sign-in tokens are kept, in this phone's Keychain; the password is not stored.
struct EightSleepSection: View {
    @State private var eight = EightModel.shared
    @State private var email = ""
    @State private var password = ""

    var body: some View {
        let _ = PerfProbe.render("EightSleepSection")
        Section {
            if eight.signedIn {
                Label("Signed in. The Home screen can steer the bed when the computer is off.",
                      systemImage: "checkmark.circle")
                    .font(.footnote)
                Button("Sign out of Eight Sleep", role: .destructive) { eight.signOut() }
            } else {
                TextField("Eight Sleep email", text: $email)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                    .keyboardType(.emailAddress).textContentType(.username)
                SecureField("Eight Sleep password", text: $password)
                    .textContentType(.password)
                Button("Sign in") {
                    Task {
                        await eight.signIn(email: email, password: password)
                        if eight.signedIn { password = "" }
                    }
                }
                .disabled(email.isEmpty || password.isEmpty || eight.busy)
                if let e = eight.error { Text(e).font(.footnote).foregroundStyle(.orange) }
            }
        } header: { Text("Eight Sleep (backup control)") } footer: {
            Text("Used only when the bed's computer can't be reached. Your password goes straight to Eight Sleep and isn't saved.")
        }
    }
}


/// Version, build and what the app can see of the bed's computer: the report to paste into a
/// chat when something is off.
struct AboutSection: View {
    @Environment(AppModel.self) private var model

    private var version: String {
        let i = Bundle.main.infoDictionary
        return "\(i?["CFBundleShortVersionString"] as? String ?? "?") (\(i?["CFBundleVersion"] as? String ?? "?"))"
    }

    private var report: String {
        let s = model.status
        let lines: [String] = [
            "SleepCtl \(version)",
            "box: " + (model.boxUnreachable ? "unreachable" : "reachable") + ", place \(model.place.rawValue)",
            "last good address: \(Store.shared.lastGoodURL ?? "none")",
            "last update: \(model.lastUpdated.map { ISO8601DateFormatter().string(from: $0) } ?? "never")",
            "state \(s?.state ?? "-"), mode \(s?.mode ?? "-"), power \(s?.powerOn.map { "\($0)" } ?? "-")",
            "heading \(s?.headingLevel.map { "\(Int($0))" } ?? "-"), now \(s?.bedNow?.nowLevel.map { "\(Int($0))" } ?? "-")",
            "alarm \(s?.wake?.wakeTime ?? "none"), daemon alive \(s?.daemonAlive.map { "\($0)" } ?? "-"), stale \(s?.stale.map { "\($0)" } ?? "-")",
            "hold until \(model.holdUntil.map { ISO8601DateFormatter().string(from: $0) } ?? "none")",
            "alerts: \(model.alerts.map(\.text).joined(separator: "; "))",
            "health last sync: \(HealthSync.shared.lastSync.map { ISO8601DateFormatter().string(from: $0) } ?? "never")",
            "last error: \(model.error ?? model.dialNote ?? "none")",
        ]
        return lines.joined(separator: "\n")
    }

    var body: some View {
        let _ = PerfProbe.render("AboutSection")
        Section {
            LabeledContent("Version", value: version)
            LabeledContent("Bed computer", value: model.boxUnreachable ? "can't reach" : "connected")
            if let t = model.lastUpdated {
                LabeledContent("Last update") { Text(t, style: .relative) }
            }
            ShareLink(item: report) {
                Label("Share diagnostics", systemImage: "square.and.arrow.up")
            }
            let crashes = CrashReporter.shared.recent()
            if !crashes.isEmpty {
                ShareLink(item: crashes.map(\.summary).joined(separator: "\n\n")) {
                    Label("Share \(crashes.count) recent crash\(crashes.count == 1 ? "" : "es")",
                          systemImage: "exclamationmark.triangle")
                }
            }
        } header: { Text("About") } footer: {
            Text("Diagnostics contain no passwords or tokens: paste them into a chat when something is off.")
        }
    }
}
