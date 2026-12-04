import Foundation
import WatchConnectivity

/// Phone -> Watch: the box's addresses and the sign-in token (so the Watch talks to the box
/// itself, on Wi-Fi or through the phone), plus the latest status for an instant first screen.
final class WatchBridge: NSObject, WCSessionDelegate, @unchecked Sendable {
    static let shared = WatchBridge()

    func activate() {
        guard WCSession.isSupported() else { return }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    private func context(status: BedStatus? = nil) -> [String: Any] {
        let s = Store.shared
        var ctx: [String: Any] = ["localURL": s.localURL, "remoteURL": s.remoteURL,
                                  "token": s.token ?? "", "sent": Date().timeIntervalSince1970]
        if let st = status ?? s.lastStatus, let d = try? JSON.encoder.encode(st) {
            ctx["status"] = d
        }
        return ctx
    }

    func pushConfig() {
        guard WCSession.isSupported(), WCSession.default.activationState == .activated,
              WCSession.default.isPaired, WCSession.default.isWatchAppInstalled else { return }
        try? WCSession.default.updateApplicationContext(context())
    }

    private var lastPush: Date = .distantPast

    /// At most every 30 s (the context is replaced, not queued, so this never piles up).
    func push(status: BedStatus) {
        guard Date().timeIntervalSince(lastPush) > 30 else { return }
        lastPush = Date()
        guard WCSession.isSupported(), WCSession.default.activationState == .activated,
              WCSession.default.isPaired, WCSession.default.isWatchAppInstalled else { return }
        try? WCSession.default.updateApplicationContext(context(status: status))
    }

    // MARK: WCSessionDelegate

    func session(_ session: WCSession, activationDidCompleteWith state: WCSessionActivationState,
                 error: Error?) {
        if state == .activated { pushConfig() }
    }

    func sessionDidBecomeInactive(_ session: WCSession) {}

    func sessionDidDeactivate(_ session: WCSession) { session.activate() }

    /// The Watch asks for the config when it has none.
    func session(_ session: WCSession, didReceiveMessage message: [String: Any],
                 replyHandler: @escaping ([String: Any]) -> Void) {
        replyHandler(context())
    }
}
