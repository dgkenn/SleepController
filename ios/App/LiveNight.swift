import ActivityKit
import Foundation

/// Starts, updates and ends the night's Live Activity (lock screen, Dynamic Island, StandBy).
/// The app can only START one while it is in front, so it does that on the first status that
/// shows a session; from then on the box keeps it current with pushes to the activity's own
/// token (TestFlight build; a sideloaded build updates it whenever the app is open), and ends
/// it in the morning. docs/ios/LIVE_ACTIVITY.md.
@MainActor
enum LiveNight {
    private static var observing = Set<String>()

    /// Away: any card ends at once (watchOS mirrors it to the wrist). Started only when
    /// `AutoOpen` allows it.
    static func sync(with s: BedStatus, presence: Place) {
        if presence == .away {
            endNow()
            return
        }
        guard ActivityAuthorizationInfo().areActivitiesEnabled else { return }
        let state = NightActivityAttributes.ContentState(status: s)
        let current = Activity<NightActivityAttributes>.activities
        if s.isSessionRunning {
            let content = ActivityContent(state: state, staleDate: Date().addingTimeInterval(1800))
            if let a = current.first {
                Task { await a.update(content) }
                observe(a)
            } else if AutoOpen.allowed(sessionRunning: true, presence: presence, now: Date()) {
                start(content)
            }
        } else {
            for a in current {
                Task {
                    await a.end(ActivityContent(state: state, staleDate: nil),
                                dismissalPolicy: .after(Date().addingTimeInterval(15 * 60)))
                }
            }
        }
    }

    static func endNow() {
        for a in Activity<NightActivityAttributes>.activities {
            Task { await a.end(nil, dismissalPolicy: .immediate) }
        }
    }

    private static func start(_ content: ActivityContent<NightActivityAttributes.ContentState>) {
        let attrs = NightActivityAttributes(startedAt: Date())
        // With a push token the box can update it all night; without the push entitlement
        // (sideloaded) that request fails, so fall back to a local-only activity.
        if let a = try? Activity.request(attributes: attrs, content: content, pushType: .token) {
            observe(a)
        } else {
            _ = try? Activity.request(attributes: attrs, content: content, pushType: nil)
        }
    }

    private static func observe(_ a: Activity<NightActivityAttributes>) {
        guard !observing.contains(a.id) else { return }
        observing.insert(a.id)
        Task {
            for await data in a.pushTokenUpdates {
                let hex = data.map { String(format: "%02x", $0) }.joined()
                try? await APIClient.shared.registerLiveActivity(token: hex,
                                                                 env: RemotePush.environment)
            }
        }
    }
}
