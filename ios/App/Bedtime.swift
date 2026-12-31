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
        // The bed first: the nightstand's start waits on the microphone permission sheet and a
        // round trip to the box, and "Going to sleep" waited on both before the bed's program
        // began (2026-12-15 UI lanes: no POST /tonight/induce while the sheet was up).
        startWatch()
        if Store.testBox == nil {               // under the UI tests the sheet covers the app
            Task { await NightstandMonitor.shared.start() }
        }
        if !sessionRunning { try await APIClient.shared.induce() }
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
        HKHealthStore().startWatchApp(with: cfg) { success, error in
            guard !success else { return }
            let why: String = error?.localizedDescription ?? "no reason given"
            Task { await Bedtime.reportLaunchFailure(why) }
        }
    }

    /// The box hears why the Watch app didn't open, once an hour at most.
    nonisolated static func reportLaunchFailure(_ why: String) async {
        guard Store.testBox == nil else { return }
        let key = "watch.launch.note.at"
        let last: Date = Store.shared.defaults.object(forKey: key) as? Date ?? .distantPast
        guard Date().timeIntervalSince(last) >= 3600 else { return }
        Store.shared.defaults.set(Date(), forKey: key)
        let note: String = "phone could not open the Watch app: \(why)"
        do {
            try await APIClient.shared.sendWatchBatch([], batteryPct: nil, note: note)
        } catch {
            Store.shared.defaults.removeObject(forKey: key)    // not heard: said at the next failure
        }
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
        AppShortcut(intent: AlarmOffControlIntent(),
                    phrases: ["Turn off the \(.applicationName) alarm", "\(.applicationName) alarm off"],
                    shortTitle: "Turn off the alarm", systemImageName: "bell.slash.fill")
        AppShortcut(intent: ImAwakeIntent(),
                    phrases: ["I'm awake in \(.applicationName)", "\(.applicationName) good morning"],
                    shortTitle: "I'm awake", systemImageName: "sun.max.fill")
    }
}
