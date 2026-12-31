import AppIntents
import Foundation

/// Intents behind the Control Center / Lock Screen controls (ios/Widgets/Controls.swift).
/// Compiled into the app AND the widget extension, so the system can run them in either.
/// "Going to sleep" needs the app (microphone, Watch launch), so it opens it and leaves a
/// request the app acts on as it comes to the front; the others talk to the box directly.

struct BedtimeControlIntent: AppIntent {
    static var title: LocalizedStringResource = "Going to sleep"
    static var description = IntentDescription("Starts the night: bed, Watch and nightstand.")
    static var openAppWhenRun: Bool = true

    func perform() async throws -> some IntentResult {
        Store.shared.defaults.set(Date().timeIntervalSince1970, forKey: BedtimeRequest.key)
        return .result()
    }
}

enum BedtimeRequest {
    static let key = "bedtime.requestedAt"

    /// True once if a control asked for bedtime in the last 2 minutes.
    static func take() -> Bool {
        let d = Store.shared.defaults
        let at = d.double(forKey: key)
        d.removeObject(forKey: key)
        return at > 0 && Date().timeIntervalSince1970 - at < 120
    }
}

struct SnoozeControlIntent: AppIntent {
    static var title: LocalizedStringResource = "Snooze"
    static var description = IntentDescription("Snoozes the bed's alarm.")

    func perform() async throws -> some IntentResult {
        try await APIClient.shared.snooze(minutes: nil)
        return .result()
    }
}

/// The phone's own backup alarm lives in the app, which sets this at launch.
enum AlarmOffHook {
    static var cancelPhoneAlarm: (() -> Void)?
}

/// Siri, Shortcuts and the control. A LiveActivityIntent runs in the app's own process, so
/// the phone's alarm can be cancelled too.
struct AlarmOffControlIntent: LiveActivityIntent {
    static var title: LocalizedStringResource = "Turn off the alarm"
    static var description = IntentDescription("Turns off tonight's alarm and stops the bed if it is ringing.")

    @MainActor
    func perform() async throws -> some IntentResult & ProvidesDialog {
        AlarmOffHook.cancelPhoneAlarm?()
        let outcome = await AlarmRetry.turnOffFromOutside()
        let said: String = AlarmRetry.spoken(outcome)
        return .result(dialog: "\(said)")
    }
}

struct LightsOffIntent: AppIntent {
    static var title: LocalizedStringResource = "Lights off"
    static var description = IntentDescription("Turns the wake lights and the light-therapy lamp off for this wake-up.")

    func perform() async throws -> some IntentResult {
        try await APIClient.shared.lightsOff()
        return .result()
    }
}

struct WakeUpControlIntent: AppIntent {
    static var title: LocalizedStringResource = "I'm awake"
    static var description = IntentDescription("Ends the night: alarm off, bed back to day mode.")

    func perform() async throws -> some IntentResult {
        try await APIClient.shared.wakeUp()
        return .result()
    }
}

struct DialStepIntent: AppIntent {
    static var title: LocalizedStringResource = "Bed warmer or cooler"
    static var description = IntentDescription("Moves the bed one dial step, like the Pod's buttons.")

    @Parameter(title: "Steps", default: 1)
    var steps: Int

    init() {}

    init(steps: Int) {
        self.steps = steps
    }

    func perform() async throws -> some IntentResult {
        let s = try await APIClient.shared.status()
        let level = s.headingLevel ?? s.deviceLevel ?? 0
        try await APIClient.shared.dialStep(steps, fromLevel: level)
        return .result()
    }
}
