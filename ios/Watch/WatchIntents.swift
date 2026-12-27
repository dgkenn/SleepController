import AppIntents
import WatchKit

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
        // the bed first: the heart stream can wait on a Health prompt
        let running = (try? await APIClient.shared.status())?.isSessionRunning ?? false
        if !running { try await APIClient.shared.induce() }
        await HeartStreamer.shared.start()
        return .result()
    }
}

struct WatchImAwakeIntent: AppIntent {
    static var title: LocalizedStringResource = "I'm awake"
    static var description = IntentDescription("Ends the night: alarm off, bed back to day mode.")

    @MainActor
    func perform() async throws -> some IntentResult {
        try await APIClient.shared.wakeUp()
        WristAlarm.shared.silence(minutes: 120)
        UserDefaults.standard.set(Date(), forKey: "woke.at")
        // keeps measuring while you get up: the automatic stand test
        HeartStreamer.shared.stopAfterGettingUp()
        return .result()
    }
}

struct WatchAlarmOffIntent: AppIntent {
    static var title: LocalizedStringResource = "Turn off the alarm"
    static var description = IntentDescription("Turns off tonight's alarm and stops the bed if it is ringing.")

    @MainActor
    func perform() async throws -> some IntentResult & ProvidesDialog {
        if Store.shared.lastStatus?.wakeAlert?.ringing == true {
            WristAlarm.shared.silence(minutes: 120)
        }
        await WatchPhoneLink.alarmFromIntent(off: true)
        let outcome = await AlarmRetry.turnOffFromOutside()
        if outcome == .notDelivered { WKInterfaceDevice.current().play(.failure) }
        let said: String = AlarmRetry.spoken(outcome)
        return .result(dialog: "\(said)")
    }
}

/// One button for every moment in bed -- for the Ultra's Action button (Settings > Action
/// Button > Shortcut > "Bed button") or Siri. During the alarm (ringing, snoozed, or its lights
/// rising): snooze. In the night: open the night controls (never ends the night). Just up with
/// the morning light on: lights off. Evening with no night running: going to sleep. Otherwise
/// the app. The decision is BedButton.action (Shared/SleepMath.swift, tested).
struct BedButtonIntent: AppIntent {
    static var title: LocalizedStringResource = "Bed button"
    static var description = IntentDescription(
        "Snooze during the alarm, the night controls at night, lights off after you get up, going to sleep in the evening.")
    // the overnight stream (going to sleep) can only start with the app in front, and the
    // night controls are the app: it always opens
    static var openAppWhenRun: Bool = true

    @MainActor
    func perform() async throws -> some IntentResult & ProvidesDialog {
        let st = try? await APIClient.shared.status()
        let d = UserDefaults.standard
        let act = BedButton.action(status: st, now: Date(),
                                   wokeAt: d.object(forKey: "woke.at") as? Date,
                                   lightsOffAt: d.object(forKey: "lights.off.at") as? Date)
        switch act {
        case .snooze:
            let mins = st?.wakeAlert?.snoozeMin ?? 9
            WristAlarm.shared.silence(minutes: Double(mins))
            try await APIClient.shared.snooze(minutes: mins)
            return .result(dialog: "Snoozed \(mins) minutes")
        case .goingToSleep:
            if !(st?.isSessionRunning ?? false) { try await APIClient.shared.induce() }
            await HeartStreamer.shared.start()
            return .result(dialog: "Good night")
        case .lightsOff:
            try await APIClient.shared.lightsOff()
            d.set(Date(), forKey: "lights.off.at")
            return .result(dialog: "Lights off")
        case .openNight:
            let lv = st?.headingLevel.map { Dial.format(Dial.dial(level: $0)) } ?? "--"
            return .result(dialog: "Bed \(lv). Turn the Crown to change it.")
        case .openApp:
            return .result(dialog: "Home Base")
        }
    }
}

struct SleepCtlWatchShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(intent: BedButtonIntent(),
                    phrases: ["\(.applicationName) bed button", "Bed button in \(.applicationName)"],
                    shortTitle: "Bed button", systemImageName: "bed.double.circle.fill")
        AppShortcut(intent: WatchAlarmOffIntent(),
                    phrases: ["Turn off the \(.applicationName) alarm", "\(.applicationName) alarm off"],
                    shortTitle: "Turn off the alarm", systemImageName: "bell.slash.fill")
        AppShortcut(intent: WatchWarmerIntent(),
                    phrases: ["\(.applicationName) warmer", "Make \(.applicationName) warmer"],
                    shortTitle: "Bed hotter", systemImageName: "arrow.up")
        AppShortcut(intent: WatchCoolerIntent(),
                    phrases: ["\(.applicationName) cooler", "Make \(.applicationName) cooler"],
                    shortTitle: "Bed colder", systemImageName: "arrow.down")
        AppShortcut(intent: WatchSnoozeIntent(),
                    phrases: ["Snooze \(.applicationName)", "\(.applicationName) snooze"],
                    shortTitle: "Snooze", systemImageName: "zzz")
        AppShortcut(intent: WatchLightsOffIntent(),
                    phrases: ["\(.applicationName) lights off", "Lights off in \(.applicationName)"],
                    shortTitle: "Lights off", systemImageName: "lightbulb.slash")
        AppShortcut(intent: WatchGoingToSleepIntent(),
                    phrases: ["Going to sleep with \(.applicationName)", "\(.applicationName) bedtime"],
                    shortTitle: "Going to sleep", systemImageName: "bed.double.fill")
        AppShortcut(intent: WatchImAwakeIntent(),
                    phrases: ["I'm awake in \(.applicationName)", "\(.applicationName) good morning"],
                    shortTitle: "I'm awake", systemImageName: "sun.max.fill")
    }
}
