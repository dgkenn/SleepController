import Foundation
import WatchKit

/// Tells the box the Watch's battery level between nights (`Shared/WatchBatteryPlan.swift`): from
/// the background refresh and the app's launch. No workout session, no permission; a failed send
/// is simply tried again at the next refresh.
@MainActor
final class WatchBatteryReport {
    static let shared = WatchBatteryReport()
    private static let lastKey = "battery.lastReport"
    private var sending = false

    func reportIfDue(now: Date = Date()) async {
        guard Store.testBox == nil, !sending else { return }
        let device = WKInterfaceDevice.current()
        device.isBatteryMonitoringEnabled = true
        let last = UserDefaults.standard.object(forKey: Self.lastKey) as? Date
        guard WatchBatteryPlan.due(now: now, lastReport: last, level: device.batteryLevel,
                                   streaming: HeartStreamer.shared.running) else { return }
        sending = true
        defer { sending = false }
        do {
            try await APIClient.shared.sendWatchBatch(
                [], batteryPct: WatchBatteryPlan.percent(device.batteryLevel))
            UserDefaults.standard.set(now, forKey: Self.lastKey)
        } catch {
            // the next refresh tries again
        }
    }
}
