import Foundation
import UserNotifications

/// The wake on the phone, with real buttons: "Snooze" and "I'm awake".
///
/// A free developer account gets no push notifications from a server, so the phone schedules
/// its OWN alarm notification at the armed wake time (and again at the end of each snooze).
/// The bed's smart wake may ring earlier; this is the phone's backstop and the place the
/// buttons live. A button press goes straight to the box (`/tonight/snooze`, `/tonight/wake-up`)
/// without opening the app.
final class AlarmNotifications: NSObject, UNUserNotificationCenterDelegate, @unchecked Sendable {
    static let shared = AlarmNotifications()

    static let category = "SLEEPCTL_WAKE"
    static let snoozeAction = "SLEEPCTL_SNOOZE"
    static let awakeAction = "SLEEPCTL_AWAKE"
    static let offAction = "SLEEPCTL_ALARM_OFF"
    private let wakeID = "sleepctl.wake"
    private let snoozeID = "sleepctl.snooze"
    private let offFailedID = "sleepctl.alarmoff.failed"

    private var center: UNUserNotificationCenter { .current() }

    func configure() {
        center.delegate = self
        let snooze = UNNotificationAction(identifier: Self.snoozeAction, title: "Snooze",
                                          options: [])
        let awake = UNNotificationAction(identifier: Self.awakeAction, title: "I'm awake",
                                         options: [])
        let off = UNNotificationAction(identifier: Self.offAction, title: "Alarm off (keep sleeping)",
                                       options: [])
        let cat = UNNotificationCategory(identifier: Self.category, actions: [snooze, off, awake],
                                         intentIdentifiers: [], options: [])
        // + the check-ins: each question's answers are its buttons (CheckinNotifications.swift)
        var all = CheckinNotifications.categories()
        all.insert(cat)
        all.insert(HeadingHomeOffer.categoryForButtons())
        center.setNotificationCategories(all)
    }

    #if DEBUG
    /// UI tests only (a simulated box): a real "How did you sleep?" in a few seconds, so its tap
    /// and its buttons can be pressed.
    func testNotification() async {
        guard Store.testBox != nil,
              let s = ProcessInfo.processInfo.environment["SLEEPCTL_UITEST_NOTIFY"],
              let wait = Double(s), await requestPermission() else { return }
        let c = content(CheckinQuestion.rested.title, CheckinQuestion.rested.body)
        c.categoryIdentifier = CheckinQuestion.rested.category
        let t = UNTimeIntervalNotificationTrigger(timeInterval: max(1, wait), repeats: false)
        try? await center.add(UNNotificationRequest(identifier: "sleepctl.uitest", content: c,
                                                    trigger: t))
    }
    #endif

    func requestPermission() async -> Bool {
        (try? await center.requestAuthorization(options: [.alert, .sound, .badge])) ?? false
    }

    private func content(_ title: String, _ body: String) -> UNMutableNotificationContent {
        let c = UNMutableNotificationContent()
        c.title = title
        c.body = body
        c.sound = .default
        c.categoryIdentifier = Self.category
        c.interruptionLevel = .timeSensitive
        return c
    }

    /// Keep the phone's alarm in step with the box: armed wake -> one notification at that time;
    /// snoozed -> one at the snooze's end; nothing armed -> none.
    func sync(with status: BedStatus) {
        CheckinNotifications.shared.statusChanged(status)   // the morning / evening check-ins
        // Settings > Notifications > "Alarm on this phone" off: the bed still wakes you
        guard LocalNudges.isOn(LocalNotify.alarm) else {
            cancelAll()
            return
        }
        // turned off and the bed says so: no backup ring, even if a time is still listed
        if AlarmLine.state(status) == .offTonight, status.wakeAlert?.snoozedUntil == nil {
            cancelAll()
            return
        }
        #if canImport(AlarmKit)
        if #available(iOS 26.0, *), syncAlarmKit(status) { return }
        #endif
        if let until = status.wakeAlert?.snoozedUntil, let d = Self.parse(until), d > Date() {
            schedule(id: snoozeID, at: d, title: "Snooze is over",
                     body: "Time to get up. Snooze again or tell the bed you're awake.")
            return
        }
        center.removePendingNotificationRequests(withIdentifiers: [snoozeID])
        guard let w = status.wake, (w.vibrationPower ?? 50) > 0, let when = status.wakeDate(),
              when > Date() else {
            center.removePendingNotificationRequests(withIdentifiers: [wakeID])
            return
        }
        schedule(id: wakeID, at: when, title: "Time to get up",
                 body: "Snooze for a few more minutes, or tell the bed you're awake.")
    }

    func snoozed(minutes: Int) {
        #if canImport(AlarmKit)
        if #available(iOS 26.0, *), WakeAlarm.authorized {
            Task { await WakeAlarm.schedule(at: Date().addingTimeInterval(Double(minutes) * 60),
                                            title: "Snooze is over") }
            return
        }
        #endif
        center.removeDeliveredNotifications(withIdentifiers: [wakeID, snoozeID])
        schedule(id: snoozeID, at: Date().addingTimeInterval(Double(minutes) * 60),
                 title: "Snooze is over",
                 body: "Time to get up. Snooze again or tell the bed you're awake.")
    }

    func cancelAll() {
        #if canImport(AlarmKit)
        if #available(iOS 26.0, *) { WakeAlarm.cancel() }
        #endif
        center.removePendingNotificationRequests(withIdentifiers: [wakeID, snoozeID])
        center.removeDeliveredNotifications(withIdentifiers: [wakeID, snoozeID, offFailedID])
    }

    #if canImport(AlarmKit)
    /// iOS 26: a real alarm (AlarmKit) instead of the notification, once the user allows it.
    /// Returns true when AlarmKit owns the alarm (the notification versions are cleared).
    @available(iOS 26.0, *)
    private func syncAlarmKit(_ status: BedStatus) -> Bool {
        if WakeAlarm.undetermined {
            if status.wake?.wakeTime != nil {
                Task {
                    if await WakeAlarm.requestAuthorization() { self.sync(with: status) }
                }
            }
            return false
        }
        guard WakeAlarm.authorized else { return false }
        center.removePendingNotificationRequests(withIdentifiers: [wakeID, snoozeID])
        // the bed is ringing for our alarm: leave the phone's own ringing with it
        if status.wakeAlert?.ringing == true, status.wake != nil { return true }
        if let until = status.wakeAlert?.snoozedUntil, let d = Self.parse(until), d > Date() {
            Task { await WakeAlarm.schedule(at: d, title: "Snooze is over") }
            return true
        }
        guard let w = status.wake, (w.vibrationPower ?? 50) > 0, let when = status.wakeDate(),
              when > Date() else {
            WakeAlarm.cancel()
            return true
        }
        Task { await WakeAlarm.schedule(at: when, title: "Time to get up") }
        return true
    }
    #endif

    private func schedule(id: String, at date: Date, title: String, body: String) {
        let comps = Calendar.current.dateComponents([.year, .month, .day, .hour, .minute, .second],
                                                    from: date)
        let trigger = UNCalendarNotificationTrigger(dateMatching: comps, repeats: false)
        center.add(UNNotificationRequest(identifier: id, content: content(title, body),
                                         trigger: trigger))
    }

    static func parse(_ iso: String) -> Date? {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = f.date(from: iso) { return d }
        f.formatOptions = [.withInternetDateTime]
        if let d = f.date(from: iso) { return d }
        // The daemon writes naive local ISO ("2026-12-04T07:09:00.123456").
        let l = DateFormatter()
        l.locale = Locale(identifier: "en_US_POSIX")
        l.timeZone = .current
        for fmt in ["yyyy-MM-dd'T'HH:mm:ss.SSSSSS", "yyyy-MM-dd'T'HH:mm:ss"] {
            l.dateFormat = fmt
            if let d = l.date(from: iso) { return d }
        }
        return nil
    }

    // MARK: delegate
    //
    // The completion-handler forms, answered on the main thread. With the `async` forms Swift
    // answers from a background thread, and UIKit then stops the app ("Call must be made on main
    // thread", signal 6: builds 680, 690 and 800, each time a notification was answered).

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                willPresent notification: UNNotification,
                                withCompletionHandler completionHandler:
                                    @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound, .list])
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        let action = response.actionIdentifier
        Task { @MainActor in
            await self.answered(action)
            completionHandler()
        }
    }

    private func answered(_ action: String) async {
        switch action {
        case Self.snoozeAction:
            let mins = Store.shared.lastStatus?.wakeAlert?.snoozeMin ?? 9
            try? await APIClient.shared.snooze(minutes: mins)
            snoozed(minutes: mins)
        case Self.awakeAction:
            try? await APIClient.shared.wakeUp()
            cancelAll()
        case Self.offAction:
            cancelAll()
            let started = Date()
            AlarmSwitch.markOff(started)
            // tried again if the network drops it (the system gives a button about 30 s)
            do {
                _ = try await AlarmRetry.send({ try await APIClient.shared.alarmOff() },
                                              cancelled: { AlarmSwitch.turnedOn(since: started) },
                                              at: [1, 3, 6, 12])
            } catch {           // never silent: the bed may still ring (its buttons try again)
                let c = content(AlarmLine.failed, "The bed's alarm may still be on.")
                try? await center.add(UNNotificationRequest(identifier: offFailedID, content: c,
                                                            trigger: nil))
            }
        default:
            if await HeadingHomeOffer.handle(action) { return }
            // a check-in's answer (Poor / OK / Great, Too cold / Too warm, drinks, ...)
            _ = await CheckinNotifications.shared.handle(actionIdentifier: action)
        }
    }
}
