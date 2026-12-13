import AppIntents

/// "Going to sleep" / "I'm awake" from the Watch itself: Siri on the Watch, a Smart Stack
/// suggestion, or the Apple Watch Ultra's Action button (Settings > Action Button > Shortcut >
/// "Going to sleep"). Same as the Watch app's buttons: heart rate + movement stream on, and the
/// fall-asleep program on the bed if no session is running yet. docs/ios/BEDTIME.md.
struct WatchGoingToSleepIntent: AppIntent {
    static var title: LocalizedStringResource = "Going to sleep"
    static var description = IntentDescription(
        "Sends your heart rate and movement to the bed all night and starts the fall-asleep program.")
    // A workout session (the overnight stream) has to start with the app in front.
    static var openAppWhenRun: Bool = true

    @MainActor
    func perform() async throws -> some IntentResult {
        await HeartStreamer.shared.start()
        let running = (try? await APIClient.shared.status())?.isSessionRunning ?? false
        if !running { try await APIClient.shared.induce() }
        return .result()
    }
}

struct WatchImAwakeIntent: AppIntent {
    static var title: LocalizedStringResource = "I'm awake"
    static var description = IntentDescription("Ends the night: alarm off, bed back to day mode.")

    @MainActor
    func perform() async throws -> some IntentResult {
        try await APIClient.shared.wakeUp()
        // keeps measuring while you get up: the automatic stand test
        HeartStreamer.shared.stopAfterGettingUp()
        return .result()
    }
}

struct SleepCtlWatchShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(intent: WatchGoingToSleepIntent(),
                    phrases: ["Going to sleep with \(.applicationName)", "\(.applicationName) bedtime"],
                    shortTitle: "Going to sleep", systemImageName: "bed.double.fill")
        AppShortcut(intent: WatchImAwakeIntent(),
                    phrases: ["I'm awake in \(.applicationName)", "\(.applicationName) good morning"],
                    shortTitle: "I'm awake", systemImageName: "sun.max.fill")
    }
}
