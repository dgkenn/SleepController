import AppIntents
import Foundation
import HealthKit

/// One bedtime routine for every way in: the Home button, Siri, Shortcuts (an NFC tag on the
/// nightstand, a Focus automation) and the Watch Ultra's Action button. docs/NIGHT_SENSORS.md.
///   1. the nightstand sensors start listening (this phone must be in the foreground to start
///      the microphone, so the intents open the app);
///   2. the Watch app is launched into its overnight heart rate + movement session;
///   3. the bed's fall-asleep program starts, unless a night is already running.
@MainActor
enum Bedtime {
    static func start(sessionRunning: Bool) async throws {
        // the bed first: the nightstand can sit on the microphone prompt, and the night must not
        // wait for it (2026-12-14, found by the UI tests)
        if !sessionRunning { try await APIClient.shared.induce() }
        startWatch()
        await NightstandMonitor.shared.start()
    }

    static func wake() async throws {
        try await APIClient.shared.wakeUp()
        await NightstandMonitor.shared.stop()
    }

    /// Launches the Watch app with a workout configuration; it starts its stream on arrival
    /// (`WatchAppDelegate.handle(_:)`). Harmless without a paired Watch.
    static func startWatch() {
        guard HKHealthStore.isHealthDataAvailable() else { return }
        let cfg = HKWorkoutConfiguration()
        cfg.activityType = .mindAndBody
        cfg.locationType = .indoor
        HKHealthStore().startWatchApp(with: cfg) { _, _ in }
    }
}

struct GoingToSleepIntent: AppIntent {
    static var title: LocalizedStringResource = "Going to sleep"
    static var description = IntentDescription(
        "Starts the bed's bedtime curve, the Watch's overnight heart rate and the nightstand sensors.")
    static var openAppWhenRun: Bool = true

    @MainActor
    func perform() async throws -> some IntentResult {
        let running = (try? await APIClient.shared.status())?.isSessionRunning ?? false
        try await Bedtime.start(sessionRunning: running)
        return .result()
    }
}

struct ImAwakeIntent: AppIntent {
    static var title: LocalizedStringResource = "I'm awake"
    static var description = IntentDescription("Ends the night: alarm off, bed back to day mode.")

    @MainActor
    func perform() async throws -> some IntentResult {
        try await Bedtime.wake()
        return .result()
    }
}

struct SleepCtlShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(intent: GoingToSleepIntent(),
                    phrases: ["Going to sleep with \(.applicationName)", "\(.applicationName) bedtime"],
                    shortTitle: "Going to sleep", systemImageName: "bed.double.fill")
        AppShortcut(intent: ImAwakeIntent(),
                    phrases: ["I'm awake in \(.applicationName)", "\(.applicationName) good morning"],
                    shortTitle: "I'm awake", systemImageName: "sun.max.fill")
    }
}
