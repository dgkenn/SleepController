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

    /// Scheduling runs one call at a time (two at once left an alarm nobody kept track of).
    private static let chain = CancellableChain()

    /// One alarm at `date` (replacing any we set). Same time as already set: nothing to do.
    static func schedule(at date: Date, title: LocalizedStringResource) async {
        let task = chain.enqueue { (generation: Int) in
            await place(at: date, title: title, generation: generation)
        }
        await task.value
    }

    /// Every alarm this app has goes, ringing ones too, and so does one still being scheduled.
    static func cancel() {
        chain.cancel()
        removeAll()
    }

    private static func place(at date: Date, title: LocalizedStringResource, generation: Int) async {
        guard chain.isCurrent(generation) else { return }
        let d = UserDefaults.standard
        if let prev = d.object(forKey: atKey) as? Double, abs(prev - date.timeIntervalSince1970) < 30,
           let stored = d.string(forKey: idKey), stillThere(stored) {
            return
        }
        removeAll()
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
            guard chain.isCurrent(generation) else {   // cancelled while it was being made
                remove(id)
                return
            }
            d.set(id.uuidString, forKey: idKey)
            d.set(date.timeIntervalSince1970, forKey: atKey)
        } catch {
            d.removeObject(forKey: idKey)
        }
    }

    private static func stillThere(_ stored: String) -> Bool {
        guard let all = try? AlarmManager.shared.alarms else { return true }
        return all.contains { $0.id.uuidString == stored }
    }

    private static func remove(_ id: UUID) {
        try? AlarmManager.shared.stop(id: id)      // refused unless it is alerting
        try? AlarmManager.shared.cancel(id: id)
    }

    private static func removeAll() {
        let d = UserDefaults.standard
        let all = (try? AlarmManager.shared.alarms) ?? []
        for alarm in all {
            if alarm.state == .alerting { try? AlarmManager.shared.stop(id: alarm.id) }
            try? AlarmManager.shared.cancel(id: alarm.id)
        }
        // the stored one too, in case the list could not be read
        if let s = d.string(forKey: idKey), let id = UUID(uuidString: s),
           !all.contains(where: { $0.id == id }) {
            remove(id)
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
