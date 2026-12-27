import Foundation
import WatchKit

/// The silent wrist alarm: when the bed's alarm goes off, the Watch taps you too -- gently for
/// the first minute, then firmly -- until you snooze, turn it off or get up. Wakes you without
/// waking anyone next to you.
///
/// Fed by the overnight stream (HeartStreamer posts to /watch/ingest every ~30 s and the box
/// answers with the alarm's state) and by the app's own status polling when it is open. The
/// overnight workout session is what lets the Watch play haptics with its screen off; without
/// the stream ("Going to sleep" on the Watch) there is no wrist alarm. Stops by itself after 15
/// minutes, and stays quiet for a snooze's length after any Snooze (app, Siri, Action button).
@MainActor
final class WristAlarm {
    static let shared = WristAlarm()

    private var task: Task<Void, Never>?
    private var startedAt: Date?
    private let maxS = 15.0 * 60
    private let silencedKey = "wrist.silenced.until"

    private var silencedUntil: Date? {
        get { UserDefaults.standard.object(forKey: silencedKey) as? Date }
        set { UserDefaults.standard.set(newValue, forKey: silencedKey) }
    }

    var buzzing: Bool { task != nil }

    /// The box's ``wake_alert`` (``{"ringing": bool, "snoozed_until": str?}``) or nil.
    func update(ringing: Bool, snoozed: Bool) {
        if ringing && !snoozed {
            start()
        } else {
            stop()
        }
    }

    func update(alarm: [String: Any]?) {
        let ringing = (alarm?["ringing"] as? Bool) ?? false
        let snoozed = alarm?["snoozed_until"].map { !($0 is NSNull) } ?? false
        update(ringing: ringing, snoozed: snoozed)
    }

    /// Quiet now and for ``minutes`` (a snooze), or for the rest of the morning (up / alarm off).
    func silence(minutes: Double) {
        stop()
        silencedUntil = Date().addingTimeInterval(minutes * 60)
    }

    /// The alarm was turned back on: the wrist may tap again.
    func unsilence() {
        silencedUntil = nil
    }

    func stop() {
        task?.cancel()
        task = nil
        startedAt = nil
    }

    private func start() {
        guard task == nil else { return }
        if let s = silencedUntil, s > Date() { return }
        let began = Date()
        startedAt = began
        task = Task { @MainActor [weak self] in
            let device = WKInterfaceDevice.current()
            while !Task.isCancelled {
                let age = Date().timeIntervalSince(began)
                guard let self, age < self.maxS else { break }
                if age < 60 {
                    device.play(.directionUp)              // gentle first minute
                    try? await Task.sleep(nanoseconds: 6_000_000_000)
                } else {
                    device.play(.notification)             // then firm, in pairs
                    try? await Task.sleep(nanoseconds: 700_000_000)
                    device.play(.notification)
                    try? await Task.sleep(nanoseconds: 4_000_000_000)
                }
            }
            self?.task = nil
        }
    }
}
