import AppIntents
import Foundation

// One-tap bed actions for the Watch, with no app screen: Siri on the wrist, the Action button,
// and (watchOS 26) Control Center / Smart Stack controls (WatchWidgets/WatchControls.swift).
// Compiled into the Watch app AND its widget extension: a control runs its intent in the
// extension. Foundation + AppIntents only here (no WatchKit: the extension has no haptics).

/// One step on the Eight Sleep dial from where the bed is heading. Held for an hour by the bed
/// (and, asleep, counted as a too-warm / too-cold awakening the learners use).
enum QuickDial {
    static func step(_ steps: Int) async throws -> String {
        let s = try await APIClient.shared.status()
        let level = s.headingLevel ?? s.targetLevel ?? -40
        try await APIClient.shared.dialStep(steps, fromLevel: level)
        let new = max(-100, min(100, level + Double(steps) * 10))
        return Dial.format(Dial.dial(level: new))
    }
}

struct WatchWarmerIntent: AppIntent {
    static var title: LocalizedStringResource = "Bed warmer"
    static var description = IntentDescription("One step warmer, held for an hour.")

    func perform() async throws -> some IntentResult & ProvidesDialog {
        let d = try await QuickDial.step(1)
        return .result(dialog: "Bed warmer: \(d)")
    }
}

struct WatchCoolerIntent: AppIntent {
    static var title: LocalizedStringResource = "Bed cooler"
    static var description = IntentDescription("One step cooler, held for an hour.")

    func perform() async throws -> some IntentResult & ProvidesDialog {
        let d = try await QuickDial.step(-1)
        return .result(dialog: "Bed cooler: \(d)")
    }
}

struct WatchSnoozeIntent: AppIntent {
    static var title: LocalizedStringResource = "Snooze the bed"
    static var description = IntentDescription("Bed, lights and phone go quiet, then wake you again.")

    func perform() async throws -> some IntentResult & ProvidesDialog {
        let s = try? await APIClient.shared.status()
        let mins = s?.wakeAlert?.snoozeMin ?? 9
        try await APIClient.shared.snooze(minutes: mins)
        UserDefaults.standard.set(Date().addingTimeInterval(Double(mins) * 60), forKey: "wrist.silenced.until")
        return .result(dialog: "Snoozed \(mins) minutes")
    }
}

struct WatchLightsOffIntent: AppIntent {
    static var title: LocalizedStringResource = "Lights off"
    static var description = IntentDescription("Wake lights and the light-therapy lamp off for this wake-up.")

    func perform() async throws -> some IntentResult & ProvidesDialog {
        try await APIClient.shared.lightsOff()
        UserDefaults.standard.set(Date(), forKey: "lights.off.at")
        return .result(dialog: "Lights off")
    }
}
