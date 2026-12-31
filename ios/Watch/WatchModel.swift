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
    var presence: Place {
        AutoOpen.presence(geofence: fence, place: place, boxAway: status?.away ?? today?.away)
    }
    /// For the stream's own start (`AutoOpen.certain`).
    var autoPresence: Place {
        AutoOpen.certain(geofence: fence, place: place, boxAway: status?.away ?? today?.away)
    }
    private var fence: Bool? {
        AutoOpen.watchGeofence(ownerHome: status?.ownerHome, place: place)
    }
    var away: Bool { presence == .away }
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
            Store.shared.defaults.set(place.rawValue, forKey: "watch.place")   // the widget's snapshot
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
            markNightAtHome()
            HeartStreamer.shared.note(status: st)
            HeartStreamer.shared.startIfNightNeedsIt(st, presence: autoPresence)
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

    private func markNightAtHome() {
        let now = Date()
        guard presence == .home, NightAtHome.counts(now) else { return }
        UserDefaults.standard.set(NightAtHome.night(now), forKey: NightAtHome.key)
    }

    // MARK: preheat / pre-cool (Shared/BedPrep.swift)

    var prepSending = false
    var prepFailed = false

    /// Success is felt only once the box shows it.
    func setPrep(_ dial: Int?) async {
        guard !prepSending else { return }
        prepSending = true
        prepFailed = false
        defer { prepSending = false }
        WKInterfaceDevice.current().play(.click)
        do {
            status = try await api.setBedPrep(dial)
            lastUpdated = Date()
            WKInterfaceDevice.current().play(.success)
        } catch {
            prepFailed = true
            WKInterfaceDevice.current().play(.failure)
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
        dropAlarmRetries()
        AlarmSwitch.markOn()        // the alarm is wanted again
        WristAlarm.shared.silence(minutes: Double(status?.wakeAlert?.snoozeMin ?? 9))
        await act { try await self.api.snooze(minutes: self.status?.wakeAlert?.snoozeMin) }
        noteFailure()
    }

    /// The alarm screen's own line when Snooze or I'm up didn't get through: the wrist is
    /// already quiet, so say it and tap it.
    var alarmNote: String?

    private func noteFailure() {
        alarmNote = error == nil ? nil : AlarmLine.failed
        if error != nil { WKInterfaceDevice.current().play(.failure) }
    }

    /// "I'm awake right now" in the night, and why: the night goes on, the box counts it.
    @discardableResult
    func declareAwake(_ reason: String) async -> Bool {
        await act { try await self.api.nightAwake(reason: reason) }
        if error == nil { WKInterfaceDevice.current().play(.success) }
        return error == nil
    }

    func wakeUp() async {
        dropAlarmRetries()
        WristAlarm.shared.silence(minutes: 120)
        await act { try await self.api.wakeUp() }
        noteFailure()
        if error == nil {           // the morning light comes on
            wokeAt = Date()
            lightsOffAt = nil
            remember()
        }
    }

    // MARK: tonight's alarm off, on again, or stopped (Shared/AlarmDelivery.swift)

    enum AlarmAction: Equatable {
        case idle
        case sending(AlarmGoal), done(AlarmGoal), failed(AlarmGoal)
    }

    var alarmAction: AlarmAction = .idle
    private var alarmRun = 0
    private var failedAt = Date.distantPast

    /// What was turned off from here, for "Turn back on".
    private struct Cleared {
        var time: String
        var windowMin: Int?
        var vibrationPower: Int?
        var at: Date
    }
    private var cleared: Cleared?

    var canTurnBackOn: Bool {
        guard let c = cleared else { return false }
        return Date().timeIntervalSince(c.at) < 16 * 3600
    }

    /// A failure the status has not since made good (it may still have arrived).
    var alarmFailed: Bool {
        guard case .failed(let goal) = alarmAction else { return false }
        // not still on the screen when the next morning's alarm rings
        guard Date().timeIntervalSince(failedAt) < 900 else { return false }
        guard let s = status else { return true }
        return !AlarmLine.isDone(goal, s)
    }

    var alarmResult: String? {
        switch alarmAction {
        case .idle: return nil
        case .sending(let g): return g == .turnOn ? "Turning it on…" : "Turning it off…"
        case .done(.turnOff): return "Alarm off tonight ✓"
        case .done(.stop): return "Stopped ✓"
        case .done(.turnOn): return "Alarm back on ✓"
        case .failed: return alarmFailed ? AlarmLine.failed : nil
        }
    }

    func alarmSheetOpened() {
        if case .done = alarmAction { alarmAction = .idle }
    }

    /// Snooze or I'm up: whatever "off" was still being retried gives way.
    private func dropAlarmRetries() {
        alarmRun += 1
        alarmAction = .idle
    }

    func turnOffAlarm() async { await end(.turnOff) }

    /// Stop it ringing (the lights too) and keep quiet for the rest of tonight.
    func stopAlarm() async { await end(.stop) }

    private func end(_ goal: AlarmGoal) async {
        if alarmAction == .sending(goal) { return }         // already being retried
        let started = Date()
        alarmRun += 1
        let run: Int = alarmRun
        alarmAction = .sending(goal)
        alarmNote = nil
        AlarmSwitch.markOff(started)
        remember(alarmOf: status, at: started)
        // the wrist goes quiet at once, whether or not the bed gets it (a failure says so)
        if goal == .stop || status?.wakeAlert?.ringing == true {
            WristAlarm.shared.silence(minutes: 120)
        }
        WatchPhoneLink.alarm(off: true)
        let api = self.api
        let before: String? = AlarmLine.time(status)
        let outcome = await AlarmRetry.carryOut(goal, send: {
            if goal == .stop { try await api.alarmOff() } else { try await api.clearWake() }
        }, status: { try await self.lookAtStatus() },
           cancelled: { run != self.alarmRun || AlarmSwitch.turnedOn(since: started) },
           replaced: { (s: BedStatus) -> Bool in AlarmLine.isNewAlarm(s, before: before) })
        guard run == alarmRun else { return }
        finish(goal, outcome)
        if goal == .stop && (outcome == .done || outcome == .notConfirmed) {
            lightsOffAt = Date()
            remember()
        }
    }

    func turnAlarmBackOn() async {
        guard let c = cleared, alarmAction != .sending(.turnOn) else { return }
        let started = Date()
        alarmRun += 1
        let run: Int = alarmRun
        alarmAction = .sending(.turnOn)
        AlarmSwitch.markOn(started)
        WristAlarm.shared.unsilence()
        let api = self.api
        let outcome = await AlarmRetry.carryOut(.turnOn, send: {
            try await api.setWake(time: c.time, windowMin: c.windowMin, vibrationPower: c.vibrationPower)
        }, status: { try await self.lookAtStatus() },
           cancelled: { run != self.alarmRun || AlarmSwitch.turnedOff(since: started) })
        // once the bed has it, so the phone reads the new status when it hears
        if outcome == .done || outcome == .notConfirmed { WatchPhoneLink.alarm(off: false) }
        guard run == alarmRun else { return }
        if outcome == .done { cleared = nil }
        finish(.turnOn, outcome)
    }

    private func finish(_ goal: AlarmGoal, _ outcome: AlarmOutcome) {
        switch outcome {
        case .done:
            alarmAction = .done(goal)
            WKInterfaceDevice.current().play(.success)
        case .cancelled:
            alarmAction = .idle
        case .notConfirmed, .notDelivered:
            failedAt = Date()
            alarmAction = .failed(goal)
            WKInterfaceDevice.current().play(.failure)
        }
    }

    private func remember(alarmOf s: BedStatus?, at: Date) {
        guard AlarmLine.canTurnOff(s), let t = s?.wake?.wakeTime ?? s?.wakeAlert?.bed?.time else { return }
        cleared = Cleared(time: String(t.prefix(5)), windowMin: s?.wake?.windowMin,
                          vibrationPower: s?.wake?.vibrationPower, at: at)
    }

    private func lookAtStatus() async throws -> BedStatus {
        let st = try await api.status()
        status = st
        lastUpdated = Date()
        return st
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
        WatchPhoneLink.flush()      // an "alarm off" said before the session was up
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
