import BackgroundTasks
import Foundation
import WidgetKit

/// While the app is closed: refresh the bed's status every ~15-30 min (iOS decides exactly
/// when), keep the alarm notification in step with the box, send new Health samples and
/// redraw the widget.
enum BackgroundRefresh {
    static let id = "com.dgkenn.sleepctl.refresh"

    static func register() {
        BGTaskScheduler.shared.register(forTaskWithIdentifier: id, using: nil) { task in
            guard let task = task as? BGAppRefreshTask else { return }
            schedule()
            let work = Task {
                if let s = try? await APIClient.shared.status() {
                    AlarmNotifications.shared.sync(with: s)
                    let place: Place = await APIClient.shared.probePlace()
                    let presence: Place = AutoOpen.presence(geofence: Store.shared.atHome,
                                                            place: place, boxAway: s.away)
                    // one missed probe in the background is not enough to end the night's card
                    let gone: Bool = Store.shared.atHome == false || s.away == true
                    await MainActor.run {
                        AppModel.kickWatchIfNeeded(s, presence: presence)
                        if gone { LiveNight.endNow() }
                    }
                }
                await HealthSync.shared.sync()
                await MovementCoach.shared.refresh()  // hourly steps up, breaks re-planned
                await RoomSensors.shared.sync()       // the bedroom from HomeKit
                await WorkRoomAir.shared.sync()       // the work room (if one is picked)
                WidgetCenter.shared.reloadAllTimelines()
                task.setTaskCompleted(success: true)
            }
            task.expirationHandler = { work.cancel() }
        }
    }

    static func schedule() {
        let req = BGAppRefreshTaskRequest(identifier: id)
        req.earliestBeginDate = Date(timeIntervalSinceNow: 15 * 60)
        try? BGTaskScheduler.shared.submit(req)
    }
}
