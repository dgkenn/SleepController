import SwiftUI

/// The sign-in gate and the tabs: Bed (the bed now, and tonight), Data, Today, Settings.
/// The selection lives in the model so an insight's button can open another tab.
struct RootView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("RootView")
        if model.loggedIn {
            let selection = Binding<BedTab>(get: { model.tab }, set: { (t: BedTab) in model.tab = t })
            // Four tabs. The web dashboard is in Data; the old Tonight tab's controls are on Bed.
            TabView(selection: selection) {
                BedView()
                    .tabItem { Label(BedTab.bed.title, systemImage: "bed.double.fill") }
                    .tag(BedTab.bed)
                DataCenterView()
                    .tabItem { Label(BedTab.data.title, systemImage: "chart.xyaxis.line") }
                    .tag(BedTab.data)
                TodayView()
                    .tabItem { Label(BedTab.today.title, systemImage: "sun.horizon.fill") }
                    .tag(BedTab.today)
                SettingsView()
                    .tabItem { Label(BedTab.settings.title, systemImage: "gearshape.fill") }
                    .tag(BedTab.settings)
            }
            .tint(Theme.moon)
            .task { await model.refresh() }
        } else {
            LoginView()
        }
    }
}

struct LoginView: View {
    @Environment(AppModel.self) private var model
    @State private var user = Store.shared.username ?? ""
    @State private var password = ""
    @State private var address = Store.shared.localURL

    var body: some View {
        let _ = PerfProbe.render("LoginView")
        NavigationStack {
            Form {
                Section {
                    TextField("Bed computer address", text: $address)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                        .keyboardType(.URL)
                } footer: {
                    Text("On your home Wi-Fi this is \(Store.defaultLocalURL).")
                }
                Section("Dashboard sign-in") {
                    TextField("Username", text: $user)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                        .textContentType(.username)
                    SecureField("Password", text: $password)
                        .textContentType(.password)
                }
                if let e = model.error { Section { ErrorBanner(text: e) } }
                Section {
                    Button(model.busy == "login" ? "Signing in…" : "Sign in") {
                        Store.shared.localURL = address
                        Task {
                            await model.login(username: user, password: password)
                            password = ""
                        }
                    }
                    .disabled(user.isEmpty || password.isEmpty || model.busy != nil)
                }
            }
            .navigationTitle("SleepCtl")
        }
    }
}
