import SwiftUI

struct RootView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("RootView")
        if model.loggedIn {
            // Five tabs: a sixth hides Settings under "More". The web dashboard is in Data.
            TabView {
                HomeView().tabItem { Label("Home", systemImage: "bed.double.fill") }
                TonightView().tabItem { Label("Tonight", systemImage: "moon.stars.fill") }
                DataCenterView().tabItem { Label("Data", systemImage: "chart.xyaxis.line") }
                TodayView().tabItem { Label("Today", systemImage: "sun.horizon.fill") }
                SettingsView().tabItem { Label("Settings", systemImage: "gearshape.fill") }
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
