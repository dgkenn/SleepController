import Foundation
import Observation
import WatchConnectivity
import WidgetKit

/// The Watch's state. The phone sends the box's addresses and the sign-in token over
/// WatchConnectivity; from then on the Watch talks to the box itself (on Wi-Fi, or through the
/// phone), so it keeps working with the phone in another room.
@MainActor
@Observable
final class WatchModel: NSObject, WCSessionDelegate {
    var status: BedStatus? = Store.shared.lastStatus
    var error: String?
    var busy = false
    /// Set up once the phone has sent its settings (the box needs no login by default).
    var configured: Bool {
        !(Store.shared.token ?? "").isEmpty || UserDefaults.standard.bool(forKey: "gotPhoneConfig")
    }
    /// The day at a glance (GET /watch/today), cached so it still shows away or offline.
    var today: WatchToday? = WatchModel.cachedToday()
    var place: Place = .unknown
    private var todayAt: Date?

    private let api = APIClient.shared
    private var poll: Task<Void, Never>?

    func activate() {
        guard WCSession.isSupported() else { return }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    func start() {
        poll?.cancel()
        poll = Task { [weak self] in
            while !Task.isCancelled {
                await self?.refresh()
                try? await Task.sleep(nanoseconds: 10_000_000_000)
            }
        }
    }

    func stop() { poll?.cancel(); poll = nil }

    func refresh() async {
        guard configured else { askPhoneForConfig(); return }
        if todayAt == nil || Date().timeIntervalSince(todayAt!) > 600 {
            todayAt = Date()
            place = await api.probePlace()
            if let t = try? await api.watchToday() {
                today = t
                if let d = try? JSON.encoder.encode(t) {
                    Store.shared.defaults.set(d, forKey: "watch.today")   // the widget reads it
                }
                WidgetCenter.shared.reloadAllTimelines()
            }
        }
        do {
            status = try await api.status()
            error = nil
        } catch {
            // away with no remote access is normal: say so once, quietly
            self.error = place == .away ? nil : error.localizedDescription
        }
    }

    /// Re-read the day on the next refresh (after logging something).
    func invalidateToday() { todayAt = nil }

    private static func cachedToday() -> WatchToday? {
        guard let d = Store.shared.defaults.data(forKey: "watch.today") else { return nil }
        return try? JSON.decoder.decode(WatchToday.self, from: d)
    }

    func act(_ action: @escaping () async throws -> Void) async {
        busy = true
        defer { busy = false }
        do {
            try await action()
            error = nil
            try? await Task.sleep(nanoseconds: 1_200_000_000)
            await refresh()
        } catch {
            self.error = error.localizedDescription
        }
    }

    func dialStep(_ steps: Int) async {
        let level = status?.headingLevel ?? -40
        await act { try await self.api.dialStep(steps, fromLevel: level) }
    }

    func snooze() async {
        await act { try await self.api.snooze(minutes: self.status?.wakeAlert?.snoozeMin) }
    }

    func wakeUp() async { await act { try await self.api.wakeUp() } }
    func alarmOff() async { await act { try await self.api.alarmOff() } }
    func induce() async { await act { try await self.api.induce() } }

    // MARK: config from the phone

    private func apply(_ ctx: [String: Any]) {
        let s = Store.shared
        if let l = ctx["localURL"] as? String, !l.isEmpty {
            s.localURL = l
            UserDefaults.standard.set(true, forKey: "gotPhoneConfig")
        }
        if let r = ctx["remoteURL"] as? String { s.remoteURL = r }
        if let t = ctx["token"] as? String { s.token = t.isEmpty ? nil : t }
        if let d = ctx["status"] as? Data, let st = try? JSON.decoder.decode(BedStatus.self, from: d) {
            status = st
            s.lastStatus = st
        }
    }

    private func askPhoneForConfig() {
        guard WCSession.default.activationState == .activated, WCSession.default.isReachable
        else { return }
        WCSession.default.sendMessage(["want": "config"], replyHandler: { [weak self] ctx in
            Task { @MainActor in self?.apply(ctx) }
        }, errorHandler: nil)
    }

    nonisolated func session(_ session: WCSession,
                             activationDidCompleteWith state: WCSessionActivationState,
                             error: Error?) {
        let ctx = session.receivedApplicationContext
        Task { @MainActor in
            if !ctx.isEmpty { self.apply(ctx) }
            if !self.configured { self.askPhoneForConfig() }
        }
    }

    nonisolated func session(_ session: WCSession,
                             didReceiveApplicationContext ctx: [String: Any]) {
        Task { @MainActor in self.apply(ctx) }
    }
}
