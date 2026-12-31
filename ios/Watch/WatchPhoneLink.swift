import Foundation
import WatchConnectivity

/// Watch -> phone: "the alarm was turned off (or back on) on the wrist", so the phone's own
/// backup alarm goes too. Sent live when the phone can be reached (that starts its app in the
/// background), else queued by the system until it next runs.
enum WatchPhoneLink {
    private static let pendingKey = "phone.alarm.pending"

    static func alarm(off: Bool) {
        UserDefaults.standard.set(AlarmRelay(off: off, at: Date()).payload, forKey: pendingKey)
        flush()
    }

    /// Sends what is waiting, once the session is up (also called as it activates).
    static func flush() {
        guard WCSession.isSupported(), WCSession.default.activationState == .activated,
              let m = UserDefaults.standard.dictionary(forKey: pendingKey) else { return }
        UserDefaults.standard.removeObject(forKey: pendingKey)
        if WCSession.default.isReachable {
            WCSession.default.sendMessage(m, replyHandler: nil, errorHandler: { _ in
                WCSession.default.transferUserInfo(m)
            })
        } else {
            WCSession.default.transferUserInfo(m)
        }
    }

    /// For Siri / the Action button: the app may have been started with no screen, so nothing
    /// has activated the session yet.
    static func alarmFromIntent(off: Bool) async {
        alarm(off: off)
        guard WCSession.isSupported(), WCSession.default.activationState != .activated else { return }
        if WCSession.default.delegate == nil { WCSession.default.delegate = Relay.shared }
        WCSession.default.activate()
        for _ in 0..<20 where WCSession.default.activationState != .activated {
            try? await Task.sleep(nanoseconds: 100_000_000)
        }
        flush()
    }

    /// Stands in until the app's model takes over the session.
    private final class Relay: NSObject, WCSessionDelegate, @unchecked Sendable {
        static let shared = Relay()
        func session(_ session: WCSession, activationDidCompleteWith state: WCSessionActivationState,
                     error: Error?) {
            WatchPhoneLink.flush()
        }
    }
}
