import Foundation
import UserNotifications

/// "Nearly home: get the bed ready?" with Warm and Cool on the notification itself
/// (Shared/HeadingHome.swift decides when). Uses the home geofence you already set; without it,
/// or with notifications off, nothing happens and nothing is asked.
enum HeadingHomeOffer {
    private static let leftKey = "headingHome.leftAt"
    private static let offeredKey = "headingHome.offeredAt"
    private static let noteID = "sleepctl.headingHome.offer"
    private static let failedID = "sleepctl.headingHome.failed"
    private static var defaults: UserDefaults { Store.shared.defaults }

    static func leftHome(now: Date = Date()) { defaults.set(now, forKey: leftKey) }

    static func categoryForButtons() -> UNNotificationCategory {
        let warm = UNNotificationAction(identifier: HeadingHome.warmAction, title: "Warm it (+3)", options: [])
        let cool = UNNotificationAction(identifier: HeadingHome.coolAction, title: "Cool it (−3)", options: [])
        return UNNotificationCategory(identifier: HeadingHome.category, actions: [warm, cool],
                                      intentIdentifiers: [], options: [])
    }

    /// Near home, or just arrived. iOS gives a region event only a few seconds.
    static func comingHome(now: Date = Date()) async {
        guard Store.testBox == nil, LocalNudges.isOn(LocalNotify.headingHome) else { return }
        let left = defaults.object(forKey: leftKey) as? Date
        let last = defaults.object(forKey: offeredKey) as? Date
        var today: WatchToday?
        if let d = defaults.data(forKey: "phone.today") {
            today = try? JSON.decoder.decode(WatchToday.self, from: d)
        }
        let bed: String? = today?.dayPlan?.bed ?? today?.tonight?.inBedBy
        // cheap first: most trips home are at the wrong hour
        guard HeadingHome.shouldOffer(now: now, leftAt: left, lastOffered: last, bed: bed,
                                      status: nil) else { return }
        let status = try? await APIClient.shared.status()
        guard HeadingHome.shouldOffer(now: now, leftAt: left, lastOffered: last, bed: bed,
                                      status: status) else { return }
        defaults.set(now, forKey: offeredKey)
        show(id: noteID, title: HeadingHome.title, body: HeadingHome.body)
    }

    /// A button was pressed. False when it isn't one of ours. Silent once the bed confirms it.
    static func handle(_ action: String) async -> Bool {
        guard let dial = HeadingHome.dial(for: action) else { return false }
        do {
            _ = try await APIClient.shared.setBedPrep(dial)
        } catch {
            show(id: failedID, title: BedPrep.failed, body: HeadingHome.body)
        }
        return true
    }

    private static func show(id: String, title: String, body: String) {
        let c = UNMutableNotificationContent()
        c.title = title
        c.body = body
        c.categoryIdentifier = HeadingHome.category
        c.sound = .default
        c.interruptionLevel = .active
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: id, content: c, trigger: nil))
    }
}
