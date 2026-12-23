import Foundation
import Observation
import WatchConnectivity
import WatchKit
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
            || Store.testBox != nil
    }
    /// The day at a glance (GET /watch/today), cached so it still shows away or offline.
    var today: WatchToday? = WatchModel.cachedToday()
    var place: Place = .unknown
    private var todayAt: Date?

    private let api = APIClient.shared
    private var poll: Task<Void, Never>?

    // +/- from buttons and the Digital Crown: batched, shown at once, confirmed against the box.
    var batch = TapBatcher()
    var optimisticLevel: Double?
    private var optimisticAt: Date?
    var dialNote: String?
    var lastUpdated: Date?
    private var sendTask: Task<Void, Never>?

    var shownLevel: Double? {
        guard let base = optimisticLevel ?? status?.headingLevel else { return nil }
        return batch.previewLevel(from: base)
    }

    /// One step (+1 / -1). False (with a failure tap on the wrist) past what the bed takes at once.
    @discardableResult
    func tapDial(_ step: Int) -> Bool {
        let base = optimisticLevel ?? status?.headingLevel ?? -40
        guard batch.add(step, fromLevel: base, now: Date()) else {
            let w = batch.waitS(now: Date())
            dialNote = w > 0 ? "Max for now · \(w) s" : "At the end"
            WKInterfaceDevice.current().play(.failure)
            return false
        }
        dialNote = nil
        sendTask?.cancel()
        sendTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_000_000_000)
            guard !Task.isCancelled else { return }
            // a task of its own: the next tap cancels only the wait above, never a request
            // already on its way (a cancelled request is a failed one)
            self?.flushDial()
        }
        return true
    }

    private var requestOut = false
    private var flushWaiting = false
    private var sendGen = 0
    private var sendActive = 0
    private var settleTask: Task<Void, Never>?
    private var settleStart = Date.distantPast

    private func flushDial() {
        Task { [weak self] in await self?.sendBatch() }
    }

    private func sendBatch() async {
        // One request at a time: taps that come while one is out wait for its answer.
        guard !requestOut else { flushWaiting = true; return }
        let base = optimisticLevel ?? status?.headingLevel ?? -40
        let (steps, deltaF) = batch.take(fromLevel: base, now: Date())
        guard steps != 0, abs(deltaF) > 0.01 else { return }
        optimisticLevel = max(-100, min(100, base + Double(steps) * 10))
        optimisticAt = Date()
        sendGen += 1
        let gen: Int = sendGen
        sendActive += 1
        busy = true
        var failure: Error?
        var attempt = 0
        // The same body each time: it is relative to `base`, an absolute level, so a send that
        // timed out but arrived is harmless to repeat. Newer taps start from this send's level.
        while true {
            requestOut = true
            do {
                try await api.nudge(deltaF: max(-60, min(60, deltaF)), fromLevel: base)
                requestOut = false
                failure = nil
                break
            } catch {
                requestOut = false
                failure = error
                if flushWaiting || batch.pending != 0 || gen != sendGen { break }
                guard NudgeRetry.retry(after: error, attempt: attempt) else { break }
                try? await Task.sleep(nanoseconds: UInt64(NudgeRetry.waitsS[attempt] * 1_000_000_000))
                attempt += 1
                if gen != sendGen || batch.pending != 0 { break }
            }
        }
        sendActive -= 1
        busy = sendActive > 0
        let superseded: Bool = gen != sendGen || flushWaiting || batch.pending != 0
        if flushWaiting {
            flushWaiting = false
            flushDial()
        }
        if let e = failure {
            if superseded { return }
            optimisticLevel = nil
            optimisticAt = nil
            self.error = e.localizedDescription
            WKInterfaceDevice.current().play(.failure)
            return
        }
        error = nil
        if optimisticLevel != nil { optimisticAt = Date() }
        WKInterfaceDevice.current().play(.success)
        startSettling()
    }

    /// While a change is being set, look at the bed every 3 s for up to a minute, only with
    /// the app in front.
    private func startSettling() {
        guard WKApplication.shared().applicationState == .active else { return }
        settleStart = Date()
        guard settleTask == nil else { return }
        settleTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_500_000_000)   // the daemon applies within ~1 s
            while !Task.isCancelled {
                guard let me = self else { return }
                await me.refresh()
                let foreground: Bool = WKApplication.shared().applicationState == .active
                let set: Bool = SettlePoll.beingSet(awaitingBed: me.optimisticLevel != nil,
                                                    status: me.status, now: Date())
                let again: Bool = SettlePoll.shouldContinue(
                    elapsedS: Date().timeIntervalSince(me.settleStart),
                    beingSet: set, foreground: foreground)
                if !again { break }
                try? await Task.sleep(nanoseconds: UInt64(SettlePoll.everyS * 1_000_000_000))
            }
            self?.settleTask = nil
        }
    }

    /// The box says whether it has your change (`app_hold`): then the dial stays on it while it
    /// is put on the bed. An older box says nothing: the old 12 s rule.
    private func confirmOptimistic(_ s: BedStatus) {
        guard let want = optimisticLevel, let at = optimisticAt else { return }
        let verdict: HeldTemp.Verdict = HeldTemp.verdict(status: s, wanted: want,
                                                         age: Date().timeIntervalSince(at),
                                                         sending: sendActive > 0)
        switch verdict {
        case .applied:
            optimisticLevel = nil
            optimisticAt = nil
            dialNote = nil
        case .setting, .notFollowing:
            dialNote = HeldTemp.sentLine(status: s, wanted: want)
        case .notTaken:
            optimisticLevel = nil
            optimisticAt = nil
            dialNote = "The bed didn't take it"
        case .waiting:
            break
        }
    }

    func activate() {
        guard WCSession.isSupported() else { return }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    /// The screens' clock (the day's phase, "last update 3 min ago"): see WatchTicking.
    var clock = Date()
    private var clockTask: Task<Void, Never>?

    func start() {
        poll?.cancel()
        poll = Task { [weak self] in
            while !Task.isCancelled {
                await self?.refresh()
                try? await Task.sleep(nanoseconds: 10_000_000_000)
            }
        }
        clock = Date()
        clockTask?.cancel()
        clockTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 15_000_000_000)
                self?.clock = Date()
            }
        }
    }

    func stop() {
        poll?.cancel(); poll = nil
        clockTask?.cancel(); clockTask = nil
    }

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
            let st = try await api.status()
            status = st
            lastUpdated = Date()
            error = nil
            pollFailures = 0
            confirmOptimistic(st)
            HeartStreamer.shared.startIfNightNeedsIt(st)
            WristAlarm.shared.update(ringing: st.wakeAlert?.ringing == true,
                                     snoozed: st.wakeAlert?.snoozedUntil != nil)
        } catch {
            // away with no remote access is normal: say so once, quietly; one dropped poll is
            // not news (it flashed a banner that moved the buttons)
            pollFailures += 1
            if pollFailures >= 2 || status == nil {
                self.error = place == .away ? nil : error.localizedDescription
            }
        }
    }

    /// Re-read the day on the next refresh (after logging something).
    func invalidateToday() { todayAt = nil }

    private static func cachedToday() -> WatchToday? {
        guard let d = Store.shared.defaults.data(forKey: "watch.today") else { return nil }
        return try? JSON.decoder.decode(WatchToday.self, from: d)
    }

    private var acting = 0
    private var pollFailures = 0

    func act(_ action: @escaping () async throws -> Void) async {
        acting += 1
        busy = true
        defer {
            acting -= 1
            busy = acting > 0
        }
        do {
            try await action()
            error = nil
            // the refresh after it no longer holds every button disabled for ~2 s
            Task { [weak self] in
                try? await Task.sleep(nanoseconds: 1_200_000_000)
                await self?.refresh()
            }
        } catch {
            self.error = error.localizedDescription
        }
    }

    func dialStep(_ steps: Int) async {
        let level = status?.headingLevel ?? -40
        await act { try await self.api.dialStep(steps, fromLevel: level) }
    }

    func snooze() async {
        WristAlarm.shared.silence(minutes: Double(status?.wakeAlert?.snoozeMin ?? 9))
        await act { try await self.api.snooze(minutes: self.status?.wakeAlert?.snoozeMin) }
    }

    /// "I'm awake right now" in the night, and why: the night goes on, the box counts it.
    @discardableResult
    func declareAwake(_ reason: String) async -> Bool {
        await act { try await self.api.nightAwake(reason: reason) }
        if error == nil { WKInterfaceDevice.current().play(.success) }
        return error == nil
    }

    func wakeUp() async {
        WristAlarm.shared.silence(minutes: 120)
        await act { try await self.api.wakeUp() }
        if error == nil {           // the morning light comes on
            wokeAt = Date()
            lightsOffAt = nil
            remember()
        }
    }
    func alarmOff() async {
        WristAlarm.shared.silence(minutes: 120)
        await act { try await self.api.alarmOff() }
        if error == nil {
            lightsOffAt = Date()
            remember()
        }
    }
    /// Wake lights and the light-therapy lamp off, and kept off for this wake-up.
    func lightsOff() async {
        await act { try await self.api.lightsOff() }
        if error == nil {
            lightsOffAt = Date()
            remember()
        }
    }
    // mirrored in UserDefaults (remember(...)): the Bed button intent reads them too
    var wokeAt: Date? = UserDefaults.standard.object(forKey: "woke.at") as? Date
    var lightsOffAt: Date? = UserDefaults.standard.object(forKey: "lights.off.at") as? Date

    private func remember() {
        UserDefaults.standard.set(wokeAt, forKey: "woke.at")
        UserDefaults.standard.set(lightsOffAt, forKey: "lights.off.at")
    }

    /// Ringing, snoozed, or the smart window's lights coming up: the alarm owns the screen.
    func alarmNear(now: Date = Date()) -> Bool {
        let s = status
        if let a = s?.wakeAlert, a.ringing == true || a.snoozedUntil != nil { return true }
        guard s?.isSessionRunning ?? false else { return false }
        return AlarmWindow.near(wake: s?.wakeDate(now: now), windowMin: s?.wake?.windowMin, now: now)
    }

    /// "I'm up" turned the morning light on, and it hasn't been turned off since.
    func morningLightOn(now: Date = Date()) -> Bool {
        AlarmWindow.morningLightOn(wokeAt: wokeAt, now: now)
            && (lightsOffAt.map { $0 < (wokeAt ?? .distantPast) } ?? true)
    }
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
