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
                Task { await MovementCoach.shared.refresh() }   // re-plan movement breaks
                Task { await RemotePush.upload() }
                Task { await UsageTracker.shared.flushIfDue(model: model) }
                // A Control Center "Going to sleep" opened the app: run the full routine.
                if BedtimeRequest.take() { Task { await model.bedtime() } }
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
        #if DEBUG
        // UI tests (a simulated box): no animations to wait out between presses
        if Store.testBox != nil { UIView.setAnimationsEnabled(false) }
        #endif
        _ = UsageTracker.shared              // notes the launch time (no sends in the first minute)
        CrashReporter.shared.start()        // last run's crash, if any, with its cause
        PerfProbe.start()                   // UI tests only (debug + a simulated box)
        AlarmNotifications.shared.configure()
        #if DEBUG
        Task { await AlarmNotifications.shared.testNotification() }
        #endif
        AlarmOffHook.cancelPhoneAlarm = { AlarmNotifications.shared.cancelAll() }
        BackgroundRefresh.register()
        WatchBridge.shared.activate()
        // ~25 Health observer queries: off the main thread, so the first screen draws at once
        // (2026-12-14, build 440: iOS killed a launch that took too long to show its screen)
        if HealthSync.shared.available {
            Task.detached(priority: .utility) { HealthSync.shared.enableBackgroundDelivery() }
        }
        // the Data tab's last replies from disk, so it shows something the moment it opens
        Task { await DataCenterStore.shared.restore() }
        MovementCoach.shared.start()        // new steps re-plan the movement breaks
        RemotePush.register()
        HomePresence.shared.activate()     // region events relaunch the app: catch them
        return true
    }

    func application(_ application: UIApplication,
                     didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        RemotePush.didRegister(deviceToken)
    }

    func application(_ application: UIApplication,
                     didFailToRegisterForRemoteNotificationsWithError error: Error) {
        // Expected on a sideloaded build (no push entitlement). Local alarms still work.
    }
}
