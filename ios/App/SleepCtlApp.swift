import SwiftUI

@main
struct SleepCtlApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @State private var model = AppModel()
    @Environment(\.scenePhase) private var phase

    var body: some Scene {
        WindowGroup {
            RootView()
                .environment(model)
                .preferredColorScheme(.dark)
        }
        .onChange(of: phase) { _, now in
            switch now {
            case .active:
                model.startPolling()
                Task { await HealthSync.shared.sync() }
            case .background:
                model.stopPolling()
                BackgroundRefresh.schedule()
            default:
                break
            }
        }
    }
}

final class AppDelegate: NSObject, UIApplicationDelegate {
    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions launchOptions:
                         [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        AlarmNotifications.shared.configure()
        BackgroundRefresh.register()
        WatchBridge.shared.activate()
        if HealthSync.shared.available {
            HealthSync.shared.enableBackgroundDelivery()
        }
        return true
    }
}
