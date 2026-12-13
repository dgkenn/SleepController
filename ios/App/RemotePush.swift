import UIKit

/// Alerts from the box as real Apple push ("No heart-rate source tonight", "Pod schedule tried
/// to cool you — blocked", "Remote access is down", "Last night's report is ready", night
/// failures). The box signs and sends them (dashboard/api/app/apns.py); the phone only hands
/// over its device token. docs/ios/PUSH.md.
///
/// Needs the push entitlement, which only the TestFlight build carries (ios/scripts/testflight.sh
/// adds it at signing). A sideloaded build simply fails to register; its local alarm
/// notifications keep working.
enum RemotePush {
    private static let tokenKey = "apns.token"
    private static let sentKey = "apns.sentDay"

    static var environment: String {
        #if DEBUG
        return "development"
        #else
        return "production"
        #endif
    }

    @MainActor static func register() {
        UIApplication.shared.registerForRemoteNotifications()
    }

    static func didRegister(_ token: Data) {
        let hex = token.map { String(format: "%02x", $0) }.joined()
        let defaults = UserDefaults.standard
        if defaults.string(forKey: tokenKey) != hex {
            defaults.set(hex, forKey: tokenKey)
            defaults.removeObject(forKey: sentKey)
        }
        Task { await upload() }
    }

    /// Send the token to the box: on a new token, then at most once a day (the box may have
    /// pruned it, or the app may have been signed in to another box).
    static func upload() async {
        let defaults = UserDefaults.standard
        guard let hex = defaults.string(forKey: tokenKey) else { return }
        let today = ISO8601DateFormatter.string(from: Date(), timeZone: .current,
                                                formatOptions: [.withFullDate])
        guard defaults.string(forKey: sentKey) != today else { return }
        do {
            try await APIClient.shared.registerPush(token: hex, env: environment)
            defaults.set(today, forKey: sentKey)
        } catch {
            // not signed in yet, or the box is unreachable: retried next time the app opens
        }
    }
}
