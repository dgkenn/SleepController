import Foundation

#if canImport(AlarmKit)
import AlarmKit
import AppIntents
import SwiftUI

/// A real alarm (iOS 26 AlarmKit): rings through Silent and Focus with full-screen
/// "I'm awake" / "Snooze" buttons, like the Clock app. Used instead of the time-sensitive
/// notification when the user allowed alarms; the buttons go straight to the box, so the
/// bed's vibration, the lights and the phone stay one alarm. AlarmNotifications decides.
@available(iOS 26.0, *)
struct SleepAlarmMetadata: AlarmMetadata {}

@available(iOS 26.0, *)
enum WakeAlarm {
    private static let idKey = "alarmkit.id"
    private static let atKey = "alarmkit.at"

    static var authorized: Bool { AlarmManager.shared.authorizationState == .authorized }
    static var undetermined: Bool { AlarmManager.shared.authorizationState == .notDetermined }

    static func requestAuthorization() async -> Bool {
        (try? await AlarmManager.shared.requestAuthorization()) == .authorized
    }

    /// One alarm at `date` (replacing any we set). Same time as already set: nothing to do.
    static func schedule(at date: Date, title: LocalizedStringResource) async {
        let d = UserDefaults.standard
        if let prev = d.object(forKey: atKey) as? Double, abs(prev - date.timeIntervalSince1970) < 30,
           d.string(forKey: idKey) != nil {
            return
        }
        cancel()
        let stop = AlarmButton(text: "I'm awake", textColor: .white, systemImageName: "sun.max.fill")
        let snooze = AlarmButton(text: "Snooze", textColor: .white, systemImageName: "zzz")
        let alert = AlarmPresentation.Alert(title: title, stopButton: stop,
                                            secondaryButton: snooze,
                                            secondaryButtonBehavior: .custom)
        let attrs = AlarmAttributes<SleepAlarmMetadata>(presentation: AlarmPresentation(alert: alert),
                                                        metadata: SleepAlarmMetadata(),
                                                        tintColor: .indigo)
        let config = AlarmManager.AlarmConfiguration<SleepAlarmMetadata>(
            schedule: .fixed(date), attributes: attrs,
            stopIntent: AlarmAwakeIntent(), secondaryIntent: AlarmSnoozeIntent())
        let id = UUID()
        do {
            _ = try await AlarmManager.shared.schedule(id: id, configuration: config)
            d.set(id.uuidString, forKey: idKey)
            d.set(date.timeIntervalSince1970, forKey: atKey)
        } catch {
            d.removeObject(forKey: idKey)
        }
    }

    static func cancel() {
        let d = UserDefaults.standard
        if let s = d.string(forKey: idKey), let id = UUID(uuidString: s) {
            try? AlarmManager.shared.cancel(id: id)
        }
        d.removeObject(forKey: idKey)
        d.removeObject(forKey: atKey)
    }
}

@available(iOS 26.0, *)
struct AlarmAwakeIntent: LiveActivityIntent {
    static var title: LocalizedStringResource = "I'm awake"

    func perform() async throws -> some IntentResult {
        try? await APIClient.shared.wakeUp()
        WakeAlarm.cancel()
        return .result()
    }
}

@available(iOS 26.0, *)
struct AlarmSnoozeIntent: LiveActivityIntent {
    static var title: LocalizedStringResource = "Snooze"

    func perform() async throws -> some IntentResult {
        let mins = Store.shared.lastStatus?.wakeAlert?.snoozeMin ?? 9
        try? await APIClient.shared.snooze(minutes: mins)
        await WakeAlarm.schedule(at: Date().addingTimeInterval(Double(mins) * 60),
                                 title: "Snooze is over")
        return .result()
    }
}
#endif

/// Whether the AlarmKit path is in use on this phone (iOS 26 SDK, iOS 26, allowed).
enum AlarmKitGate {
    static var active: Bool {
        #if canImport(AlarmKit)
        if #available(iOS 26.0, *) { return WakeAlarm.authorized }
        #endif
        return false
    }
}
